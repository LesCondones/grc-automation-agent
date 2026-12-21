"""Document formats: text extraction and in-place edits for Excel and Word.

Used in two places:
  - app.py: uploaded files are extracted with `extract_text` and attached to
    the next chat turn as <uploaded_document> blocks;
  - tools.py: repo files in binary formats (.xlsx, .docx, .pdf) are rendered
    with `extract_text` for reading/searching, and edited with
    `xlsx_set_cells` / `docx_replace`.

Renderings are markdown so the agents can read them like any other doc:
  - .xlsx: one "## Sheet: <name>" section per sheet, as a table whose header
    holds column letters and whose first column holds row numbers, so every
    value has a cell address (e.g. C5).
  - .docx: headings become "#" lines; paragraphs and tables in body order.
  - .pdf: page text. PDFs are read-only.
"""

from __future__ import annotations

import io
import zipfile
from copy import deepcopy

TEXT_EXTENSIONS = {"md", "markdown", "txt", "csv", "json", "yaml", "yml"}
BINARY_DOC_EXTENSIONS = {"xlsx", "docx", "pdf"}
SUPPORTED_EXTENSIONS = TEXT_EXTENSIONS | BINARY_DOC_EXTENSIONS

MAX_XLSX_ROWS = 2000  # per sheet, to keep renderings inside the context window

# Zip parts openpyxl does not load, so a load→save round trip would delete them.
_XLSX_LOSSY_PREFIXES = ("xl/charts/", "xl/drawings/", "xl/media/")

CellValue = str | int | float | bool | None


def file_ext(path: str) -> str:
    return path.rsplit(".", 1)[-1].lower() if "." in path else ""


def extract_text(filename: str, data: bytes) -> str:
    """Return a best-effort plain-text/markdown rendering of a file.

    Args:
        filename: File name or path, used only to pick an extraction method.
        data: Raw file bytes.

    Returns:
        Extracted text, or an "ERROR: ..." string if extraction failed.
    """
    ext = file_ext(filename)
    if ext in TEXT_EXTENSIONS:
        return data.decode("utf-8", errors="replace")
    extractor = {"pdf": _extract_pdf, "xlsx": _extract_xlsx, "docx": _extract_docx}.get(ext)
    if extractor is None:
        return (
            f"ERROR: unsupported file type '.{ext}'. Supported: "
            + ", ".join(sorted(SUPPORTED_EXTENSIONS))
            + ". (Legacy .doc/.xls must be re-saved as .docx/.xlsx.)"
        )
    try:
        return extractor(data)
    except Exception as e:  # malformed/encrypted files surface as tool errors
        return f"ERROR: failed to parse .{ext} file: {type(e).__name__}: {e}"


# --------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------


def _extract_pdf(data: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    pages = [page.extract_text() or "" for page in reader.pages]
    text = "\n\n".join(p.strip() for p in pages if p.strip())
    if not text:
        return "ERROR: no extractable text found in PDF (it may be scanned/image-only)."
    return text


def _cell_md(value) -> str:
    if value is None:
        return ""
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _extract_xlsx(data: bytes) -> str:
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter

    # Cached values for display; formulas as a fallback where no cached value
    # exists (e.g. a workbook last saved by openpyxl, which can't recalculate).
    values_wb = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    formulas_wb = load_workbook(io.BytesIO(data), read_only=True)

    sections = []
    for ws in values_wb.worksheets:
        f_rows = formulas_wb[ws.title].iter_rows(values_only=True)
        rows = []
        for r_idx, (values, formulas) in enumerate(
            zip(ws.iter_rows(values_only=True), f_rows), start=1
        ):
            merged = [v if v is not None else f for v, f in zip(values, formulas)]
            if any(v not in (None, "") for v in merged):
                rows.append((r_idx, merged))

        header = f"## Sheet: {ws.title}"
        if not rows:
            sections.append(f"{header}\n\n(empty sheet)")
            continue
        width = max(
            max((i + 1 for i, v in enumerate(vals) if v not in (None, "")), default=0)
            for _, vals in rows
        )
        truncated = len(rows) > MAX_XLSX_ROWS
        rows = rows[:MAX_XLSX_ROWS]
        cols = [get_column_letter(i) for i in range(1, width + 1)]
        lines = [
            "| Row | " + " | ".join(cols) + " |",
            "|---|" + "---|" * width,
        ]
        for r_idx, vals in rows:
            cells = [_cell_md(v) for v in list(vals[:width]) + [None] * (width - len(vals))]
            lines.append(f"| {r_idx} | " + " | ".join(cells) + " |")
        if truncated:
            lines.append(f"\n[...truncated after {MAX_XLSX_ROWS} non-empty rows...]")
        sections.append(header + "\n\n" + "\n".join(lines))

    values_wb.close()
    formulas_wb.close()
    return "\n\n".join(sections)


def _extract_docx(data: bytes) -> str:
    from docx import Document
    from docx.table import Table

    doc = Document(io.BytesIO(data))
    blocks = []
    for item in doc.iter_inner_content():
        if isinstance(item, Table):
            blocks.append(_docx_table_md(item))
            continue
        text = item.text.strip()
        if not text:
            continue
        style = item.style.name if item.style is not None else ""
        if style == "Title":
            blocks.append(f"# {text}")
        elif style.startswith("Heading ") and style[8:].isdigit():
            blocks.append("#" * min(int(style[8:]), 6) + f" {text}")
        elif style.startswith("List"):
            blocks.append(f"- {text}")
        else:
            blocks.append(text)
    return "\n\n".join(blocks) if blocks else "(empty document)"


def _docx_table_md(table) -> str:
    rows = [[_cell_md(c.text) for c in row.cells] for row in table.rows]
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    lines = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * width]
    lines += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Edits
# --------------------------------------------------------------------------


def xlsx_set_cells(
    data: bytes, sheet: str, updates: list[tuple[str, CellValue]]
) -> tuple[bytes, list[tuple[str, CellValue, CellValue]]]:
    """Set cell values in one sheet, preserving styles and formulas elsewhere.

    Returns (new workbook bytes, [(cell, old value, new value), ...]).
    Raises ValueError for an unknown sheet, a bad cell reference, or a
    workbook containing parts openpyxl would silently drop on save.
    """
    from openpyxl import load_workbook
    from openpyxl.utils.cell import coordinate_from_string
    from openpyxl.utils.exceptions import CellCoordinatesException

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        lossy = sorted(
            {n.split("/")[1] for n in zf.namelist() if n.startswith(_XLSX_LOSSY_PREFIXES)}
        )
    if lossy:
        raise ValueError(
            f"workbook contains {', '.join(lossy)}, which would be lost if the "
            "agent saved it; edit this workbook manually in Excel"
        )

    wb = load_workbook(io.BytesIO(data))
    if sheet not in wb.sheetnames:
        raise ValueError(f"no sheet named {sheet!r}; sheets are {wb.sheetnames}")
    ws = wb[sheet]
    changes = []
    for ref, value in updates:
        ref = ref.strip().upper()
        try:
            coordinate_from_string(ref)
        except (CellCoordinatesException, ValueError):
            raise ValueError(f"{ref!r} is not a single-cell reference like 'C5'") from None
        changes.append((ref, ws[ref].value, value))
        ws[ref].value = value
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue(), changes


def _docx_paragraphs(doc):
    """Every paragraph in the body, including inside (nested) table cells."""
    from docx.table import Table

    def walk(container):
        for item in container.iter_inner_content():
            if isinstance(item, Table):
                seen = set()
                for row in item.rows:
                    for cell in row.cells:
                        if id(cell._tc) in seen:  # merged cells repeat
                            continue
                        seen.add(id(cell._tc))
                        yield from walk(cell)
            else:
                yield item

    yield from walk(doc)


def docx_replace(data: bytes, find: str, replace: str) -> bytes:
    """Replace the single occurrence of `find` in a Word document.

    `find` must lie within one paragraph (or table cell paragraph) and occur
    exactly once in the document. Formatting is preserved: the replacement
    takes the formatting of the first run it overlaps; text before and after
    keeps its own runs. Newlines in `replace` start new paragraphs that copy
    the matched paragraph's style (e.g. to append list items or log entries).

    Raises ValueError if `find` is missing, ambiguous, or spans paragraphs.
    """
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.text.hyperlink import Hyperlink
    from docx.text.paragraph import Paragraph

    doc = Document(io.BytesIO(data))
    paragraphs = list(_docx_paragraphs(doc))
    total = sum(p.text.count(find) for p in paragraphs)
    if total == 0:
        raise ValueError(
            "'find' text is not present in any single paragraph or table cell "
            "(it cannot span paragraphs, and heading '#' markers from the "
            "rendering are not part of the text)"
        )
    if total > 1:
        raise ValueError(
            f"'find' text appears {total} times; include more surrounding words "
            "so it matches exactly once"
        )
    para = next(p for p in paragraphs if find in p.text)

    runs = []
    for item in para.iter_inner_content():
        runs.extend(item.runs if isinstance(item, Hyperlink) else [item])
    if "".join(r.text for r in runs) != para.text:
        raise ValueError("paragraph contains content that can't be edited safely")

    first_line, *extra_lines = replace.split("\n")
    start = para.text.index(find)
    end = start + len(find)
    pos = 0
    first_run = None
    for run in runs:
        run_start, run_end = pos, pos + len(run.text)
        pos = run_end
        if run_end <= start or run_start >= end:
            continue
        local_start = max(start, run_start) - run_start
        local_end = min(end, run_end) - run_start
        if first_run is None:
            first_run = run
            run.text = run.text[:local_start] + first_line + run.text[local_end:]
        else:
            run.text = run.text[:local_start] + run.text[local_end:]

    anchor = para._p
    for line in extra_lines:
        new_p = OxmlElement("w:p")
        if para._p.pPr is not None:
            new_p.append(deepcopy(para._p.pPr))
        anchor.addnext(new_p)
        anchor = new_p
        new_run = Paragraph(new_p, para._parent).add_run(line)
        if first_run is not None and first_run._r.rPr is not None:
            new_run._r.insert(0, deepcopy(first_run._r.rPr))

    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()
