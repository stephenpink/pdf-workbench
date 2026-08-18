import os
import sys
import tempfile

import fitz

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from pdf_workbench import TextEditTarget, builtin_font_name, hex_to_rgb, int_to_rgb, normalize_rect, replace_text_target


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        source = os.path.join(tmp, "source.pdf")
        edited = os.path.join(tmp, "edited.pdf")

        doc = fitz.open()
        page = doc.new_page(width=400, height=300)
        page.insert_text((72, 72), "PDF Workbench smoke test", fontsize=14)
        doc.save(source)
        doc.close()

        doc = fitz.open(source)
        page = doc[0]
        rect = normalize_rect(70, 55, 250, 85)
        annot = page.add_rect_annot(rect)
        annot.set_colors(stroke=hex_to_rgb("#336699"))
        annot.update()
        span = page.get_text("dict")["blocks"][0]["lines"][0]["spans"][0]
        target = TextEditTarget(
            page_index=0,
            rect=fitz.Rect(span["bbox"]),
            text=span["text"],
            font_size=float(span["size"]),
            fontname=builtin_font_name(span["font"]),
            color=int_to_rgb(span["color"]),
        )
        assert replace_text_target(doc, target, "PDF Workbench WYSIWYG edit")
        assert doc.page_count == 1
        doc.save(edited, garbage=4, deflate=True)
        doc.close()

        reopened = fitz.open(edited)
        assert reopened.page_count == 1
        text = reopened[0].get_text("text")
        assert "WYSIWYG edit" in text
        assert "smoke test" not in text
        reopened.close()
    print("smoke test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
