"""Text extraction for documents uploaded through the Streamlit UI.

Supports plain text formats natively and PDF via pypdf. Extracted text is
handed to app.py, which wraps it in <uploaded_document> tags and attaches it
to the next chat turn so the agent can use it as source material for edits.
"""

from __future__ import annotations

TEXT_EXTENSIONS = {"md", "markdown", "txt", "csv", "json", "yaml", "yml"}


def extract_text(filename: str, data: bytes) -> str:
    """Return the best-effort plain-text contents of an uploaded file.

    Args:
        filename: Original filename, used only to pick an extraction method.
        data: Raw file bytes.

    Returns:
        Extracted text, or an "ERROR: ..." string if extraction failed.
    """
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""

    if ext in TEXT_EXTENSIONS:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data.decode("utf-8", errors="replace")

    if ext == "pdf":
        return _extract_pdf(data)

    return f"ERROR: unsupported file type '.{ext}'. Supported: pdf, md, txt, csv, json, yaml."


def _extract_pdf(data: bytes) -> str:
    import io

    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        pages = [page.extract_text() or "" for page in reader.pages]
    except Exception as e:
        return f"ERROR: failed to parse PDF: {e}"

    text = "\n\n".join(p.strip() for p in pages if p.strip())
    if not text:
        return "ERROR: no extractable text found in PDF (it may be scanned/image-only)."
    return text
