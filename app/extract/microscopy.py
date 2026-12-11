"""Bina 0.4 Microscopy as a third OCR engine for scanned Persian pages.

Bina 0.4 Microscopy (Reza2kn, https://huggingface.co/Reza2kn/Bina-0.4-Microscopy,
CC BY-NC 4.0 — the user is obtaining a commercial licence from the
author) reads printed Persian with two small line detectors and one
8.14M-parameter CTC line reader on ONNX Runtime (CPU). Measured on
this project's own fixture (2026-12-11, real C405 math p.50 dominant
image): 17 lines / 207 words in 8.8 s, vs Ketab 15 / 207 / 11.4 s and
Tesseract 14 / 206 / 4.8 s. It agrees with Ketab line-by-line far more
often than Tesseract does (9/18 vs 3/17) and reads plain numbers
(1000/2000/3000) correctly — but it mangles thousands separators
(۷۰۰٬۰۰۰ read as ۷٬۰۰۰٬۰۰۰, an extra zero; ۱۰۰٬۰۰۰ as ۱٬۰۰۰٬۰۰۰),
where Ketab reads them correctly. That is why Microscopy is a THIRD
engine, never the primary on number lines: see
app/extract/dual_ocr.py compare_three_readings — agreement of >=2
engines is accepted, Ketab is primary among agreers, and any number
disagreement goes to human review, never auto-resolved.

Rules of this module (same hybrid design as ketab.py):
- opt-in only: the caller asks for engine "microscopy" (or "triple");
  anything else (or a missing package) means Tesseract. The live
  default stays Tesseract until a real-book pilot proves the switch.
- the model files (weights + the author's reference runtime
  microscopy.py / bina_rtl.py) are downloaded once from Hugging Face
  at a pinned revision with size+hash verification, into the app's
  data dir; the reference runtime is loaded as-is via importlib.
- a Microscopy failure (import, model download, empty result) never
  raises here: the caller falls back to the other engines. An empty
  page is a failure, not a result — a silently empty page must never
  ship.
"""

from __future__ import annotations

import hashlib
import importlib.util
import logging
import os
import pathlib
import sys
import urllib.request

logger = logging.getLogger(__name__)

ENGINE_MICROSCOPY = "microscopy"
ENGINE_TRIPLE = "triple"

# Bina 0.4 Microscopy (Reza2kn, CC BY-NC 4.0): pinned revision + file
# manifest (path, size, digest — sha256 for large files, git blob sha1
# for small ones), same manifest the FarsiOCR desktop app uses.
MICRO_REPO = "Reza2kn/Bina-0.4-Microscopy"
MICRO_REVISION = "78886cef0ba985b47f9807a0a059f60be94087bc"
MICRO_URL = f"https://huggingface.co/{MICRO_REPO}/resolve/{MICRO_REVISION}/"
MICRO_READER = "reader.int8.onnx"
MICRO_FILES = [
    ("microscopy.py", 15130, "3ecf0b97d5aca62359480ba9b88c0aa4c0436fff"),
    ("bina_rtl.py", 6097, "1c3ec99ac3ed4bcec2d13231e99849ce11bcdaa9"),
    ("vocab.json", 20007, "a7b47cb32bc04ac4a868582886e93f619555f723"),
    ("README.md", 15418, "183f79a72440b32dcac752c322f1c1c181067760"),
    ("det_main.onnx", 2858861, "19834986995b2445d4242b4ddf691568fd9c62f23ad639310f460f8f839122b4"),
    ("det_print.onnx", 2858861, "fe5aa44fa6092c79ee165a1f3fc741bb27e2c5f2d935cf099f0591a86a5b7ee8"),
    ("reader.int8.onnx", 8912732, "6f63a4f371541961c46afe32a7887ff73d173458187eca2971bfd80a06c308e2"),
]

APP_NAME = "doc-extractor"

_ENGINE = None
_ENGINE_DIR = None


def _data_dir() -> pathlib.Path:
    """App data dir: XDG / Library / LOCALAPPDATA per platform."""
    if os.name == "nt":
        base = pathlib.Path(os.environ.get("LOCALAPPDATA")
                            or pathlib.Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = pathlib.Path.home() / "Library" / "Application Support"
    else:
        base = pathlib.Path(os.environ.get("XDG_DATA_HOME")
                            or pathlib.Path.home() / ".local" / "share")
    return base / APP_NAME


def model_dir(root: pathlib.Path | str | None = None) -> pathlib.Path:
    """Where the Microscopy model files live (downloaded on first use)."""
    if root is not None:
        return pathlib.Path(root)
    return _data_dir() / "models" / f"bina-0.4-microscopy-{MICRO_REVISION[:8]}"


def is_microscopy_available() -> bool:
    """True when the runtime dependencies import (onnxruntime, cv2,
    rapidfuzz — numpy/Pillow are hard dependencies of the app)."""
    try:
        import importlib.util

        return all(importlib.util.find_spec(name) is not None
                   for name in ("onnxruntime", "cv2", "rapidfuzz"))
    except Exception:  # noqa: BLE001
        return False


def _git_blob_sha1(path: pathlib.Path) -> str:
    h = hashlib.sha1()
    h.update(b"blob %d\0" % path.stat().st_size)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _matches(path: pathlib.Path, size: int, digest: str) -> bool:
    if not path.is_file() or path.stat().st_size != size:
        return False
    return (_sha256(path) if len(digest) == 64
            else _git_blob_sha1(path)) == digest


def download_microscopy(root: pathlib.Path | str | None = None) -> pathlib.Path:
    """Download the model files (once) with size+hash verification.

    Files already present and matching are kept; a damaged download is
    removed and raises, so a corrupt model is never used silently.
    """
    root = model_dir(root)
    root.mkdir(parents=True, exist_ok=True)
    for path, size, digest in MICRO_FILES:
        dest = root / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        if _matches(dest, size, digest):
            continue
        request = urllib.request.Request(
            MICRO_URL + path, headers={"User-Agent": "doc-extractor"})
        with urllib.request.urlopen(request, timeout=120) as response, \
                open(dest, "wb") as out:
            while True:
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                out.write(chunk)
        if not _matches(dest, size, digest):
            dest.unlink(missing_ok=True)
            raise IOError(f"Downloaded file is damaged: {path}")
    (root / ".verified").write_text(MICRO_REVISION, encoding="utf-8")
    return root


def _load_module(model_dir_path: pathlib.Path):
    """Load the author's reference runtime (microscopy.py) as-is."""
    name = "bina_microscopy"
    spec = importlib.util.spec_from_file_location(
        name, model_dir_path / "microscopy.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    # microscopy.py reads vocab.json with Path.read_text() and no
    # encoding, which on Windows means cp1252 and fails on Persian
    # letters: give it a UTF-8 default.
    module.ROOT = _Utf8Path(module.ROOT)
    return module


class _Utf8Path(type(pathlib.Path())):
    def read_text(self, encoding=None, *args, **kwargs):
        return super().read_text(encoding or "utf-8", *args, **kwargs)


def _get_engine(root: pathlib.Path | str | None = None):
    """Load (once per process) and cache the Microscopy engine."""
    global _ENGINE, _ENGINE_DIR
    model_root = model_dir(root)
    if _ENGINE is None or _ENGINE_DIR != model_root:
        download_microscopy(model_root)
        module = _load_module(model_root)
        threads = max(1, min(8, (os.cpu_count() or 2) // 2))
        _ENGINE = module.Microscopy(device="cpu", backend="onnx",
                                    reader=MICRO_READER, threads=threads)
        _ENGINE_DIR = model_root
    return _ENGINE


def run_microscopy_page(image, name: str = "page") -> list[dict]:
    """Read one page image with Bina 0.4 Microscopy.

    ``image`` is a PIL image (the 300-DPI render, same pixels Tesseract
    reads, or the dominant embedded image itself). Returns raw OCR
    lines in the shape ``_run_tesseract_tsv`` returns — ``{"text",
    "bbox_px", "conf"}`` with boxes in image pixels — in reading
    order, so the caller can run the exact same grouping, garbage
    filtering and scoring as for Tesseract. ``conf`` is the reader's
    line confidence scaled to 0-100; lines below 50 are dropped (the
    reference runtime's own floor).

    Raises on any failure (import, model download, analysis): the
    caller treats that as "fall back to the other engines", never as
    an empty page. Returns [] only when the page genuinely has no
    readable lines.
    """
    engine = _get_engine()
    result = engine(image)
    raw: list[dict] = []
    for line in result.get("lines") or []:
        text = (line.get("text") or "").strip()
        conf = float(line.get("confidence") or 0.0) * 100.0
        if not text or conf < 50.0:
            continue
        x0, y0, x1, y1 = (int(v) for v in line["box"])
        raw.append({"text": text, "bbox_px": [x0, y0, x1, y1],
                    "conf": round(conf, 1)})
    return raw


def run_microscopy_page_safe(image, name: str = "page") -> list[dict]:
    """Like ``run_microscopy_page`` but never raises: [] on any failure."""
    try:
        if not is_microscopy_available():
            return []
        return run_microscopy_page(image, name)
    except Exception:  # noqa: BLE001
        logger.warning("microscopy OCR failed for %s; falling back",
                       name, exc_info=True)
        return []
