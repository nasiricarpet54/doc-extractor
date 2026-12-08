"""EPUB / HTML / TXT / MD extraction with ebooklib + BeautifulSoup.

EPUB: chapters in spine order (one page per spine document), text/tables/
images in document order. HTML: same walk over the body. TXT/MD: plain
text, with Markdown headings and pipe tables recognised.
"""

from __future__ import annotations

import base64
import re
from pathlib import Path

from bs4 import BeautifulSoup, Tag

from .common import (clean_text, count_words, detect_lang, make_style,
                     normalize_text)
from .paginate import paginate_blocks

BLOCK_TAGS = ["h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "pre",
              "blockquote", "table", "img", "figcaption", "code"]


def _code_language(el: Tag) -> str | None:
    """The listing's language from a ``language-xxx`` / ``lang-xxx``
    class on the <pre>/<code> element (or its inner <code>)."""
    nodes = [el, el.find("code")]
    for node in nodes:
        if node is None:
            continue
        for cls in node.get("class") or []:
            m = re.match(r"(?:language|lang)-([A-Za-z0-9_+-]+)", cls)
            if m:
                return m.group(1).lower()
    return None


def _parse_style_attr(style: str) -> dict:
    out: dict[str, str] = {}
    for part in (style or "").split(";"):
        if ":" not in part:
            continue
        k, v = part.split(":", 1)
        out[k.strip().lower()] = v.strip()
    return out


def _css_size_to_pt(value: str | None) -> float | None:
    if not value:
        return None
    m = re.match(r"([\d.]+)\s*(pt|px|em|rem|%)?", value.strip())
    if not m:
        return None
    num, unit = float(m.group(1)), m.group(2) or "px"
    if unit == "pt":
        return num
    if unit == "px":
        return num * 0.75
    if unit in ("em", "rem"):
        return num * 12.0
    return None


def _css_color_to_hex(value: str | None) -> str | None:
    if not value:
        return None
    v = value.strip().lower()
    if re.fullmatch(r"#[0-9a-f]{6}", v):
        return v
    if re.fullmatch(r"#[0-9a-f]{3}", v):
        return "#" + "".join(c * 2 for c in v[1:])
    m = re.fullmatch(r"rgb\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)", v)
    if m:
        return "#%02x%02x%02x" % tuple(int(x) for x in m.groups())
    return None  # named colors: left unknown


def _element_style(el: Tag, text: str) -> dict:
    """Style from the source's own formatting: inline text-align (inherited
    up the ancestors), align attributes, <center>, bold/italic tags and
    inline font-size / color / line-height / margins."""
    align = None
    font_size = None
    color = None
    line_height = None
    sb = sa = 0.0
    node = el
    while node is not None and getattr(node, "name", None):
        if getattr(node, "name", None) == "center":
            align = "center"
        st = _parse_style_attr(node.get("style") or "")
        if align is None and "text-align" in st:
            a = st["text-align"].lower()
            if a in ("right", "left", "center", "justify"):
                align = a
        if node.get("align"):
            a = node.get("align").lower()
            if align is None and a in ("right", "left", "center", "justify"):
                align = a
        if node is el:
            if "font-size" in st:
                font_size = _css_size_to_pt(st["font-size"])
            if "color" in st:
                color = _css_color_to_hex(st["color"])
            if "line-height" in st:
                try:
                    line_height = float(st["line-height"])
                except ValueError:
                    pts = _css_size_to_pt(st["line-height"])
                    if pts and font_size:
                        line_height = round(pts / font_size, 2)
            if "margin-top" in st:
                sb = _css_size_to_pt(st["margin-top"]) or 0.0
            if "margin-bottom" in st:
                sa = _css_size_to_pt(st["margin-bottom"]) or 0.0
        node = node.parent
    if align is None:
        align = "right" if detect_lang(text) == "fa" else "left"
    bold = el.name in ("b", "strong") or el.find(["b", "strong"]) is not None
    italic = el.name in ("i", "em") or el.find(["i", "em"]) is not None
    return make_style(font_size=font_size, bold=bold, italic=italic,
                      color=color, align=align, line_height=line_height,
                      space_before=sb, space_after=sa)


def _table_rows(table: Tag) -> list[list[str]]:
    rows: list[list[str]] = []
    for tr in table.find_all("tr"):
        cells = [clean_text(normalize_text(c.get_text(" ", strip=True)))
                 for c in tr.find_all(["td", "th"])]
        if any(c.strip() for c in cells):
            rows.append(cells)
    return rows


def _walk_soup(soup: BeautifulSoup, out_dir: Path, img_counter: list[int],
               images: list[dict], page_no: int) -> tuple[list[dict], int, int]:
    """Walk block-level elements in document order. Returns blocks, words, tables."""
    blocks: list[dict] = []
    words = 0
    tables = 0
    body = soup.body or soup
    # find_all preserves document order; skip elements nested inside tables
    # or inside another block element (to avoid double counting).
    for el in body.find_all(BLOCK_TAGS):
        if el.find_parent(["table", "li", "blockquote", "pre"]):
            continue
        if el.name == "code" and el.find_parent(
                ["p", "h1", "h2", "h3", "h4", "h5", "h6"]):
            continue  # inline code inside a paragraph stays inline text
        if el.name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            text = clean_text(normalize_text(el.get_text(" ", strip=True)))
            if text:
                blocks.append({"type": "heading", "level": int(el.name[1]),
                               "text": text, "lang": detect_lang(text),
                               "style": _element_style(el, text)})
                words += count_words(text)
        elif el.name == "table":
            rows = _table_rows(el)
            if rows:
                blocks.append({"type": "table", "rows": rows})
                tables += 1
                words += sum(count_words(c) for r in rows for c in r)
        elif el.name == "img":
            src = el.get("src", "") or ""
            alt = el.get("alt", "") or ""
            if src.startswith("data:image/"):
                try:
                    header, data = src.split(",", 1)
                    ext = header.split("/")[1].split(";")[0].replace("jpeg", "jpg")
                    img_counter[0] += 1
                    name = f"img_{img_counter[0]:03d}.{ext}"
                    (out_dir / "images" / name).write_bytes(base64.b64decode(data))
                    images.append({"id": f"img_{img_counter[0]:03d}", "filename": name,
                                   "page": page_no, "width": None, "height": None,
                                   "format": ext, "original": True,
                                   "bytes": len(data)})
                    blk: dict = {"type": "image", "image_id": f"img_{img_counter[0]:03d}"}
                    if alt:
                        blk["alt"] = alt
                    blocks.append(blk)
                except Exception:
                    continue
            else:
                blk = {"type": "image", "src": src}
                if alt:
                    blk["alt"] = alt
                blocks.append(blk)
        elif el.name == "pre":
            # A code listing: RAW text (indentation is content), never
            # whitespace-collapsed like a paragraph.
            for br in el.find_all("br"):
                br.replace_with("\n")
            text = el.get_text().replace("\r", "").strip("\n")
            if text.strip():
                blk: dict = {"type": "code", "text": text, "lang": "en"}
                lang = _code_language(el)
                if lang:
                    blk["language"] = lang
                blocks.append(blk)
                words += count_words(text)
        elif el.name == "code":
            # A standalone <code> block (not inline in a paragraph).
            text = el.get_text().strip()
            if text:
                blk = {"type": "code", "text": text, "lang": "en"}
                lang = _code_language(el)
                if lang:
                    blk["language"] = lang
                blocks.append(blk)
                words += count_words(text)
        else:  # p, li, blockquote, figcaption
            text = clean_text(normalize_text(el.get_text(" ", strip=True)))
            if text:
                prefix = "• " if el.name == "li" else ""
                blocks.append({"type": "text", "text": prefix + text,
                               "lang": detect_lang(text),
                               "style": _element_style(el, text)})
                words += count_words(text)
    return blocks, words, tables


def extract_epub(path: Path, out_dir: Path, progress_cb=None) -> dict:
    from ebooklib import epub as epub_lib
    from ebooklib import ITEM_DOCUMENT, ITEM_IMAGE

    images_dir = out_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    book = epub_lib.read_epub(str(path))

    # save all embedded images first, keyed by their href basename
    img_by_name: dict[str, dict] = {}
    img_counter = [0]
    images: list[dict] = []
    for item in book.get_items_of_type(ITEM_IMAGE):
        img_counter[0] += 1
        name = item.get_name().split("/")[-1]
        ext = Path(name).suffix.lstrip(".") or "bin"
        fname = f"img_{img_counter[0]:03d}.{ext}"
        (images_dir / fname).write_bytes(item.get_content())
        rec = {"id": f"img_{img_counter[0]:03d}", "filename": fname,
               "page": 1, "width": None, "height": None,
               "format": ext, "original": True,
               "bytes": len(item.get_content())}
        images.append(rec)
        img_by_name[name] = rec

    pages: list[dict] = []
    total_words = 0
    total_tables = 0
    spine_ids = [sid for sid, _ in book.spine]
    page_no = 0
    for sid in spine_ids:
        item = book.get_item_with_id(sid)
        if item is None or item.get_type() != ITEM_DOCUMENT:
            continue
        # skip the navigation document (not a chapter)
        if sid == "nav" or item.get_name().endswith("nav.xhtml"):
            continue
        page_no += 1
        idx = page_no
        soup = BeautifulSoup(item.get_content(), "lxml")
        blocks, words, tables = _walk_soup(soup, out_dir, img_counter, images, idx)
        # resolve <img src> that point at embedded files
        for b in blocks:
            if b["type"] == "image" and "src" in b:
                base = b["src"].split("/")[-1].split("#")[0]
                if base in img_by_name:
                    rec = img_by_name[base]
                    rec["page"] = idx
                    b["image_id"] = rec["id"]
                    del b["src"]
        total_words += words
        total_tables += tables
        pages.append({"page": idx, "blocks": blocks})
        if progress_cb:
            progress_cb(idx, max(1, len(spine_ids)))
    if not pages:
        pages = [{"page": 1, "blocks": []}]
    return {
        "filename": path.name, "filetype": "epub", "pages": pages,
        "images": images,
        "stats": {"pages": len(pages), "words": total_words,
                  "images": len(images), "tables": total_tables},
    }


def extract_html(path: Path, out_dir: Path, progress_cb=None) -> dict:
    images_dir = out_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    soup = BeautifulSoup(path.read_text(encoding="utf-8", errors="replace"), "lxml")
    images: list[dict] = []
    blocks, words, tables = _walk_soup(soup, out_dir, [0], images, 1)
    if progress_cb:
        progress_cb(1, 1)
    return {
        "filename": path.name, "filetype": "html",
        "pages": [{"page": 1, "blocks": blocks}],
        "images": images,
        "stats": {"pages": 1, "words": words,
                  "images": len(images), "tables": tables},
    }


def extract_text(path: Path, out_dir: Path, progress_cb=None) -> dict:
    raw = normalize_text(path.read_text(encoding="utf-8", errors="replace"))
    # Fenced code keeps the file's RAW lines: normalization must not
    # touch code text (indentation is content). Line counts match the
    # normalized lines exactly (normalization never adds/removes \n).
    raw_lines = path.read_text(encoding="utf-8",
                               errors="replace").splitlines()
    blocks: list[dict] = []
    words = 0
    tables = 0
    is_md = path.suffix.lower() == ".md"
    lines = raw.splitlines()
    i = 0
    buf: list[str] = []

    def flush():
        nonlocal words
        text = clean_text("\n".join(buf))
        buf.clear()
        if text:
            blocks.append({"type": "text", "text": text, "lang": detect_lang(text),
                           "style": make_style(
                               align="right" if detect_lang(text) == "fa" else "left")})
            words += count_words(text)

    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            # Fenced code block (MD and TXT alike): RAW lines, so
            # indentation survives; the info string names the language.
            flush()
            info = line.strip()[3:].strip()
            lang = info.split()[0].lower() if info else None
            j = i + 1
            code_lines: list[str] = []
            while j < len(lines) and not lines[j].strip().startswith("```"):
                code_lines.append(raw_lines[j])
                j += 1
            while code_lines and not code_lines[-1].strip():
                code_lines.pop()
            if code_lines:
                blk: dict = {"type": "code",
                             "text": "\n".join(code_lines), "lang": "en"}
                if lang:
                    blk["language"] = lang
                blocks.append(blk)
                words += count_words("\n".join(code_lines))
            i = j + 1  # skip the closing fence (or EOF)
            continue
        if is_md:
            m = re.match(r"^(#{1,6})\s+(.*)", line)
            if m:
                flush()
                text = clean_text(m.group(2))
                blocks.append({"type": "heading", "level": len(m.group(1)),
                               "text": text, "lang": detect_lang(text),
                               "style": make_style(
                                   align="right" if detect_lang(text) == "fa" else "left")})
                words += count_words(text)
                i += 1
                continue
            if line.strip().startswith("|") and i + 1 < len(lines) and re.match(
                    r"^\s*\|?[\s:|-]+\|?\s*$", lines[i + 1]):
                flush()
                rows = []
                j = i
                while j < len(lines) and lines[j].strip().startswith("|"):
                    rows.append([clean_text(c) for c in
                                 lines[j].strip().strip("|").split("|")])
                    j += 1
                rows = [r for r in rows if any(c.strip() for c in r)]
                if len(rows) >= 2:
                    rows = rows[:1] + rows[2:]  # drop separator row
                    blocks.append({"type": "table", "rows": rows})
                    tables += 1
                    words += sum(count_words(c) for r in rows for c in r)
                i = j
                continue
        if not line.strip():
            flush()
        else:
            buf.append(line)
        i += 1
    flush()
    if progress_cb:
        progress_cb(1, 1)
    # Logical pagination (Phase 2.1): chapter boundaries + ~2800-char
    # budget, block-level only. TXT has no headings, so only the budget
    # applies there; MD headings split at «فصل» like Word does.
    pages = paginate_blocks(blocks)
    return {
        "filename": path.name, "filetype": path.suffix.lstrip(".").lower(),
        "pages": pages,
        "images": [],
        "stats": {"pages": len(pages), "words": words, "images": 0, "tables": tables},
    }
