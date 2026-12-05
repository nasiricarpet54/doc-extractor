"""Render the extracted book as a complete, attractive web page (book.html).

Generated from the SAME extracted JSON (single source of truth): page by
page, each book page its own section with its real page number, text blocks
in reading order, images in place, tables as real HTML tables.

The file references images/... with relative paths, so it works both inside
the downloaded ZIP and when served from /api/jobs/{id}/book.html.
"""

from __future__ import annotations

import html
from pathlib import Path

FONT_LINK = ("<link rel=\"stylesheet\" href=\"https://fonts.googleapis.com/"
             "css2?family=Vazirmatn:wght@400;500;700;900&display=swap\">")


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
                labels_by_image: dict | None = None) -> str:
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
        return f"<h{level}{attr}>{_esc(b.get('text', ''))}</h{level}>"
    if t == "text":
        if b.get("notice"):
            # a page that yielded no text: a clear Persian notice, not
            # a bare image (OCR provenance stays in the JSON only)
            return (f"<p class=\"notice\">{_esc(b.get('text', ''))}</p>")
        lines = b.get("lines")
        if lines:
            # per-line styles: each line is its own visual line, mirroring
            # the original alignment / size / weight / color line by line.
            spans = "".join(
                f"<span class=\"line\" style=\"{_style_css(ln.get('style') or {}, block=False)}\">"
                f"{_esc(ln.get('text', ''))}</span>"
                for ln in lines)
            return f"<div class=\"para\"{attr}>{spans}</div>"
        text = _esc(b.get("text", "")).replace("\n", "<br>")
        return f"<p{attr}>{text}</p>"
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


def render_book_html(result: dict) -> str:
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


def write_book_html(result: dict, job_dir: Path) -> Path:
    p = job_dir / "book.html"
    p.write_text(render_book_html(result), encoding="utf-8")
    return p
