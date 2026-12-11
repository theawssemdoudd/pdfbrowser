# PDFGO Web (FastAPI)

A browser-based FastAPI port of the uploaded Android PDFGO project. It preserves the tool catalogue and PDFGO visual direction while moving conversion execution to a Python server.

## Run locally

```bash
python -m venv .venv
# Windows: .venv\\Scripts\\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

Open http://127.0.0.1:8000. API docs: http://127.0.0.1:8000/docs

## Included
- Responsive English/Arabic interface, tool search and categories.
- Multi-file upload, drag & drop, page ranges, quality/DPI and compression options.
- PDF merge, split, page extraction, compression, image extraction, PDF text/HTML export and rasterization.
- Image-to-PDF and common image format conversions, TXT-to-PDF, DOCX-to-TXT, PDF-to-DOCX/XLSX/PPTX/CSV/RTF.
- LibreOffice-based office/HTML/CSV/Markdown/RTF-to-PDF when LibreOffice is installed.
- Browser-local recent conversion history.

## Notes
Some catalogue entries are retained for parity but not all have a server-side implementation yet (notably OCR and PDF/A/EPUB). `/api/health` reports LibreOffice availability. Install Tesseract for OCR integration if required. Configure a reverse proxy and HTTPS before public deployment; set upload limits and retention cleanup appropriate to your hosting environment.

## Deployment with Docker

```bash
docker build -t pdfgo-web .
docker run --name pdfgo-web -p 8000:8000 -v pdfgo_storage:/srv/pdfgo/storage --restart unless-stopped pdfgo-web
```

For a public production deployment, place it behind HTTPS/reverse proxy, add authentication/rate limits if needed, and configure scheduled cleanup of generated files in `storage/`. The PDF/A endpoint uses Ghostscript's normal restricted mode; some sandboxed hosts may deny its file access and return a clear conversion error.
