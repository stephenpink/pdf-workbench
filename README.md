# PDF Workbench

A local Windows PDF reader/editor built for a small Acrobat-like workflow without cloud services or a subscription.

## Run

Double-click `Start-PDF-Workbench.cmd`, or run:

```powershell
python .\pdf_workbench.py
```

You can also pass a file path:

```powershell
python .\pdf_workbench.py "C:\path\to\file.pdf"
```

## Current Features

### Reading
- Single-page, continuous-scroll, or two-page book/spread view. In spread view, PDF page 1 appears on the right opposite a blank page.
- Zoom anchored at the mouse pointer, fit-width, fit-page, actual size, virtualized lazy thumbnails, cached page rendering, collapsible side panels, and keyboard navigation.
- Only visible thumbnail rows plus a small buffer are created, even for thousand-page documents. Thumbnails are separate images up to 120 x 160 pixels, with no background thumbnail rendering while their panel is hidden.
- Page-image caching is limited to 12 entries and 96 MiB of cached pixels; adjacent-page prefetch skips oversized renders. Displayed pages and PDF processing buffers use additional memory.
- A compact two-row toolbar keeps search and view controls accessible in smaller windows. The tools panel scrolls when needed.
- In single/spread view, scrolling past the bottom or top edge of a page flips to the next or previous page; continuous view scrolls the whole document naturally.
- Clickable links: internal links jump to their page, web links open in your browser after confirmation; the cursor and status bar show link targets on hover.
- Night mode: inverted page rendering for low-light reading.
- Outline tab beside the Pages thumbnails: the PDF's bookmarks as a clickable tree.
- Search text, jump between matches (the view scrolls to the active match), and a Search tab listing every match with context — click a result to jump to it.
- Open password-protected PDFs, with a recent-files menu and per-document memory of your last page, zoom, view mode, and scroll position, including continuous reading.

### Editing and annotation
- Undo/Redo for document changes (annotations, edits, redactions, page operations, form fills).
- Fill PDF forms: click a form field with the Pan tool to type into text fields, toggle checkboxes, pick radio buttons, and choose from dropdowns. Field outlines can be toggled in the View menu.
- Select Text tool: drag a box over the page and the text inside is copied to the clipboard.
- WYSIWYG text edit mode for replacing existing visible text blocks in-place.
- Add highlight, free text, ink, rectangle, and redaction annotations; erase annotations by clicking them.
- Place an image stamp (for example a signature PNG) anywhere on a page.
- Apply real redactions through PyMuPDF after marking redaction areas.

### Scans
- Scan Cleanup: CamScanner-style page flattening. Auto-detects the document corners in a photographed or skewed scan (drag the corners to adjust), perspective-corrects it to a flat page, and cleans it up (black & white, grayscale, or color enhancement). Apply to one page or the whole document.
- Make Searchable Copy (OCR): renders each page and adds a hidden text layer via Tesseract, so scanned PDFs become searchable (requires Tesseract language data; auto-detected if installed).
- Insert an image (photo/scan) as a new PDF page.
- Save Reduced Size Copy: downsamples oversized embedded images and rewrites the file.

### Organizing
- Rotate (one page or all), move, duplicate, delete, and insert pages; drag thumbnails to reorder pages.
- Extract any page range (for example `2-5, 8`) to a new PDF.
- Combine several PDFs into a new file; split a PDF every N pages or at top-level bookmarks.
- Document Properties editor (title, author, subject, keywords).
- Right-click the page for common page and view actions.
- Save in place or save as a new PDF using a verified temporary file and atomic replacement. If saving fails, the original file is unchanged and your edits remain open for retrying. Password protection is retained through saving and undo/redo.
- Window size, panel layout, night mode, and annotation color are remembered between sessions (settings live in `%APPDATA%\PDF Workbench`).

## Shortcuts

- `Ctrl+O`: open.
- `Ctrl+S`: save.
- `Ctrl+Shift+S`: save as.
- `Ctrl+Z` / `Ctrl+Y`: undo / redo document changes.
- `Ctrl+F`: find. `F3` / `Shift+F3`: next / previous match. `Esc`: clear search.
- `Ctrl+G`: jump to the page number box.
- `Ctrl+E`: WYSIWYG edit existing text.
- `Ctrl++` / `Ctrl+-`: zoom.
- `Ctrl+0`: fit width. `Ctrl+2`: fit page. `Ctrl+1`: actual size.
- `Page Up` / `Page Down`: previous or next page. `Home` / `End`: first or last page.
- `Space` / `Shift+Space`: read forward or backward one screen at a time.
- Arrow keys: scroll the page (after clicking it).
- `Ctrl+Mouse Wheel`: zoom at the mouse pointer.
- Mouse wheel past the page edge: flip to the next or previous page.

## Notes

This app uses PyMuPDF. It is suitable for local personal use, but PyMuPDF/MuPDF licensing matters if you distribute the app or use it commercially. Review the PyMuPDF and MuPDF license terms before sharing builds.

Redactions are not permanent until you click `Apply Redactions` and then save the PDF.

This first version deliberately does not try to edit arbitrary existing PDF body text like a word processor. It focuses on the Acrobat-style operations that are reliable in PDFs: reading, searching, annotation, redaction, and page organization.

The WYSIWYG text editor replaces the selected visible text block by removing the original block and writing the new text back in the same area. It is best for small corrections, labels, dates, names, and short paragraph changes. Complex PDFs with custom fonts, layered graphics, or tight layouts may need manual review after saving.

## Verification

```powershell
python -m unittest discover -s tests -v
python tests/smoke_test.py
python pdf_workbench.py --self-test
```

The regression suite exercises real Tk canvas images, thousand-page thumbnail virtualization, navigation, book spreads, continuous-view resume, cache limits, password protection, and simulated save failures. Tests isolate settings and use generated PDFs. The packaged executable also accepts `--self-test`, including native rendering and save checks (exit code 0 means success).
