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

- Open password-protected PDFs.
- View pages with zoom, fit-width, lazy thumbnails, cached page rendering, collapsible side panels, and keyboard navigation.
- Use single-page or two-page book/spread view. In spread view, PDF page 1 appears on the right opposite a blank page.
- Search text, jump between matches, copy current page text, and highlight matches.
- WYSIWYG text edit mode for replacing existing visible text blocks in-place.
- Add highlight, free text, ink, rectangle, and redaction annotations.
- Erase annotations by clicking them with the Erase tool.
- Apply real redactions through PyMuPDF after marking redaction areas.
- Rotate, move, duplicate, delete, extract, and insert pages from another PDF.
- Save in place or save as a new PDF.

## Shortcuts

- `Ctrl+O`: open.
- `Ctrl+S`: save.
- `Ctrl+Shift+S`: save as.
- `Ctrl+F`: find.
- `Ctrl+E`: WYSIWYG edit existing text.
- `Ctrl++` / `Ctrl+-`: zoom.
- `Ctrl+0`: fit width.
- `Page Up` / `Page Down`: previous or next page.
- `Ctrl+Mouse Wheel`: zoom at the current page.

## Notes

This app uses PyMuPDF. It is suitable for local personal use, but PyMuPDF/MuPDF licensing matters if you distribute the app or use it commercially. Review the PyMuPDF and MuPDF license terms before sharing builds.

Redactions are not permanent until you click `Apply Redactions` and then save the PDF.

This first version deliberately does not try to edit arbitrary existing PDF body text like a word processor. It focuses on the Acrobat-style operations that are reliable in PDFs: reading, searching, annotation, redaction, and page organization.

The WYSIWYG text editor replaces the selected visible text block by removing the original block and writing the new text back in the same area. It is best for small corrections, labels, dates, names, and short paragraph changes. Complex PDFs with custom fonts, layered graphics, or tight layouts may need manual review after saving.
