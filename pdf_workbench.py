import bisect
import io
import json
import math
import os
import re
import sys
import tempfile
import traceback
import tkinter as tk
import webbrowser
from collections import OrderedDict, deque
from dataclasses import dataclass
from math import ceil
from tkinter import colorchooser, filedialog, messagebox, simpledialog, ttk

import fitz
from PIL import Image, ImageChops, ImageEnhance, ImageFilter, ImageOps, ImageTk


APP_NAME = "PDF Workbench"
MIN_DRAG_PIXELS = 4
APP_ICON_RELATIVE_PATH = os.path.join("assets", "pdf_workbench.ico")
PAGE_RENDER_CACHE_LIMIT = 12
PAGE_RENDER_CACHE_BYTES = 96 * 1024 * 1024
PAGE_PREFETCH_MAX_BYTES = 16 * 1024 * 1024
PAGE_PREFETCH_RADIUS = 1
CONTINUOUS_PAGE_GAP = 18
VIEWER_BG_DAY = "#73777d"
VIEWER_BG_NIGHT = "#1d2024"
THUMBNAIL_CACHE_LIMIT = 96
THUMBNAIL_BATCH_SIZE = 8
THUMBNAIL_ROW_HEIGHT = 200
THUMBNAIL_OVERSCAN = 2
ZOOM_MIN = 0.25
ZOOM_MAX = 5.0
MAX_RECENT_FILES = 10
MAX_FILE_STATES = 40
MAX_UNDO_STEPS = 10
MAX_UNDO_TOTAL_BYTES = 256 * 1024 * 1024
WHEEL_FLIP_COOLDOWN_MS = 350


@dataclass
class DrawState:
    tool: str = "pan"
    start_x: float | None = None
    start_y: float | None = None
    temp_item: int | None = None
    points: list[tuple[float, float]] | None = None


@dataclass
class TextEditTarget:
    page_index: int
    rect: fitz.Rect
    text: str
    font_size: float
    fontname: str
    color: tuple[float, float, float]


def normalize_rect(x0: float, y0: float, x1: float, y1: float) -> fitz.Rect:
    rect = fitz.Rect(x0, y0, x1, y1)
    rect.normalize()
    return rect


def hex_to_rgb(color: str) -> tuple[float, float, float]:
    color = color.lstrip("#")
    if len(color) != 6:
        return (0.0, 0.0, 0.0)
    return (
        int(color[0:2], 16) / 255,
        int(color[2:4], 16) / 255,
        int(color[4:6], 16) / 255,
    )


def fitz_rect_to_tuple(rect: fitz.Rect) -> tuple[float, float, float, float]:
    return (rect.x0, rect.y0, rect.x1, rect.y1)


def resource_path(relative_path: str) -> str:
    base_path = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base_path, relative_path)


def settings_file_path() -> str:
    base = os.environ.get("PDF_WORKBENCH_SETTINGS_DIR")
    if not base:
        base = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "PDF Workbench")
    return os.path.join(base, "settings.json")


def read_json_settings(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json_settings(path: str, data: dict) -> None:
    directory = os.path.dirname(path)
    try:
        os.makedirs(directory, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(prefix=".settings-", suffix=".json", dir=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
        os.replace(temp_path, path)
    except OSError:
        pass


def clamp_zoom(value: float) -> float:
    return max(ZOOM_MIN, min(ZOOM_MAX, value))


def parse_page_ranges(spec: str, page_count: int) -> list[int]:
    pages: list[int] = []
    for part in spec.replace(" ", "").split(","):
        if not part:
            continue
        first, dash, last = part.partition("-")
        try:
            start = int(first)
            end = int(last) if dash else start
        except ValueError:
            raise ValueError(f"Could not read '{part}'. Use page numbers like 3 or 2-5.") from None
        if min(start, end) < 1 or max(start, end) > page_count:
            raise ValueError(f"Pages must be between 1 and {page_count}.")
        if end >= start:
            pages.extend(range(start - 1, end))
        else:
            pages.extend(range(start - 1, end - 2, -1))
    if not pages:
        raise ValueError("No pages were given.")
    return pages


def split_every_n(page_count: int, n: int) -> list[tuple[int, int]]:
    if n < 1:
        raise ValueError("Pages per file must be at least 1.")
    ranges: list[tuple[int, int]] = []
    start = 0
    while start < page_count:
        end = min(start + n, page_count) - 1
        ranges.append((start, end))
        start += n
    return ranges


def split_at_bookmarks(toc: list, page_count: int) -> list[tuple[int, int]]:
    if page_count <= 0:
        return []
    found: set[int] = set()
    for entry in toc:
        try:
            level, page = int(entry[0]), int(entry[2])
        except (TypeError, ValueError, IndexError):
            continue
        if level == 1 and page >= 1:
            found.add(max(0, min(page_count - 1, page - 1)))
    if not found:
        return []
    boundaries = sorted({0, *found})
    ranges: list[tuple[int, int]] = []
    for index, start in enumerate(boundaries):
        end = boundaries[index + 1] - 1 if index + 1 < len(boundaries) else page_count - 1
        if end >= start:
            ranges.append((start, end))
    return ranges


def find_tessdata() -> str | None:
    env_dir = os.environ.get("TESSDATA_PREFIX")
    if env_dir and os.path.isdir(env_dir):
        return env_dir
    default_dir = r"C:\Program Files\Tesseract-OCR\tessdata"
    if os.path.isdir(default_dir):
        return default_dir
    return None


# Scan-cleanup image pipeline (pure stdlib + Pillow).

_DETECT_LONG_SIDE = 320
_DETECT_BLUR_RADIUS = 2
_MIN_COMPONENT_COVERAGE = 0.20
_MIN_QUAD_AREA_FRACTION = 0.25
_MIN_CORNER_SEPARATION_FRACTION = 0.05
_FALLBACK_INSET_FRACTION = 0.02
_BW_LOW = 120
_BW_HIGH = 200
_NEIGHBORS_8: tuple[tuple[int, int], ...] = (
    (-1, -1), (0, -1), (1, -1),
    (-1, 0), (1, 0),
    (-1, 1), (0, 1), (1, 1),
)


def auto_detect_document_quad(image: Image.Image) -> list[tuple[float, float]]:
    """Detect the 4 corners of a lighter document page on a darker background,
    in full-resolution image coordinates, ordered [TL, TR, BR, BL]. Never
    raises: failures fall back to the full-image corners inset by 2%."""
    orig_w, orig_h = image.size
    try:
        if orig_w < 2 or orig_h < 2:
            return _fallback_quad(orig_w, orig_h)
        long_side = max(orig_w, orig_h)
        scale = _DETECT_LONG_SIDE / float(long_side)
        small_w = max(1, round(orig_w * scale))
        small_h = max(1, round(orig_h * scale))
        small_gray = image.convert("L").resize((small_w, small_h), Image.Resampling.BILINEAR)
        blurred = small_gray.filter(ImageFilter.GaussianBlur(_DETECT_BLUR_RADIUS))
        threshold = _isodata_threshold(blurred.histogram())
        binary = blurred.point(lambda p: 255 if p > threshold else 0)
        pixels = list(binary.get_flattened_data())
        total_small_pixels = small_w * small_h
        size, corners = _find_largest_bright_component(pixels, small_w, small_h)
        if corners is None or size < _MIN_COMPONENT_COVERAGE * total_small_pixels:
            return _fallback_quad(orig_w, orig_h)
        inv_scale = 1.0 / scale
        tl, tr, br, bl = corners
        quad = [
            (tl[0] * inv_scale, tl[1] * inv_scale),
            (tr[0] * inv_scale, tr[1] * inv_scale),
            (br[0] * inv_scale, br[1] * inv_scale),
            (bl[0] * inv_scale, bl[1] * inv_scale),
        ]
        image_area = float(orig_w * orig_h)
        if image_area <= 0 or _polygon_area(quad) < _MIN_QUAD_AREA_FRACTION * image_area:
            return _fallback_quad(orig_w, orig_h)
        diagonal = math.hypot(orig_w, orig_h)
        min_corner_dist = _MIN_CORNER_SEPARATION_FRACTION * diagonal
        for i in range(4):
            for j in range(i + 1, 4):
                if math.hypot(quad[i][0] - quad[j][0], quad[i][1] - quad[j][1]) < min_corner_dist:
                    return _fallback_quad(orig_w, orig_h)
        return quad
    except Exception:
        return _fallback_quad(orig_w, orig_h)


def _fallback_quad(width: int, height: int) -> list[tuple[float, float]]:
    inset_x = width * _FALLBACK_INSET_FRACTION
    inset_y = height * _FALLBACK_INSET_FRACTION
    return [
        (inset_x, inset_y),
        (width - inset_x, inset_y),
        (width - inset_x, height - inset_y),
        (inset_x, height - inset_y),
    ]


def _isodata_threshold(histogram: list[int]) -> float:
    total = sum(histogram)
    if total == 0:
        return 128.0
    t = sum(i * c for i, c in enumerate(histogram)) / total
    for _ in range(30):
        low_sum = low_count = 0
        high_sum = high_count = 0
        for i, c in enumerate(histogram):
            if c == 0:
                continue
            if i <= t:
                low_sum += i * c
                low_count += c
            else:
                high_sum += i * c
                high_count += c
        low_mean = (low_sum / low_count) if low_count else t
        high_mean = (high_sum / high_count) if high_count else t
        new_t = (low_mean + high_mean) / 2.0
        if abs(new_t - t) < 0.5:
            return new_t
        t = new_t
    return t


def _find_largest_bright_component(
    pixels: list[int], width: int, height: int
) -> tuple[int, tuple | None]:
    visited = bytearray(width * height)
    best_size = 0
    best_corners = None
    for start_idx in range(width * height):
        if visited[start_idx] or not pixels[start_idx]:
            continue
        start_x = start_idx % width
        start_y = start_idx // width
        visited[start_idx] = 1
        queue: deque[tuple[int, int]] = deque([(start_x, start_y)])
        size = 0
        min_sum = max_sum = start_x + start_y
        min_diff = max_diff = start_x - start_y
        p_min_sum = p_max_sum = p_min_diff = p_max_diff = (start_x, start_y)
        while queue:
            x, y = queue.popleft()
            size += 1
            s = x + y
            d = x - y
            if s < min_sum:
                min_sum = s
                p_min_sum = (x, y)
            if s > max_sum:
                max_sum = s
                p_max_sum = (x, y)
            if d < min_diff:
                min_diff = d
                p_min_diff = (x, y)
            if d > max_diff:
                max_diff = d
                p_max_diff = (x, y)
            for dx, dy in _NEIGHBORS_8:
                nx = x + dx
                ny = y + dy
                if 0 <= nx < width and 0 <= ny < height:
                    nidx = ny * width + nx
                    if not visited[nidx] and pixels[nidx]:
                        visited[nidx] = 1
                        queue.append((nx, ny))
        if size > best_size:
            best_size = size
            best_corners = (p_min_sum, p_max_diff, p_max_sum, p_min_diff)
    return best_size, best_corners


def _polygon_area(points: list[tuple[float, float]]) -> float:
    n = len(points)
    total = 0.0
    for i in range(n):
        x1, y1 = points[i]
        x2, y2 = points[(i + 1) % n]
        total += x1 * y2 - x2 * y1
    return abs(total) / 2.0


def flatten_document(
    image: Image.Image, quad: list[tuple[float, float]], max_side: int = 3500
) -> Image.Image:
    """Perspective-extract `quad` (TL, TR, BR, BL) into a flat rectangle.
    PIL quirk: Image.transform(..., Image.QUAD, data) maps the OUTPUT rect
    onto a SOURCE quad whose 8 floats are ordered NW, SW, SE, NE."""
    tl, tr, br, bl = quad[0], quad[1], quad[2], quad[3]
    top_len = math.hypot(tr[0] - tl[0], tr[1] - tl[1])
    bottom_len = math.hypot(br[0] - bl[0], br[1] - bl[1])
    left_len = math.hypot(bl[0] - tl[0], bl[1] - tl[1])
    right_len = math.hypot(br[0] - tr[0], br[1] - tr[1])
    out_w = max(50, round((top_len + bottom_len) / 2.0))
    out_h = max(50, round((left_len + right_len) / 2.0))
    long_side = max(out_w, out_h)
    if long_side > max_side:
        factor = max_side / long_side
        out_w = max(50, round(out_w * factor))
        out_h = max(50, round(out_h * factor))
    data = (tl[0], tl[1], bl[0], bl[1], br[0], br[1], tr[0], tr[1])
    return image.transform((out_w, out_h), Image.QUAD, data, resample=Image.Resampling.BICUBIC)


def enhance_scan(image: Image.Image, mode: str) -> Image.Image:
    if mode == "original":
        return image.copy()
    if mode == "gray":
        return _enhance_gray(image)
    if mode == "bw":
        return _enhance_bw(image)
    if mode == "color":
        return _enhance_color(image)
    raise ValueError(f"Unknown enhance mode: {mode!r}")


def _flatten_illumination(gray: Image.Image, background: Image.Image | None = None) -> Image.Image:
    if background is None:
        long_side = max(gray.size)
        radius = max(1.0, long_side / 40.0)
        background = gray.filter(ImageFilter.GaussianBlur(radius=radius))
    return ImageChops.subtract(gray, background, scale=1.0, offset=255)


def _enhance_gray(image: Image.Image) -> Image.Image:
    gray = image.convert("L")
    flattened = _flatten_illumination(gray)
    result = ImageOps.autocontrast(flattened, cutoff=1)
    return result.filter(ImageFilter.UnsharpMask(radius=2, percent=50, threshold=2))


def _bw_curve() -> list[int]:
    span = _BW_HIGH - _BW_LOW
    lut = []
    for v in range(256):
        if v <= _BW_LOW:
            lut.append(0)
        elif v >= _BW_HIGH:
            lut.append(255)
        else:
            lut.append(round((v - _BW_LOW) * 255 / span))
    return lut


def _enhance_bw(image: Image.Image) -> Image.Image:
    return _enhance_gray(image).point(_bw_curve())


def _enhance_color(image: Image.Image) -> Image.Image:
    rgb = image.convert("RGB")
    shared_gray = rgb.convert("L")
    long_side = max(rgb.size)
    radius = max(1.0, long_side / 40.0)
    background = shared_gray.filter(ImageFilter.GaussianBlur(radius=radius))
    channels = rgb.split()
    flattened_channels = tuple(
        _flatten_illumination(channel, background=background) for channel in channels
    )
    merged = Image.merge("RGB", flattened_channels)
    result = ImageOps.autocontrast(merged, cutoff=1)
    result = ImageEnhance.Color(result).enhance(1.25)
    return result.filter(ImageFilter.UnsharpMask(radius=1.5, percent=40, threshold=2))


def process_scan(
    image: Image.Image,
    quad: list[tuple[float, float]] | None = None,
    mode: str = "gray",
    max_side: int = 3500,
) -> Image.Image:
    resolved_quad = quad if quad is not None else auto_detect_document_quad(image)
    return enhance_scan(flatten_document(image, resolved_quad, max_side), mode)


def int_to_rgb(color: int | None) -> tuple[float, float, float]:
    if color is None:
        return (0.0, 0.0, 0.0)
    return (
        ((color >> 16) & 255) / 255,
        ((color >> 8) & 255) / 255,
        (color & 255) / 255,
    )


def builtin_font_name(font_name: str | None) -> str:
    name = (font_name or "").lower()
    if "cour" in name or "mono" in name:
        return "cour"
    if "times" in name or "serif" in name:
        return "tiro"
    return "helv"


def clamp_rect(rect: fitz.Rect, bounds: fitz.Rect) -> fitz.Rect:
    return fitz.Rect(
        max(bounds.x0, rect.x0),
        max(bounds.y0, rect.y0),
        min(bounds.x1, rect.x1),
        min(bounds.y1, rect.y1),
    )


def inflate_rect(rect: fitz.Rect, amount: float, bounds: fitz.Rect) -> fitz.Rect:
    return clamp_rect(
        fitz.Rect(rect.x0 - amount, rect.y0 - amount, rect.x1 + amount, rect.y1 + amount),
        bounds,
    )


def expanded_text_rect(rect: fitz.Rect, text: str, font_size: float, page_rect: fitz.Rect) -> fitz.Rect:
    margin = 8
    max_width = max(40.0, page_rect.x1 - rect.x0 - margin)
    longest_line = max((len(line) for line in text.splitlines()), default=1)
    estimated_width = max(rect.width, min(max_width, longest_line * font_size * 0.62 + 16))
    usable_width = max(1.0, estimated_width - 8)
    estimated_lines = 0
    for line in text.splitlines() or [""]:
        estimated_lines += max(1, ceil((len(line) * font_size * 0.55) / usable_width))
    estimated_height = max(rect.height, estimated_lines * font_size * 1.35 + 10)
    return fitz.Rect(
        rect.x0,
        rect.y0,
        min(page_rect.x1 - margin, rect.x0 + estimated_width),
        min(page_rect.y1 - margin, rect.y0 + estimated_height),
    )


def page_has_redaction_annotations(page: fitz.Page) -> bool:
    for annot in page.annots() or []:
        if annot.type[0] == fitz.PDF_ANNOT_REDACT:
            return True
    return False


def replace_text_target(doc: fitz.Document, target: TextEditTarget, replacement_text: str) -> bool:
    page = doc.load_page(target.page_index)
    if page_has_redaction_annotations(page):
        raise ValueError("Apply or remove pending redaction areas on this page before editing existing text.")

    redaction_rect = inflate_rect(target.rect, 1.5, page.rect)
    redaction = page.add_redact_annot(redaction_rect, fill=(1, 1, 1))
    redaction.update()
    page.apply_redactions()

    text = replacement_text.rstrip()
    if not text:
        return True

    insert_rect = expanded_text_rect(target.rect, text, target.font_size, page.rect)
    for size in (target.font_size, target.font_size * 0.9, target.font_size * 0.8, 6.0):
        result = page.insert_textbox(
            insert_rect,
            text,
            fontsize=max(6.0, size),
            fontname=target.fontname,
            color=target.color,
            align=0,
        )
        if result >= 0:
            return True
    return False


class PDFWorkbench:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(APP_NAME)
        self._set_window_icon()
        self.settings = read_json_settings(settings_file_path())
        self.root.geometry(self._sanitized_geometry(self.settings.get("geometry")) or "1320x860")
        self.root.minsize(980, 680)

        self.doc: fitz.Document | None = None
        self._document_password = ""
        self.path: str | None = None
        self.current_page = 0
        self.zoom = 1.25
        self.dirty = False
        saved_dir = self.settings.get("last_open_dir")
        self.last_open_dir = saved_dir if isinstance(saved_dir, str) and os.path.isdir(saved_dir) else os.path.expanduser("~")

        saved_color = self.settings.get("active_color")
        self.active_color = saved_color if isinstance(saved_color, str) and saved_color.startswith("#") else "#f6c343"
        self.stroke_width = tk.DoubleVar(value=2.0)
        self.font_size = tk.DoubleVar(value=12.0)
        self.search_text = tk.StringVar()
        self.page_text = tk.StringVar(value="0")
        self.zoom_text = tk.StringVar(value="125%")
        self.status_text = tk.StringVar(value="Open a PDF to begin.")
        self.tool_var = tk.StringVar(value="pan")
        self.view_mode = tk.StringVar(value="single")
        self.draw = DrawState()

        self.page_origin = (24, 24)
        self.page_pixel_width = 0
        self.page_pixel_height = 0
        self.page_photo: ImageTk.PhotoImage | None = None
        self.page_photos: list[ImageTk.PhotoImage] = []
        self.displayed_pages: dict[int, tuple[float, float, int, int]] = {}
        self.active_drag_page: int | None = None
        self.thumbnail_images: list[ImageTk.PhotoImage] = []
        self.render_revision = 0
        self.page_render_cache: OrderedDict[tuple[int, int, int], tuple[ImageTk.PhotoImage, int, int]] = OrderedDict()
        self.page_prefetch_job: str | None = None
        self.thumbnail_cache: OrderedDict[tuple[int, int], ImageTk.PhotoImage] = OrderedDict()
        self.thumbnail_slots: dict[int, dict[str, object]] = {}
        self.thumbnail_job: str | None = None
        self._thumb_drag: dict | None = None
        self.search_hits: list[tuple[int, fitz.Rect]] = []
        self.search_query_cache = ""
        self.active_hit = -1
        self.search_results_summary = tk.StringVar(value="")
        self.text_editor: tk.Text | None = None
        self.text_editor_window: int | None = None
        self.text_editor_controls: ttk.Frame | None = None
        self.text_editor_controls_window: int | None = None
        self.text_editor_target: TextEditTarget | None = None
        self.left_panel_visible = self.settings.get("left_panel_visible", True) is not False
        self.right_panel_visible = self.settings.get("right_panel_visible", True) is not False
        self.recent_files: list[str] = [p for p in self.settings.get("recent_files", []) if isinstance(p, str)][:MAX_RECENT_FILES]
        raw_states = self.settings.get("file_states")
        self.file_states: dict[str, dict] = (
            {key: value for key, value in raw_states.items() if isinstance(value, dict)} if isinstance(raw_states, dict) else {}
        )
        self.undo_stack: list[bytes] = []
        self.redo_stack: list[bytes] = []
        self.last_wheel_flip_time = 0
        self.night_mode = tk.BooleanVar(value=self.settings.get("night_mode") is True)
        self.show_form_fields = tk.BooleanVar(value=True)
        self.pending_stamp_path: str | None = None
        self._page_sizes_cache: tuple[tuple[int, int], list[tuple[float, float]]] | None = None
        self._cont_offsets: list[float] = []
        self._cont_layout_cache: tuple | None = None
        self._cont_total_height = 1.0
        self._cont_visible_sig: tuple | None = None
        self._cont_navigation: tuple[float, int] | None = None
        self._cont_job: str | None = None
        self._pan_press_xy: tuple[int, int] | None = None
        self._hover_active = False
        self._page_links_cache: dict[int, tuple[int, list[dict]]] = {}
        self._widget_rects_cache: dict[int, tuple[int, list[tuple[fitz.Rect, int, str]]]] = {}
        self.form_editor: tk.Widget | None = None
        self.form_editor_window: int | None = None
        self.form_editor_target: tuple[int, tuple[float, float, float, float], str, int] | None = None

        self._build_styles()
        self._build_menu()
        self._build_ui()
        self._bind_shortcuts()
        self._apply_saved_panel_visibility()
        self._update_actions()

        if len(sys.argv) > 1 and os.path.exists(sys.argv[1]):
            self.root.after(150, lambda: self.open_path(sys.argv[1]))

    def _sanitized_geometry(self, geometry) -> str | None:
        if not isinstance(geometry, str):
            return None
        match = re.fullmatch(r"(\d+)x(\d+)(?:([+-]\d+)([+-]\d+))?", geometry)
        if match is None:
            return None
        width, height = int(match.group(1)), int(match.group(2))
        if width < 700 or height < 480:
            return None
        if match.group(3) is None:
            return geometry
        x, y = int(match.group(3)), int(match.group(4))
        if x < -40 or y < -40 or x > self.root.winfo_screenwidth() - 160 or y > self.root.winfo_screenheight() - 160:
            return f"{width}x{height}"
        return geometry

    def _apply_saved_panel_visibility(self) -> None:
        if not self.left_panel_visible:
            self.main_pane.forget(self.left_panel)
        if not self.right_panel_visible:
            self.main_pane.forget(self.right_panel)

    def _set_window_icon(self) -> None:
        icon_path = resource_path(APP_ICON_RELATIVE_PATH)
        if not os.path.exists(icon_path):
            return
        try:
            self.root.iconbitmap(icon_path)
        except tk.TclError:
            pass

    def _build_styles(self) -> None:
        self.style = ttk.Style()
        try:
            self.style.theme_use("clam")
        except tk.TclError:
            pass
        self.style.configure("Toolbar.TFrame", background="#eef1f4")
        self.style.configure("Side.TFrame", background="#f7f8fa")
        self.style.configure("Status.TLabel", padding=(8, 4))
        self.style.configure("Tool.TButton", padding=(8, 5))
        self.style.configure("Active.Tool.TButton", padding=(8, 5), relief="sunken")
        self.style.configure("Danger.TButton", foreground="#8a1f11")

    def _build_menu(self) -> None:
        menu = tk.Menu(self.root)
        self.root.config(menu=menu)

        file_menu = tk.Menu(menu, tearoff=False)
        file_menu.add_command(label="Open...", accelerator="Ctrl+O", command=self.open_file)
        self.recent_menu = tk.Menu(file_menu, tearoff=False)
        file_menu.add_cascade(label="Open Recent", menu=self.recent_menu)
        file_menu.add_command(label="Save", accelerator="Ctrl+S", command=self.save_file)
        file_menu.add_command(label="Save As...", accelerator="Ctrl+Shift+S", command=self.save_file_as)
        file_menu.add_separator()
        file_menu.add_command(label="Extract Pages...", command=self.extract_pages)
        file_menu.add_command(label="Combine PDFs into New File...", command=self.combine_pdfs)
        file_menu.add_command(label="Split PDF...", command=self.split_pdf)
        file_menu.add_command(label="Save Reduced Size Copy...", command=self.save_reduced_copy)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self.close)
        menu.add_cascade(label="File", menu=file_menu)

        edit_menu = tk.Menu(menu, tearoff=False)
        edit_menu.add_command(label="Undo", accelerator="Ctrl+Z", command=self.undo)
        edit_menu.add_command(label="Redo", accelerator="Ctrl+Y", command=self.redo)
        edit_menu.add_separator()
        edit_menu.add_command(label="Copy Current Page Text", command=self.copy_page_text)
        edit_menu.add_command(label="Document Properties...", command=self.document_properties)
        edit_menu.add_command(label="Find", accelerator="Ctrl+F", command=self.focus_search)
        edit_menu.add_separator()
        edit_menu.add_command(label="WYSIWYG Edit Text Tool", accelerator="Ctrl+E", command=lambda: self.set_tool("edit_text"))
        edit_menu.add_command(label="Erase Annotation Tool", command=lambda: self.set_tool("erase"))
        menu.add_cascade(label="Edit", menu=edit_menu)

        view_menu = tk.Menu(menu, tearoff=False)
        view_menu.add_command(label="Zoom In", accelerator="Ctrl++", command=self.zoom_in)
        view_menu.add_command(label="Zoom Out", accelerator="Ctrl+-", command=self.zoom_out)
        view_menu.add_command(label="Fit Width", accelerator="Ctrl+0", command=self.fit_width)
        view_menu.add_command(label="Fit Page", accelerator="Ctrl+2", command=self.fit_page)
        view_menu.add_command(label="Actual Size", accelerator="Ctrl+1", command=lambda: self.set_zoom(1.0))
        view_menu.add_separator()
        view_menu.add_radiobutton(label="Single Page View", value="single", variable=self.view_mode, command=self.set_view_mode_from_menu)
        view_menu.add_radiobutton(label="Continuous Scroll View", value="continuous", variable=self.view_mode, command=self.set_view_mode_from_menu)
        view_menu.add_radiobutton(label="Two Page Book View", value="spread", variable=self.view_mode, command=self.set_view_mode_from_menu)
        view_menu.add_separator()
        view_menu.add_checkbutton(label="Night Mode (Invert Page Colors)", variable=self.night_mode, command=self.toggle_night_mode)
        view_menu.add_checkbutton(label="Show Form Fields", variable=self.show_form_fields, command=self.render_page)
        view_menu.add_command(label="Show / Hide Thumbnails", command=self.toggle_thumbnails_panel)
        view_menu.add_command(label="Show / Hide Tools", command=self.toggle_tools_panel)
        view_menu.add_separator()
        view_menu.add_command(label="Previous Page", accelerator="Page Up", command=self.previous_page)
        view_menu.add_command(label="Next Page", accelerator="Page Down", command=self.next_page)
        view_menu.add_command(label="First Page", accelerator="Home", command=lambda: self.go_to_page(0))
        view_menu.add_command(label="Last Page", accelerator="End", command=self.go_to_last_page)
        menu.add_cascade(label="View", menu=view_menu)

        page_menu = tk.Menu(menu, tearoff=False)
        page_menu.add_command(label="Rotate Left", command=lambda: self.rotate_page(-90))
        page_menu.add_command(label="Rotate Right", command=lambda: self.rotate_page(90))
        page_menu.add_command(label="Rotate All Pages Left", command=lambda: self.rotate_all_pages(-90))
        page_menu.add_command(label="Rotate All Pages Right", command=lambda: self.rotate_all_pages(90))
        page_menu.add_command(label="Move Page Up", command=lambda: self.move_page(-1))
        page_menu.add_command(label="Move Page Down", command=lambda: self.move_page(1))
        page_menu.add_command(label="Duplicate Page", command=self.duplicate_page)
        page_menu.add_command(label="Insert Pages From PDF...", command=self.insert_pdf_pages)
        page_menu.add_command(label="Insert Image as Page...", command=self.insert_image_as_page)
        page_menu.add_separator()
        page_menu.add_command(label="Delete Page", command=self.delete_page)
        menu.add_cascade(label="Page", menu=page_menu)

        tools_menu = tk.Menu(menu, tearoff=False)
        for label, tool in [
            ("Pan / Scroll", "pan"),
            ("Select Text", "select_text"),
            ("Edit Existing Text", "edit_text"),
            ("Highlight", "highlight"),
            ("Text Box", "text"),
            ("Ink", "ink"),
            ("Rectangle", "rectangle"),
            ("Redaction Area", "redact"),
            ("Erase Annotation", "erase"),
        ]:
            tools_menu.add_radiobutton(label=label, value=tool, variable=self.tool_var, command=lambda t=tool: self.set_tool(t))
        tools_menu.add_separator()
        tools_menu.add_command(label="Scan Cleanup (Flatten Page)...", command=self.open_scan_cleanup)
        tools_menu.add_command(label="Place Image Stamp...", command=self.place_image_stamp)
        tools_menu.add_command(label="Make Searchable Copy (OCR)...", command=self.make_searchable_ocr)
        tools_menu.add_separator()
        tools_menu.add_command(label="Apply Redactions", command=self.apply_redactions)
        menu.add_cascade(label="Tools", menu=tools_menu)
        self.rebuild_recent_menu()

    def _build_ui(self) -> None:
        toolbar = ttk.Frame(self.root, style="Toolbar.TFrame")
        toolbar.pack(side=tk.TOP, fill=tk.X)

        self._toolbar_button(toolbar, "Open", self.open_file).pack(side=tk.LEFT, padx=(8, 3), pady=6)
        self._toolbar_button(toolbar, "Save", self.save_file).pack(side=tk.LEFT, padx=3, pady=6)
        self._toolbar_button(toolbar, "Undo", self.undo).pack(side=tk.LEFT, padx=3, pady=6)
        self._toolbar_button(toolbar, "Redo", self.redo).pack(side=tk.LEFT, padx=3, pady=6)
        self._toolbar_button(toolbar, "Pages", self.toggle_thumbnails_panel).pack(side=tk.LEFT, padx=3, pady=6)
        self._toolbar_button(toolbar, "Tools", self.toggle_tools_panel).pack(side=tk.LEFT, padx=3, pady=6)
        ttk.Separator(toolbar, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=6, pady=6)
        for label, mode in (("Single", "single"), ("Scroll", "continuous"), ("Spread", "spread")):
            ttk.Radiobutton(
                toolbar, text=label, value=mode, variable=self.view_mode,
                command=self.apply_view_mode_change, style="Toolbutton",
            ).pack(side=tk.LEFT, padx=1, pady=6)

        toolbar = ttk.Frame(self.root, style="Toolbar.TFrame")
        toolbar.pack(side=tk.TOP, fill=tk.X, padx=(6, 0))

        self._toolbar_button(toolbar, "<", self.previous_page, width=3).pack(side=tk.LEFT, padx=2, pady=6)
        self.page_entry = ttk.Entry(toolbar, width=6, textvariable=self.page_text)
        page_entry = self.page_entry
        page_entry.pack(side=tk.LEFT, padx=2, pady=6)
        page_entry.bind("<Return>", self.go_to_page_from_entry)
        self.page_count_label = ttk.Label(toolbar, text="/ 0")
        self.page_count_label.pack(side=tk.LEFT, padx=(1, 4))
        self._toolbar_button(toolbar, ">", self.next_page, width=3).pack(side=tk.LEFT, padx=2, pady=6)

        ttk.Separator(toolbar, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=6, pady=6)
        self._toolbar_button(toolbar, "-", self.zoom_out, width=3).pack(side=tk.LEFT, padx=2, pady=6)
        ttk.Label(toolbar, textvariable=self.zoom_text, width=6, anchor=tk.CENTER).pack(side=tk.LEFT, padx=2)
        self._toolbar_button(toolbar, "+", self.zoom_in, width=3).pack(side=tk.LEFT, padx=2, pady=6)
        self._toolbar_button(toolbar, "Fit", self.fit_width).pack(side=tk.LEFT, padx=3, pady=6)

        ttk.Separator(toolbar, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=6, pady=6)
        ttk.Label(toolbar, text="Find").pack(side=tk.LEFT, padx=(4, 2))
        self.search_entry = ttk.Entry(toolbar, width=28, textvariable=self.search_text)
        self.search_entry.pack(side=tk.LEFT, padx=2, pady=6)
        self.search_entry.bind("<Return>", lambda _event: self.find_next())
        self._toolbar_button(toolbar, "Prev", self.find_previous).pack(side=tk.LEFT, padx=2, pady=6)
        self._toolbar_button(toolbar, "Next", self.find_next).pack(side=tk.LEFT, padx=2, pady=6)
        self._toolbar_button(toolbar, "Highlight", self.highlight_search_matches).pack(side=tk.LEFT, padx=2, pady=6)

        main = ttk.PanedWindow(self.root, orient=tk.HORIZONTAL)
        main.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self.main_pane = main

        left = ttk.Frame(main, style="Side.TFrame", width=208)
        self.left_panel = left
        left.pack_propagate(False)
        self.left_tabs = ttk.Notebook(left)
        self.left_tabs.pack(fill=tk.BOTH, expand=True, padx=2, pady=(6, 2))
        thumbs_tab = ttk.Frame(self.left_tabs, style="Side.TFrame")
        self.thumbs_tab = thumbs_tab
        outline_tab = ttk.Frame(self.left_tabs, style="Side.TFrame")
        search_tab = ttk.Frame(self.left_tabs, style="Side.TFrame")
        self.left_tabs.add(thumbs_tab, text="Pages")
        self.left_tabs.add(outline_tab, text="Outline")
        self.left_tabs.add(search_tab, text="Search")

        self.outline_tree = ttk.Treeview(outline_tab, show="tree", selectmode="browse")
        outline_scroll = ttk.Scrollbar(outline_tab, orient=tk.VERTICAL, command=self.outline_tree.yview)
        self.outline_tree.configure(yscrollcommand=outline_scroll.set)
        self.outline_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        outline_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.outline_tree.bind("<<TreeviewSelect>>", self.on_outline_select)

        search_top = ttk.Frame(search_tab, style="Side.TFrame")
        search_top.pack(fill=tk.X, padx=4, pady=(6, 2))
        search_results_entry = ttk.Entry(search_top, textvariable=self.search_text)
        search_results_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        search_results_entry.bind("<Return>", lambda _event: self.populate_search_results())
        ttk.Button(search_top, text="List", command=self.populate_search_results).pack(side=tk.LEFT, padx=(4, 0))
        ttk.Label(search_tab, textvariable=self.search_results_summary).pack(fill=tk.X, padx=4, pady=(0, 4), anchor=tk.W)
        search_tree_frame = ttk.Frame(search_tab, style="Side.TFrame")
        search_tree_frame.pack(fill=tk.BOTH, expand=True, padx=4, pady=(0, 6))
        self.search_results_tree = ttk.Treeview(search_tree_frame, show="headings", columns=("page", "match"), selectmode="browse")
        self.search_results_tree.heading("page", text="Pg")
        self.search_results_tree.heading("match", text="Match")
        self.search_results_tree.column("page", width=34, anchor=tk.CENTER, stretch=False)
        self.search_results_tree.column("match", width=150, stretch=True)
        search_results_scroll = ttk.Scrollbar(search_tree_frame, orient=tk.VERTICAL, command=self.search_results_tree.yview)
        self.search_results_tree.configure(yscrollcommand=search_results_scroll.set)
        self.search_results_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        search_results_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.search_results_tree.bind("<<TreeviewSelect>>", self.on_search_result_select)

        self.thumb_canvas = tk.Canvas(thumbs_tab, width=182, highlightthickness=0, background="#f7f8fa", yscrollincrement=24)
        self.thumb_scroll = ttk.Scrollbar(thumbs_tab, orient=tk.VERTICAL, command=self.on_thumbnail_yview)
        self.thumb_canvas.bind("<Configure>", lambda _event: self.schedule_thumbnail_render())
        self.left_tabs.bind("<<NotebookTabChanged>>", lambda _event: self.schedule_thumbnail_render())
        self.thumb_canvas.bind("<MouseWheel>", self.on_thumbnail_mousewheel)
        self.thumb_canvas.bind("<Button-4>", self.on_thumbnail_mousewheel)
        self.thumb_canvas.bind("<Button-5>", self.on_thumbnail_mousewheel)
        self.thumb_canvas.configure(yscrollcommand=self.thumb_scroll.set)
        self.thumb_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.thumb_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        main.add(left, weight=0)

        viewer_frame = ttk.Frame(main)
        self.viewer_frame = viewer_frame
        self.canvas = tk.Canvas(viewer_frame, background=VIEWER_BG_NIGHT if self.night_mode.get() else VIEWER_BG_DAY, highlightthickness=0)
        self.v_scroll = ttk.Scrollbar(viewer_frame, orient=tk.VERTICAL, command=self.canvas.yview)
        self.h_scroll = ttk.Scrollbar(viewer_frame, orient=tk.HORIZONTAL, command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=self._on_canvas_yscroll, xscrollcommand=self.h_scroll.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.v_scroll.grid(row=0, column=1, sticky="ns")
        self.h_scroll.grid(row=1, column=0, sticky="ew")
        viewer_frame.rowconfigure(0, weight=1)
        viewer_frame.columnconfigure(0, weight=1)
        main.add(viewer_frame, weight=1)

        right = ttk.Frame(main, style="Side.TFrame", width=265)
        self.right_panel = right
        right.pack_propagate(False)
        self.tools_canvas = tk.Canvas(right, highlightthickness=0, background="#f7f8fa", yscrollincrement=24)
        tools_scroll = ttk.Scrollbar(right, orient=tk.VERTICAL, command=self.tools_canvas.yview)
        self.tools_canvas.configure(yscrollcommand=tools_scroll.set)
        tools_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.tools_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.tools_content = ttk.Frame(self.tools_canvas, style="Side.TFrame")
        tools_window = self.tools_canvas.create_window((0, 0), window=self.tools_content, anchor=tk.NW)
        self.tools_content.bind("<Configure>", lambda _event: self.tools_canvas.configure(scrollregion=self.tools_canvas.bbox("all")))
        self.tools_canvas.bind("<Configure>", lambda event: self.tools_canvas.itemconfigure(tools_window, width=event.width))
        self._build_tools_panel(self.tools_content)
        self._bind_tools_scroll(self.tools_canvas)
        main.add(right, weight=0)

        status = ttk.Label(self.root, textvariable=self.status_text, style="Status.TLabel", anchor=tk.W)
        status.pack(side=tk.BOTTOM, fill=tk.X)

        self.canvas.configure(takefocus=True)
        self.canvas.bind("<ButtonPress-1>", self.on_canvas_press)
        self.canvas.bind("<B1-Motion>", self.on_canvas_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_canvas_release)
        self.canvas.bind("<MouseWheel>", self.on_mousewheel)
        self.canvas.bind("<Button-4>", self.on_mousewheel)
        self.canvas.bind("<Button-5>", self.on_mousewheel)
        self.canvas.bind("<Button-3>", self.on_canvas_context)
        self.canvas.bind("<Motion>", self.on_canvas_motion)
        self.canvas.bind("<Up>", lambda _event: self._scroll_step(0, -2))
        self.canvas.bind("<Down>", lambda _event: self._scroll_step(0, 2))
        self.canvas.bind("<Left>", lambda _event: self._scroll_step(-2, 0))
        self.canvas.bind("<Right>", lambda _event: self._scroll_step(2, 0))
        self._build_context_menu()

    def _build_context_menu(self) -> None:
        menu = tk.Menu(self.canvas, tearoff=False)
        menu.add_command(label="Copy Page Text", command=self.copy_page_text)
        menu.add_separator()
        menu.add_command(label="Rotate Left", command=lambda: self.rotate_page(-90))
        menu.add_command(label="Rotate Right", command=lambda: self.rotate_page(90))
        menu.add_command(label="Duplicate Page", command=self.duplicate_page)
        menu.add_command(label="Delete Page", command=self.delete_page)
        menu.add_separator()
        menu.add_command(label="Fit Width", command=self.fit_width)
        menu.add_command(label="Fit Page", command=self.fit_page)
        self.canvas_menu = menu

    def on_canvas_context(self, event) -> None:
        if self.doc is None:
            return
        location = self.event_to_page_location(event)
        if location is not None and location[0] != self.current_page:
            self.current_page = location[0]
            self._update_actions()
            self.update_thumbnail_selection()
        try:
            self.canvas_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.canvas_menu.grab_release()

    def _scroll_step(self, dx: int, dy: int) -> None:
        if self.doc is None:
            return
        if dx:
            self.canvas.xview_scroll(dx, "units")
        if dy:
            self.canvas.yview_scroll(dy, "units")

    def _build_tools_panel(self, parent: ttk.Frame) -> None:
        ttk.Label(parent, text="Tools", font=("Segoe UI", 10, "bold")).pack(anchor=tk.W, padx=12, pady=(10, 6))

        tool_grid = ttk.Frame(parent, style="Side.TFrame")
        tool_grid.pack(fill=tk.X, padx=10)
        tools = [
            ("Pan", "pan"),
            ("Select Text", "select_text"),
            ("Edit Text", "edit_text"),
            ("Highlight", "highlight"),
            ("Text", "text"),
            ("Ink", "ink"),
            ("Box", "rectangle"),
            ("Redact", "redact"),
            ("Erase", "erase"),
        ]
        for index, (label, tool) in enumerate(tools):
            btn = ttk.Radiobutton(tool_grid, text=label, value=tool, variable=self.tool_var, command=lambda t=tool: self.set_tool(t))
            btn.grid(row=index // 2, column=index % 2, sticky="ew", padx=2, pady=2)
        tool_grid.columnconfigure(0, weight=1)
        tool_grid.columnconfigure(1, weight=1)

        color_frame = ttk.LabelFrame(parent, text="Appearance")
        color_frame.pack(fill=tk.X, padx=10, pady=10)
        self.color_swatch = tk.Label(color_frame, background=self.active_color, width=4, relief=tk.RIDGE)
        self.color_swatch.grid(row=0, column=0, padx=8, pady=8, sticky=tk.W)
        ttk.Button(color_frame, text="Color", command=self.choose_color).grid(row=0, column=1, padx=4, pady=8, sticky=tk.W)
        ttk.Label(color_frame, text="Line").grid(row=1, column=0, padx=8, pady=4, sticky=tk.W)
        ttk.Spinbox(color_frame, from_=0.5, to=12, increment=0.5, textvariable=self.stroke_width, width=6).grid(row=1, column=1, padx=4, pady=4, sticky=tk.W)
        ttk.Label(color_frame, text="Text").grid(row=2, column=0, padx=8, pady=4, sticky=tk.W)
        ttk.Spinbox(color_frame, from_=6, to=72, increment=1, textvariable=self.font_size, width=6).grid(row=2, column=1, padx=4, pady=4, sticky=tk.W)

        search_frame = ttk.LabelFrame(parent, text="Text")
        search_frame.pack(fill=tk.X, padx=10, pady=4)
        ttk.Button(search_frame, text="Copy Page Text", command=self.copy_page_text).pack(fill=tk.X, padx=8, pady=(8, 4))
        ttk.Button(search_frame, text="Highlight All Matches", command=lambda: self.highlight_search_matches(all_pages=True)).pack(fill=tk.X, padx=8, pady=(0, 8))

        page_frame = ttk.LabelFrame(parent, text="Page Operations")
        page_frame.pack(fill=tk.X, padx=10, pady=10)
        ttk.Button(page_frame, text="Rotate Left", command=lambda: self.rotate_page(-90)).grid(row=0, column=0, sticky="ew", padx=4, pady=4)
        ttk.Button(page_frame, text="Rotate Right", command=lambda: self.rotate_page(90)).grid(row=0, column=1, sticky="ew", padx=4, pady=4)
        ttk.Button(page_frame, text="Move Up", command=lambda: self.move_page(-1)).grid(row=1, column=0, sticky="ew", padx=4, pady=4)
        ttk.Button(page_frame, text="Move Down", command=lambda: self.move_page(1)).grid(row=1, column=1, sticky="ew", padx=4, pady=4)
        ttk.Button(page_frame, text="Duplicate", command=self.duplicate_page).grid(row=2, column=0, sticky="ew", padx=4, pady=4)
        ttk.Button(page_frame, text="Insert PDF", command=self.insert_pdf_pages).grid(row=2, column=1, sticky="ew", padx=4, pady=4)
        ttk.Button(page_frame, text="Extract...", command=self.extract_pages).grid(row=3, column=0, sticky="ew", padx=4, pady=4)
        ttk.Button(page_frame, text="Delete Page", command=self.delete_page, style="Danger.TButton").grid(row=3, column=1, sticky="ew", padx=4, pady=4)
        ttk.Button(page_frame, text="Apply Redactions", command=self.apply_redactions, style="Danger.TButton").grid(row=4, column=0, columnspan=2, sticky="ew", padx=4, pady=(8, 6))
        page_frame.columnconfigure(0, weight=1)
        page_frame.columnconfigure(1, weight=1)

    def _bind_tools_scroll(self, widget: tk.Widget) -> None:
        if not isinstance(widget, (tk.Spinbox, ttk.Spinbox)):
            widget.bind("<MouseWheel>", self.on_tools_mousewheel)
        for child in widget.winfo_children():
            self._bind_tools_scroll(child)

    def on_tools_mousewheel(self, event) -> str:
        self.tools_canvas.yview_scroll(-3 if event.delta > 0 else 3, "units")
        return "break"

    def _toolbar_button(self, parent: tk.Widget, text: str, command, width: int | None = None) -> ttk.Button:
        kwargs = {"text": text, "command": command, "width": max(4, len(text) + 1)}
        if width is not None:
            kwargs["width"] = width
        return ttk.Button(parent, **kwargs)

    def toggle_thumbnails_panel(self) -> None:
        if self.left_panel_visible:
            self.main_pane.forget(self.left_panel)
            self.left_panel_visible = False
            self.cancel_thumbnail_job()
            self.set_status("Thumbnails panel hidden.")
        else:
            self.main_pane.insert(0, self.left_panel, weight=0)
            self.left_panel_visible = True
            self.render_thumbnails()
            self.set_status("Thumbnails panel shown.")

    def toggle_tools_panel(self) -> None:
        if self.right_panel_visible:
            self.main_pane.forget(self.right_panel)
            self.right_panel_visible = False
            self.set_status("Tools panel hidden.")
        else:
            self.main_pane.add(self.right_panel, weight=0)
            self.right_panel_visible = True
            self.set_status("Tools panel shown.")

    def toggle_spread_mode(self) -> None:
        self.view_mode.set("single" if self.view_mode.get() == "spread" else "spread")
        self.apply_view_mode_change()

    def toggle_continuous_mode(self) -> None:
        self.view_mode.set("single" if self.view_mode.get() == "continuous" else "continuous")
        self.apply_view_mode_change()

    def set_view_mode_from_menu(self) -> None:
        self.apply_view_mode_change()

    def apply_view_mode_change(self) -> None:
        if self.doc is None:
            return
        if self.view_mode.get() == "continuous":
            self.go_to_page(self.current_page)
        else:
            self.render_page()
        self.update_thumbnail_selection()
        mode = {
            "spread": "Two page book view",
            "continuous": "Continuous scroll view",
        }.get(self.view_mode.get(), "Single page view")
        self.set_status(f"{mode}.")

    def toggle_night_mode(self) -> None:
        self.canvas.configure(background=VIEWER_BG_NIGHT if self.night_mode.get() else VIEWER_BG_DAY)
        self.invalidate_render_caches()
        self.render_page()
        self.update_thumbnail_selection()
        self.set_status("Night mode on." if self.night_mode.get() else "Night mode off.")

    def _bind_shortcuts(self) -> None:
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.bind("<Control-o>", lambda _event: self.open_file())
        self.root.bind("<Control-s>", lambda _event: self.save_file())
        self.root.bind("<Control-S>", lambda _event: self.save_file_as())
        self.root.bind("<Control-e>", lambda _event: self.set_tool("edit_text"))
        self.root.bind("<Control-f>", lambda _event: self.focus_search())
        self.root.bind("<Control-g>", lambda _event: self.focus_page_entry())
        self.root.bind("<Control-z>", lambda _event: None if self._typing_focus() else self.undo())
        self.root.bind("<Control-y>", lambda _event: None if self._typing_focus() else self.redo())
        self.root.bind("<Control-Z>", lambda _event: None if self._typing_focus() else self.redo())
        self.root.bind("<Control-plus>", lambda _event: self.zoom_in())
        self.root.bind("<Control-equal>", lambda _event: self.zoom_in())
        self.root.bind("<Control-minus>", lambda _event: self.zoom_out())
        self.root.bind("<Control-0>", lambda _event: self.fit_width())
        self.root.bind("<Control-Key-1>", lambda _event: self.set_zoom(1.0))
        self.root.bind("<Control-Key-2>", lambda _event: self.fit_page())
        self.root.bind("<F3>", lambda _event: self.find_next())
        self.root.bind("<Shift-F3>", lambda _event: self.find_previous())
        self.root.bind("<Escape>", self.on_escape)
        self.root.bind("<Home>", lambda _event: None if self._keyboard_nav_blocked() else self.go_to_page(0))
        self.root.bind("<End>", lambda _event: None if self._keyboard_nav_blocked() else self.go_to_last_page())
        self.root.bind("<space>", self.on_space)
        self.root.bind("<Shift-space>", lambda event: self.on_space(event, reverse=True))
        self.root.bind("<Prior>", lambda _event: None if self._typing_focus() else self.previous_page())
        self.root.bind("<Next>", lambda _event: None if self._typing_focus() else self.next_page())

    def _typing_focus(self) -> bool:
        try:
            widget = self.root.focus_get()
        except (KeyError, tk.TclError):
            return True
        return isinstance(widget, (tk.Entry, ttk.Entry, tk.Text, tk.Spinbox, ttk.Spinbox, tk.Listbox))

    def _keyboard_nav_blocked(self) -> bool:
        if self._typing_focus():
            return True
        try:
            widget = self.root.focus_get()
        except (KeyError, tk.TclError):
            return True
        if widget is None:
            return False
        try:
            widget_class = widget.winfo_class()
        except tk.TclError:
            return True
        return widget_class in {
            "TButton",
            "TRadiobutton",
            "TCheckbutton",
            "TNotebook",
            "Treeview",
            "Button",
            "Radiobutton",
            "Checkbutton",
        }

    def focus_page_entry(self) -> None:
        self.page_entry.focus_set()
        self.page_entry.select_range(0, tk.END)

    def on_space(self, _event=None, reverse: bool = False) -> None:
        if self.doc is None or self._keyboard_nav_blocked():
            return
        if self.view_mode.get() == "continuous":
            self.canvas.yview_scroll(-1 if reverse else 1, "pages")
            return
        top, bottom = self.canvas.yview()
        if reverse:
            if top <= 0.001:
                if self.current_page > 0:
                    self.previous_page()
                    self.canvas.yview_moveto(1.0)
            else:
                self.canvas.yview_scroll(-1, "pages")
        else:
            if bottom >= 0.999:
                if self.current_page < self.doc.page_count - 1:
                    self.next_page()
            else:
                self.canvas.yview_scroll(1, "pages")

    def on_escape(self, _event=None) -> None:
        if self.form_editor is not None:
            self.destroy_form_editor()
            self.set_status("Cancelled form edit.")
            return
        if self.text_editor is not None:
            self.cancel_wysiwyg_text_edit()
            return
        if self.tool_var.get() == "stamp":
            self.cleanup_temp_drawings()
            self.pending_stamp_path = None
            self.set_tool("pan")
            return
        if self.draw.temp_item is not None or self.draw.points:
            self.cleanup_temp_drawings()
            return
        if self.search_hits or self.search_query_cache:
            self.clear_search_results()
            self.canvas.delete("search")
            self.set_status("Cleared search results.")

    def go_to_last_page(self) -> None:
        if self.doc is not None:
            self.go_to_page(self.doc.page_count - 1)

    def _require_doc(self) -> bool:
        if self.doc is None:
            self.set_status("Open a PDF first.")
            return False
        return True

    def _update_actions(self) -> None:
        if self.doc is None:
            self.page_text.set("0")
            self.page_count_label.config(text="/ 0")
            self.zoom_text.set(f"{round(self.zoom * 100)}%")
            return
        page_count = self.doc.page_count
        self.current_page = max(0, min(self.current_page, page_count - 1))
        self.page_text.set(str(self.current_page + 1))
        self.page_count_label.config(text=f"/ {page_count}")
        self.zoom_text.set(f"{round(self.zoom * 100)}%")
        suffix = " *" if self.dirty else ""
        name = os.path.basename(self.path) if self.path else "Untitled PDF"
        self.root.title(f"{APP_NAME} - {name}{suffix}")

    def set_status(self, message: str) -> None:
        self.status_text.set(message)

    def mark_dirty(self) -> None:
        self.invalidate_render_caches()
        self.dirty = True
        self._update_actions()

    def clear_search_results(self) -> None:
        self.search_hits.clear()
        self.search_query_cache = ""
        self.active_hit = -1
        self.search_results_tree.delete(*self.search_results_tree.get_children())
        self.search_results_summary.set("")

    def cancel_thumbnail_job(self) -> None:
        if self.thumbnail_job is not None:
            try:
                self.root.after_cancel(self.thumbnail_job)
            except tk.TclError:
                pass
            self.thumbnail_job = None

    def cancel_page_prefetch_job(self) -> None:
        if self.page_prefetch_job is not None:
            try:
                self.root.after_cancel(self.page_prefetch_job)
            except tk.TclError:
                pass
            self.page_prefetch_job = None

    def invalidate_render_caches(self) -> None:
        self.cancel_page_prefetch_job()
        self.render_revision += 1
        self.page_render_cache.clear()
        self.thumbnail_cache.clear()
        for slot in self.thumbnail_slots.values():
            label = slot.get("thumb")
            if isinstance(label, (tk.Label, tk.Button)):
                label.configure(image="", text="...")
            slot.pop("photo", None)

    def reset_render_caches(self) -> None:
        self.cancel_thumbnail_job()
        self.cancel_page_prefetch_job()
        self.render_revision += 1
        self.page_render_cache.clear()
        self.thumbnail_cache.clear()
        self._clear_thumbnail_slots()
        self.thumbnail_images.clear()
        self._page_links_cache.clear()
        self._widget_rects_cache.clear()
        self._page_sizes_cache = None
        self._cont_layout_cache = None
        self._cont_offsets = []
        self._cont_visible_sig = None
        self._cont_navigation = None
        if self._cont_job is not None:
            self.root.after_cancel(self._cont_job)
            self._cont_job = None

    def confirm_discard_changes(self) -> bool:
        if not self.dirty:
            return True
        response = messagebox.askyesnocancel(
            "Unsaved changes",
            "Save changes before continuing?",
            parent=self.root,
        )
        if response is None:
            return False
        if response:
            return self.save_file()
        return True

    def open_file(self) -> None:
        if not self.confirm_discard_changes():
            return
        path = filedialog.askopenfilename(
            title="Open PDF",
            initialdir=self.last_open_dir,
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")],
        )
        if path:
            self.open_path(path)

    def open_path(self, path: str) -> None:
        try:
            doc = fitz.open(path)
            password = ""
            if doc.needs_pass:
                password = simpledialog.askstring("Password Required", "Enter the PDF password:", show="*", parent=self.root)
                if password is None:
                    doc.close()
                    return
                if not doc.authenticate(password):
                    doc.close()
                    messagebox.showerror("Open Failed", "The password was not accepted.", parent=self.root)
                    return
            if self.doc is not None:
                self.remember_file_state()
                self.doc.close()
            self.doc = doc
            self._document_password = password
            self.path = os.path.abspath(path)
            self.last_open_dir = os.path.dirname(self.path)
            self.current_page = 0
            self.dirty = False
            self.undo_stack.clear()
            self.redo_stack.clear()
            self.reset_render_caches()
            self.clear_search_results()
            self.search_text.set("")
            self.root.update_idletasks()
            self.canvas.yview_moveto(0.0)
            self.canvas.xview_moveto(0.0)
            if self.apply_file_state():
                state = self.file_states[self._file_state_key(self.path)]
                self.go_to_page(self.current_page)
                self.restore_scroll_state(state)
            else:
                self.fit_width()
            self.render_thumbnails()
            self.update_thumbnail_selection(reveal=True)
            self.populate_outline()
            self.add_recent_file(self.path)
            self.save_settings()
            if getattr(self.doc, "is_form_pdf", False):
                self.set_status(f"Opened {os.path.basename(path)}. This PDF has form fields — click one with the Pan tool to fill it.")
            else:
                self.set_status(f"Opened {os.path.basename(path)}.")
        except Exception as exc:
            messagebox.showerror("Open Failed", f"Could not open the PDF.\n\n{exc}", parent=self.root)

    def save_file(self) -> bool:
        if not self._require_doc():
            return False
        if not self.path:
            return self.save_file_as()
        return self._save_to_original_path()

    def save_file_as(self) -> bool:
        if not self._require_doc():
            return False
        default_name = os.path.basename(self.path) if self.path else "document.pdf"
        path = filedialog.asksaveasfilename(
            title="Save PDF As",
            initialdir=self.last_open_dir,
            initialfile=default_name,
            defaultextension=".pdf",
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")],
        )
        if not path:
            return False
        return self._save_to_path(path)

    def _save_to_original_path(self) -> bool:
        assert self.doc is not None and self.path is not None
        return self._save_to_path(self.path)

    def _open_snapshot(self, data: bytes) -> fitz.Document:
        doc = fitz.open(stream=data, filetype="pdf")
        if doc.needs_pass and not doc.authenticate(self._document_password):
            doc.close()
            raise ValueError("Could not unlock the document copy.")
        return doc

    def _save_to_path(self, path: str) -> bool:
        assert self.doc is not None
        path = os.path.abspath(path)
        temp_path = None
        try:
            fd, temp_path = tempfile.mkstemp(prefix=".pdf-workbench-", suffix=".pdf", dir=os.path.dirname(path))
            os.close(fd)
            self.doc.save(temp_path, garbage=4, deflate=True, encryption=fitz.PDF_ENCRYPT_KEEP)
            with fitz.open(temp_path) as check:
                if check.needs_pass and not check.authenticate(self._document_password):
                    raise ValueError("Could not verify the saved PDF password.")
                if check.page_count != self.doc.page_count:
                    raise ValueError("The saved PDF has an unexpected page count.")
            # Windows cannot replace a file held by MuPDF. Keep an editable,
            # authenticated copy alive before releasing the original handle.
            if self.doc.name and self._file_state_key(self.doc.name) == self._file_state_key(path):
                detached = self._open_snapshot(self.doc.tobytes(encryption=fitz.PDF_ENCRYPT_KEEP))
                self.doc.close()
                self.doc = detached
            with open(temp_path, "rb+") as handle:
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
        except Exception as exc:
            messagebox.showerror("Save Failed", f"Could not save the PDF. Your edits are still open; retry Save or use Save As.\n\n{exc}", parent=self.root)
            return False
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
        self.path = path
        self.last_open_dir = os.path.dirname(path)
        self.dirty = False
        self._update_actions()
        self.add_recent_file(path)
        self.save_settings()
        self.set_status(f"Saved {os.path.basename(path)}.")
        return True

    def close(self) -> None:
        if not self.confirm_discard_changes():
            return
        self.destroy_text_editor()
        self.destroy_form_editor()
        self.cancel_page_prefetch_job()
        self.cancel_thumbnail_job()
        if self._cont_job is not None:
            try:
                self.root.after_cancel(self._cont_job)
            except tk.TclError:
                pass
            self._cont_job = None
        self.save_settings()
        if self.doc is not None:
            self.doc.close()
        self.root.destroy()

    def _file_state_key(self, path: str) -> str:
        return os.path.normcase(os.path.abspath(path))

    def remember_file_state(self) -> None:
        if self.doc is None or not self.path:
            return
        key = self._file_state_key(self.path)
        self.file_states.pop(key, None)
        self.file_states[key] = {
            "page": self.current_page,
            "zoom": round(self.zoom, 4),
            "view": self.view_mode.get(),
            "scroll_x": self.canvas.xview()[0],
            "scroll_y": self.canvas.yview()[0],
        }
        if self.view_mode.get() == "continuous" and self._cont_offsets:
            top = self.canvas.canvasy(0)
            page = self._continuous_page_at(top)
            self.file_states[key].update(
                scroll_page=page,
                scroll_offset=(top - self._cont_offsets[page]) / self.zoom,
            )
        while len(self.file_states) > MAX_FILE_STATES:
            self.file_states.pop(next(iter(self.file_states)))

    def apply_file_state(self) -> bool:
        if self.doc is None or not self.path:
            return False
        state = self.file_states.get(self._file_state_key(self.path))
        if not isinstance(state, dict):
            return False
        try:
            self.current_page = max(0, min(int(state.get("page", 0)), self.doc.page_count - 1))
            self.zoom = clamp_zoom(float(state.get("zoom", self.zoom)))
        except (TypeError, ValueError):
            return False
        if state.get("view") in ("single", "spread", "continuous"):
            self.view_mode.set(state["view"])
        return True

    def restore_scroll_state(self, state: dict) -> None:
        try:
            x = float(state.get("scroll_x", 0))
            y = float(state.get("scroll_y", 0))
            if not math.isfinite(x) or not math.isfinite(y):
                return
            self.canvas.xview_moveto(max(0, min(1, x)))
            if self.view_mode.get() == "continuous":
                if "scroll_page" not in state:
                    return
                page = max(0, min(len(self._cont_offsets) - 1, int(state["scroll_page"])))
                offset = float(state.get("scroll_offset", 0))
                if not math.isfinite(offset):
                    return
                height = self._page_sizes_points()[page][1]
                offset = max(-CONTINUOUS_PAGE_GAP / self.zoom, min(height, offset))
                y = (self._cont_offsets[page] + offset * self.zoom) / self._cont_total_height
            self.canvas.yview_moveto(max(0, min(1, y)))
            if self.view_mode.get() == "continuous":
                self.render_page()
        except (TypeError, ValueError, OverflowError):
            return

    def save_settings(self) -> None:
        self.remember_file_state()
        write_json_settings(
            settings_file_path(),
            {
                "geometry": self.root.geometry(),
                "last_open_dir": self.last_open_dir,
                "active_color": self.active_color,
                "left_panel_visible": self.left_panel_visible,
                "right_panel_visible": self.right_panel_visible,
                "night_mode": self.night_mode.get(),
                "recent_files": self.recent_files,
                "file_states": self.file_states,
            },
        )

    def add_recent_file(self, path: str) -> None:
        path = os.path.abspath(path)
        key = os.path.normcase(path)
        self.recent_files = [p for p in self.recent_files if os.path.normcase(p) != key]
        self.recent_files.insert(0, path)
        del self.recent_files[MAX_RECENT_FILES:]
        self.rebuild_recent_menu()

    def rebuild_recent_menu(self) -> None:
        self.recent_menu.delete(0, tk.END)
        if not self.recent_files:
            self.recent_menu.add_command(label="(No recent files)", state=tk.DISABLED)
            return
        for index, path in enumerate(self.recent_files, start=1):
            directory = os.path.dirname(path)
            if len(directory) > 46:
                directory = "…" + directory[-45:]
            self.recent_menu.add_command(
                label=f"{index}. {os.path.basename(path)}  ({directory})",
                command=lambda p=path: self.open_recent(p),
            )
        self.recent_menu.add_separator()
        self.recent_menu.add_command(label="Clear List", command=self.clear_recent_files)

    def open_recent(self, path: str) -> None:
        if not os.path.exists(path):
            self.recent_files = [p for p in self.recent_files if os.path.normcase(p) != os.path.normcase(path)]
            self.rebuild_recent_menu()
            self.set_status(f"File no longer exists: {os.path.basename(path)}.")
            return
        if not self.confirm_discard_changes():
            return
        self.open_path(path)

    def clear_recent_files(self) -> None:
        self.recent_files.clear()
        self.rebuild_recent_menu()
        self.save_settings()

    def push_undo(self) -> bool:
        if self.doc is None:
            return False
        try:
            data = self.doc.tobytes(encryption=fitz.PDF_ENCRYPT_KEEP)
        except Exception:
            self.undo_stack.clear()
            self.redo_stack.clear()
            return False
        self.undo_stack.append(data)
        self.redo_stack.clear()
        self._trim_undo_stack()
        return True

    def discard_last_undo(self) -> None:
        if self.undo_stack:
            self.undo_stack.pop()

    def _trim_undo_stack(self) -> None:
        while len(self.undo_stack) > MAX_UNDO_STEPS:
            self.undo_stack.pop(0)
        while len(self.undo_stack) > 1 and sum(len(item) for item in self.undo_stack) > MAX_UNDO_TOTAL_BYTES:
            self.undo_stack.pop(0)

    def undo(self) -> None:
        if self.doc is None or not self.undo_stack:
            self.set_status("Nothing to undo.")
            return
        try:
            current = self.doc.tobytes(encryption=fitz.PDF_ENCRYPT_KEEP)
        except Exception as exc:
            self.set_status(f"Undo failed: {exc}")
            return
        self.redo_stack.append(current)
        self._restore_snapshot(self.undo_stack.pop())
        self.set_status("Undid the last document change.")

    def redo(self) -> None:
        if self.doc is None or not self.redo_stack:
            self.set_status("Nothing to redo.")
            return
        try:
            current = self.doc.tobytes(encryption=fitz.PDF_ENCRYPT_KEEP)
        except Exception as exc:
            self.set_status(f"Redo failed: {exc}")
            return
        self.undo_stack.append(current)
        self._restore_snapshot(self.redo_stack.pop())
        self.set_status("Redid the last document change.")

    def _restore_snapshot(self, data: bytes) -> None:
        self.destroy_text_editor()
        page_number = self.current_page
        restored = self._open_snapshot(data)
        if self.doc is not None:
            self.doc.close()
        self.doc = restored
        self.current_page = max(0, min(page_number, self.doc.page_count - 1))
        self.dirty = True
        self.clear_search_results()
        self.reset_render_caches()
        self.go_to_page(self.current_page)
        self.render_thumbnails()
        self.populate_outline()

    @property
    def page_render_cache_bytes(self) -> int:
        # Tk stores display pixels as four bytes, independently of the RGB input.
        return sum(width * height * 4 for _, width, height in self.page_render_cache.values())

    def get_page_render(self, page_index: int, zoom: float) -> tuple[ImageTk.PhotoImage, int, int]:
        assert self.doc is not None
        zoom_key = int(round(zoom * 1000))
        cache_key = (self.render_revision, page_index, zoom_key)
        cached = self.page_render_cache.get(cache_key)
        if cached is not None:
            self.page_render_cache.move_to_end(cache_key)
            return cached
        page = self.doc.load_page(page_index)
        matrix = fitz.Matrix(zoom, zoom)
        pixel_rect = (page.rect * matrix).irect
        estimated_bytes = pixel_rect.width * pixel_rect.height * 4
        while self.page_render_cache and (
            len(self.page_render_cache) >= PAGE_RENDER_CACHE_LIMIT
            or self.page_render_cache_bytes + estimated_bytes > PAGE_RENDER_CACHE_BYTES
        ):
            self.page_render_cache.popitem(last=False)
        pix = page.get_pixmap(matrix=matrix, alpha=False, annots=True)
        image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        if self.night_mode.get():
            image = ImageOps.invert(image)
        photo = ImageTk.PhotoImage(image)
        cached = (photo, pix.width, pix.height)
        if pix.width * pix.height * 4 <= PAGE_RENDER_CACHE_BYTES:
            self.page_render_cache[cache_key] = cached
        return cached

    def schedule_page_prefetch(self) -> None:
        self.cancel_page_prefetch_job()
        if self.doc is None or self.view_mode.get() == "continuous":
            return
        self.page_prefetch_job = self.root.after(90, self.prefetch_adjacent_pages)

    def prefetch_adjacent_pages(self) -> None:
        self.page_prefetch_job = None
        if self.doc is None:
            return
        zoom_key = int(round(self.zoom * 1000))
        candidates: list[int] = []
        visible = sorted(self.displayed_pages) or [self.current_page]
        for offset in range(1, PAGE_PREFETCH_RADIUS + 1):
            candidates.extend([visible[-1] + offset, visible[0] - offset])
        for page_index in candidates:
            if page_index < 0 or page_index >= self.doc.page_count:
                continue
            cache_key = (self.render_revision, page_index, zoom_key)
            if cache_key in self.page_render_cache:
                continue
            try:
                rect = (self.doc.load_page(page_index).rect * fitz.Matrix(self.zoom, self.zoom)).irect
                size = rect.width * rect.height * 4
                if size > PAGE_PREFETCH_MAX_BYTES or self.page_render_cache_bytes + size > PAGE_RENDER_CACHE_BYTES:
                    continue
                self.get_page_render(page_index, self.zoom)
            except Exception:
                return
            self.page_prefetch_job = self.root.after(90, self.prefetch_adjacent_pages)
            break

    def render_page(self) -> None:
        if self.text_editor is not None:
            self.destroy_text_editor()
        if self.form_editor is not None:
            self.destroy_form_editor()
        if self.doc is None or self.doc.page_count == 0:
            self.canvas.delete("all")
            self._update_actions()
            return
        try:
            self.canvas.delete("all")
            self.displayed_pages.clear()
            self.page_photos.clear()
            self.page_photo = None
            mode = self.view_mode.get()
            if mode == "spread":
                self.render_spread_pages()
            elif mode == "continuous":
                self.render_continuous_pages()
            else:
                self.render_single_page()
            self.draw_search_overlays()
            self.draw_form_field_outlines()
            self._update_actions()
            self.schedule_page_prefetch()
        except Exception as exc:
            self.set_status(f"Render failed: {exc}")

    def render_single_page(self) -> None:
        self.page_photo, self.page_pixel_width, self.page_pixel_height = self.get_page_render(self.current_page, self.zoom)
        self.page_photos = [self.page_photo]
        x0, y0 = self.page_origin
        self.draw_page_frame(x0, y0, self.page_pixel_width, self.page_pixel_height)
        self.canvas.create_image(x0, y0, image=self.page_photo, anchor=tk.NW)
        self.displayed_pages[self.current_page] = (x0, y0, self.page_pixel_width, self.page_pixel_height)
        self.canvas.configure(scrollregion=(0, 0, self.page_pixel_width + (2 * x0), self.page_pixel_height + (2 * y0)))

    def spread_pages_for_current(self) -> tuple[int | None, int | None]:
        if self.doc is None or self.doc.page_count == 0:
            return (None, None)
        if self.current_page <= 0:
            return (None, 0)
        left = 1 + ((self.current_page - 1) // 2) * 2
        right = left + 1 if left + 1 < self.doc.page_count else None
        return (left, right)

    def render_spread_pages(self) -> None:
        assert self.doc is not None
        left_page, right_page = self.spread_pages_for_current()
        gap = 24
        x0, y0 = self.page_origin
        page_specs: list[tuple[int | None, ImageTk.PhotoImage | None, int, int]] = []
        reference_page = right_page if right_page is not None else left_page
        reference_width = reference_height = 0
        if reference_page is not None:
            rect = (self.doc.load_page(reference_page).rect * fitz.Matrix(self.zoom, self.zoom)).irect
            reference_width, reference_height = rect.width, rect.height

        for page_index in (left_page, right_page):
            if page_index is None:
                page_specs.append((None, None, reference_width, reference_height))
                continue
            photo, width, height = self.get_page_render(page_index, self.zoom)
            self.page_photos.append(photo)
            page_specs.append((page_index, photo, width, height))

        cursor_x = x0
        max_height = 0
        total_width = 0
        for index, (page_index, photo, width, height) in enumerate(page_specs):
            if width <= 0 or height <= 0:
                continue
            self.draw_page_frame(cursor_x, y0, width, height)
            if photo is not None and page_index is not None:
                self.canvas.create_image(cursor_x, y0, image=photo, anchor=tk.NW)
                self.displayed_pages[page_index] = (cursor_x, y0, width, height)
            max_height = max(max_height, height)
            total_width += width
            if index == 0:
                cursor_x += width + gap
                total_width += gap

        self.page_pixel_width = max(1, total_width)
        self.page_pixel_height = max(1, max_height)
        self.canvas.configure(scrollregion=(0, 0, self.page_pixel_width + (2 * x0), self.page_pixel_height + (2 * y0)))

    def draw_page_frame(self, x0: float, y0: float, width: int, height: int) -> None:
        night = self.night_mode.get()
        self.canvas.create_rectangle(
            x0 - 1,
            y0 - 1,
            x0 + width + 1,
            y0 + height + 1,
            fill="#101214" if night else "#ffffff",
            outline="#3c4046" if night else "#50545a",
            width=1,
        )

    def _page_sizes_points(self) -> list[tuple[float, float]]:
        assert self.doc is not None
        key = (self.doc.page_count, self.render_revision)
        if self._page_sizes_cache is not None and self._page_sizes_cache[0] == key:
            return self._page_sizes_cache[1]
        sizes = []
        for page_index in range(self.doc.page_count):
            rect = self.doc.load_page(page_index).rect
            sizes.append((rect.width, rect.height))
        self._page_sizes_cache = (key, sizes)
        return sizes

    def _continuous_layout(self) -> tuple[list[float], float, float]:
        key = (self.render_revision, self.zoom, self.doc.page_count)
        if self._cont_layout_cache is not None and self._cont_layout_cache[0] == key:
            return self._cont_layout_cache[1]
        sizes = self._page_sizes_points()
        x0, y0 = self.page_origin
        offsets: list[float] = []
        cursor = float(y0)
        max_width = 1.0
        for width, height in sizes:
            offsets.append(cursor)
            cursor += height * self.zoom + CONTINUOUS_PAGE_GAP
            max_width = max(max_width, width * self.zoom)
        total_height = cursor - CONTINUOUS_PAGE_GAP + y0
        layout = (offsets, max_width, total_height)
        self._cont_layout_cache = (key, layout)
        return layout

    def _prepare_continuous_view(self) -> None:
        offsets, max_width, total_height = self._continuous_layout()
        self._cont_offsets = offsets
        self._cont_total_height = max(1.0, total_height)
        self.canvas.configure(scrollregion=(0, 0, max_width + 2 * self.page_origin[0], self._cont_total_height))

    def render_continuous_pages(self) -> None:
        assert self.doc is not None
        offsets, max_width, total_height = self._continuous_layout()
        self._cont_offsets = offsets
        self._cont_total_height = max(1.0, total_height)
        x0, y0 = self.page_origin
        self.canvas.configure(scrollregion=(0, 0, max_width + 2 * x0, self._cont_total_height))
        sizes = self._page_sizes_points()
        view_height = max(1, self.canvas.winfo_height())
        view_top = self.canvas.canvasy(0)
        view_bottom = view_top + view_height
        margin = view_height
        first = max(0, bisect.bisect_right(offsets, view_top - margin) - 1)
        for page_index in range(first, len(offsets)):
            offset = offsets[page_index]
            if offset > view_bottom + margin:
                break
            page_width = sizes[page_index][0] * self.zoom
            page_x = x0 + max(0.0, (max_width - page_width) / 2)
            try:
                photo, pixel_width, pixel_height = self.get_page_render(page_index, self.zoom)
            except Exception:
                continue
            self.page_photos.append(photo)
            self.draw_page_frame(page_x, offset, pixel_width, pixel_height)
            self.canvas.create_image(page_x, offset, image=photo, anchor=tk.NW)
            self.displayed_pages[page_index] = (page_x, offset, pixel_width, pixel_height)
        if self.displayed_pages:
            top_page = min(self.displayed_pages)
            self.page_pixel_width = self.displayed_pages[top_page][2]
            self.page_pixel_height = self.displayed_pages[top_page][3]
        self._cont_visible_sig = self._continuous_signature()

    def _continuous_signature(self) -> tuple:
        return (
            tuple(sorted(self.displayed_pages)),
            int(round(self.zoom * 1000)),
            self.render_revision,
            int(self.canvas.canvasy(0)),
        )

    def _continuous_page_at(self, canvas_y: float) -> int:
        if not self._cont_offsets:
            return 0
        return max(0, min(len(self._cont_offsets) - 1, bisect.bisect_right(self._cont_offsets, canvas_y) - 1))

    def _on_canvas_yscroll(self, first: str, last: str) -> None:
        self.v_scroll.set(first, last)
        if self.doc is not None and self.view_mode.get() == "continuous":
            self.schedule_continuous_render()

    def schedule_continuous_render(self) -> None:
        if self._cont_job is not None:
            return
        self._cont_job = self.root.after(25, self._continuous_render_tick)

    def _continuous_render_tick(self) -> None:
        self._cont_job = None
        if self.doc is None or self.view_mode.get() != "continuous":
            return
        if self.text_editor is not None or self.form_editor is not None:
            return
        visible_top = self.canvas.canvasy(0)
        if self._cont_navigation is not None and abs(visible_top - self._cont_navigation[0]) < 1:
            reading_page = self._cont_navigation[1]
        else:
            self._cont_navigation = None
            reading_page = self._continuous_page_at(visible_top + 10)
        if reading_page != self.current_page:
            self.current_page = reading_page
            self._update_actions()
            self.update_thumbnail_selection(reveal=True)
        view_height = max(1, self.canvas.winfo_height())
        needs_render = self._cont_visible_sig is None
        if not needs_render:
            prev_pages, prev_zoom, prev_revision, prev_top = self._cont_visible_sig
            if prev_zoom != int(round(self.zoom * 1000)) or prev_revision != self.render_revision:
                needs_render = True
            elif abs(prev_top - int(visible_top)) > view_height // 2:
                needs_render = True
            else:
                first = self._continuous_page_at(visible_top)
                last = self._continuous_page_at(visible_top + view_height)
                if not prev_pages or first < prev_pages[0] or last > prev_pages[-1]:
                    needs_render = True
        if needs_render:
            self.render_page()

    def render_thumbnails(self) -> None:
        self.cancel_thumbnail_job()
        self._clear_thumbnail_slots()
        self._thumb_drag = None
        count = self.doc.page_count if self.doc is not None else 0
        self.thumb_canvas.configure(scrollregion=(0, 0, 1, count * THUMBNAIL_ROW_HEIGHT))
        self.schedule_thumbnail_render(delay=1)

    def _clear_thumbnail_slots(self) -> None:
        for slot in self.thumbnail_slots.values():
            self.thumb_canvas.delete(slot["window"])
            slot["frame"].destroy()
        self.thumbnail_slots.clear()

    def _sync_thumbnail_slots(self, visible: set[int]) -> None:
        for page_index in set(self.thumbnail_slots) - visible:
            slot = self.thumbnail_slots.pop(page_index)
            self.thumb_canvas.delete(slot["window"])
            slot["frame"].destroy()
        width = max(140, self.thumb_canvas.winfo_width() - 16)
        for slot in self.thumbnail_slots.values():
            self.thumb_canvas.itemconfigure(slot["window"], width=width)
        for page_index in sorted(visible - self.thumbnail_slots.keys()):
            frame = tk.Frame(self.thumb_canvas, background="#f7f8fa")
            border = "#1c6fb8" if page_index == self.current_page else "#c5cbd3"
            thumb = tk.Label(
                frame,
                text="...",
                background="#ffffff",
                foreground="#6b7280",
                borderwidth=2,
                relief=tk.SOLID,
                highlightbackground=border,
                highlightthickness=2,
                compound=tk.CENTER,
                cursor="hand2",
                takefocus=False,
            )
            text = tk.Label(frame, text=str(page_index + 1), background="#f7f8fa", foreground="#24272c")
            thumb.place(relx=0.5, y=6, anchor=tk.N, width=128, height=168)
            text.place(relx=0.5, y=176, anchor=tk.N, width=80, height=22)
            window = self.thumb_canvas.create_window(
                (8, page_index * THUMBNAIL_ROW_HEIGHT), window=frame,
                anchor=tk.NW, width=width, height=THUMBNAIL_ROW_HEIGHT,
            )
            self.thumbnail_slots[page_index] = {"frame": frame, "thumb": thumb, "text": text, "window": window}
            for widget in (frame, text):
                widget.configure(cursor="hand2")
            for widget in (frame, thumb, text):
                widget.bind("<ButtonPress-1>", lambda event, i=page_index: self.on_thumb_press(i, event))
                widget.bind("<B1-Motion>", self.on_thumb_motion)
                widget.bind("<ButtonRelease-1>", self.on_thumb_release)
            for widget in (frame, thumb, text):
                widget.bind("<MouseWheel>", self.on_thumbnail_mousewheel)
                widget.bind("<Button-4>", self.on_thumbnail_mousewheel)
                widget.bind("<Button-5>", self.on_thumbnail_mousewheel)

    def on_thumbnail_yview(self, *args) -> None:
        self.thumb_canvas.yview(*args)
        self.schedule_thumbnail_render(delay=15)

    def on_thumbnail_mousewheel(self, event) -> str:
        if event.num == 4:
            delta = 120
        elif event.num == 5:
            delta = -120
        else:
            delta = event.delta
        self.thumb_canvas.yview_scroll(-3 if delta > 0 else 3, "units")
        self.schedule_thumbnail_render(delay=15)
        return "break"

    def schedule_thumbnail_render(self, delay: int = 30) -> None:
        self.cancel_thumbnail_job()
        if not self._thumbnails_active():
            return
        self.thumbnail_job = self.root.after(delay, self.render_visible_thumbnails)

    def _thumbnails_active(self) -> bool:
        return self.doc is not None and self.left_panel_visible and self.left_tabs.select() == str(self.thumbs_tab)

    def visible_thumbnail_indices(self) -> set[int]:
        if self.doc is None:
            return set()
        top = max(0, self.thumb_canvas.canvasy(0))
        bottom = top + max(1, self.thumb_canvas.winfo_height())
        first = max(0, int(top // THUMBNAIL_ROW_HEIGHT) - THUMBNAIL_OVERSCAN)
        last = min(self.doc.page_count, int(bottom // THUMBNAIL_ROW_HEIGHT) + THUMBNAIL_OVERSCAN + 1)
        visible = set(range(first, last))
        if self._thumb_drag is not None:
            visible.add(self._thumb_drag["source"])
        return visible

    def render_visible_thumbnails(self) -> None:
        self.thumbnail_job = None
        if not self._thumbnails_active():
            return
        visible = self.visible_thumbnail_indices()
        self._sync_thumbnail_slots(visible)
        pending = [
            page_index
            for page_index in sorted(visible)
            if (self.render_revision, page_index) not in self.thumbnail_cache or "photo" not in self.thumbnail_slots.get(page_index, {})
        ]
        for page_index in pending[:THUMBNAIL_BATCH_SIZE]:
            self.render_thumbnail(page_index)
        self.trim_thumbnail_cache(visible)
        if len(pending) > THUMBNAIL_BATCH_SIZE:
            self.schedule_thumbnail_render(delay=20)

    def render_thumbnail(self, page_index: int) -> None:
        if self.doc is None or page_index < 0 or page_index >= self.doc.page_count:
            return
        slot = self.thumbnail_slots.get(page_index)
        if slot is None:
            return
        cache_key = (self.render_revision, page_index)
        photo = self.thumbnail_cache.get(cache_key)
        if photo is None:
            page = self.doc.load_page(page_index)
            page_rect = page.rect
            scale = min(120 / page_rect.width, 160 / page_rect.height, 0.35)
            pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False, annots=True)
            image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            if self.night_mode.get():
                image = ImageOps.invert(image)
            photo = ImageTk.PhotoImage(image)
            self.thumbnail_cache[cache_key] = photo
        self.thumbnail_cache.move_to_end(cache_key)
        thumb = slot.get("thumb")
        if isinstance(thumb, (tk.Label, tk.Button)):
            thumb.configure(image=photo, text="")
        slot["photo"] = photo

    def trim_thumbnail_cache(self, keep: set[int]) -> None:
        keep_keys = {(self.render_revision, index) for index in keep}
        while len(self.thumbnail_cache) > THUMBNAIL_CACHE_LIMIT:
            remove_key = None
            for cache_key in self.thumbnail_cache.keys():
                if cache_key not in keep_keys:
                    remove_key = cache_key
                    break
            if remove_key is None:
                break
            self.thumbnail_cache.pop(remove_key, None)
            _, page_index = remove_key
            slot = self.thumbnail_slots.get(page_index)
            if slot is not None and page_index not in keep:
                thumb = slot.get("thumb")
                if isinstance(thumb, (tk.Label, tk.Button)):
                    thumb.configure(image="", text="...")
                slot.pop("photo", None)

    def update_thumbnail_selection(self, reveal: bool = False) -> None:
        if reveal and self.doc is not None and self._thumb_drag is None:
            top = self.thumb_canvas.canvasy(0)
            height = max(1, self.thumb_canvas.winfo_height())
            row_top = self.current_page * THUMBNAIL_ROW_HEIGHT
            row_bottom = row_top + THUMBNAIL_ROW_HEIGHT
            if row_top < top or row_bottom > top + height:
                target = row_top if row_top < top else max(0, row_bottom - height)
                self.thumb_canvas.yview_moveto(target / max(1, self.doc.page_count * THUMBNAIL_ROW_HEIGHT))
        for page_index, slot in self.thumbnail_slots.items():
            thumb = slot.get("thumb")
            if isinstance(thumb, (tk.Label, tk.Button)):
                border = "#1c6fb8" if page_index == self.current_page else "#c5cbd3"
                thumb.configure(highlightbackground=border)
        self.schedule_thumbnail_render()

    def on_thumb_press(self, page_index: int, event) -> None:
        self._thumb_drag = {"source": page_index, "target": page_index, "y": event.y_root, "dragging": False}

    def on_thumb_motion(self, event) -> None:
        if self._thumb_drag is None or self.doc is None:
            return
        if not self._thumb_drag["dragging"] and abs(event.y_root - self._thumb_drag["y"]) <= 14:
            return
        self._thumb_drag["dragging"] = True
        canvas_y = self.thumb_canvas.canvasy(event.y_root - self.thumb_canvas.winfo_rooty())
        target = max(0, min(self.doc.page_count - 1, int(canvas_y // THUMBNAIL_ROW_HEIGHT)))
        self._thumb_drag["target"] = target
        for page_index, slot in self.thumbnail_slots.items():
            frame = slot.get("frame")
            if isinstance(frame, tk.Frame):
                frame.configure(background="#cfe3f7" if page_index == target else "#f7f8fa")

    def on_thumb_release(self, _event) -> None:
        drag = self._thumb_drag
        self._thumb_drag = None
        for slot in self.thumbnail_slots.values():
            frame = slot.get("frame")
            if isinstance(frame, tk.Frame):
                frame.configure(background="#f7f8fa")
        if drag is None or self.doc is None:
            return
        source = drag["source"]
        if not drag["dragging"]:
            self.open_thumbnail_page(source)
            return
        target = drag["target"]
        if target == source:
            return
        move_to = target if source > target else (target + 1 if target + 1 < self.doc.page_count else -1)
        self.push_undo()
        self.doc.move_page(source, move_to)
        self.current_page = target
        self.clear_search_results()
        self.mark_dirty()
        self.render_page()
        self.render_thumbnails()
        self.populate_outline()
        self.set_status(f"Moved page {source + 1} to position {target + 1}.")

    def populate_outline(self) -> None:
        tree = getattr(self, "outline_tree", None)
        if tree is None:
            return
        tree.delete(*tree.get_children())
        if self.doc is None:
            return
        try:
            toc = self.doc.get_toc(simple=True)
        except Exception:
            toc = []
        if not toc:
            tree.insert("", tk.END, text="(No outline in this PDF)", values=(-1,))
            return
        parents: dict[int, str] = {0: ""}
        for entry in toc:
            try:
                level, title, page = int(entry[0]), str(entry[1]), int(entry[2])
            except (TypeError, ValueError, IndexError):
                continue
            parent = ""
            for shallower in range(level - 1, -1, -1):
                if shallower in parents:
                    parent = parents[shallower]
                    break
            node = tree.insert(parent, tk.END, text=title.strip() or "(Untitled)", values=(page,), open=level < 2)
            parents[level] = node
            for deeper in [key for key in parents if key > level]:
                parents.pop(deeper)

    def on_outline_select(self, _event=None) -> None:
        if self.doc is None:
            return
        selection = self.outline_tree.selection()
        if not selection:
            return
        values = self.outline_tree.item(selection[0], "values")
        try:
            page = int(values[0]) if values else -1
        except (TypeError, ValueError):
            return
        if page >= 1:
            self.go_to_page(page - 1)

    def open_thumbnail_page(self, page_index: int) -> None:
        self.go_to_page(page_index)
        self.canvas.focus_set()

    def go_to_page(self, page_index: int) -> None:
        if not self._require_doc():
            return
        self.current_page = max(0, min(page_index, self.doc.page_count - 1))
        if self.view_mode.get() == "continuous":
            self._prepare_continuous_view()
            target = max(0.0, self._cont_offsets[self.current_page] - 10)
            self.canvas.yview_moveto(target / self._cont_total_height)
            self._cont_navigation = (self.canvas.canvasy(0), self.current_page)
            self.render_page()
        else:
            self.render_page()
            self.canvas.yview_moveto(0.0)
        self.update_thumbnail_selection(reveal=True)

    def go_to_page_from_entry(self, _event=None) -> None:
        if not self._require_doc():
            return
        try:
            page_num = int(self.page_text.get())
        except ValueError:
            self._update_actions()
            return
        self.go_to_page(page_num - 1)

    def previous_page(self) -> None:
        if self.doc is None or self.current_page <= 0:
            return
        if self.view_mode.get() == "spread":
            left_page, _right_page = self.spread_pages_for_current()
            target = 0 if left_page is None or left_page <= 1 else left_page - 2
            self.go_to_page(target)
        else:
            self.go_to_page(self.current_page - 1)

    def next_page(self) -> None:
        if self.doc is None or self.current_page >= self.doc.page_count - 1:
            return
        if self.view_mode.get() == "spread":
            if self.current_page == 0:
                target = 1
            else:
                left_page, _right_page = self.spread_pages_for_current()
                target = (left_page or self.current_page) + 2
            self.go_to_page(min(target, self.doc.page_count - 1))
        else:
            self.go_to_page(self.current_page + 1)

    def zoom_in(self) -> None:
        self.set_zoom(self.zoom * 1.15)

    def zoom_out(self) -> None:
        self.set_zoom(self.zoom / 1.15)

    def set_zoom(self, new_zoom: float, anchor: tuple[int, int] | None = None) -> None:
        if self.doc is None:
            return
        new_zoom = clamp_zoom(new_zoom)
        if abs(new_zoom - self.zoom) < 1e-9:
            return
        if anchor is None:
            anchor = (max(1, self.canvas.winfo_width()) // 2, max(1, self.canvas.winfo_height()) // 2)
        anchor_x, anchor_y = anchor
        old_zoom = self.zoom
        if self.view_mode.get() == "continuous" and self._cont_offsets:
            anchor_canvas_y = self.canvas.canvasy(anchor_y)
            page_index = self._continuous_page_at(anchor_canvas_y)
            page_y = (anchor_canvas_y - self._cont_offsets[page_index]) / old_zoom
            self._cont_navigation = None
            self.zoom = new_zoom
            self._prepare_continuous_view()
            if page_index < len(self._cont_offsets):
                top = self._cont_offsets[page_index] + page_y * new_zoom - anchor_y
                self.canvas.yview_moveto(max(0.0, top) / self._cont_total_height)
            self.render_page()
            return
        page_x = (self.canvas.canvasx(anchor_x) - self.page_origin[0]) / old_zoom
        page_y = (self.canvas.canvasy(anchor_y) - self.page_origin[1]) / old_zoom
        self.zoom = new_zoom
        self.render_page()
        self._scroll_canvas_to(
            self.page_origin[0] + page_x * new_zoom - anchor_x,
            self.page_origin[1] + page_y * new_zoom - anchor_y,
        )

    def _scroll_canvas_to(self, left: float, top: float) -> None:
        region = str(self.canvas.cget("scrollregion")).split()
        if len(region) != 4:
            return
        width, height = float(region[2]), float(region[3])
        if width > 0:
            self.canvas.xview_moveto(max(0.0, left) / width)
        if height > 0:
            self.canvas.yview_moveto(max(0.0, top) / height)

    def _viewer_canvas_size(self) -> tuple[int, int]:
        width = self.canvas.winfo_width()
        height = self.canvas.winfo_height()
        if width < 50:
            width = 820
        if height < 50:
            height = 640
        return (max(200, width - 72), max(200, height - 56))

    def _spread_layout_size(self) -> tuple[float, float] | None:
        left_page, right_page = self.spread_pages_for_current()
        pages = [page_index for page_index in (left_page, right_page) if page_index is not None]
        if not pages:
            return None
        total_width = sum(self.doc.load_page(page_index).rect.width for page_index in pages) + (24 if len(pages) == 2 else 0)
        if left_page is None and right_page is not None:
            total_width = (self.doc.load_page(right_page).rect.width * 2) + 24
        max_height = max(self.doc.load_page(page_index).rect.height for page_index in pages)
        return (total_width, max_height)

    def fit_width(self) -> None:
        if not self._require_doc():
            return
        canvas_width, _ = self._viewer_canvas_size()
        if self.view_mode.get() == "spread":
            layout = self._spread_layout_size()
            if layout is None:
                return
            self.zoom = clamp_zoom(canvas_width / layout[0])
        elif self.view_mode.get() == "continuous":
            max_width = max(width for width, _height in self._page_sizes_points())
            self.zoom = clamp_zoom(canvas_width / max_width)
            self.go_to_page(self.current_page)
            return
        else:
            page = self.doc.load_page(self.current_page)
            self.zoom = clamp_zoom(canvas_width / page.rect.width)
        self.render_page()

    def fit_page(self) -> None:
        if not self._require_doc():
            return
        canvas_width, canvas_height = self._viewer_canvas_size()
        if self.view_mode.get() == "spread":
            layout = self._spread_layout_size()
            if layout is None:
                return
            self.zoom = clamp_zoom(min(canvas_width / layout[0], canvas_height / layout[1]))
        else:
            rect = self.doc.load_page(self.current_page).rect
            self.zoom = clamp_zoom(min(canvas_width / rect.width, canvas_height / rect.height))
        if self.view_mode.get() == "continuous":
            self.go_to_page(self.current_page)
            return
        self.render_page()
        self.canvas.yview_moveto(0.0)

    def focus_search(self) -> None:
        self.search_entry.focus_set()
        self.search_entry.select_range(0, tk.END)

    def build_search_hits(self) -> None:
        self.clear_search_results()
        if self.doc is None:
            return
        query = self.search_text.get().strip()
        if not query:
            return
        self.search_query_cache = query
        for page_index in range(self.doc.page_count):
            page = self.doc.load_page(page_index)
            for rect in page.search_for(query):
                self.search_hits.append((page_index, rect))

    def ensure_search_hits(self) -> None:
        query = self.search_text.get().strip()
        if self.search_query_cache != query:
            self.build_search_hits()

    def find_next(self) -> None:
        self._find_step(1)

    def find_previous(self) -> None:
        self._find_step(-1)

    def _find_step(self, step: int) -> None:
        if not self._require_doc():
            return
        query = self.search_text.get().strip()
        if not query:
            self.set_status("Enter search text first.")
            return
        self.ensure_search_hits()
        if not self.search_hits or self.active_hit == -1:
            self.build_search_hits()
        if not self.search_hits:
            self.render_page()
            self.set_status(f"No matches for '{query}'.")
            return
        self.active_hit = (self.active_hit + step) % len(self.search_hits)
        self.go_to_page(self.search_hits[self.active_hit][0])
        self.scroll_to_active_hit()
        self.update_thumbnail_selection()
        self.set_status(f"Match {self.active_hit + 1} of {len(self.search_hits)}.")

    def scroll_to_active_hit(self) -> None:
        if not (0 <= self.active_hit < len(self.search_hits)):
            return
        page_index, rect = self.search_hits[self.active_hit]
        display = self.displayed_pages.get(page_index)
        if display is None:
            return
        region = str(self.canvas.cget("scrollregion")).split()
        if len(region) != 4:
            return
        region_width, region_height = float(region[2]), float(region[3])
        x_origin, y_origin, _, _ = display
        hit_top = y_origin + rect.y0 * self.zoom
        hit_left = x_origin + rect.x0 * self.zoom
        view_top = self.canvas.canvasy(0)
        view_bottom = self.canvas.canvasy(max(1, self.canvas.winfo_height()))
        if not (view_top + 20 <= hit_top <= view_bottom - 40) and region_height > 0:
            self.canvas.yview_moveto(max(0.0, hit_top - 90) / region_height)
        view_left = self.canvas.canvasx(0)
        view_right = self.canvas.canvasx(max(1, self.canvas.winfo_width()))
        if not (view_left + 10 <= hit_left <= view_right - 40) and region_width > 0:
            self.canvas.xview_moveto(max(0.0, hit_left - 90) / region_width)

    def draw_search_overlays(self) -> None:
        if self.doc is None:
            return
        query = self.search_text.get().strip()
        if not query:
            return
        self.ensure_search_hits()
        matrix = fitz.Matrix(self.zoom, self.zoom)
        for index, (page_index, rect) in enumerate(self.search_hits):
            if page_index not in self.displayed_pages:
                continue
            x_origin, y_origin, _, _ = self.displayed_pages[page_index]
            display = rect * matrix
            is_active = index == self.active_hit
            self.canvas.create_rectangle(
                x_origin + display.x0,
                y_origin + display.y0,
                x_origin + display.x1,
                y_origin + display.y1,
                outline="#d98200" if not is_active else "#e60023",
                width=2 if not is_active else 3,
                tags=("search",),
            )

    def highlight_search_matches(self, all_pages: bool = False) -> None:
        if not self._require_doc():
            return
        query = self.search_text.get().strip()
        if not query:
            self.set_status("Enter search text first.")
            self.focus_search()
            return
        pages = range(self.doc.page_count) if all_pages else [self.current_page]
        added = 0
        color = hex_to_rgb(self.active_color)
        self.push_undo()
        for page_index in pages:
            page = self.doc.load_page(page_index)
            quads = page.search_for(query, quads=True)
            for quad in quads:
                annot = page.add_highlight_annot(quad)
                if annot is not None:
                    annot.set_colors(stroke=color)
                    annot.update()
                    added += 1
        if not added:
            self.discard_last_undo()
        if added:
            self.mark_dirty()
            self.build_search_hits()
            self.render_page()
            self.update_thumbnail_selection()
        self.set_status(f"Added {added} highlight annotations.")

    def populate_search_results(self) -> None:
        if not self._require_doc():
            return
        query = self.search_text.get().strip()
        if not query:
            self.set_status("Enter search text first.")
            return
        self.ensure_search_hits()
        if not self.search_hits:
            self.build_search_hits()
        tree = self.search_results_tree
        tree.delete(*tree.get_children())
        hits = self.search_hits
        shown = hits[:500]
        pages_by_index: dict[int, fitz.Page] = {}
        for idx, (page_index, rect) in enumerate(shown):
            page = pages_by_index.get(page_index)
            if page is None:
                page = self.doc.load_page(page_index)
                pages_by_index[page_index] = page
            line_clip = fitz.Rect(page.rect.x0, rect.y0 - 2, page.rect.x1, rect.y1 + 2)
            snippet = " ".join(page.get_text("text", clip=line_clip).split())[:80]
            tree.insert("", tk.END, iid=str(idx), values=(page_index + 1, snippet))
        summary = f"{len(hits)} matches for '{query}'"
        if len(hits) > 500:
            summary += " (showing first 500)"
        self.search_results_summary.set(summary)
        self.set_status(summary)

    def on_search_result_select(self, _event=None) -> None:
        selection = self.search_results_tree.selection()
        if not selection:
            return
        try:
            idx = int(selection[0])
        except ValueError:
            return
        if idx >= len(self.search_hits):
            return
        self.active_hit = idx
        self.go_to_page(self.search_hits[idx][0])
        self.scroll_to_active_hit()
        self.update_thumbnail_selection()
        self.set_status(f"Match {idx + 1} of {len(self.search_hits)}.")

    def copy_page_text(self) -> None:
        if not self._require_doc():
            return
        page = self.doc.load_page(self.current_page)
        text = page.get_text("text")
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.set_status("Copied current page text to the clipboard.")

    def set_tool(self, tool: str) -> None:
        self.tool_var.set(tool)
        self.draw.tool = tool
        self.set_status(f"Tool: {tool}.")

    def destroy_text_editor(self) -> None:
        if self.text_editor_window is not None:
            self.canvas.delete(self.text_editor_window)
        if self.text_editor_controls_window is not None:
            self.canvas.delete(self.text_editor_controls_window)
        if self.text_editor is not None:
            self.text_editor.destroy()
        if self.text_editor_controls is not None:
            self.text_editor_controls.destroy()
        self.text_editor = None
        self.text_editor_window = None
        self.text_editor_controls = None
        self.text_editor_controls_window = None
        self.text_editor_target = None

    def find_text_edit_target(self, x: float, y: float) -> TextEditTarget | None:
        if self.doc is None:
            return None
        page = self.doc.load_page(self.current_page)
        point = fitz.Point(x, y)
        candidates: list[tuple[float, TextEditTarget]] = []
        text_data = page.get_text("dict")
        for block in text_data.get("blocks", []):
            if block.get("type") != 0:
                continue
            rect = fitz.Rect(block.get("bbox", (0, 0, 0, 0)))
            if rect.is_empty:
                continue
            padded = inflate_rect(rect, 3.0, page.rect)
            if not padded.contains(point):
                continue
            lines: list[str] = []
            first_span = None
            for line in block.get("lines", []):
                line_text = "".join(span.get("text", "") for span in line.get("spans", []))
                if line_text.strip():
                    lines.append(line_text)
                if first_span is None:
                    first_span = next((span for span in line.get("spans", []) if span.get("text", "").strip()), None)
            text = "\n".join(lines).strip()
            if not text or first_span is None:
                continue
            target = TextEditTarget(
                page_index=self.current_page,
                rect=rect,
                text=text,
                font_size=float(first_span.get("size", 12.0)),
                fontname=builtin_font_name(first_span.get("font")),
                color=int_to_rgb(first_span.get("color")),
            )
            candidates.append((rect.width * rect.height, target))
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0])
        return candidates[0][1]

    def start_wysiwyg_text_edit(self, x: float, y: float) -> None:
        if self.text_editor is not None:
            self.set_status("Apply or cancel the current text edit first.")
            return
        target = self.find_text_edit_target(x, y)
        if target is None:
            self.set_status("No editable text block found at that point.")
            return
        self.text_editor_target = target
        display = self.displayed_pages.get(target.page_index, (*self.page_origin, self.page_pixel_width, self.page_pixel_height))
        canvas_x = display[0] + target.rect.x0 * self.zoom
        canvas_y = display[1] + target.rect.y0 * self.zoom
        editor_width = max(160, int(target.rect.width * self.zoom + 24))
        editor_height = max(46, int(target.rect.height * self.zoom + 24))
        editor_font_size = max(8, int(target.font_size * self.zoom))

        self.text_editor = tk.Text(
            self.canvas,
            wrap=tk.WORD,
            undo=True,
            font=("Segoe UI", editor_font_size),
            background="#fffef6",
            foreground="#111827",
            insertbackground="#111827",
            relief=tk.SOLID,
            borderwidth=1,
            highlightthickness=2,
            highlightbackground="#d98200",
            highlightcolor="#d98200",
        )
        self.text_editor.insert("1.0", target.text)
        self.text_editor.tag_add("sel", "1.0", "end-1c")
        self.text_editor_window = self.canvas.create_window(
            canvas_x,
            canvas_y,
            window=self.text_editor,
            anchor=tk.NW,
            width=editor_width,
            height=editor_height,
        )

        self.text_editor_controls = ttk.Frame(self.canvas)
        ttk.Button(self.text_editor_controls, text="Apply", command=self.apply_wysiwyg_text_edit).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(self.text_editor_controls, text="Cancel", command=lambda: self.cancel_wysiwyg_text_edit()).pack(side=tk.LEFT)
        self.text_editor_controls_window = self.canvas.create_window(
            canvas_x,
            canvas_y + editor_height + 6,
            window=self.text_editor_controls,
            anchor=tk.NW,
        )
        self.text_editor.bind("<Control-Return>", lambda _event: (self.apply_wysiwyg_text_edit(), "break")[1])
        self.text_editor.bind("<Escape>", lambda _event: (self.cancel_wysiwyg_text_edit(), "break")[1])
        self.text_editor.focus_set()
        self.set_status("Editing PDF text. Ctrl+Enter applies; Esc cancels.")

    def cancel_wysiwyg_text_edit(self) -> None:
        self.destroy_text_editor()
        self.set_status("Canceled text edit.")

    def apply_wysiwyg_text_edit(self) -> None:
        if self.doc is None or self.text_editor is None or self.text_editor_target is None:
            return
        target = self.text_editor_target
        replacement = self.text_editor.get("1.0", "end-1c")
        pushed = self.push_undo()
        try:
            fully_inserted = replace_text_target(self.doc, target, replacement)
        except ValueError as exc:
            if pushed:
                self.discard_last_undo()
            messagebox.showwarning("WYSIWYG Edit Text", str(exc), parent=self.root)
            return
        except Exception as exc:
            self.mark_dirty()
            self.render_page()
            hint = " Press Ctrl+Z to restore the page." if pushed else ""
            messagebox.showerror("WYSIWYG Edit Failed", f"Could not edit the selected text.\n\n{exc}{hint}", parent=self.root)
            return
        self.destroy_text_editor()
        self.clear_search_results()
        self.mark_dirty()
        self.render_page()
        self.update_thumbnail_selection()
        if fully_inserted:
            self.set_status("Edited existing PDF text.")
        else:
            self.set_status("Edited text, but the replacement may not fully fit in the original area.")

    def choose_color(self) -> None:
        color = colorchooser.askcolor(color=self.active_color, parent=self.root)
        if color and color[1]:
            self.active_color = color[1]
            self.color_swatch.config(background=self.active_color)

    def event_to_page_location(self, event) -> tuple[int, float, float] | None:
        if self.doc is None:
            return None
        canvas_x = self.canvas.canvasx(event.x)
        canvas_y = self.canvas.canvasy(event.y)
        for page_index, (x0, y0, width, height) in self.displayed_pages.items():
            local_x = canvas_x - x0
            local_y = canvas_y - y0
            if 0 <= local_x <= width and 0 <= local_y <= height:
                return (page_index, local_x / self.zoom, local_y / self.zoom)
        return None

    def event_to_page_xy(self, event, page_index: int | None = None) -> tuple[float, float] | None:
        if self.doc is None:
            return None
        if page_index is None:
            location = self.event_to_page_location(event)
            if location is None:
                return None
            return (location[1], location[2])
        display = self.displayed_pages.get(page_index)
        if display is None:
            return None
        canvas_x = self.canvas.canvasx(event.x) - display[0]
        canvas_y = self.canvas.canvasy(event.y) - display[1]
        if canvas_x < 0 or canvas_y < 0 or canvas_x > display[2] or canvas_y > display[3]:
            return None
        return (canvas_x / self.zoom, canvas_y / self.zoom)

    def on_canvas_press(self, event) -> None:
        if self.doc is None:
            return
        self.canvas.focus_set()
        tool = self.tool_var.get()
        if self.text_editor is not None:
            self.set_status("Apply or cancel the current text edit first.")
            return
        if self.form_editor is not None:
            self._commit_form_editor()
        self.draw = DrawState(tool=tool)
        if tool == "pan":
            self._pan_press_xy = (event.x, event.y)
            self.canvas.scan_mark(event.x, event.y)
            return
        location = self.event_to_page_location(event)
        if location is None:
            return
        page_index, x, y = location
        self.current_page = page_index
        self.active_drag_page = page_index
        if tool == "edit_text":
            self.start_wysiwyg_text_edit(x, y)
            return
        if tool == "text":
            self.add_text_annotation(x, y)
            return
        if tool == "erase":
            self.erase_annotation_at(x, y)
            return
        self.draw.start_x = x
        self.draw.start_y = y
        if tool == "ink":
            self.draw.points = [(x, y)]
        else:
            cx = self.canvas.canvasx(event.x)
            cy = self.canvas.canvasy(event.y)
            outline = "#1c6fb8" if tool == "select_text" else self.active_color
            self.draw.temp_item = self.canvas.create_rectangle(cx, cy, cx, cy, outline=outline, width=2, dash=(4, 2))

    def on_canvas_drag(self, event) -> None:
        if self.doc is None:
            return
        tool = self.draw.tool
        if tool == "pan":
            self.canvas.scan_dragto(event.x, event.y, gain=1)
            return
        point = self.event_to_page_xy(event, self.active_drag_page)
        if point is None:
            return
        x, y = point
        if tool == "ink" and self.draw.points is not None:
            last_x, last_y = self.draw.points[-1]
            self.draw.points.append((x, y))
            x0, y0, _, _ = self.displayed_pages.get(self.active_drag_page or self.current_page, (*self.page_origin, self.page_pixel_width, self.page_pixel_height))
            self.canvas.create_line(
                x0 + last_x * self.zoom,
                y0 + last_y * self.zoom,
                x0 + x * self.zoom,
                y0 + y * self.zoom,
                fill=self.active_color,
                width=max(1, self.stroke_width.get()),
                capstyle=tk.ROUND,
                smooth=True,
                tags=("temp-ink",),
            )
        elif self.draw.temp_item is not None and self.draw.start_x is not None and self.draw.start_y is not None:
            x0, y0, _, _ = self.displayed_pages.get(self.active_drag_page or self.current_page, (*self.page_origin, self.page_pixel_width, self.page_pixel_height))
            self.canvas.coords(
                self.draw.temp_item,
                x0 + self.draw.start_x * self.zoom,
                y0 + self.draw.start_y * self.zoom,
                x0 + x * self.zoom,
                y0 + y * self.zoom,
            )

    def on_canvas_release(self, event) -> None:
        if self.doc is None:
            return
        tool = self.draw.tool
        if tool == "pan":
            press = self._pan_press_xy
            self._pan_press_xy = None
            if press is not None and abs(event.x - press[0]) < 5 and abs(event.y - press[1]) < 5:
                self._handle_pan_click(event)
            return
        if tool in ("edit_text", "text", "erase"):
            return
        point = self.event_to_page_xy(event, self.active_drag_page)
        if point is None:
            self.cleanup_temp_drawings()
            return
        x, y = point
        if tool == "ink":
            self.finish_ink()
            return
        if self.draw.start_x is None or self.draw.start_y is None:
            self.cleanup_temp_drawings()
            return
        if abs((x - self.draw.start_x) * self.zoom) < MIN_DRAG_PIXELS or abs((y - self.draw.start_y) * self.zoom) < MIN_DRAG_PIXELS:
            self.cleanup_temp_drawings()
            return
        rect = normalize_rect(self.draw.start_x, self.draw.start_y, x, y)
        if tool == "select_text":
            page_index = self.active_drag_page if self.active_drag_page is not None else self.current_page
            self.cleanup_temp_drawings()
            self.copy_text_in_rect(page_index, rect)
            return
        if tool == "stamp":
            self.place_stamp_rect(rect)
            self.cleanup_temp_drawings()
            return
        if tool == "highlight":
            self.add_highlight_rect(rect)
        elif tool == "rectangle":
            self.add_rectangle_annotation(rect)
        elif tool == "redact":
            self.add_redaction_area(rect)
        self.cleanup_temp_drawings()
        self.render_page()
        self.update_thumbnail_selection()

    def copy_text_in_rect(self, page_index: int, rect: fitz.Rect) -> None:
        if self.doc is None:
            return
        page = self.doc.load_page(page_index)
        text = page.get_text("text", clip=rect, sort=True).strip()
        if not text:
            self.set_status("No text found in the selected area.")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.set_status(f"Copied {len(text)} characters to the clipboard.")

    def _links_for_page(self, page_index: int) -> list[dict]:
        cached = self._page_links_cache.get(page_index)
        if cached is not None and cached[0] == self.render_revision:
            return cached[1]
        links: list[dict] = []
        try:
            links = self.doc.load_page(page_index).get_links()
        except Exception:
            links = []
        self._page_links_cache[page_index] = (self.render_revision, links)
        return links

    def _widget_rects_for_page(self, page_index: int) -> list[tuple[fitz.Rect, int, str]]:
        cached = self._widget_rects_cache.get(page_index)
        if cached is not None and cached[0] == self.render_revision:
            return cached[1]
        rects: list[tuple[fitz.Rect, int, str]] = []
        try:
            page = self.doc.load_page(page_index)
            for widget in page.widgets() or []:
                rects.append((fitz.Rect(widget.rect), widget.field_type, widget.field_name or ""))
        except Exception:
            rects = []
        self._widget_rects_cache[page_index] = (self.render_revision, rects)
        return rects

    def _handle_pan_click(self, event) -> None:
        location = self.event_to_page_location(event)
        if location is None:
            return
        page_index, x, y = location
        point = fitz.Point(x, y)
        for rect, field_type, name in self._widget_rects_for_page(page_index):
            if rect.contains(point):
                self._activate_widget(page_index, rect, name, field_type)
                return
        for link in self._links_for_page(page_index):
            link_rect = link.get("from")
            if link_rect is not None and fitz.Rect(link_rect).contains(point):
                self._follow_link(link)
                return

    def _follow_link(self, link: dict) -> None:
        kind = link.get("kind")
        if kind == fitz.LINK_GOTO and link.get("page", -1) >= 0:
            self.go_to_page(link["page"])
            self.set_status(f"Followed link to page {link['page'] + 1}.")
            return
        if kind == fitz.LINK_NAMED:
            name = link.get("name") or link.get("nameddest") or ""
            resolved = None
            try:
                if name and hasattr(self.doc, "resolve_names"):
                    resolved = self.doc.resolve_names().get(name)
            except Exception:
                resolved = None
            if isinstance(resolved, dict) and resolved.get("page", -1) >= 0:
                self.go_to_page(resolved["page"])
                return
            self.set_status("Could not resolve the link destination.")
            return
        if kind == fitz.LINK_URI:
            uri = link.get("uri", "")
            if uri and messagebox.askyesno("Open Link", f"Open this link in your browser?\n\n{uri}", parent=self.root):
                webbrowser.open(uri)
            return
        self.set_status("This link type isn't supported.")

    def on_canvas_motion(self, event) -> None:
        if self.doc is None or self.tool_var.get() != "pan" or (event.state & 0x0100):
            return
        location = self.event_to_page_location(event)
        hover: tuple[str, str] | None = None
        if location is not None:
            page_index, x, y = location
            point = fitz.Point(x, y)
            for rect, _field_type, name in self._widget_rects_for_page(page_index):
                if rect.contains(point):
                    hover = ("Form field", name or "(unnamed)")
                    break
            if hover is None:
                for link in self._links_for_page(page_index):
                    link_rect = link.get("from")
                    if link_rect is None or not fitz.Rect(link_rect).contains(point):
                        continue
                    if link.get("kind") == fitz.LINK_URI:
                        hover = ("Link", link.get("uri", ""))
                    elif link.get("kind") == fitz.LINK_GOTO:
                        hover = ("Link", f"go to page {link.get('page', 0) + 1}")
                    else:
                        hover = ("Link", "")
                    break
        if hover is not None and not self._hover_active:
            self._hover_active = True
            self.canvas.configure(cursor="hand2")
        elif hover is None and self._hover_active:
            self._hover_active = False
            self.canvas.configure(cursor="")
        if hover is not None and hover[1]:
            self.set_status(f"{hover[0]}: {hover[1]}")

    def _find_widget(self, page_index: int, rect_tuple: tuple[float, float, float, float], field_name: str):
        # Returns (page, widget): the page reference must stay alive while the
        # widget is used, or PyMuPDF unbinds the annotation.
        try:
            page = self.doc.load_page(page_index)
            for widget in page.widgets() or []:
                if (widget.field_name or "") != field_name:
                    continue
                rect = widget.rect
                if all(abs(a - b) < 1.0 for a, b in zip(rect_tuple, (rect.x0, rect.y0, rect.x1, rect.y1))):
                    return (page, widget)
        except Exception:
            return None
        return None

    def _activate_widget(self, page_index: int, rect: fitz.Rect, field_name: str, field_type: int) -> None:
        found = self._find_widget(page_index, (rect.x0, rect.y0, rect.x1, rect.y1), field_name)
        if found is None:
            return
        checkbox = getattr(fitz, "PDF_WIDGET_TYPE_CHECKBOX", 2)
        combobox = getattr(fitz, "PDF_WIDGET_TYPE_COMBOBOX", 3)
        listbox = getattr(fitz, "PDF_WIDGET_TYPE_LISTBOX", 4)
        radiobutton = getattr(fitz, "PDF_WIDGET_TYPE_RADIOBUTTON", 5)
        text_type = getattr(fitz, "PDF_WIDGET_TYPE_TEXT", 7)
        if field_type == checkbox:
            self._toggle_checkbox_widget(found, field_name)
        elif field_type == radiobutton:
            self._select_radio_widget(found, field_name)
        elif field_type in (text_type, combobox, listbox):
            self._open_form_editor(page_index, found[1], field_name, field_type)
        else:
            self.set_status("This form field type isn't supported (button or signature).")

    def _apply_widget_value(self, found: tuple, value, field_name: str) -> None:
        _page, widget = found
        self.push_undo()
        try:
            widget.field_value = value
            widget.update()
        except Exception as exc:
            self.discard_last_undo()
            messagebox.showerror("Form Field", f"Could not set the field value.\n\n{exc}", parent=self.root)
            return
        self.mark_dirty()
        self.render_page()
        self.update_thumbnail_selection()
        self.set_status(f"Filled form field '{field_name or 'unnamed'}'.")

    def _toggle_checkbox_widget(self, found: tuple, field_name: str) -> None:
        _page, widget = found
        current = str(widget.field_value or "")
        currently_on = current not in ("", "Off", "False", "None")
        if currently_on:
            new_value = False
        else:
            try:
                new_value = widget.on_state()
            except Exception:
                new_value = True
            if new_value is None:
                new_value = True
        self._apply_widget_value(found, new_value, field_name)

    def _select_radio_widget(self, found: tuple, field_name: str) -> None:
        _page, widget = found
        try:
            new_value = widget.on_state()
        except Exception:
            new_value = True
        self._apply_widget_value(found, new_value, field_name)

    def _open_form_editor(self, page_index: int, widget, field_name: str, field_type: int) -> None:
        display = self.displayed_pages.get(page_index)
        if display is None:
            return
        rect = widget.rect
        canvas_x = display[0] + rect.x0 * self.zoom
        canvas_y = display[1] + rect.y0 * self.zoom
        width = max(90, int(rect.width * self.zoom))
        height = max(24, int(rect.height * self.zoom))
        combobox = getattr(fitz, "PDF_WIDGET_TYPE_COMBOBOX", 3)
        listbox = getattr(fitz, "PDF_WIDGET_TYPE_LISTBOX", 4)
        multiline_flag = getattr(fitz, "PDF_TX_FIELD_IS_MULTILINE", 1 << 12)
        current_value = widget.field_value if widget.field_value is not None else ""
        if field_type in (combobox, listbox):
            choices = []
            for choice in widget.choice_values or []:
                if isinstance(choice, (list, tuple)) and choice:
                    choices.append(str(choice[-1]))
                else:
                    choices.append(str(choice))
            editor = ttk.Combobox(self.canvas, values=choices)
            editor.set(str(current_value))
            editor.bind("<<ComboboxSelected>>", lambda _event: self._commit_form_editor())
            editor.bind("<Return>", lambda _event: (self._commit_form_editor(), "break")[1])
        elif int(widget.field_flags or 0) & multiline_flag:
            editor = tk.Text(self.canvas, wrap=tk.WORD, font=("Segoe UI", max(9, int(10 * self.zoom))))
            editor.insert("1.0", str(current_value))
            editor.bind("<Control-Return>", lambda _event: (self._commit_form_editor(), "break")[1])
            height = max(height, 60)
        else:
            editor = ttk.Entry(self.canvas)
            editor.insert(0, str(current_value))
            editor.bind("<Return>", lambda _event: (self._commit_form_editor(), "break")[1])
        editor.bind("<Escape>", lambda _event: (self.destroy_form_editor(), self.set_status("Cancelled form edit."), "break")[2])
        self.form_editor = editor
        self.form_editor_target = (page_index, (rect.x0, rect.y0, rect.x1, rect.y1), field_name, field_type)
        self.form_editor_window = self.canvas.create_window(
            canvas_x, canvas_y, window=editor, anchor=tk.NW, width=width, height=height
        )
        editor.focus_set()
        hint = "Ctrl+Enter applies" if isinstance(editor, tk.Text) else "Enter applies"
        self.set_status(f"Editing form field '{field_name or 'unnamed'}'. {hint}; Esc cancels.")

    def _commit_form_editor(self) -> None:
        if self.form_editor is None or self.form_editor_target is None:
            return
        page_index, rect_tuple, field_name, _field_type = self.form_editor_target
        if isinstance(self.form_editor, tk.Text):
            new_value = self.form_editor.get("1.0", "end-1c")
        else:
            new_value = self.form_editor.get()
        self.destroy_form_editor()
        found = self._find_widget(page_index, rect_tuple, field_name)
        if found is None:
            self.set_status("Form field no longer found.")
            return
        current_value = found[1].field_value if found[1].field_value is not None else ""
        if str(current_value) == new_value:
            self.set_status("Form field unchanged.")
            return
        self._apply_widget_value(found, new_value, field_name)

    def destroy_form_editor(self) -> None:
        if self.form_editor_window is not None:
            self.canvas.delete(self.form_editor_window)
        if self.form_editor is not None:
            self.form_editor.destroy()
        self.form_editor = None
        self.form_editor_window = None
        self.form_editor_target = None

    def draw_form_field_outlines(self) -> None:
        if self.doc is None or not self.show_form_fields.get():
            return
        if not getattr(self.doc, "is_form_pdf", False):
            return
        for page_index, (x_origin, y_origin, _width, _height) in self.displayed_pages.items():
            for rect, _field_type, _name in self._widget_rects_for_page(page_index):
                self.canvas.create_rectangle(
                    x_origin + rect.x0 * self.zoom,
                    y_origin + rect.y0 * self.zoom,
                    x_origin + rect.x1 * self.zoom,
                    y_origin + rect.y1 * self.zoom,
                    outline="#4a90d9",
                    width=1,
                    dash=(2, 3),
                    tags=("formfield",),
                )

    def cleanup_temp_drawings(self) -> None:
        if self.draw.temp_item is not None:
            self.canvas.delete(self.draw.temp_item)
        self.canvas.delete("temp-ink")
        self.active_drag_page = None
        self.draw = DrawState(tool=self.tool_var.get())

    def add_highlight_rect(self, rect: fitz.Rect) -> None:
        page = self.doc.load_page(self.current_page)
        self.push_undo()
        annot = page.add_highlight_annot(rect)
        if annot is None:
            self.discard_last_undo()
            return
        annot.set_colors(stroke=hex_to_rgb(self.active_color))
        annot.update()
        self.mark_dirty()
        self.set_status("Added highlight.")

    def add_rectangle_annotation(self, rect: fitz.Rect) -> None:
        page = self.doc.load_page(self.current_page)
        self.push_undo()
        annot = page.add_rect_annot(rect)
        annot.set_colors(stroke=hex_to_rgb(self.active_color))
        annot.set_border(width=max(0.5, self.stroke_width.get()))
        annot.update()
        self.mark_dirty()
        self.set_status("Added rectangle annotation.")

    def add_redaction_area(self, rect: fitz.Rect) -> None:
        page = self.doc.load_page(self.current_page)
        self.push_undo()
        annot = page.add_redact_annot(rect, text="", fill=(0, 0, 0))
        annot.update()
        self.mark_dirty()
        self.set_status("Marked a redaction area. Use Apply Redactions to make it permanent.")

    def place_image_stamp(self) -> None:
        if not self._require_doc():
            return
        path = filedialog.askopenfilename(
            title="Place Image Stamp",
            initialdir=self.last_open_dir,
            filetypes=[("Image files", "*.png *.jpg *.jpeg *.bmp *.tif *.tiff *.webp"), ("All files", "*.*")],
        )
        if path:
            self.pending_stamp_path = path
            self.set_tool("stamp")
            self.set_status("Drag a rectangle on the page to place the image. Esc cancels.")

    def place_stamp_rect(self, rect: fitz.Rect) -> None:
        if not self.pending_stamp_path:
            self.set_tool("pan")
            return
        page = self.doc.load_page(self.current_page)
        self.push_undo()
        try:
            page.insert_image(rect, filename=self.pending_stamp_path, keep_proportion=True)
        except Exception as exc:
            self.discard_last_undo()
            messagebox.showerror("Place Image Stamp", f"Could not place the image.\n\n{exc}", parent=self.root)
            self.set_tool("pan")
            return
        self.mark_dirty()
        self.render_page()
        self.update_thumbnail_selection()
        self.set_tool("pan")
        self.set_status("Placed image stamp.")

    def add_text_annotation(self, x: float, y: float) -> None:
        text = simpledialog.askstring("Text Box", "Text to place on the page:", parent=self.root)
        if not text:
            return
        page = self.doc.load_page(self.current_page)
        self.push_undo()
        size = max(6.0, self.font_size.get())
        width = max(180, min(page.rect.width - x, len(text) * size * 0.65 + 24))
        height = max(size * 2.2, min(160, (text.count("\n") + 2) * size * 1.4))
        rect = fitz.Rect(x, y, min(page.rect.width, x + width), min(page.rect.height, y + height))
        annot = page.add_freetext_annot(
            rect,
            text,
            fontsize=size,
            fontname="helv",
            text_color=hex_to_rgb(self.active_color),
            fill_color=(1, 1, 1),
            border_width=0.5,
            opacity=0.95,
        )
        annot.update()
        self.mark_dirty()
        self.render_page()
        self.update_thumbnail_selection()
        self.set_status("Added text box.")

    def finish_ink(self) -> None:
        if self.doc is None or not self.draw.points or len(self.draw.points) < 2:
            self.cleanup_temp_drawings()
            return
        page = self.doc.load_page(self.current_page)
        handwriting = [[(x, y) for x, y in self.draw.points]]
        self.push_undo()
        annot = page.add_ink_annot(handwriting)
        annot.set_colors(stroke=hex_to_rgb(self.active_color))
        annot.set_border(width=max(0.5, self.stroke_width.get()))
        annot.update()
        self.mark_dirty()
        self.cleanup_temp_drawings()
        self.render_page()
        self.update_thumbnail_selection()
        self.set_status("Added ink annotation.")

    def erase_annotation_at(self, x: float, y: float) -> None:
        page = self.doc.load_page(self.current_page)
        point = fitz.Point(x, y)
        annots = list(page.annots() or [])
        for annot in reversed(annots):
            if annot.rect.contains(point):
                self.push_undo()
                page.delete_annot(annot)
                self.mark_dirty()
                self.render_page()
                self.update_thumbnail_selection()
                self.set_status("Deleted annotation.")
                return
        self.set_status("No annotation at that point.")

    def rotate_page(self, degrees: int) -> None:
        if not self._require_doc():
            return
        page = self.doc.load_page(self.current_page)
        self.push_undo()
        page.set_rotation((page.rotation + degrees) % 360)
        self.mark_dirty()
        self.render_page()
        self.update_thumbnail_selection()
        self.set_status("Rotated page.")

    def rotate_all_pages(self, degrees: int) -> None:
        if not self._require_doc():
            return
        self.push_undo()
        for page_index in range(self.doc.page_count):
            page = self.doc.load_page(page_index)
            page.set_rotation((page.rotation + degrees) % 360)
        self.mark_dirty()
        self.render_page()
        self.update_thumbnail_selection()
        self.set_status(f"Rotated all {self.doc.page_count} pages.")

    def move_page(self, direction: int) -> None:
        if not self._require_doc():
            return
        target = self.current_page + direction
        if target < 0 or target >= self.doc.page_count:
            return
        self.push_undo()
        self.doc.move_page(self.current_page, target)
        self.current_page = target
        self.clear_search_results()
        self.mark_dirty()
        self.render_page()
        self.render_thumbnails()
        self.populate_outline()
        self.set_status("Moved page.")

    def duplicate_page(self) -> None:
        if not self._require_doc():
            return
        self.push_undo()
        self.doc.copy_page(self.current_page, self.current_page + 1)
        self.current_page += 1
        self.clear_search_results()
        self.mark_dirty()
        self.render_page()
        self.render_thumbnails()
        self.populate_outline()
        self.set_status("Duplicated page.")

    def delete_page(self) -> None:
        if not self._require_doc():
            return
        if self.doc.page_count == 1:
            messagebox.showwarning("Delete Page", "A PDF must keep at least one page.", parent=self.root)
            return
        if not messagebox.askyesno("Delete Page", f"Delete page {self.current_page + 1}?", parent=self.root):
            return
        self.push_undo()
        self.doc.delete_page(self.current_page)
        self.current_page = min(self.current_page, self.doc.page_count - 1)
        self.clear_search_results()
        self.mark_dirty()
        self.render_page()
        self.render_thumbnails()
        self.populate_outline()
        self.set_status("Deleted page.")

    def insert_pdf_pages(self) -> None:
        if not self._require_doc():
            return
        path = filedialog.askopenfilename(
            title="Insert PDF",
            initialdir=self.last_open_dir,
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")],
        )
        if not path:
            return
        pushed = False
        try:
            source = fitz.open(path)
            if source.needs_pass:
                password = simpledialog.askstring("Password Required", "Enter the PDF password:", show="*", parent=self.root)
                if password is None:
                    source.close()
                    return
                if not source.authenticate(password):
                    source.close()
                    messagebox.showerror("Insert Failed", "The password was not accepted.", parent=self.root)
                    return
            pushed = self.push_undo()
            self.doc.insert_pdf(source, start_at=self.current_page + 1)
            inserted = source.page_count
            source.close()
            self.current_page += 1
            self.clear_search_results()
            self.mark_dirty()
            self.render_page()
            self.render_thumbnails()
            self.populate_outline()
            self.set_status(f"Inserted {inserted} page(s).")
        except Exception as exc:
            if pushed:
                self.discard_last_undo()
            messagebox.showerror("Insert Failed", f"Could not insert the PDF.\n\n{exc}", parent=self.root)

    def extract_pages(self) -> None:
        if not self._require_doc():
            return
        spec = simpledialog.askstring(
            "Extract Pages",
            f"Pages to extract (1-{self.doc.page_count}), for example: 2-5, 8",
            initialvalue=str(self.current_page + 1),
            parent=self.root,
        )
        if not spec:
            return
        try:
            pages = parse_page_ranges(spec, self.doc.page_count)
        except ValueError as exc:
            messagebox.showwarning("Extract Pages", str(exc), parent=self.root)
            return
        stem = os.path.splitext(os.path.basename(self.path))[0] if self.path else "document"
        default_name = f"{stem} pages {spec.replace(' ', '').replace(',', '+')}.pdf"
        path = filedialog.asksaveasfilename(
            title="Extract Pages",
            initialdir=self.last_open_dir,
            initialfile=default_name,
            defaultextension=".pdf",
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")],
        )
        if not path:
            return
        if self.path and os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(self.path)):
            messagebox.showwarning("Extract Pages", "Choose a different file name than the open document.", parent=self.root)
            return
        try:
            out = fitz.open()
            for page_index in pages:
                out.insert_pdf(self.doc, from_page=page_index, to_page=page_index)
            out.save(path, garbage=4, deflate=True)
            out.close()
            self.set_status(f"Extracted {len(pages)} page(s) to {os.path.basename(path)}.")
        except Exception as exc:
            messagebox.showerror("Extract Failed", f"Could not extract the pages.\n\n{exc}", parent=self.root)

    def apply_redactions(self) -> None:
        if not self._require_doc():
            return
        if not messagebox.askyesno(
            "Apply Redactions",
            "This permanently removes content inside all redaction areas in the document. Continue?",
            parent=self.root,
        ):
            return
        applied_pages = 0
        self.push_undo()
        try:
            for page_index in range(self.doc.page_count):
                page = self.doc.load_page(page_index)
                if page.apply_redactions():
                    applied_pages += 1
            if not applied_pages:
                self.discard_last_undo()
            if applied_pages:
                self.mark_dirty()
                self.render_page()
                self.update_thumbnail_selection()
                self.set_status(f"Applied redactions on {applied_pages} page(s).")
            else:
                self.set_status("No redaction areas found.")
        except Exception as exc:
            messagebox.showerror("Redaction Failed", f"Could not apply redactions.\n\n{exc}", parent=self.root)

    def render_page_image_for_scan(self, page_index: int) -> tuple[Image.Image, float]:
        assert self.doc is not None
        page = self.doc.load_page(page_index)
        long_points = max(page.rect.width, page.rect.height)
        dpi = min(300.0, 72.0 * 3500.0 / max(1.0, long_points))
        matrix = fitz.Matrix(dpi / 72.0, dpi / 72.0)
        pix = page.get_pixmap(matrix=matrix, alpha=False)
        image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        return image, dpi

    def replace_page_with_image(self, page_index: int, image: Image.Image, dpi: float, mode: str) -> None:
        assert self.doc is not None
        width_points = image.width * 72.0 / dpi
        height_points = image.height * 72.0 / dpi
        buffer = io.BytesIO()
        if mode == "bw":
            image.save(buffer, format="PNG", optimize=True)
        else:
            image.save(buffer, format="JPEG", quality=88)
        new_page = self.doc.new_page(pno=page_index + 1, width=width_points, height=height_points)
        new_page.insert_image(new_page.rect, stream=buffer.getvalue())
        self.doc.delete_page(page_index)

    def scan_cleanup_page(self, page_index: int, quad: list[tuple[float, float]], mode: str, dpi: float, image: Image.Image) -> None:
        processed = enhance_scan(flatten_document(image, quad), mode)
        self.push_undo()
        try:
            self.replace_page_with_image(page_index, processed, dpi, mode)
        except Exception:
            self.discard_last_undo()
            raise
        self._after_scan_cleanup()
        self.set_status(f"Cleaned up page {page_index + 1}.")

    def scan_cleanup_all_pages(self, mode: str, progress=None) -> int:
        assert self.doc is not None
        self.push_undo()
        cleaned = 0
        failed: list[int] = []
        total = self.doc.page_count
        for page_index in range(total):
            try:
                image, dpi = self.render_page_image_for_scan(page_index)
                processed = process_scan(image, mode=mode)
                self.replace_page_with_image(page_index, processed, dpi, mode)
                cleaned += 1
            except Exception:
                failed.append(page_index + 1)
            if progress is not None:
                progress(page_index + 1, total)
        if cleaned == 0:
            self.discard_last_undo()
        self._after_scan_cleanup()
        if failed:
            self.set_status(f"Cleaned {cleaned} pages; failed on: {', '.join(map(str, failed[:8]))}.")
        else:
            self.set_status(f"Cleaned up all {cleaned} pages.")
        return cleaned

    def _after_scan_cleanup(self) -> None:
        self.clear_search_results()
        self.mark_dirty()
        self.render_page()
        self.render_thumbnails()
        self.populate_outline()

    def open_scan_cleanup(self) -> None:
        if not self._require_doc():
            return
        ScanCleanupDialog(self, self.current_page)

    def document_properties(self) -> None:
        if not self._require_doc():
            return
        metadata = self.doc.metadata or {}
        dialog = tk.Toplevel(self.root)
        dialog.title("Document Properties")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        dialog.grab_set()

        fields = ("title", "author", "subject", "keywords")
        labels = ("Title", "Author", "Subject", "Keywords")
        entries: dict[str, ttk.Entry] = {}
        form = ttk.Frame(dialog)
        form.pack(fill=tk.X, padx=12, pady=(12, 6))
        for row, (key, label) in enumerate(zip(fields, labels)):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky=tk.W, padx=(0, 8), pady=4)
            entry = ttk.Entry(form, width=40)
            entry.insert(0, metadata.get(key) or "")
            entry.grid(row=row, column=1, sticky="ew", pady=4)
            entries[key] = entry
        form.columnconfigure(1, weight=1)

        if self.path and os.path.exists(self.path):
            size_text = f"{os.path.getsize(self.path) / (1024 * 1024):.1f} MB"
        else:
            size_text = "n/a (not yet saved)"
        summary = (
            f"Pages: {self.doc.page_count}\n"
            f"File size: {size_text}\n"
            f"Format: {metadata.get('format') or 'n/a'}\n"
            f"Producer: {metadata.get('producer') or 'n/a'}"
        )
        ttk.Label(dialog, text=summary, justify=tk.LEFT).pack(fill=tk.X, padx=12, pady=(0, 10), anchor=tk.W)

        button_row = ttk.Frame(dialog)
        button_row.pack(fill=tk.X, padx=12, pady=(0, 12))

        def on_cancel() -> None:
            dialog.destroy()

        def on_save() -> None:
            new_values = {key: entries[key].get() for key in fields}
            if all(new_values[key] == (metadata.get(key) or "") for key in fields):
                dialog.destroy()
                self.set_status("Document properties unchanged.")
                return
            self.push_undo()
            new_meta = dict(self.doc.metadata or {})
            new_meta.update(new_values)
            self.doc.set_metadata(new_meta)
            self.mark_dirty()
            dialog.destroy()
            self.set_status("Updated document properties.")

        ttk.Button(button_row, text="Save", command=on_save).pack(side=tk.RIGHT, padx=(4, 0))
        ttk.Button(button_row, text="Cancel", command=on_cancel).pack(side=tk.RIGHT)
        dialog.protocol("WM_DELETE_WINDOW", on_cancel)
        dialog.bind("<Escape>", lambda _event: on_cancel())
        entries["title"].focus_set()

    def _combine_into(self, paths: list[str], out_path: str) -> tuple[int, int, list[str]]:
        merged = fitz.open()
        files_merged = 0
        total_pages = 0
        skipped: list[str] = []
        try:
            for path in paths:
                try:
                    source = fitz.open(path)
                except Exception:
                    skipped.append(os.path.basename(path))
                    continue
                if source.needs_pass:
                    source.close()
                    skipped.append(os.path.basename(path))
                    continue
                merged.insert_pdf(source)
                total_pages += source.page_count
                source.close()
                files_merged += 1
            if files_merged == 0:
                raise ValueError("No files could be merged.")
            merged.save(out_path, garbage=4, deflate=True)
        finally:
            merged.close()
        return files_merged, total_pages, skipped

    def combine_pdfs(self) -> None:
        paths = filedialog.askopenfilenames(
            title="Combine PDFs into New File",
            initialdir=self.last_open_dir,
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")],
        )
        if not paths:
            return
        out_path = filedialog.asksaveasfilename(
            title="Combine PDFs into New File",
            initialdir=self.last_open_dir,
            initialfile="combined.pdf",
            defaultextension=".pdf",
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")],
        )
        if not out_path:
            return
        out_norm = os.path.normcase(os.path.abspath(out_path))
        input_norms = {os.path.normcase(os.path.abspath(p)) for p in paths}
        current_norm = os.path.normcase(os.path.abspath(self.path)) if self.path else None
        if out_norm in input_norms or out_norm == current_norm:
            messagebox.showwarning(
                "Combine PDFs",
                "Choose an output file name different from the input files and the open document.",
                parent=self.root,
            )
            return
        try:
            files_merged, total_pages, skipped = self._combine_into(list(paths), out_path)
        except Exception as exc:
            messagebox.showerror("Combine Failed", f"Could not combine the PDFs.\n\n{exc}", parent=self.root)
            return
        self.set_status(f"Combined {files_merged} files ({total_pages} pages) into {os.path.basename(out_path)}.")
        if skipped:
            messagebox.showwarning(
                "Combine PDFs",
                "These files needed a password and were skipped:\n\n" + "\n".join(skipped),
                parent=self.root,
            )
        if messagebox.askyesno("Combine PDFs", "Open the combined PDF now?", parent=self.root):
            if self.confirm_discard_changes():
                self.open_path(out_path)

    def split_pdf(self) -> None:
        if not self._require_doc():
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Split PDF")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        dialog.grab_set()

        mode = tk.StringVar(value="every_n")
        every_n = tk.IntVar(value=10)
        stem = os.path.splitext(os.path.basename(self.path))[0] if self.path else "document"
        base_name = tk.StringVar(value=stem)

        body = ttk.Frame(dialog)
        body.pack(fill=tk.BOTH, expand=True, padx=12, pady=12)

        every_row = ttk.Frame(body)
        every_row.pack(fill=tk.X, anchor=tk.W, pady=(0, 4))
        ttk.Radiobutton(every_row, text="Every N pages", value="every_n", variable=mode).pack(side=tk.LEFT)
        ttk.Spinbox(every_row, from_=1, to=500, increment=1, textvariable=every_n, width=6).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Radiobutton(body, text="At top-level bookmarks", value="bookmarks", variable=mode).pack(anchor=tk.W, pady=(0, 8))

        name_row = ttk.Frame(body)
        name_row.pack(fill=tk.X, pady=(0, 12))
        ttk.Label(name_row, text="Base name").pack(side=tk.LEFT)
        ttk.Entry(name_row, textvariable=base_name, width=28).pack(side=tk.LEFT, padx=(8, 0), fill=tk.X, expand=True)

        def do_split() -> None:
            base = base_name.get().strip() or "document"
            if mode.get() == "every_n":
                try:
                    n = int(every_n.get())
                except (TypeError, tk.TclError):
                    messagebox.showwarning("Split PDF", "Enter a valid number of pages.", parent=dialog)
                    return
                try:
                    ranges = split_every_n(self.doc.page_count, n)
                except ValueError as exc:
                    messagebox.showwarning("Split PDF", str(exc), parent=dialog)
                    return
            else:
                try:
                    toc = self.doc.get_toc(simple=True)
                except Exception:
                    toc = []
                ranges = split_at_bookmarks(toc, self.doc.page_count)
                if not ranges:
                    messagebox.showwarning("Split PDF", "This PDF has no top-level bookmarks to split on.", parent=dialog)
                    return
            folder = filedialog.askdirectory(title="Choose Folder for Split Files", initialdir=self.last_open_dir, parent=dialog)
            if not folder:
                return
            targets = [os.path.join(folder, f"{base}-part{i:02d}-p{a + 1}-{b + 1}.pdf") for i, (a, b) in enumerate(ranges, start=1)]
            if any(os.path.exists(target) for target in targets):
                if not messagebox.askyesno("Split PDF", "Overwrite existing files?", parent=dialog):
                    return
            try:
                for target, (a, b) in zip(targets, ranges):
                    out = fitz.open()
                    out.insert_pdf(self.doc, from_page=a, to_page=b)
                    out.save(target, garbage=4, deflate=True)
                    out.close()
            except Exception as exc:
                messagebox.showerror("Split Failed", f"Could not split the PDF.\n\n{exc}", parent=dialog)
                return
            dialog.destroy()
            messagebox.showinfo("Split PDF", f"Split into {len(targets)} files in {folder}.", parent=self.root)
            self.set_status(f"Split into {len(targets)} files in {folder}.")

        button_row = ttk.Frame(body)
        button_row.pack(fill=tk.X)
        ttk.Button(button_row, text="Choose Folder & Split", command=do_split).pack(side=tk.RIGHT)
        ttk.Button(button_row, text="Cancel", command=dialog.destroy).pack(side=tk.RIGHT, padx=(0, 6))
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        dialog.bind("<Escape>", lambda _event: dialog.destroy())

    def _insert_image_page(self, image_path: str) -> None:
        with Image.open(image_path) as im:
            width, height = im.size
        scale = min(595.0 / width, 842.0 / height)
        page_w, page_h = width * scale, height * scale
        self.push_undo()
        try:
            new_page = self.doc.new_page(pno=self.current_page + 1, width=page_w, height=page_h)
            new_page.insert_image(new_page.rect, filename=image_path)
        except Exception:
            self.discard_last_undo()
            raise
        self.clear_search_results()
        self.mark_dirty()
        self.current_page += 1
        self.render_page()
        self.render_thumbnails()
        self.populate_outline()
        self.set_status(f"Inserted image as page {self.current_page + 1}.")

    def insert_image_as_page(self) -> None:
        if not self._require_doc():
            return
        path = filedialog.askopenfilename(
            title="Insert Image as Page",
            initialdir=self.last_open_dir,
            filetypes=[("Image files", "*.png *.jpg *.jpeg *.bmp *.tif *.tiff *.webp"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            self._insert_image_page(path)
        except Exception as exc:
            messagebox.showerror("Insert Image Failed", f"Could not insert the image.\n\n{exc}", parent=self.root)

    def _reduce_to_path(self, out_path: str) -> tuple[int, int]:
        data = self.doc.tobytes()
        work = fitz.open("pdf", data)
        try:
            work.rewrite_images(dpi_threshold=200, dpi_target=150, quality=75, lossy=True, lossless=True)
        except Exception:
            pass
        try:
            work.subset_fonts()
        except Exception:
            pass
        work.ez_save(out_path)
        work.close()
        bytes_before = os.path.getsize(self.path) if self.path and os.path.exists(self.path) else len(data)
        bytes_after = os.path.getsize(out_path)
        return bytes_before, bytes_after

    def save_reduced_copy(self) -> None:
        if not self._require_doc():
            return
        stem = os.path.splitext(os.path.basename(self.path))[0] if self.path else "document"
        default_name = f"{stem} (reduced).pdf"
        path = filedialog.asksaveasfilename(
            title="Save Reduced Size Copy",
            initialdir=self.last_open_dir,
            initialfile=default_name,
            defaultextension=".pdf",
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")],
        )
        if not path:
            return
        if self.path and os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(self.path)):
            messagebox.showwarning("Save Reduced Size Copy", "Choose a different file name than the open document.", parent=self.root)
            return
        try:
            bytes_before, bytes_after = self._reduce_to_path(path)
        except Exception as exc:
            messagebox.showerror("Save Failed", f"Could not save a reduced copy.\n\n{exc}", parent=self.root)
            return
        before_mb = bytes_before / (1024 * 1024)
        after_mb = bytes_after / (1024 * 1024)
        message = f"{os.path.basename(path)}: {before_mb:.1f} MB -> {after_mb:.1f} MB."
        messagebox.showinfo("Save Reduced Size Copy", message, parent=self.root)
        self.set_status(message)

    def _ocr_to_path(self, out_path: str, language: str, tessdata: str, progress=None) -> None:
        out = fitz.open()
        page_count = self.doc.page_count
        for index in range(page_count):
            page = self.doc.load_page(index)
            pix = page.get_pixmap(matrix=fitz.Matrix(300 / 72, 300 / 72), alpha=False)
            if hasattr(pix, "set_dpi"):
                pix.set_dpi(300, 300)
            ocr_bytes = pix.pdfocr_tobytes(language=language, tessdata=tessdata)
            src = fitz.open("pdf", ocr_bytes)
            out.insert_pdf(src)
            src.close()
            if progress:
                progress(index, page_count)
        out.save(out_path, garbage=4, deflate=True)
        out.close()

    def make_searchable_ocr(self) -> None:
        if not self._require_doc():
            return
        tessdata = find_tessdata()
        if tessdata is None:
            messagebox.showinfo(
                "Make Searchable Copy",
                "OCR needs Tesseract language data. Install Tesseract-OCR, or set the TESSDATA_PREFIX "
                "environment variable to point at its tessdata folder.",
                parent=self.root,
            )
            return
        language = simpledialog.askstring(
            "Make Searchable Copy",
            "OCR language(s), e.g. eng, or eng+deu+lat:",
            initialvalue="eng",
            parent=self.root,
        )
        if not language:
            return
        stem = os.path.splitext(os.path.basename(self.path))[0] if self.path else "document"
        default_name = f"{stem} (searchable).pdf"
        path = filedialog.asksaveasfilename(
            title="Make Searchable Copy",
            initialdir=self.last_open_dir,
            initialfile=default_name,
            defaultextension=".pdf",
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")],
        )
        if not path:
            return
        if self.path and os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(self.path)):
            messagebox.showwarning("Make Searchable Copy", "Choose a different file name than the open document.", parent=self.root)
            return
        if not messagebox.askyesno(
            "Make Searchable Copy",
            "This renders every page at 300 DPI and runs OCR on it, which takes a second or two per page. Continue?",
            parent=self.root,
        ):
            return

        def progress(i: int, n: int) -> None:
            self.set_status(f"OCR page {i + 1}/{n}...")
            self.root.update_idletasks()

        try:
            self._ocr_to_path(path, language, tessdata, progress=progress)
        except Exception as exc:
            messagebox.showerror(
                "OCR Failed",
                f"Could not create a searchable copy. The language pack for '{language}' may be missing.\n\n{exc}",
                parent=self.root,
            )
            return
        self.set_status(f"Saved searchable copy to {os.path.basename(path)}.")
        if messagebox.askyesno("Make Searchable Copy", "Open the searchable copy?", parent=self.root):
            if self.confirm_discard_changes():
                self.open_path(path)

    def on_mousewheel(self, event) -> None:
        if self.doc is None:
            return
        ctrl = (event.state & 0x0004) != 0
        shift = (event.state & 0x0001) != 0
        if event.num == 4:
            delta = 120
        elif event.num == 5:
            delta = -120
        else:
            delta = event.delta
        if ctrl:
            factor = 1.15 if delta > 0 else 1 / 1.15
            self.set_zoom(self.zoom * factor, anchor=(event.x, event.y))
            return
        if shift:
            self.canvas.xview_scroll(-1 if delta > 0 else 1, "units")
            return
        if self.view_mode.get() == "continuous":
            self.canvas.yview_scroll(-3 if delta > 0 else 3, "units")
            return
        top, bottom = self.canvas.yview()
        now = int(getattr(event, "time", 0))
        cooled = now - self.last_wheel_flip_time >= WHEEL_FLIP_COOLDOWN_MS or now < self.last_wheel_flip_time
        if delta < 0 and bottom >= 0.999:
            if cooled and self.current_page < self.doc.page_count - 1:
                self.last_wheel_flip_time = now
                self.next_page()
            return
        if delta > 0 and top <= 0.001:
            if cooled and self.current_page > 0:
                self.last_wheel_flip_time = now
                self.previous_page()
                self.canvas.yview_moveto(1.0)
            return
        self.canvas.yview_scroll(-3 if delta > 0 else 3, "units")


class ScanCleanupDialog:
    HANDLE_RADIUS = 7
    GRAB_DISTANCE = 16

    def __init__(self, app: PDFWorkbench, page_index: int) -> None:
        self.app = app
        self.page_index = page_index
        self.window = tk.Toplevel(app.root)
        self.window.title(f"Scan Cleanup - Page {page_index + 1}")
        self.window.transient(app.root)
        self.window.grab_set()
        self.window.protocol("WM_DELETE_WINDOW", self.window.destroy)

        self.source_image, self.dpi = app.render_page_image_for_scan(page_index)
        self.quad = auto_detect_document_quad(self.source_image)
        view_limit = 640.0
        self.view_scale = min(1.0, view_limit / max(self.source_image.size))
        view_size = (
            max(1, round(self.source_image.width * self.view_scale)),
            max(1, round(self.source_image.height * self.view_scale)),
        )
        self.view_image = self.source_image.resize(view_size, Image.Resampling.BILINEAR)
        self.view_photo = ImageTk.PhotoImage(self.view_image)
        self.preview_photo: ImageTk.PhotoImage | None = None

        self.mode_var = tk.StringVar(value="gray")
        self.preview_on = tk.BooleanVar(value=False)
        self.drag_corner: int | None = None
        self.status_var = tk.StringVar(value="Drag the corner handles to match the page edges.")

        body = ttk.Frame(self.window, padding=8)
        body.pack(fill=tk.BOTH, expand=True)
        self.canvas = tk.Canvas(
            body,
            width=view_size[0],
            height=view_size[1],
            background="#3d4046",
            highlightthickness=0,
            cursor="crosshair",
        )
        self.canvas.grid(row=0, column=0, rowspan=2, padx=(0, 10))
        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", lambda _event: setattr(self, "drag_corner", None))

        controls = ttk.Frame(body)
        controls.grid(row=0, column=1, sticky="new")
        ttk.Button(controls, text="Auto Detect Corners", command=self.auto_detect).pack(fill=tk.X, pady=2)
        ttk.Button(controls, text="Reset to Full Page", command=self.reset_corners).pack(fill=tk.X, pady=2)

        enhance_frame = ttk.LabelFrame(controls, text="Enhancement")
        enhance_frame.pack(fill=tk.X, pady=(10, 4))
        for label, value in (
            ("Black && white document", "bw"),
            ("Grayscale document", "gray"),
            ("Color document", "color"),
            ("No enhancement", "original"),
        ):
            ttk.Radiobutton(
                enhance_frame,
                text=label,
                value=value,
                variable=self.mode_var,
                command=self.refresh_preview_if_on,
            ).pack(anchor=tk.W, padx=8, pady=2)

        ttk.Checkbutton(
            controls, text="Preview result", variable=self.preview_on, command=self.update_view
        ).pack(anchor=tk.W, pady=(4, 10))

        ttk.Button(controls, text="Apply to This Page", command=self.apply_current).pack(fill=tk.X, pady=2)
        ttk.Button(controls, text="Apply to All Pages...", command=self.apply_all).pack(fill=tk.X, pady=2)
        ttk.Button(controls, text="Cancel", command=self.window.destroy).pack(fill=tk.X, pady=(10, 2))

        status = ttk.Label(body, textvariable=self.status_var, wraplength=220, justify=tk.LEFT)
        status.grid(row=1, column=1, sticky="sew", pady=(8, 0))
        body.columnconfigure(1, minsize=230)

        self.update_view()

    def view_quad(self) -> list[tuple[float, float]]:
        return [(x * self.view_scale, y * self.view_scale) for x, y in self.quad]

    def update_view(self) -> None:
        self.canvas.delete("all")
        if self.preview_on.get():
            try:
                processed = process_scan(self.view_image, quad=self.view_quad(), mode=self.mode_var.get())
                self.preview_photo = ImageTk.PhotoImage(processed)
                self.canvas.create_image(0, 0, image=self.preview_photo, anchor=tk.NW)
                self.status_var.set("Preview of the cleaned page. Untick Preview to adjust corners.")
                return
            except Exception as exc:
                self.preview_on.set(False)
                self.status_var.set(f"Preview failed: {exc}")
        self.canvas.create_image(0, 0, image=self.view_photo, anchor=tk.NW)
        points = self.view_quad()
        flat = [coord for point in points for coord in point]
        self.canvas.create_polygon(*flat, outline="#2f8f4e", fill="", width=2)
        for index, (x, y) in enumerate(points):
            radius = self.HANDLE_RADIUS
            self.canvas.create_oval(
                x - radius,
                y - radius,
                x + radius,
                y + radius,
                outline="#ffffff",
                width=2,
                fill="#2f8f4e",
                tags=(f"handle{index}",),
            )

    def refresh_preview_if_on(self) -> None:
        if self.preview_on.get():
            self.update_view()

    def auto_detect(self) -> None:
        self.quad = auto_detect_document_quad(self.source_image)
        self.preview_on.set(False)
        self.update_view()

    def reset_corners(self) -> None:
        width, height = self.source_image.size
        self.quad = [(0.0, 0.0), (float(width), 0.0), (float(width), float(height)), (0.0, float(height))]
        self.preview_on.set(False)
        self.update_view()

    def on_press(self, event) -> None:
        if self.preview_on.get():
            return
        best_index = None
        best_distance = self.GRAB_DISTANCE + 1
        for index, (x, y) in enumerate(self.view_quad()):
            distance = ((event.x - x) ** 2 + (event.y - y) ** 2) ** 0.5
            if distance < best_distance:
                best_distance = distance
                best_index = index
        self.drag_corner = best_index

    def on_drag(self, event) -> None:
        if self.drag_corner is None or self.preview_on.get():
            return
        width, height = self.source_image.size
        x = max(0.0, min(float(width), event.x / self.view_scale))
        y = max(0.0, min(float(height), event.y / self.view_scale))
        self.quad[self.drag_corner] = (x, y)
        self.update_view()

    def apply_current(self) -> None:
        try:
            self.app.scan_cleanup_page(self.page_index, self.quad, self.mode_var.get(), self.dpi, self.source_image)
        except Exception as exc:
            messagebox.showerror("Scan Cleanup", f"Could not clean up the page.\n\n{exc}", parent=self.window)
            return
        self.window.destroy()

    def apply_all(self) -> None:
        total = self.app.doc.page_count
        if not messagebox.askyesno(
            "Scan Cleanup",
            f"Flatten and clean all {total} pages with auto-detected corners?\n"
            "This replaces every page image and may take a few seconds per page.",
            parent=self.window,
        ):
            return

        def progress(done: int, count: int) -> None:
            self.status_var.set(f"Cleaning page {done} of {count}...")
            self.window.update_idletasks()

        try:
            self.app.scan_cleanup_all_pages(self.mode_var.get(), progress)
        except Exception as exc:
            messagebox.showerror("Scan Cleanup", f"Cleanup failed.\n\n{exc}", parent=self.window)
            return
        self.window.destroy()


def main() -> int:
    if "--self-test" in sys.argv:
        try:
            return run_self_test()
        except Exception:
            if sys.stderr is not None:
                traceback.print_exc()
            return 1
    root = tk.Tk()
    app = PDFWorkbench(root)
    try:
        root.mainloop()
    except Exception:
        traceback.print_exc()
        return 1
    finally:
        if app.doc is not None:
            try:
                app.doc.close()
            except Exception:
                pass
    return 0


def run_self_test() -> int:
    assert parse_page_ranges("1-3,7", 10) == [0, 1, 2, 6]
    assert parse_page_ranges("3-1", 5) == [2, 1, 0]
    assert parse_page_ranges(" 2 ", 2) == [1]
    for bad_spec in ("", "0", "abc", "4-9", "-2"):
        try:
            parse_page_ranges(bad_spec, 3)
            raise AssertionError(f"parse_page_ranges accepted {bad_spec!r}")
        except ValueError:
            pass

    previous_settings_dir = os.environ.get("PDF_WORKBENCH_SETTINGS_DIR")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        os.environ["PDF_WORKBENCH_SETTINGS_DIR"] = tmp
        try:
            settings_path = settings_file_path()
            write_json_settings(settings_path, {"recent_files": ["x.pdf"], "geometry": "1000x700+10+10"})
            stored = read_json_settings(settings_path)
            assert stored["recent_files"] == ["x.pdf"]
            assert stored["geometry"] == "1000x700+10+10"
        finally:
            if previous_settings_dir is None:
                os.environ.pop("PDF_WORKBENCH_SETTINGS_DIR", None)
            else:
                os.environ["PDF_WORKBENCH_SETTINGS_DIR"] = previous_settings_dir

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        source = os.path.join(tmp, "source.pdf")
        edited = os.path.join(tmp, "edited.pdf")

        doc = fitz.open()
        page = doc.new_page(width=400, height=300)
        page.insert_text((72, 72), "PDF Workbench self test secret", fontsize=14)
        page.insert_text((72, 110), "redaction secret", fontsize=14)
        doc.save(source)
        doc.close()

        doc = fitz.open(source)
        page = doc[0]
        span = page.get_text("dict")["blocks"][0]["lines"][0]["spans"][0]
        target = TextEditTarget(
            page_index=0,
            rect=fitz.Rect(span["bbox"]),
            text=span["text"],
            font_size=float(span["size"]),
            fontname=builtin_font_name(span["font"]),
            color=int_to_rgb(span["color"]),
        )
        assert replace_text_target(doc, target, "PDF Workbench self test replaced text")
        page = doc[0]
        annot = page.add_rect_annot(normalize_rect(70, 55, 250, 85))
        annot.set_colors(stroke=hex_to_rgb("#336699"))
        annot.update()
        ink = page.add_ink_annot([[(20, 120), (80, 140), (140, 115)]])
        ink.set_colors(stroke=hex_to_rgb("#dd3333"))
        ink.set_border(width=2)
        ink.update()
        redact = page.add_redact_annot(fitz.Rect(72, 92, 178, 118), fill=(0, 0, 0))
        redact.update()
        page.apply_redactions()
        doc.save(edited, garbage=4, deflate=True)
        doc.close()

        reopened = fitz.open(edited)
        assert reopened.page_count == 1
        assert "replaced text" in reopened[0].get_text("text")
        assert "secret" not in reopened[0].get_text("text")
        reopened.close()
    run_reader_self_test()
    print("PDF Workbench self-test passed")
    return 0


def run_reader_self_test() -> None:
    """Exercise the native rendering path in both source and packaged builds."""
    def fail_dialog(title, message, **_kwargs):
        raise AssertionError(f"{title}: {message}")

    previous_settings_dir = os.environ.get("PDF_WORKBENCH_SETTINGS_DIR")
    previous_showerror = messagebox.showerror
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["PDF_WORKBENCH_SETTINGS_DIR"] = tmp
        root = tk.Tk()
        root.attributes("-alpha", 0.0)
        app = PDFWorkbench(root)
        messagebox.showerror = fail_dialog
        errors = []
        root.report_callback_exception = lambda *args: errors.append(args)
        try:
            root.update()
            path = os.path.join(tmp, "reader.pdf")
            with fitz.open() as doc:
                for index in range(6):
                    page = doc.new_page(width=400, height=600)
                    page.insert_text((40, 60), f"Reader test {index + 1}")
                doc.save(path)
            app.open_path(path)
            for mode in ("single", "spread", "continuous"):
                app.view_mode.set(mode)
                app.go_to_page(4)
                assert 4 in app.displayed_pages, app.status_text.get()
                images = [i for i in app.canvas.find_all() if app.canvas.type(i) == "image"]
                assert images and len(images) == len(app.displayed_pages)
                assert app.page_count_label.cget("text") == "/ 6"
                for item in images:
                    name = app.canvas.itemcget(item, "image")
                    assert int(root.tk.call("image", "width", name)) > 0
            app.render_visible_thumbnails()
            assert app.thumbnail_slots
            assert all("photo" in slot for slot in app.thumbnail_slots.values())
            app.doc[4].insert_text((40, 100), "Saved in packaged reader")
            app.mark_dirty()
            assert app.save_file()
            with fitz.open(path) as saved:
                assert "Saved in packaged reader" in saved[4].get_text()
            root.update()
            assert not errors, errors
        finally:
            app.dirty = False
            app.close()
            messagebox.showerror = previous_showerror
            if previous_settings_dir is None:
                os.environ.pop("PDF_WORKBENCH_SETTINGS_DIR", None)
            else:
                os.environ["PDF_WORKBENCH_SETTINGS_DIR"] = previous_settings_dir


if __name__ == "__main__":
    raise SystemExit(main())
