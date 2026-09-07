"""Native Tk rendering regressions. Run with python -m unittest discover -s tests -v."""

import os
from pathlib import Path
import sys
import tempfile
import time
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import fitz

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pdf_workbench as workbench


class ReaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixtures = tempfile.TemporaryDirectory()
        cls.book = Path(cls.fixtures.name) / "book.pdf"
        with fitz.open() as doc:
            for index in range(1000):
                page = doc.new_page(width=400, height=600)
                page.draw_rect(fitz.Rect(20, 20, 120, 120), fill=(0.1, 0.4, 0.7))
                page.insert_text((40, 160), f"Page {index + 1}")
            doc.save(cls.book)

    @classmethod
    def tearDownClass(cls):
        cls.fixtures.cleanup()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, PDF_WORKBENCH_SETTINGS_DIR=self.tmp.name)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.argv = patch.object(sys, "argv", ["reader-test"])
        self.argv.start()
        self.addCleanup(self.argv.stop)
        self.errors = patch.object(workbench.messagebox, "showerror")
        self.showerror = self.errors.start()
        self.addCleanup(self.errors.stop)
        self.root = tk.Tk()
        self.root.attributes("-alpha", 0.0)
        self.app = workbench.PDFWorkbench(self.root)
        self.callback_errors = []
        self.root.report_callback_exception = lambda *args: self.callback_errors.append(args)
        self.root.geometry("1100x760+40+40")
        self.root.update()

    def tearDown(self):
        self.app.dirty = False
        self.app.close()
        self.assertEqual(self.callback_errors, [], "Tk callback failed")

    def pump(self, seconds=0.12):
        end = time.perf_counter() + seconds
        while time.perf_counter() < end:
            self.root.update()
            time.sleep(0.005)

    def open_book(self):
        self.app.open_path(str(self.book))
        self.showerror.assert_not_called()
        self.pump()

    def assert_rendered(self, page):
        self.assertIn(page, self.app.displayed_pages)
        items = [i for i in self.app.canvas.find_all() if self.app.canvas.type(i) == "image"]
        self.assertEqual(len(items), len(self.app.displayed_pages))
        self.assertTrue(items, self.app.status_text.get())
        self.assertNotIn("failed", self.app.status_text.get().lower())
        for item in items:
            name = self.app.canvas.itemcget(item, "image")
            self.assertGreater(int(self.root.tk.call("image", "width", name)), 0)
        self.assertEqual(self.app.page_count_label.cget("text"), "/ 1000")

    def test_page_entry_and_thumbnail_click_render_content(self):
        self.open_book()
        self.app.page_text.set("500")
        self.app.go_to_page_from_entry()
        self.assertEqual(self.app.page_text.get(), "500")
        self.assert_rendered(499)
        self.pump()
        slot = self.app.thumbnail_slots[499]
        self.app.on_thumb_press(499, SimpleNamespace(y_root=slot["thumb"].winfo_rooty()))
        self.app.on_thumb_release(None)
        self.assert_rendered(499)
        photo = self.app.page_photos[0]
        pixel = self.root.tk.call(str(photo), "get", int(50 * self.app.zoom), int(50 * self.app.zoom))
        self.assertLess(pixel[0], 100)
        self.assertGreater(pixel[2], 140)
        self.app.next_page()
        self.assert_rendered(500)
        self.app.previous_page()
        self.assert_rendered(499)

    def test_thumbnails_are_virtual_small_and_stable(self):
        self.open_book()
        self.assertLess(len(self.app.thumbnail_slots), 16)
        region = self.app.thumb_canvas.cget("scrollregion")
        for fraction in (0.2, 0.5, 0.9, 1.0):
            self.app.on_thumbnail_yview("moveto", fraction)
            self.pump()
            self.assertLess(len(self.app.thumbnail_slots), 16)
            self.assertEqual(self.app.thumb_canvas.cget("scrollregion"), region)
            for slot in self.app.thumbnail_slots.values():
                self.assertEqual(int(self.app.thumb_canvas.itemcget(slot["window"], "height")), workbench.THUMBNAIL_ROW_HEIGHT)
                if slot["frame"].winfo_ismapped():
                    self.assertEqual(slot["frame"].winfo_height(), workbench.THUMBNAIL_ROW_HEIGHT)
                photo = slot["photo"]
                self.assertLessEqual(photo.width(), 121)
                self.assertLessEqual(photo.height(), 161)
        self.assertIn(999, self.app.thumbnail_slots)
        self.assertLessEqual(len(self.app.thumbnail_cache), workbench.THUMBNAIL_CACHE_LIMIT)

    def test_hidden_thumbnails_do_no_render_work(self):
        self.open_book()
        with patch.object(self.app, "render_thumbnail") as render:
            self.app.toggle_thumbnails_panel()
            self.app.go_to_page(800)
            self.app.render_visible_thumbnails()
            self.pump()
            render.assert_not_called()
            self.app.toggle_thumbnails_panel()
            self.app.left_tabs.select(1)
            self.pump()
            self.app.render_visible_thumbnails()
            render.assert_not_called()
        self.app.left_tabs.select(0)
        self.pump()
        self.assertIn(800, self.app.thumbnail_slots)

    def test_thumbnail_drag_reorders_and_undo_restores(self):
        self.open_book()
        self.app._thumb_drag = {"source": 0, "target": 2, "dragging": True}
        self.app.on_thumb_release(None)
        self.assertIn("Page 1", self.app.doc[2].get_text())
        self.assertIn("Page 2", self.app.doc[0].get_text())
        self.app.undo()
        self.assertIn("Page 1", self.app.doc[0].get_text())

    def test_spread_cover_right_and_page_turns(self):
        self.open_book()
        self.app.toggle_spread_mode()
        self.assertEqual(self.app.spread_pages_for_current(), (None, 0))
        self.assert_rendered(0)
        self.assertGreater(self.app.displayed_pages[0][0], self.app.page_origin[0])
        self.app.next_page()
        self.assertEqual(set(self.app.displayed_pages), {1, 2})
        self.assert_rendered(2)
        self.app.next_page()
        self.assertEqual(set(self.app.displayed_pages), {3, 4})

    def test_continuous_jump_and_search_render_immediately(self):
        self.open_book()
        self.app.toggle_continuous_mode()
        self.app.go_to_page(749)
        self.assert_rendered(749)
        self.assertAlmostEqual(self.app.canvas.canvasy(0), self.app._cont_offsets[749] - 10, delta=2)
        self.app.search_text.set("Page 901")
        self.app.find_next()
        self.assert_rendered(900)
        self.assertTrue(self.app.canvas.find_withtag("search"))

    def test_continuous_resume_restores_page_and_offset(self):
        self.open_book()
        self.app.toggle_continuous_mode()
        self.app.set_zoom(1.4)
        self.app.go_to_page(620)
        top = self.app._cont_offsets[620] + 235
        self.app.canvas.yview_moveto(top / self.app._cont_total_height)
        self.pump()
        self.app.save_settings()
        expected = self.app.canvas.canvasy(0)
        states = workbench.read_json_settings(workbench.settings_file_path())["file_states"]
        self.app.close()
        self.root = tk.Tk()
        self.root.attributes("-alpha", 0.0)
        self.app = workbench.PDFWorkbench(self.root)
        self.root.report_callback_exception = lambda *args: self.callback_errors.append(args)
        self.root.update()
        self.assertEqual(self.app.file_states, states)
        self.app.open_path(str(self.book))
        self.pump()
        self.assertEqual(self.app.view_mode.get(), "continuous")
        self.assertAlmostEqual(self.app.zoom, 1.4)
        self.assertAlmostEqual(self.app.canvas.canvasy(0), expected, delta=2)
        self.assert_rendered(620)

    def test_continuous_page_number_stays_selected_when_zoomed_out(self):
        self.open_book()
        self.app.toggle_continuous_mode()
        self.app.set_zoom(0.25)
        for page in (10, 500, 999):
            self.app.go_to_page(page)
            self.pump()
            self.assertEqual(self.app.current_page, page)
            self.assertEqual(self.app.page_text.get(), str(page + 1))
            self.assert_rendered(page)
        self.app.go_to_page(500)
        self.app.canvas.yview_scroll(10, "units")
        self.pump()
        self.assertEqual(self.app.current_page, self.app._continuous_page_at(self.app.canvas.canvasy(10)))

    def test_page_cache_respects_bytes_and_oversized_frames(self):
        self.open_book()
        self.app.invalidate_render_caches()
        with patch.object(workbench, "PAGE_RENDER_CACHE_BYTES", 2_000_000):
            for index in range(10):
                self.app.get_page_render(index, 1.0)
                self.assertLessEqual(self.app.page_render_cache_bytes, 2_000_000)
            photo, width, height = self.app.get_page_render(40, 2.0)
            self.assertEqual(photo.width(), width)
            self.assertEqual(photo.height(), height)
            self.assertNotIn((self.app.render_revision, 40, 2000), self.app.page_render_cache)
            self.assertLessEqual(self.app.page_render_cache_bytes, 2_000_000)

    def test_edit_invalidates_page_and_thumbnail_images(self):
        self.open_book()
        old_photo = self.app.get_page_render(0, self.app.zoom)[0]
        old_thumb = self.app.thumbnail_slots[0]["photo"]
        annotation = self.app.doc[0].add_rect_annot(fitz.Rect(20, 20, 120, 120))
        annotation.set_colors(stroke=(1, 0, 0), fill=(1, 0, 0))
        annotation.update()
        self.app.mark_dirty()
        self.app.render_page()
        self.app.render_visible_thumbnails()
        self.assertIsNot(old_photo, self.app.page_photos[0])
        self.assertIsNot(old_thumb, self.app.thumbnail_slots[0]["photo"])
        pixel = self.root.tk.call(str(self.app.page_photos[0]), "get", int(50 * self.app.zoom), int(50 * self.app.zoom))
        self.assertGreater(pixel[0], 240)
        self.assertLess(pixel[2], 20)

    def editable_copy(self, encrypted=False):
        path = Path(self.tmp.name) / "editable.pdf"
        with fitz.open() as doc:
            page = doc.new_page()
            page.insert_text((50, 50), "Original")
            options = dict(encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="owner-secret", user_pw="reader-secret") if encrypted else {}
            doc.save(path, **options)
        with patch.object(workbench.simpledialog, "askstring", return_value="reader-secret"):
            self.app.open_path(str(path))
        self.showerror.assert_not_called()
        self.app.doc[0].insert_text((50, 100), "Unsaved edit")
        self.app.mark_dirty()
        return path

    def test_failed_replace_preserves_original_and_live_edits_for_retry(self):
        path = self.editable_copy()
        original = path.read_bytes()
        with patch.object(workbench.os, "replace", side_effect=PermissionError("simulated file lock")):
            self.assertFalse(self.app.save_file())
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(self.app.doc.is_closed)
        self.assertTrue(self.app.dirty)
        self.assertIn("Unsaved edit", self.app.doc[0].get_text())
        self.assertTrue(self.app.save_file())
        with fitz.open(path) as doc:
            self.assertIn("Unsaved edit", doc[0].get_text())
        self.assertFalse(self.app.dirty)
        self.assertEqual(list(Path(self.tmp.name).glob(".pdf-workbench-*")), [])

    def test_failed_temp_creation_is_handled(self):
        self.editable_copy()
        with patch.object(workbench.tempfile, "mkstemp", side_effect=PermissionError("simulated readonly directory")):
            self.assertFalse(self.app.save_file())
        self.assertFalse(self.app.doc.is_closed)
        self.assertTrue(self.app.dirty)
        self.assertIn("Unsaved edit", self.app.doc[0].get_text())

    def test_save_as_then_save_and_save_back_to_original(self):
        path = self.editable_copy()
        original = path.read_bytes()
        target = Path(self.tmp.name) / "saved-as.pdf"
        with patch.object(workbench.filedialog, "asksaveasfilename", return_value=str(target)):
            self.assertTrue(self.app.save_file_as())
        self.assertEqual(path.read_bytes(), original)
        self.app.doc[0].insert_text((50, 140), "Second edit")
        self.app.mark_dirty()
        self.assertTrue(self.app.save_file())
        with fitz.open(target) as doc:
            self.assertIn("Second edit", doc[0].get_text())
        self.assertTrue(self.app._save_to_path(str(path)))
        with fitz.open(path) as doc:
            self.assertIn("Second edit", doc[0].get_text())

    def test_encryption_survives_undo_save_failure_and_retry(self):
        path = self.editable_copy(encrypted=True)
        with patch.object(workbench.os, "replace", side_effect=PermissionError("simulated lock")):
            self.assertFalse(self.app.save_file())
        self.assertFalse(self.app.doc.is_closed)
        self.assertIn("Unsaved edit", self.app.doc[0].get_text())
        self.assertTrue(self.app.save_file())
        self.app.push_undo()
        self.app.doc[0].insert_text((50, 140), "Temporary edit")
        self.app.mark_dirty()
        self.app.undo()
        self.assertNotIn("Temporary edit", self.app.doc[0].get_text())
        self.app.redo()
        self.assertIn("Temporary edit", self.app.doc[0].get_text())
        with patch.object(workbench.os, "replace", side_effect=PermissionError("simulated lock")):
            self.assertFalse(self.app.save_file())
        self.assertTrue(self.app.save_file())
        with fitz.open(path) as doc:
            self.assertTrue(doc.needs_pass)
            self.assertTrue(doc.authenticate("reader-secret"))
            self.assertIn("Unsaved edit", doc[0].get_text())
        self.assertTrue(self.app.save_file())

    def test_navigation_keys_do_not_discard_editor_text(self):
        self.open_book()
        self.app.search_entry.focus_force()
        self.root.update()
        self.app.search_entry.event_generate("<Next>")
        self.root.update()
        self.assertEqual(self.app.current_page, 0)
        self.app.canvas.focus_force()
        self.root.update()
        self.app.canvas.event_generate("<Next>")
        self.root.update()
        self.assertEqual(self.app.current_page, 1)
        self.assert_rendered(1)

    def test_toolbar_and_tools_are_accessible_at_minimum_window_size(self):
        self.root.geometry("980x680+40+40")
        self.root.update()
        for widget in self.app.search_entry.master.winfo_children():
            self.assertTrue(widget.winfo_ismapped())
            self.assertLessEqual(widget.winfo_x() + widget.winfo_reqwidth(), self.root.winfo_width())
        self.app.tools_canvas.yview_moveto(1.0)
        self.root.update()
        buttons = []
        def visit(widget):
            if isinstance(widget, workbench.ttk.Button):
                buttons.append(widget)
            for child in widget.winfo_children():
                visit(child)
        visit(self.app.tools_content)
        apply_button = next(w for w in buttons if w.cget("text") == "Apply Redactions")
        bottom = apply_button.winfo_rooty() + apply_button.winfo_height()
        self.assertLessEqual(bottom, self.app.tools_canvas.winfo_rooty() + self.app.tools_canvas.winfo_height())


if __name__ == "__main__":
    unittest.main()
