"""RED-first tests: SVG must be rasterized to PNG before vision dispatch.

Measured 2026-10-13 on the openai_codex lane (gpt-6-astra):
  text ........................ 200 OK
  PNG 27 KB (1600x1600) ....... 200 OK, real vision ("Red", 3012 vision tokens)
  SVG  90 bytes (3 lines) ..... 503 all providers exhausted
  SVG  470 KB (FB.svg) ....... 503 all providers exhausted
=> the lane hard-rejects image/svg+xml.  MIME, not size, not load.
"""
import base64
import importlib.util
import sys
import tempfile
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "fleet" / "visual_consult.py"
_spec = importlib.util.spec_from_file_location("visual_consult", _SCRIPT)
vc = importlib.util.module_from_spec(_spec)
sys.modules["visual_consult"] = vc
_spec.loader.exec_module(vc)

_TINY_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100">'
    '<rect width="100" height="100" fill="green"/></svg>'
)


def _write_svg(tmpdir: Path) -> Path:
    p = tmpdir / "board.svg"
    p.write_text(_TINY_SVG, encoding="utf-8")
    return p


def test_svg_encodes_as_png():
    with tempfile.TemporaryDirectory() as td:
        p = _write_svg(Path(td))
        mime, url = vc._encode_file(p)
        assert mime == "image/png", f"expected image/png, got {mime}"
        assert url.startswith("data:image/png;base64,"), "must be a PNG data URL"
        raw = base64.b64decode(url.split(",", 1)[1], validate=False)
        assert raw[:8] == b"\x89PNG\r\n\x1a\n", "payload is not a real PNG"


def test_png_passes_through_unchanged():
    # a real 1x1 PNG (magic bytes) must NOT be re-encoded or mime-shifted
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNg"
        "YGBgAAAABQABh6FO1AAAAABJRU5ErkJggg=="
    )
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "img.png"
        p.write_bytes(png)
        mime, url = vc._encode_file(p)
        assert mime == "image/png"
        raw = base64.b64decode(url.split(",", 1)[1], validate=False)
        assert raw == png, "PNG payload was mutated on pass-through"


def test_no_converter_fails_loudly():
    # with no rasterizer on PATH, the error must NAME the problem, not
    # masquerade as router exhaustion downstream
    import shutil

    real_which = shutil.which

    def fake_which(name, *a, **k):
        if name in ("rsvg-convert", "magick", "convert"):
            return None
        return real_which(name)

    shutil.which = fake_which
    try:
        with tempfile.TemporaryDirectory() as td:
            p = _write_svg(Path(td))
            try:
                vc._encode_file(p)
            except ValueError as e:
                msg = str(e).lower()
                assert "svg" in msg and ("rsvg" in msg or "convert" in msg), \
                    f"error must name the missing rasterizer: {e}"
            else:
                raise AssertionError(
                    "expected a loud ValueError when no rasterizer exists")
    finally:
        shutil.which = real_which