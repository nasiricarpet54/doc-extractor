"""Reading-order tests: a two-column RTL page reads the right column
first, as two separate blocks (not one merged block)."""

from __future__ import annotations

from app.extract import extract_file
from tests.make_samples import ORDER_LEFT_COL, ORDER_RIGHT_COL, SAMPLES


def test_two_column_rtl_order(tmp_path):
    result = extract_file(SAMPLES / "sample_order.pdf", tmp_path)
    blocks = [b for p in result["pages"] for b in p["blocks"]
              if b.get("type") == "text"]
    texts = [b["text"] for b in blocks]
    right_idx = next(i for i, t in enumerate(texts) if ORDER_RIGHT_COL in t)
    left_idx = next(i for i, t in enumerate(texts) if ORDER_LEFT_COL in t)
    assert right_idx < left_idx, f"right column must come first: {texts!r}"
    # two separate blocks, not one merged block
    assert not any(ORDER_RIGHT_COL in t and ORDER_LEFT_COL in t
                   for t in texts), f"columns merged into one block: {texts!r}"
