"""Render the extracted book as a complete, attractive web page (book.html).

Generated from the SAME extracted JSON (single source of truth): page by
page, each book page its own section with its real page number, text blocks
in reading order, images in place, tables as real HTML tables.

The file references images/... with relative paths, so it works both inside
the downloaded ZIP and when served from /api/jobs/{id}/book.html.

Interactive layer (concepts + translation): when ``concepts`` or a
``translation`` is passed, the faithful rendering stays exactly the same
and a layer is added on top — concept highlights + popups, a
chapter-grouped table of contents, and (when a translation exists) a
second translated view behind a toggle. Without concepts and without a
translation the output is BYTE-IDENTICAL to the plain renderer
(pinned by tests/golden_book_plain.html).
"""

from __future__ import annotations

import html
import json
import re
from pathlib import Path

from app.concepts import normalize_term

FONT_LINK = ("<link rel=\"stylesheet\" href=\"https://fonts.googleapis.com/"
             "css2?family=Vazirmatn:wght@400;500;700;900&display=swap\">")

MAX_MARKS_PER_PAGE = 12

_TASHKEEL = set(range(0x064B, 0x0653)) | {0x0670}


def _esc(s: str) -> str:
    return html.escape(s or "")


def _style_css(style: dict, block: bool = True) -> str:
    """Inline CSS from a Style dict (PDF points -> px at 96/72)."""
    if not style:
        return ""
    parts: list[str] = []
    if style.get("align"):
        parts.append(f"text-align:{style['align']}")
    fs = style.get("font_size")
    if fs:
        px = max(11, min(44, round(fs * 4 / 3)))
        parts.append(f"font-size:{px}px")
    if style.get("bold"):
        parts.append("font-weight:700")
    if style.get("italic"):
        parts.append("font-style:italic")
    if style.get("color"):
        parts.append(f"color:{style['color']}")
    if style.get("line_height"):
        parts.append(f"line-height:{style['line_height']}")
    if block:
        sb = style.get("space_before") or 0
        sa = style.get("space_after") or 0
        if sb:
            parts.append(f"margin-top:{max(0, min(60, round(sb * 4 / 3)))}px")
        if sa:
            parts.append(f"margin-bottom:{max(0, min(60, round(sa * 4 / 3)))}px")
    return "; ".join(parts)


def _overlay_svg(labels: list[dict], img_bbox: list[float],
                 vector: bool) -> str:
    """SVG overlay with an image's labels at their exact positions.

    The viewBox is the picture's PDF bbox (points), so a label's
    coordinates map 1:1 and the text scales with the picture. On a
    vector-chart render the labels are also baked into the pixels
    (partially, at the clip's edges), so each label gets a white backing
    rect that covers the baked-in copy; on a raster picture the labels
    sit directly on the photo, with no backing.
    """
    if not labels:
        return ""
    ix0, iy0, ix1, iy1 = img_bbox
    w, h = max(1.0, ix1 - ix0), max(1.0, iy1 - iy0)
    parts = [f'<svg class="lbls" viewBox="0 0 {w:.1f} {h:.1f}" '
             f'preserveAspectRatio="none">']
    for lbl in labels:
        bb = lbl.get("bbox") or [0, 0, 0, 0]
        style = lbl.get("style") or {}
        fs = style.get("font_size") or max(8.0, (bb[3] - bb[1]) * 0.85)
        cx = (bb[0] + bb[2]) / 2 - ix0
        cy = (bb[1] + bb[3]) / 2 - iy0
        fill = style.get("color") or "#1f2937"
        weight = "700" if style.get("bold") else "400"
        if vector:
            parts.append(
                f'<rect x="{bb[0] - ix0 - 2:.1f}" y="{bb[1] - iy0 - 2:.1f}" '
                f'width="{bb[2] - bb[0] + 4:.1f}" height="{bb[3] - bb[1] + 4:.1f}" '
                f'fill="#ffffff" rx="2"/>')
        lines = (lbl.get("text") or "").split("\n")
        n = len(lines)
        y_first = cy - (n - 1) * fs * 0.7
        tspans = "".join(
            f'<tspan x="{cx:.1f}" y="{y_first + i * fs * 1.4:.1f}">{_esc(t)}</tspan>'
            for i, t in enumerate(lines))
        parts.append(
            f'<text font-size="{fs:.1f}" font-weight="{weight}" fill="{_esc(fill)}" '
            f'text-anchor="middle" dominant-baseline="central">{tspans}</text>')
    parts.append("</svg>")
    return "".join(parts)


def _block_html(b: dict, page_no: int, img_by_id: dict,
                labels_by_image: dict | None = None,
                marked: str | list[str] | None = None) -> str:
    """One block as HTML.

    ``marked`` (interactive layer only) is pre-rendered, already-escaped
    HTML for the block's text: a string for plain/heading blocks, one
    string per line for ``lines`` blocks. When None, the block renders
    exactly as the plain renderer does."""
    t = b.get("type")
    if t in ("text", "heading") and b.get("overlay_on"):
        # drawn on its picture at its exact position, not as a paragraph
        if b["overlay_on"] in img_by_id:
            return ""
    style = b.get("style") or {}
    css = _style_css(style)
    attr = f' style="{css}"' if css else ""
    if t == "heading":
        level = max(1, min(3, int(b.get("level") or 1)))
        inner = marked if isinstance(marked, str) else _esc(b.get("text", ""))
        return f"<h{level}{attr}>{inner}</h{level}>"
    if t == "text":
        if b.get("notice"):
            # a page that yielded no text: a clear Persian notice, not
            # a bare image (OCR provenance stays in the JSON only)
            return (f"<p class=\"notice\">{_esc(b.get('text', ''))}</p>")
        lines = b.get("lines")
        if lines:
            # per-line styles: each line is its own visual line, mirroring
            # the original alignment / size / weight / color line by line.
            if isinstance(marked, list):
                spans = "".join(
                    f"<span class=\"line\" style=\"{_style_css(ln.get('style') or {}, block=False)}\">"
                    f"{m}</span>"
                    for ln, m in zip(lines, marked))
            else:
                spans = "".join(
                    f"<span class=\"line\" style=\"{_style_css(ln.get('style') or {}, block=False)}\">"
                    f"{_esc(ln.get('text', ''))}</span>"
                    for ln in lines)
            return f"<div class=\"para\"{attr}>{spans}</div>"
        text = marked if isinstance(marked, str) \
            else _esc(b.get("text", "")).replace("\n", "<br>")
        return f"<p{attr}>{text}</p>"
    if t == "code":
        # A code listing: LTR, monospace, raw text (indentation kept).
        # Styles are inline, not in the shared stylesheet, so the plain
        # book.html golden output stays byte-identical for books with
        # no code blocks.
        return (f"<pre class=\"code\" dir=\"ltr\" style=\"direction:ltr;"
                f"text-align:left;background:#f3ecdc;"
                f"border:1px solid #c6a15b;border-left:4px solid #c6a15b;"
                f"border-radius:10px;padding:12px 14px;overflow-x:auto;"
                f"font-family:Consolas,'Liberation Mono',Menlo,Courier,monospace;"
                f"font-size:14px;line-height:1.6;white-space:pre;\">"
                f"<code>{_esc(b.get('text', ''))}</code></pre>")
    if t == "table":
        rows = b.get("rows") or []
        if not rows:
            return ""
        out = ["<div class=\"tbl-wrap\"><table>"]
        for i, row in enumerate(rows):
            tag = "th" if i == 0 else "td"
            out.append("<tr>" + "".join(f"<{tag}>{_esc(c)}</{tag}>" for c in row) + "</tr>")
        out.append("</table></div>")
        return "".join(out)
    if t == "image":
        img_id = b.get("image_id")
        if img_id and img_id in img_by_id:
            fname = img_by_id[img_id]["filename"]
            labels = (labels_by_image or {}).get(img_id, [])
            svg = _overlay_svg(labels, b.get("bbox") or [0, 0, 0, 0],
                               bool(b.get("vector")))
            return (f"<figure><div class=\"img-wrap\"><img loading=\"lazy\" src=\"images/{_esc(fname)}\" "
                    f"alt=\"{_esc(img_id)}\">{svg}</div>"
                    f"<figcaption>تصویر {_esc(img_id)} — صفحهٔ {page_no}</figcaption></figure>")
        if b.get("src"):
            return (f"<figure><img loading=\"lazy\" src=\"{_esc(b['src'])}\" alt=\"image\">"
                    f"<figcaption>تصویر — صفحهٔ {page_no}</figcaption></figure>")
        return ""
    return ""


def _render_plain(result: dict) -> str:
    """The plain book.html, exactly as it has always been rendered.

    Do not touch this function: tests/golden_book_plain.html pins its
    output byte-for-byte."""
    filename = result.get("filename", "book")
    stats = result.get("stats", {})
    img_by_id = {im["id"]: im for im in result.get("images", [])}

    toc: list[tuple[int, str, int]] = []  # (page, text, level)
    sections: list[str] = []
    for page in result.get("pages", []):
        pno = page["page"]
        parts = [f"<section class=\"page\" id=\"page-{pno}\" data-page=\"{pno}\">",
                 f"<div class=\"page-badge\">صفحهٔ {pno}</div>"]
        labels_by_image: dict[str, list[dict]] = {}
        for b in page.get("blocks", []):
            if b.get("overlay_on"):
                labels_by_image.setdefault(b["overlay_on"], []).append(b)
        for b in page.get("blocks", []):
            if b.get("type") == "heading":
                toc.append((pno, b.get("text", ""), int(b.get("level") or 1)))
            parts.append(_block_html(b, pno, img_by_id, labels_by_image))
        parts.append("</section>")
        sections.append("\n".join(parts))

    toc_html = "\n".join(
        f"<a class=\"toc-item lvl{lvl}\" href=\"#page-{pno}\">"
        f"<span class=\"toc-pg\">{pno}</span> {_esc(text)}</a>"
        for pno, text, lvl in toc) or "<p class=\"muted\">تیتری پیدا نشد.</p>"

    return f"""<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{_esc(filename)} — کتاب</title>
{FONT_LINK}
<style>
  :root {{ --ink:#1f2937; --muted:#6b7280; --accent:#0e4d3c; --gold:#c6a15b; --line:#e5e0d8; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:"Vazirmatn",Tahoma,Arial,sans-serif; background:#f7f5f0; color:var(--ink); line-height:2; }}
  .topbar {{ position:sticky; top:0; z-index:10; background:var(--accent); color:#fff;
             display:flex; gap:10px; align-items:center; padding:10px 16px; flex-wrap:wrap; }}
  .topbar .title {{ font-weight:700; flex:1; min-width:200px; }}
  .topbar button, .topbar input {{ font-family:inherit; border:0; border-radius:8px; padding:7px 12px; font-size:14px; }}
  .topbar button {{ background:var(--gold); color:#222; cursor:pointer; font-weight:700; }}
  .topbar input {{ width:80px; text-align:center; }}
  .topbar .count {{ font-size:13px; opacity:.85; }}
  .toc {{ background:#fff; border-bottom:1px solid var(--line); padding:14px 20px; }}
  .toc h2 {{ margin:0 0 8px; font-size:16px; color:var(--accent); }}
  .toc-item {{ display:block; padding:3px 0; color:var(--ink); text-decoration:none; font-size:14px; }}
  .toc-item:hover {{ color:var(--accent); }}
  .toc-item.lvl2 {{ padding-right:18px; }} .toc-item.lvl3 {{ padding-right:36px; }}
  .toc-pg {{ display:inline-block; min-width:34px; color:var(--muted); font-size:12px; }}
  main {{ max-width:820px; margin:0 auto; padding:20px 16px 80px; }}
  .page {{ background:#fff; border:1px solid var(--line); border-radius:14px;
          padding:28px 30px; margin-bottom:28px; box-shadow:0 2px 10px rgba(0,0,0,.05); }}
  .page-badge {{ display:inline-block; background:var(--accent); color:#fff; font-size:13px;
                font-weight:700; border-radius:20px; padding:3px 14px; margin-bottom:14px; }}
  h1 {{ font-size:24px; color:var(--accent); }} h2 {{ font-size:20px; }} h3 {{ font-size:17px; }}
  p {{ font-size:16px; margin:10px 0; text-align:justify; }}
  .para {{ margin:10px 0; }}
  .para .line {{ display:block; }}
  figure {{ margin:20px 0; text-align:center; }}
  figure img {{ max-width:100%; border-radius:10px; border:1px solid var(--line); }}
  .img-wrap {{ display:inline-block; position:relative; line-height:0; max-width:100%; }}
  .img-wrap img {{ display:block; }}
  .lbls {{ position:absolute; inset:0; width:100%; height:100%; pointer-events:none; }}
  .lbls text {{ font-family:"Vazirmatn",Tahoma,Arial,sans-serif; }}
  figcaption {{ font-size:12px; color:var(--muted); margin-top:6px; }}
  .tbl-wrap {{ overflow-x:auto; margin:14px 0; }}
  table {{ border-collapse:collapse; width:100%; font-size:14px; line-height:1.8; }}
  th, td {{ border:1px solid #ccc; padding:6px 10px; text-align:right; }}
  th {{ background:#f0ede6; }}
  .notice {{ background:#fef3c7; border:1px solid #f59e0b; color:#92400e; border-radius:10px;
            padding:14px 18px; text-align:center; font-weight:700; }}
  .muted {{ color:var(--muted); }}
</style>
</head>
<body>
<div class="topbar">
  <span class="title">{_esc(filename)}</span>
  <span class="count">{stats.get("pages", 0)} صفحه • {stats.get("words", 0):,} کلمه • {stats.get("images", 0)} تصویر • {stats.get("tables", 0)} جدول</span>
  <button onclick="goPage(currentPage()-1)">‹ صفحهٔ قبل</button>
  <button onclick="goPage(currentPage()+1)">صفحهٔ بعد ›</button>
  <input id="jump" type="number" min="1" placeholder="صفحه">
  <button onclick="goPage(parseInt(document.getElementById('jump').value)||1)">برو</button>
</div>
<div class="toc"><h2>فهرست</h2>{toc_html}</div>
<main>
{chr(10).join(sections)}
</main>
<script>
function pages() {{ return [...document.querySelectorAll('.page')].map(s => +s.dataset.page); }}
function currentPage() {{
  const mid = window.scrollY + window.innerHeight / 2;
  let cur = pages()[0] || 1;
  for (const s of document.querySelectorAll('.page')) {{
    if (s.offsetTop <= mid) cur = +s.dataset.page;
  }}
  return cur;
}}
function goPage(n) {{
  const all = pages();
  if (!all.length) return;
  n = Math.max(all[0], Math.min(all[all.length-1], n));
  const el = document.getElementById('page-' + n);
  if (el) el.scrollIntoView({{ behavior: 'smooth' }});
}}
document.getElementById('jump').addEventListener('keydown', e => {{
  if (e.key === 'Enter') goPage(parseInt(e.target.value) || 1);
}});
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# interactive layer
# ---------------------------------------------------------------------------

def _match_index(text: str) -> tuple[str, list[int]]:
    """Normalized text + index map (normalized position -> original
    position). Same normalization as concepts.normalize_term (diacritics
    dropped, ZWNJ -> space, whitespace runs collapsed), so a term found
    in the chapter text matches here too."""
    norm_chars: list[str] = []
    index_map: list[int] = []
    prev_space = False
    for i, ch in enumerate(text):
        if ord(ch) in _TASHKEEL or ch == "\u200d":
            continue
        if ch == "\u200c":
            ch = " "
        if ch.isspace():
            if prev_space:
                continue
            ch = " "
            prev_space = True
        else:
            prev_space = False
        norm_chars.append(ch)
        index_map.append(i)
    while norm_chars and norm_chars[0] == " ":
        norm_chars.pop(0)
        index_map.pop(0)
    while norm_chars and norm_chars[-1] == " ":
        norm_chars.pop()
        index_map.pop()
    return "".join(norm_chars), index_map


def _mark_unit(text: str, terms: list[tuple[str, str]], seen: set[str],
               budget: int) -> tuple[str, set[str]]:
    """Wrap the first occurrence of each not-yet-seen concept term in
    ``text`` with <mark>. ``terms`` is [(normalized term, concept id)]
    longest first, so «راهنمای نقشه» wins over «نقشه» inside the same
    text. Returns (html, newly marked concept ids)."""
    if not text or not terms or budget <= 0:
        return _esc(text).replace("\n", "<br>"), set()
    norm_text, index_map = _match_index(text)
    spans: list[tuple[int, int, str]] = []
    for norm_term, concept_id in terms:
        if concept_id in seen or not norm_term:
            continue
        pos = norm_text.find(norm_term)
        if pos < 0:
            continue
        start = index_map[pos]
        end = index_map[pos + len(norm_term) - 1] + 1
        if any(start < e and s < end for s, e, _ in spans):
            continue
        spans.append((start, end, concept_id))
        if len(spans) >= budget:
            break
    if not spans:
        return _esc(text).replace("\n", "<br>"), set()
    spans.sort()
    parts: list[str] = []
    last = 0
    used: set[str] = set()
    for start, end, concept_id in spans:
        parts.append(_esc(text[last:start]))
        parts.append(
            f'<mark class="concept" data-concept="{concept_id}">'
            f"{_esc(text[start:end])}</mark>")
        used.add(concept_id)
        last = end
    parts.append(_esc(text[last:]))
    return "".join(parts).replace("\n", "<br>"), used


def _lessons(result: dict, chapters: list[dict]) -> list[tuple[int, str]]:
    """Non-chapter headings in reading order: the lessons for the
    grouped TOC and the prev/next-lesson buttons."""
    chapter_titles = {normalize_term(c["title"]) for c in chapters}
    lessons: list[tuple[int, str]] = []
    for page in result.get("pages", []):
        for block in page.get("blocks", []):
            if block.get("type") != "heading":
                continue
            text = (block.get("text") or "").strip()
            if not text:
                continue
            norm = normalize_term(text)
            if norm in chapter_titles or norm in ("فهرست", "درس"):
                continue
            lessons.append((page["page"], text))
    return lessons


INTERACTIVE_CSS = """
  :root { --ink:#1f2937; --muted:#6b7280; --accent:#0e4d3c; --gold:#c6a15b; --gold-soft:#fdf6e3; --line:#e5e0d8; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:"Vazirmatn",Tahoma,Arial,sans-serif; background:#f7f5f0; color:var(--ink); line-height:2; }
  .topbar { position:sticky; top:0; z-index:20; background:var(--accent); color:#fff;
             display:flex; gap:10px; align-items:center; padding:10px 16px; flex-wrap:wrap; }
  .topbar .title { font-weight:700; flex:1; min-width:200px; }
  .topbar button, .topbar input { font-family:inherit; border:0; border-radius:8px; padding:7px 12px; font-size:14px; }
  .topbar button { background:var(--gold); color:#222; cursor:pointer; font-weight:700; }
  .topbar button.ghost { background:rgba(255,255,255,.16); color:#fff; }
  .topbar input { width:80px; text-align:center; }
  .topbar .count { font-size:13px; opacity:.85; }
  .toc { background:#fff; border-bottom:1px solid var(--line); padding:14px 20px; }
  .toc h2 { margin:0 0 8px; font-size:16px; color:var(--accent); }
  .chapter { margin:6px 0; }
  .chapter > button { background:none; border:0; font-family:inherit; font-size:15px; font-weight:700;
                      color:var(--ink); cursor:pointer; padding:2px 0; display:flex; gap:6px; align-items:center; }
  .chapter > button .chev { display:inline-block; transition:transform 200ms; color:var(--gold); }
  .chapter.open > button .chev { transform:rotate(90deg); }
  .lessons { display:none; padding-right:20px; }
  .chapter.open .lessons { display:block; }
  .toc-item { display:block; padding:3px 0; color:var(--ink); text-decoration:none; font-size:14px; }
  .toc-item:hover { color:var(--accent); }
  .toc-item.active { color:var(--accent); font-weight:700; }
  .toc-item.lvl2 { padding-right:18px; } .toc-item.lvl3 { padding-right:36px; }
  .toc-pg { display:inline-block; min-width:34px; color:var(--muted); font-size:12px; }
  .concepts-index { background:#fff; border-bottom:1px solid var(--line); padding:14px 20px; }
  .concepts-index h2 { margin:0 0 8px; font-size:16px; color:var(--accent); }
  .concepts-index h3 { margin:10px 0 4px; font-size:14px; color:var(--muted); }
  .concept-chip { display:inline-block; margin:3px 4px 3px 0; padding:4px 12px; border-radius:20px;
                  border:1px solid var(--gold); background:var(--gold-soft); color:var(--ink);
                  font-size:14px; cursor:pointer; font-family:inherit; }
  .concept-chip:hover { background:var(--gold); }
  main { max-width:820px; margin:0 auto; padding:20px 16px 80px; }
  #book-translated { display:none; }
  body.show-translation #book-translated { display:block; }
  body.show-translation #book-original { display:none; }
  .page { background:#fff; border:1px solid var(--line); border-radius:14px;
          padding:28px 30px; margin-bottom:28px; box-shadow:0 2px 10px rgba(0,0,0,.05); }
  html.js .page { opacity:0; transform:translateY(8px); transition:opacity 300ms ease, transform 300ms ease; }
  html.js .page.in { opacity:1; transform:none; }
  .page-badge { display:inline-block; background:var(--accent); color:#fff; font-size:13px;
                font-weight:700; border-radius:20px; padding:3px 14px; margin-bottom:14px; }
  h1 { font-size:24px; color:var(--accent); } h2 { font-size:20px; } h3 { font-size:17px; }
  p { font-size:16px; margin:10px 0; text-align:justify; }
  .para { margin:10px 0; }
  .para .line { display:block; }
  figure { margin:20px 0; text-align:center; }
  figure img { max-width:100%; border-radius:10px; border:1px solid var(--line);
               transition:transform 200ms ease, box-shadow 200ms ease; }
  figure img:hover { transform:scale(1.02); box-shadow:0 6px 20px rgba(0,0,0,.15); }
  .img-wrap { display:inline-block; position:relative; line-height:0; max-width:100%; }
  .img-wrap img { display:block; }
  .lbls { position:absolute; inset:0; width:100%; height:100%; pointer-events:none; }
  .lbls text { font-family:"Vazirmatn",Tahoma,Arial,sans-serif; }
  figcaption { font-size:12px; color:var(--muted); margin-top:6px; }
  .tbl-wrap { overflow-x:auto; margin:14px 0; }
  table { border-collapse:collapse; width:100%; font-size:14px; line-height:1.8; }
  th, td { border:1px solid #ccc; padding:6px 10px; text-align:right; }
  th { background:#f0ede6; }
  .notice { background:#fef3c7; border:1px solid #f59e0b; color:#92400e; border-radius:10px;
            padding:14px 18px; text-align:center; font-weight:700; }
  .muted { color:var(--muted); }
  /* --- interactive layer: concept highlights --- */
  mark.concept { background:linear-gradient(transparent 62%, #f6d98a 62%);
                 color:inherit; cursor:pointer; border-radius:3px; padding:0 2px; }
  mark.concept:hover { background:#f6d98a; }
  body.no-concepts mark.concept { background:transparent; cursor:default; }
  mark.concept.pulse { animation:pulse 1.2s ease; }
  @keyframes pulse {
    0% { box-shadow:0 0 0 0 rgba(198,161,91,.7); }
    100% { box-shadow:0 0 0 12px rgba(198,161,91,0); }
  }
  /* --- popup --- */
  .overlay { position:fixed; inset:0; background:rgba(0,0,0,.45); z-index:50;
             display:flex; align-items:center; justify-content:center; padding:16px;
             opacity:0; pointer-events:none; transition:opacity 150ms ease; }
  .overlay.open { opacity:1; pointer-events:auto; }
  .popup { background:#fff; border-radius:16px; max-width:520px; width:100%;
           max-height:85vh; overflow-y:auto; padding:24px 26px; position:relative;
           transform:scale(.96); opacity:0; transition:transform 180ms ease, opacity 180ms ease; }
  .overlay.open .popup { transform:scale(1); opacity:1; }
  .popup h2 { margin:0 0 4px; font-size:22px; color:var(--accent); }
  .popup h3 { margin:16px 0 4px; font-size:15px; color:var(--accent); }
  .popup p { margin:6px 0; font-size:15px; }
  .popup .example { background:var(--gold-soft); border-right:4px solid var(--gold);
                    border-radius:8px; padding:10px 14px; margin:10px 0; }
  .popup .example p { margin:0; }
  .popup .close { position:absolute; top:10px; left:10px; width:34px; height:34px; border-radius:50%;
                  border:0; background:#f0ede6; font-size:18px; cursor:pointer; font-family:inherit; }
  .popup .book-link { display:inline-block; margin-top:12px; color:var(--accent); font-weight:700; font-size:14px; }
  .popup .related { margin-top:14px; border-top:1px solid var(--line); padding-top:10px; }
  .popup .related button { margin:3px 4px 3px 0; padding:4px 12px; border-radius:20px;
                           border:1px solid var(--gold); background:#fff; cursor:pointer; font-family:inherit; font-size:14px; }
  .popup .ai-note { margin-top:14px; font-size:12px; color:var(--muted); }
  @media (max-width:600px) {
    .overlay { align-items:flex-end; padding:0; }
    .popup { border-radius:16px 16px 0 0; max-height:85vh; }
  }
  @media (prefers-reduced-motion: reduce) {
    * { animation:none !important; transition:none !important; }
    html.js .page { opacity:1; transform:none; }
  }
"""


def _render_interactive(result: dict, concepts: dict | None,
                        translation: dict | None,
                        chapters: list[dict] | None) -> str:
    filename = result.get("filename", "book")
    stats = result.get("stats", {})
    img_by_id = {im["id"]: im for im in result.get("images", [])}
    concepts = concepts or {}
    concept_map: dict = concepts.get("concepts") or {}
    has_concepts = bool(concept_map)
    translation_pages: dict = {}
    if translation:
        raw_pages = translation.get("pages") or {}
        translation_pages = {int(k): v for k, v in raw_pages.items()}
    has_translation = bool(translation_pages)
    chapters = chapters or []

    # concept terms, longest first (so «راهنمای نقشه» wins over «نقشه»)
    terms = sorted(
        ((normalize_term(c["term"]), cid)
         for cid, c in concept_map.items()),
        key=lambda pair: -len(pair[0]))

    lessons = _lessons(result, chapters)
    lesson_pages = sorted({pno for pno, _ in lessons})

    # -- original sections, with concept highlights -------------------
    sections: list[str] = []
    flat_toc: list[tuple[int, str, int]] = []
    for page in result.get("pages", []):
        pno = page["page"]
        parts = [f"<section class=\"page\" id=\"page-{pno}\" data-page=\"{pno}\">",
                 f"<div class=\"page-badge\">صفحهٔ {pno}</div>"]
        labels_by_image: dict[str, list[dict]] = {}
        for b in page.get("blocks", []):
            if b.get("overlay_on"):
                labels_by_image.setdefault(b["overlay_on"], []).append(b)
        seen: set[str] = set()
        marks_used = 0
        for b in page.get("blocks", []):
            if b.get("type") == "heading":
                flat_toc.append((pno, b.get("text", ""),
                                 int(b.get("level") or 1)))
            marked = None
            if (has_concepts and b.get("type") in ("text", "heading")
                    and not b.get("overlay_on") and not b.get("notice")
                    and marks_used < MAX_MARKS_PER_PAGE):
                lines = b.get("lines")
                if lines:
                    marked_lines: list[str] = []
                    for line in lines:
                        html_line, used = _mark_unit(
                            line.get("text", ""), terms, seen,
                            MAX_MARKS_PER_PAGE - marks_used)
                        marked_lines.append(html_line)
                        seen |= used
                        marks_used += len(used)
                    marked = marked_lines
                else:
                    html_text, used = _mark_unit(
                        b.get("text", ""), terms, seen,
                        MAX_MARKS_PER_PAGE - marks_used)
                    marked = html_text
                    seen |= used
                    marks_used += len(used)
            parts.append(_block_html(b, pno, img_by_id, labels_by_image,
                                     marked=marked))
        parts.append("</section>")
        sections.append("\n".join(parts))

    # -- translated sections ------------------------------------------
    translated_sections: list[str] = []
    if has_translation:
        by_page = {p["page"]: p for p in result.get("pages", [])}
        for page in result.get("pages", []):
            pno = page["page"]
            parts = [f"<section class=\"page\" id=\"tpage-{pno}\" data-page=\"{pno}\">",
                     f"<div class=\"page-badge\">صفحهٔ {pno}</div>"]
            text = translation_pages.get(pno)
            if text:
                for line in str(text).split("\n"):
                    line = line.strip()
                    if line:
                        parts.append(f"<p>{_esc(line)}</p>")
            else:
                for b in page.get("blocks", []):
                    if b.get("type") in ("text", "heading") \
                            and not b.get("overlay_on"):
                        parts.append(_block_html(b, pno, img_by_id))
            has_table = any(b.get("type") == "table"
                            for b in page.get("blocks", []))
            if has_table:
                parts.append(
                    "<p class=\"muted\">جدول این صفحه در نمای اصلی است — "
                    f"<a href=\"#page-{pno}\" onclick=\"showView('original');"
                    f" goPage({pno}); return false;\">مشاهده در متن اصلی</a></p>")
            for b in page.get("blocks", []):
                if b.get("type") == "image":
                    parts.append(_block_html(b, pno, img_by_id))
            parts.append("</section>")
            translated_sections.append("\n".join(parts))

    # -- table of contents --------------------------------------------
    if chapters:
        toc_parts: list[str] = []
        for ci, chapter in enumerate(chapters):
            start, end = chapter["start_page"], chapter["end_page"]
            chapter_lessons = [(pno, text) for pno, text in lessons
                               if start <= pno <= end]
            open_cls = " open" if ci == 0 else ""
            items = "\n".join(
                f"<a class=\"toc-item\" href=\"#page-{pno}\" data-page=\"{pno}\">"
                f"<span class=\"toc-pg\">{pno}</span> {_esc(text)}</a>"
                for pno, text in chapter_lessons)
            toc_parts.append(
                f"<div class=\"chapter{open_cls}\" data-start=\"{start}\">"
                f"<button onclick=\"this.parentElement.classList.toggle('open')\">"
                f"<span class=\"chev\">▸</span> {_esc(chapter['title'])}</button>"
                f"<div class=\"lessons\">{items}</div></div>")
        toc_html = "\n".join(toc_parts)
    else:
        toc_html = "\n".join(
            f"<a class=\"toc-item lvl{lvl}\" href=\"#page-{pno}\">"
            f"<span class=\"toc-pg\">{pno}</span> {_esc(text)}</a>"
            for pno, text, lvl in flat_toc) \
            or "<p class=\"muted\">تیتری پیدا نشد.</p>"

    # -- concepts index -------------------------------------------------
    concepts_html = ""
    if has_concepts:
        by_chapter = concepts.get("by_chapter") or []
        groups: list[str] = []
        for group in by_chapter:
            chips = "".join(
                f"<button class=\"concept-chip\" "
                f"onclick=\"jumpToConcept('{cid}')\">"
                f"{_esc(concept_map[cid]['term'])}</button>"
                for cid in group.get("concept_ids") or []
                if cid in concept_map)
            if chips:
                groups.append(f"<h3>{_esc(group['title'])}</h3>{chips}")
        if groups:
            concepts_html = ("<div class=\"concepts-index\">"
                             "<h2>مفاهیم این کتاب</h2>"
                             + "".join(groups) + "</div>")

    # -- topbar ----------------------------------------------------------
    topbar_extra = ""
    if lesson_pages:
        topbar_extra += (
            "<button class=\"ghost\" onclick=\"goLesson(-1)\">‹ درس قبل</button>"
            "<button class=\"ghost\" onclick=\"goLesson(1)\">درس بعد ›</button>")
    if has_concepts:
        topbar_extra += (
            "<button id=\"toggle-concepts\" onclick=\"toggleConcepts()\">"
            "پنهان کردن مفاهیم</button>")
    if has_translation:
        lang = {"fa": "فارسی", "en": "English",
                "ar": "العربية"}.get(translation.get("lang") or "", "")
        topbar_extra += (
            "<button id=\"toggle-translation\" "
            "onclick=\"toggleTranslation()\">ترجمه"
            + (f" ({lang})" if lang else "") + "</button>")

    # -- scripts ----------------------------------------------------------
    lesson_js = ""
    if lesson_pages:
        lesson_js = (
            f"const LESSON_PAGES = {json.dumps(lesson_pages)};\n"
            "function goLesson(dir) {\n"
            "  const cur = currentPage();\n"
            "  let target = dir > 0 ? LESSON_PAGES.find(p => p > cur) "
            ": [...LESSON_PAGES].reverse().find(p => p < cur);\n"
            "  if (target === undefined) target = dir > 0 "
            "? LESSON_PAGES[LESSON_PAGES.length-1] : LESSON_PAGES[0];\n"
            "  goPage(target);\n"
            "}\n")
    concepts_js = ""
    if has_concepts:
        concepts_js = (
            "function toggleConcepts() {\n"
            "  const hidden = document.body.classList.toggle('no-concepts');\n"
            "  document.getElementById('toggle-concepts').textContent = "
            "hidden ? 'نمایش مفاهیم' : 'پنهان کردن مفاهیم';\n"
            "}\n"
            "function openConcept(id, pushHash) {\n"
            "  const c = CONCEPTS[id];\n"
            "  if (!c) return;\n"
            "  lastFocus = document.activeElement;\n"
            "  const rel = (c.related || []).map(rid =>\n"
            "    `<button onclick=\"openConcept('${rid}')\">"
            "${CONCEPTS[rid].term}</button>`).join('');\n"
            "  document.getElementById('popup').innerHTML =\n"
            "    `<button class=\"close\" onclick=\"closePopup()\" "
            "aria-label=\"بستن\">✕</button>\n"
            "     <h2>${c.term}</h2>\n"
            "     <h3>به زبان ساده</h3><p>${c.explanation}</p>\n"
            "     <h3>مثال از زندگی</h3>"
            "<div class=\"example\"><p>${c.example}</p></div>\n"
            "     <a class=\"book-link\" href=\"#page-${c.page}\" "
            "onclick=\"closePopup(); setTimeout(()=>goPage(${c.page}),50)\">"
            "در کتاب، صفحهٔ ${c.page} ←</a>\n"
            "     ${rel ? `<div class=\"related\"><b>مرتبط:</b><br>"
            "${rel}</div>` : ''}\n"
            "     <div class=\"ai-note\">توضیح کمکی با هوش مصنوعی، "
            "از روی متن همین کتاب.</div>`;\n"
            "  document.getElementById('overlay').classList.add('open');\n"
            "  document.getElementById('popup').focus();\n"
            "  if (pushHash !== false) "
            "history.replaceState(null, '', '#concept-' + id);\n"
            "}\n"
            "function closePopup() {\n"
            "  document.getElementById('overlay').classList.remove('open');\n"
            "  if (location.hash.startsWith('#concept-')) "
            "history.replaceState(null, '', location.pathname);\n"
            "  if (lastFocus && lastFocus.focus) lastFocus.focus();\n"
            "}\n"
            "function jumpToConcept(id) {\n"
            "  const c = CONCEPTS[id];\n"
            "  if (!c) return;\n"
            "  showView('original');\n"
            "  goPage(c.page);\n"
            "  setTimeout(() => {\n"
            "    const mark = document.querySelector("
            "`#page-${c.page} mark[data-concept=\"${id}\"]`);\n"
            "    if (mark) { mark.classList.remove('pulse'); "
            "void mark.offsetWidth; mark.classList.add('pulse'); }\n"
            "    openConcept(id);\n"
            "  }, 450);\n"
            "}\n"
            "document.addEventListener('keydown', e => { "
            "if (e.key === 'Escape') closePopup(); });\n"
            "document.querySelectorAll('mark.concept').forEach(m =>\n"
            "  m.addEventListener('click', () => "
            "openConcept(m.dataset.concept)));\n")
    translation_js = ""
    if has_translation:
        translation_js = (
            "function showView(v) {\n"
            "  const tr = v === 'translated';\n"
            "  document.body.classList.toggle('show-translation', tr);\n"
            "  const btn = document.getElementById('toggle-translation');\n"
            "  if (btn) btn.textContent = tr ? 'متن اصلی' : 'ترجمه';\n"
            "}\n"
            "function toggleTranslation() {\n"
            "  showView(document.body.classList.contains('show-translation') "
            "? 'original' : 'translated');\n"
            "}\n")
    else:
        translation_js = "function showView(v) {}\n"
    deep_link_js = ""
    if has_concepts:
        deep_link_js = (
            "/* deep link: #concept-id opens the popup on load */\n"
            "if (location.hash.startsWith('#concept-')) {\n"
            "  openConcept(location.hash.replace('#concept-', ''), false);\n"
            "}\n")

    concepts_json = ""
    if has_concepts:
        concepts_json = (
            "<script type=\"application/json\" id=\"concepts-data\">"
            + json.dumps(concept_map, ensure_ascii=False)
            + "</script>\n")
    concepts_decl = ""
    overlay_html = ""
    if has_concepts:
        concepts_decl = (
            "const CONCEPTS = JSON.parse("
            "document.getElementById('concepts-data').textContent);\n"
            "let lastFocus = null;\n")
        overlay_html = (
            "<div class=\"overlay\" id=\"overlay\" "
            "onclick=\"if(event.target===this) closePopup()\">"
            "<div class=\"popup\" role=\"dialog\" aria-modal=\"true\" "
            "id=\"popup\" tabindex=\"-1\"></div></div>\n")

    translated_main = ""
    if has_translation:
        translated_main = (
            "<main id=\"book-translated\">\n"
            + "\n".join(translated_sections)
            + "\n</main>\n")

    return f"""<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{_esc(filename)} — کتاب</title>
{FONT_LINK}
<script>document.documentElement.classList.add('js');</script>
<style>{INTERACTIVE_CSS}
</style>
</head>
<body>
<div class="topbar">
  <span class="title">{_esc(filename)}</span>
  <span class="count">{stats.get("pages", 0)} صفحه • {stats.get("words", 0):,} کلمه • {stats.get("images", 0)} تصویر • {stats.get("tables", 0)} جدول</span>
  {topbar_extra}
  <button onclick="goPage(currentPage()-1)">‹ صفحهٔ قبل</button>
  <button onclick="goPage(currentPage()+1)">صفحهٔ بعد ›</button>
  <input id="jump" type="number" min="1" placeholder="صفحه">
  <button onclick="goPage(parseInt(document.getElementById('jump').value)||1)">برو</button>
</div>
<div class="toc"><h2>فهرست</h2>{toc_html}</div>
{concepts_html}
<main id="book-original">
{chr(10).join(sections)}
</main>
{translated_main}{overlay_html}{concepts_json}<script>
{concepts_decl}function visibleMain() {{ return document.body.classList.contains('show-translation') ? 'book-translated' : 'book-original'; }}
function pages() {{ return [...document.querySelectorAll('#' + visibleMain() + ' .page')].map(s => +s.dataset.page); }}
function currentPage() {{
  const mid = window.scrollY + window.innerHeight / 2;
  let cur = pages()[0] || 1;
  for (const s of document.querySelectorAll('#' + visibleMain() + ' .page')) {{
    if (s.offsetTop <= mid) cur = +s.dataset.page;
  }}
  return cur;
}}
function goPage(n) {{
  const all = pages();
  if (!all.length) return;
  n = Math.max(all[0], Math.min(all[all.length-1], n));
  const prefix = document.body.classList.contains('show-translation') ? 'tpage-' : 'page-';
  const el = document.getElementById(prefix + n);
  if (el) el.scrollIntoView({{ behavior: 'smooth' }});
}}
document.getElementById('jump').addEventListener('keydown', e => {{
  if (e.key === 'Enter') goPage(parseInt(e.target.value) || 1);
}});
{lesson_js}{translation_js}{concepts_js}/* reveal on scroll (enhancement only: without JS everything is visible) */
const io = new IntersectionObserver(entries => {{
  entries.forEach(en => {{ if (en.isIntersecting) {{ en.target.classList.add('in'); io.unobserve(en.target); }} }});
}}, {{ threshold: 0.05 }});
document.querySelectorAll('.page').forEach(s => io.observe(s));
/* highlight active chapter in TOC */
const tocObs = new IntersectionObserver(entries => {{
  entries.forEach(en => {{
    if (!en.isIntersecting) return;
    const pg = +en.target.dataset.page;
    document.querySelectorAll('.toc-item').forEach(a =>
      a.classList.toggle('active', +a.dataset.page === pg));
  }});
}}, {{ rootMargin: '-40% 0px -55% 0px' }});
document.querySelectorAll('.page').forEach(s => tocObs.observe(s));
{deep_link_js}</script>
</body>
</html>
"""


def render_book_html(result: dict, concepts: dict | None = None,
                     translation: dict | None = None,
                     chapters: list[dict] | None = None) -> str:
    """Render book.html.

    Without concepts and without a translation this is exactly the
    plain renderer (byte-identical, pinned by the golden test). With
    either, the faithful rendering stays and the interactive layer is
    added on top."""
    if not (concepts or {}).get("concepts") and not (
            translation or {}).get("pages"):
        return _render_plain(result)
    return _render_interactive(result, concepts, translation, chapters)


def write_book_html(result: dict, job_dir: Path,
                    concepts: dict | None = None,
                    translation: dict | None = None,
                    chapters: list[dict] | None = None) -> Path:
    p = job_dir / "book.html"
    p.write_text(render_book_html(result, concepts, translation, chapters),
                 encoding="utf-8")
    return p
