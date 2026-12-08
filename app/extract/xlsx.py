"""Excel workbook as a book (Mini App Phase 2.3).

A ``.xlsx`` uploaded as a book becomes readable pages: every sheet is a
section (its name a level-1 heading when it is meaningful), tabular
rows become table blocks and single-cell rows become text, in reading
order. Pagination reuses the same block-level splitter as text
(chapter boundaries + ~2800-character budget), so Excel books paginate
like every other book. ``.xls`` is NOT supported — openpyxl cannot read
the old binary format; re-save the file as ``.xlsx``.
"""

from __future__ import annotations

import datetime
import re
from pathlib import Path

from .common import (
    clean_text,
    count_words,
    detect_lang,
    make_style,
)
from .paginate import paginate_blocks

__all__ = ["extract_xlsx"]

_DEFAULT_SHEET_RE = re.compile(r"^sheet\d+$", re.IGNORECASE)
_TABLE_CHUNK_ROWS = 40


def _cell_text(cell) -> str:
    """One cell as plain text (numbers/dates become readable strings)."""
    if cell is None:
        return ""
    if isinstance(cell, bool):
        return "بله" if cell else "خیر"
    if isinstance(cell, datetime.datetime):
        return cell.strftime("%Y-%m-%d %H:%M")
    if isinstance(cell, datetime.date):
        return cell.isoformat()
    if isinstance(cell, float) and cell.is_integer():
        return str(int(cell))
    return clean_text(str(cell))


def _is_table_row(row: tuple) -> bool:
    return sum(1 for c in row if _cell_text(c)) >= 2


def extract_xlsx(path: Path, out_dir: Path, progress_cb=None) -> dict:
    try:
        import openpyxl
    except ImportError:
        raise ValueError(
            "خواندن اکسل روی سرور ممکن نیست (کتابخانهٔ openpyxl نصب "
            "نشده است) — فایل را به Word یا PDF تبدیل کن.")
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    blocks: list[dict] = []
    words = 0
    tables = 0
    try:
        for ws in wb.worksheets:
            rows = [tuple(r) for r in ws.iter_rows(values_only=True)]
            rows = [r for r in rows
                    if any(_cell_text(c) for c in r)]
            if not rows:
                continue
            title = str(ws.title or "").strip()
            if title and not _DEFAULT_SHEET_RE.match(title):
                blocks.append({"type": "heading", "level": 1,
                               "text": clean_text(title),
                               "lang": detect_lang(title),
                               "style": make_style()})
                words += count_words(title)
            # A table is a run of multi-cell rows; single-cell rows are
            # prose. A header row starts a table when the next row is
            # also multi-cell (or it is the only multi-cell row).
            i = 0
            buf: list[str] = []

            def flush_text():
                nonlocal words
                text = clean_text("\n".join(buf))
                buf.clear()
                if text:
                    blocks.append({"type": "text", "text": text,
                                   "lang": detect_lang(text),
                                   "style": make_style(
                                       align="right"
                                       if detect_lang(text) == "fa"
                                       else "left")})
                    words += count_words(text)

            while i < len(rows):
                row = rows[i]
                if _is_table_row(row):
                    flush_text()
                    chunk: list[list[str]] = []
                    while i < len(rows) and _is_table_row(rows[i]):
                        chunk.append([_cell_text(c) for c in rows[i]])
                        i += 1
                        if len(chunk) >= _TABLE_CHUNK_ROWS:
                            break
                    chunk = [r for r in chunk if any(c.strip() for c in r)]
                    if chunk:
                        blocks.append({"type": "table", "rows": chunk})
                        tables += 1
                        words += sum(count_words(c) for r in chunk for c in r)
                    continue
                buf.append(_cell_text(row[0]) if len(row) == 1
                           else " | ".join(_cell_text(c) for c in row
                                           if _cell_text(c)))
                i += 1
            flush_text()
    finally:
        try:
            wb.close()
        except Exception:  # noqa: BLE001
            pass
    if progress_cb:
        progress_cb(1, 1)
    pages = paginate_blocks(blocks)
    return {
        "filename": path.name, "filetype": "xlsx",
        "pages": pages,
        "images": [],
        "stats": {"pages": len(pages), "words": words,
                  "images": 0, "tables": tables},
    }
