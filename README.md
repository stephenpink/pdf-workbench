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

- Open password-protected PDFs, with a recent-files menu and per-document memory of your last page, zoom, and view mode.
- View pages with zoom (anchored at the mouse pointer), fit-width, fit-page, actual size, lazy thumbnails, cached page rendering, collapsible side panels, and keyboard navigation.
- Scrolling past the bottom or top edge of a page flips to the next or previous page, so a document reads continuously with the mouse wheel or Space.
- Outline tab beside the Pages thumbnails: the PDF's bookmarks as a clickable tree.
- Use single-page or two-page book/spread view. In spread view, PDF page 1 appears on the right opposite a blank page.
- Search text, jump between matches (the view scrolls to the active match), copy page text, and highlight matches.
- Select Text tool: drag a box over the page and the text inside is copied to the clipboard.
- Undo/Redo for document changes (annotations, edits, redactions, page operations).
- WYSIWYG text edit mode for replacing existing visible text blocks in-place.
- Add highlight, free text, ink, rectangle, and redaction annotations.
- Erase annotations by clicking them with the Erase tool.
- Apply real redactions through PyMuPDF after marking redaction areas.
- Rotate (one page or all), move, duplicate, delete, and insert pages; extract any page range (for example `2-5, 8`) to a new PDF.
- Right-click the page for common page and view actions.
- Save in place or save as a new PDF. Window size, panel layout, and annotation color are remembered between sessions (settings live in `%APPDATA%\PDF Workbench`).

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
