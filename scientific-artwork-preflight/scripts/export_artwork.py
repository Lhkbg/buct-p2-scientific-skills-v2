#!/usr/bin/env python3
"""Export one matplotlib figure and measure the resulting artwork.

Public CLI:
    export_artwork.py <requirements.json> <figure_script.py> <output_directory>

The private --render-child entry point is used only for process isolation.
"""

from __future__ import annotations

import argparse
import copy
import datetime as _datetime
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from typing import Any

# Keep the CLI entry point importable when an optional runtime dependency is
# absent, so main() can still write an honest preflight.json failure report.
DEPENDENCY_ERROR: str | None = None
try:
    import numpy as np
    from PIL import Image, ImageChops, ImageStat
    from pypdf import PdfReader, PdfWriter
    try:  # pypdf exposes ContentStream in generic on current releases.
        from pypdf.generic import ContentStream
    except ImportError:  # Compatibility with older pypdf releases.
        from pypdf.contentstream import ContentStream  # type: ignore
    from pypdf.generic import IndirectObject
except ImportError as exc:
    DEPENDENCY_ERROR = f"required Python dependency unavailable: {exc}"
    np = None  # type: ignore[assignment]
    Image = ImageChops = ImageStat = None  # type: ignore[assignment]
    PdfReader = PdfWriter = ContentStream = None  # type: ignore[assignment]
    IndirectObject = ()  # type: ignore[assignment,misc]

SCHEMA_VERSION = "1.1"
DEFAULT_TOTAL_BUDGET_SECONDS = 900.0


class GlobalDeadline:
    """One monotonic budget shared by export, conversion, and rendering."""

    def __init__(self, seconds: float) -> None:
        seconds = _number(seconds, "total budget seconds")
        if seconds <= 0:
            raise ArtworkError("total budget seconds must be positive")
        self.started = time.monotonic()
        self.expires = self.started + seconds
        # Preserve a proportional slice for report writing/final inspection.
        self.reserve_seconds = min(15.0, max(0.02, seconds * 0.05))

    def remaining(self) -> float:
        return max(0.0, self.expires - time.monotonic())

    def child_timeout(self, requested: float) -> float:
        return max(0.0, min(float(requested), self.remaining() - self.reserve_seconds))


GLOBAL_DEADLINE: GlobalDeadline | None = None
FORMATS = {".tif": "TIFF", ".tiff": "TIFF", ".pdf": "PDF", ".eps": "EPS"}
TIFF_COMPRESSION = {
    "none": None,
    "raw": None,
    "lzw": "tiff_lzw",
    "deflate": "tiff_adobe_deflate",
    "adobe_deflate": "tiff_adobe_deflate",
    "zip": "tiff_adobe_deflate",
    "packbits": "tiff_packbits",
    "jpeg": "tiff_jpeg",
    "jpg": "tiff_jpeg",
    "group4": "tiff_group4",
    "ccitt_group4": "tiff_group4",
}
TIFF_COMPRESSION_CODES = {
    1: "none",
    5: "lzw",
    7: "jpeg",
    8: "deflate",
    32946: "deflate",
    32773: "packbits",
    4: "group4",
}
MODE_ALIASES = {
    "rgb": "RGB",
    "rgba": "RGBA",
    "cmyk": "CMYK",
    "l": "L",
    "gray": "L",
    "grey": "L",
    "grayscale": "L",
    "greyscale": "L",
    "la": "LA",
    "1": "1",
    "mono": "1",
    "monochrome": "1",
    "bitonal": "1",
}
MISSING_GLYPH_RE = re.compile(
    r"missing glyph|glyph\s+.+missing|findfont:.*(?:not found|missing)", re.I
)


class ArtworkError(RuntimeError):
    pass


def _json_dump(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise ArtworkError(f"{label} must be a number")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ArtworkError(f"{label} must be a number") from exc
    if not math.isfinite(result):
        raise ArtworkError(f"{label} must be finite")
    return result


def _first(mapping: dict[str, Any], names: list[str], default: Any = None) -> Any:
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return default


def _bool(value: Any, label: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.lower() in ("true", "false", "yes", "no", "1", "0"):
        return value.lower() in ("true", "yes", "1")
    raise ArtworkError(f"{label} must be boolean")


def normalize_requirements(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ArtworkError("requirements JSON must contain an object")
    file_name = raw.get("file_name")
    if not isinstance(file_name, str) or not file_name.strip():
        raise ArtworkError("file_name is required")
    file_name = file_name.strip()
    if Path(file_name).name != file_name or file_name in (".", ".."):
        raise ArtworkError("file_name must be a plain filename without directories")
    suffix = Path(file_name).suffix.lower()
    if suffix not in FORMATS:
        raise ArtworkError("file_name must end in .tif, .tiff, .pdf, or .eps")

    dimensions = raw.get("dimensions") if isinstance(raw.get("dimensions"), dict) else {}
    units = str(_first(raw, ["units", "dimension_units"], dimensions.get("units", "in"))).lower()
    scale = {"in": 1.0, "inch": 1.0, "inches": 1.0, "mm": 1 / 25.4, "cm": 1 / 2.54, "pt": 1 / 72.0}.get(units)
    if scale is None:
        raise ArtworkError("units must be in, mm, cm, or pt")
    width_value = _first(raw, ["width_in", "width_inches", "physical_width_inches"])
    height_value = _first(raw, ["height_in", "height_inches", "physical_height_inches"])
    if width_value is None:
        width_value = _first(raw, ["width", "physical_width"], dimensions.get("width"))
        width = _number(width_value, "width") * scale
    else:
        width = _number(width_value, "width_inches")
    if height_value is None:
        height_value = _first(raw, ["height", "physical_height"], dimensions.get("height"))
        height = _number(height_value, "height") * scale
    else:
        height = _number(height_value, "height_inches")
    if width <= 0 or height <= 0:
        raise ArtworkError("width and height must be positive")

    dpi_explicit = _first(raw, ["dpi", "raster_dpi", "resolution_dpi"]) is not None
    dpi = int(round(_number(_first(raw, ["dpi", "raster_dpi", "resolution_dpi"], 300), "dpi")))
    if dpi <= 0 or dpi > 4800:
        raise ArtworkError("dpi must be between 1 and 4800")
    if FORMATS[suffix] == "TIFF" and (round(width * dpi) > 50000 or round(height * dpi) > 50000 or width * height * dpi * dpi > 250_000_000):
        raise ArtworkError("requested TIFF exceeds the 250-megapixel safety limit")

    mode_name = str(_first(raw, ["color_mode", "colour_mode", "mode"], "RGB")).strip()
    color_mode = MODE_ALIASES.get(mode_name.lower())
    if color_mode is None:
        raise ArtworkError("supported declared color modes are RGB, RGBA, CMYK, L/grayscale, LA, and 1")
    if FORMATS[suffix] != "TIFF" and color_mode not in ("RGB", "CMYK", "L"):
        # Export anyway as RGB so that the report can fail the declaration honestly.
        color_mode = color_mode

    compression_value = raw.get("compression", "none" if FORMATS[suffix] != "PDF" else "deflate")
    if isinstance(compression_value, dict):
        compression_value = _first(compression_value, ["type", "method", "name"], "none")
    compression = str(compression_value).strip().lower().replace("-", "_")
    if compression in ("zlib", "flate", "flatedecode"):
        compression = "deflate"
    if compression in ("uncompressed", "off", "false"):
        compression = "none"
    if FORMATS[suffix] == "TIFF" and compression not in TIFF_COMPRESSION:
        raise ArtworkError(f"unsupported TIFF compression: {compression}")

    transparent_value = _first(raw, ["transparent", "transparency", "alpha"], color_mode in ("RGBA", "LA"))
    transparent = _bool(transparent_value, "transparent")
    fonts = raw.get("fonts") if isinstance(raw.get("fonts"), dict) else {}
    embed_value = _first(raw, ["font_embedding", "embed_fonts"], fonts.get("embedded"))
    editable_value = _first(raw, ["font_editability", "editable_text", "text_editable"], fonts.get("editable"))
    if "text_as_paths" in raw:
        editable_value = not _bool(raw["text_as_paths"], "text_as_paths")
    font_embedding = None if embed_value is None else _bool(embed_value, "font_embedding")
    font_editability = None if editable_value is None else _bool(editable_value, "font_editability")
    vector_value = _first(raw, ["vector_content", "keep_vector", "vector"])
    vector_content = None if vector_value is None else _bool(vector_value, "vector_content")
    vector_paths_value = raw.get("vector_paths_present")
    vector_paths_present = None if vector_paths_value is None else _bool(vector_paths_value, "vector_paths_present")
    vector_only_value = raw.get("vector_only")
    vector_only = None if vector_only_value is None else _bool(vector_only_value, "vector_only")
    unexpected_raster_value = raw.get("unexpected_raster")
    unexpected_raster = None if unexpected_raster_value is None else _bool(unexpected_raster_value, "unexpected_raster")
    source_vector_value = raw.get("source_vector_preserved")
    source_vector_preserved = None if source_vector_value is None else _bool(source_vector_value, "source_vector_preserved")

    line = raw.get("line_width") if isinstance(raw.get("line_width"), dict) else raw.get("line_widths", {})
    if not isinstance(line, dict):
        line = {}
    line_units = str(_first(raw, ["line_width_units"], line.get("units", "pt"))).lower()
    line_scale = {"pt": 1.0, "point": 1.0, "points": 1.0, "in": 72.0, "mm": 72 / 25.4}.get(line_units)
    if line_scale is None:
        raise ArtworkError("line width units must be pt, in, or mm")
    min_line = _first(raw, ["min_line_width_pt", "minimum_line_width_pt"])
    max_line = _first(raw, ["max_line_width_pt", "maximum_line_width_pt"])
    if min_line is not None:
        min_line = _number(min_line, "min_line_width_pt")
    else:
        min_value = _first(raw, ["min_line_width", "minimum_line_width"], _first(line, ["min", "minimum"]))
        min_line = None if min_value is None else _number(min_value, "min_line_width") * line_scale
    if max_line is not None:
        max_line = _number(max_line, "max_line_width_pt")
    else:
        max_value = _first(raw, ["max_line_width", "maximum_line_width"], _first(line, ["max", "maximum"]))
        max_line = None if max_value is None else _number(max_value, "max_line_width") * line_scale
    if min_line is not None and min_line < 0 or max_line is not None and max_line < 0:
        raise ArtworkError("line width limits cannot be negative")

    file_size = raw.get("file_size") if isinstance(raw.get("file_size"), dict) else {}
    max_bytes = _first(raw, ["max_bytes", "max_file_size_bytes"], file_size.get("max_bytes"))
    if max_bytes is None and _first(raw, ["max_file_size_kb"], file_size.get("max_kb")) is not None:
        max_bytes = _number(_first(raw, ["max_file_size_kb"], file_size.get("max_kb")), "max_file_size_kb") * 1024
    if max_bytes is None and _first(raw, ["max_file_size_mb"], file_size.get("max_mb")) is not None:
        max_bytes = _number(_first(raw, ["max_file_size_mb"], file_size.get("max_mb")), "max_file_size_mb") * 1024 * 1024
    max_bytes = None if max_bytes is None else int(max_bytes)
    if max_bytes is not None and max_bytes < 0:
        raise ArtworkError("maximum file size cannot be negative")

    timeout_seconds = int(round(_number(raw.get("timeout_seconds", 90), "timeout_seconds")))
    timeout_seconds = min(300, max(5, timeout_seconds))
    preview_dpi = int(round(_number(raw.get("preview_dpi", 144), "preview_dpi")))
    preview_dpi = min(600, max(36, preview_dpi))
    tolerance_inches = _number(raw.get("dimension_tolerance_inches", 0.01), "dimension_tolerance_inches")
    if tolerance_inches < 0:
        raise ArtworkError("dimension_tolerance_inches cannot be negative")

    return {
        "file_name": file_name,
        "format": FORMATS[suffix],
        "width_inches": width,
        "height_inches": height,
        "dpi": dpi,
        "dpi_explicit": dpi_explicit,
        "color_mode": color_mode,
        "compression": compression,
        "transparent": transparent,
        "font_embedding": font_embedding,
        "font_editability": font_editability,
        "vector_content": vector_content,
        "vector_paths_present": vector_paths_present,
        "vector_only": vector_only,
        "unexpected_raster": unexpected_raster,
        "source_vector_preserved": source_vector_preserved,
        "min_line_width_pt": min_line,
        "max_line_width_pt": max_line,
        "max_bytes": max_bytes,
        "timeout_seconds": timeout_seconds,
        "preview_dpi": preview_dpi,
        "dimension_tolerance_inches": tolerance_inches,
        "jpeg_quality": int(raw.get("jpeg_quality", 95)),
    }


def load_requirements(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ArtworkError(f"cannot read requirements JSON: {exc}") from exc
    return normalize_requirements(raw)


def run_process(args: list[str], timeout: float, cwd: Path | None = None, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Run without a shell; kill the whole process group on timeout.

    Every child shares GLOBAL_DEADLINE. The reserve is never lent to a child,
    leaving time to write failure/partial reports and perform finalization.
    """
    requested_timeout = float(timeout)
    timeout = GLOBAL_DEADLINE.child_timeout(requested_timeout) if GLOBAL_DEADLINE else requested_timeout
    if timeout <= 0:
        return {
            "returncode": None, "stdout": "",
            "stderr": f"Global artwork budget exhausted before child start; reserved finalization time remains (requested {requested_timeout:g}s).",
            "timed_out": True, "global_deadline_exceeded": True, "command": args,
        }
    try:
        process = subprocess.Popen(
            args,
            cwd=str(cwd) if cwd else None,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except OSError as exc:
        return {"returncode": None, "stdout": "", "stderr": str(exc), "timed_out": False, "command": args}
    try:
        stdout, stderr = process.communicate(timeout=timeout)
        timed_out = False
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        stdout, stderr = process.communicate()
        stderr += f"\nProcess exceeded {timeout:.3f} seconds (global deadline applied) and was killed."
    return {
        "returncode": process.returncode,
        "stdout": stdout[-12000:],
        "stderr": stderr[-12000:],
        "timed_out": timed_out,
        "command": args,
    }


def render_child(requirements_path: Path, figure_script: Path, raw_output: Path, source_rgb: Path) -> None:
    req = load_requirements(requirements_path)
    os.environ["MPLBACKEND"] = "Agg"
    import matplotlib
    matplotlib.use("Agg", force=True)
    from matplotlib import pyplot as plt
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.image import AxesImage

    script_path = figure_script.resolve()
    spec = importlib.util.spec_from_file_location("artwork_input_figure", script_path)
    if spec is None or spec.loader is None:
        raise ArtworkError("cannot load figure script")
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(script_path.parent))
    spec.loader.exec_module(module)
    make_figure = getattr(module, "make_figure", None)
    if not callable(make_figure):
        raise ArtworkError("figure script must define callable make_figure()")
    figure = make_figure()
    if not isinstance(figure, Figure):
        raise ArtworkError("make_figure() must return matplotlib.figure.Figure")
    try:
        figure.set_size_inches(req["width_inches"], req["height_inches"], forward=True)
        figure.set_dpi(req["dpi"])
        layout_engine = figure.get_layout_engine()
        if figure.get_tight_layout() or (layout_engine is not None and layout_engine.__class__.__name__ in ("TightLayoutEngine", "PlaceHolderLayoutEngine")):
            # tight_layout() was computed at the script's original size; recompute it
            # for the required physical size to avoid clipped labels after resizing.
            figure.tight_layout()
        rc = {
            "pdf.fonttype": 42,
            "ps.fonttype": 42,
            "pdf.use14corefonts": False,
            "ps.useafm": False,
            "pdf.compression": 6 if req["compression"] == "deflate" else 0,
        }
        stamp = _datetime.datetime(2000, 1, 1, tzinfo=_datetime.timezone.utc)
        with matplotlib.rc_context(rc):
            if req["format"] == "TIFF":
                canvas = FigureCanvasAgg(figure)
                hidden_patches = []
                if req["transparent"]:
                    # Match savefig(transparent=True) without an intermediate resize:
                    # suppress only figure/axes background patches during the Agg draw.
                    for patch in [figure.patch] + [axis.patch for axis in figure.axes]:
                        hidden_patches.append((patch, patch.get_visible()))
                        patch.set_visible(False)
                try:
                    canvas.draw()
                    rgba = np.array(canvas.buffer_rgba(), dtype=np.uint8, copy=True)
                finally:
                    for patch, visibility in hidden_patches:
                        patch.set_visible(visibility)
                source = Image.fromarray(rgba, "RGBA")
                if req["color_mode"] == "CMYK":
                    source.convert("RGB").save(source_rgb, format="PNG")
                target_mode = req["color_mode"]
                if req["transparent"] and target_mode == "RGB":
                    target_mode = "RGBA"
                elif req["transparent"] and target_mode == "L":
                    target_mode = "LA"
                if target_mode == "RGBA":
                    image = source
                elif target_mode == "LA":
                    image = source.convert("LA")
                elif target_mode == "CMYK":
                    image = source.convert("RGB").convert("CMYK")
                else:
                    image = source.convert(target_mode)
                save_args: dict[str, Any] = {
                    "format": "TIFF",
                    "dpi": (req["dpi"], req["dpi"]),
                    "compression": TIFF_COMPRESSION[req["compression"]],
                }
                if req["compression"] in ("jpeg", "jpg"):
                    save_args["quality"] = req["jpeg_quality"]
                image.save(raw_output, **save_args)
                image.close()
                source.close()
            else:
                fmt = req["format"].lower()
                metadata = {"CreationDate": stamp, "ModDate": stamp, "Creator": "scientific-artwork-preflight"}
                native_image_states = []
                for axis in figure.axes:
                    for artist in axis.images:
                        if type(artist) is AxesImage:
                            native_image_states.append((artist, artist.get_interpolation()))
                            # Vector backends can transform native pixels directly.
                            # Prevent output-DPI resampling from manufacturing pixels.
                            artist.set_interpolation("none")
                try:
                    figure.savefig(
                        raw_output,
                        format=fmt,
                        dpi=req["dpi"],
                        transparent=req["transparent"],
                        metadata=metadata,
                    )
                finally:
                    for artist, interpolation in native_image_states:
                        artist.set_interpolation(interpolation)
    finally:
        figure.clear()
        plt.close(figure)
        plt.close("all")


def render_to_preview(artifact: Path, preview: Path, fmt: str, dpi: int, timeout: int) -> dict[str, Any]:
    attempts: list[dict[str, Any]] = []
    if fmt == "TIFF":
        try:
            with Image.open(artifact) as image:
                image.load()
                if image.mode == "RGBA":
                    background = Image.new("RGBA", image.size, "white")
                    background.alpha_composite(image)
                    rgb = background.convert("RGB")
                elif image.mode == "LA":
                    rgba = image.convert("RGBA")
                    background = Image.new("RGBA", image.size, "white")
                    background.alpha_composite(rgba)
                    rgb = background.convert("RGB")
                else:
                    rgb = image.convert("RGB")
                rgb.save(preview, format="PNG", dpi=(dpi, dpi))
                rgb.close()
            return {"success": True, "renderer": "Pillow", "attempts": [{"renderer": "Pillow", "success": True}]}
        except Exception as exc:
            return {"success": False, "renderer": "Pillow", "attempts": [{"renderer": "Pillow", "success": False, "error": str(exc)}]}

    # Each optional renderer is selected at runtime, never assumed to exist.
    try:
        import fitz  # type: ignore
        try:
            document = fitz.open(artifact)
            page = document[0]
            pixmap = page.get_pixmap(matrix=fitz.Matrix(dpi / 72, dpi / 72), alpha=False)
            pixmap.save(preview)
            document.close()
            attempts.append({"renderer": "PyMuPDF", "success": True})
            return {"success": True, "renderer": "PyMuPDF", "attempts": attempts}
        except Exception as exc:
            attempts.append({"renderer": "PyMuPDF", "success": False, "error": str(exc)})
    except ImportError:
        attempts.append({"renderer": "PyMuPDF", "success": False, "error": "not installed"})

    pdftoppm = shutil.which("pdftoppm")
    if pdftoppm and fmt == "PDF":
        prefix = preview.with_suffix("")
        result = run_process([pdftoppm, "-f", "1", "-singlefile", "-r", str(dpi), "-png", str(artifact), str(prefix)], timeout)
        attempts.append({"renderer": "pdftoppm", "success": result["returncode"] == 0 and preview.exists(), "stderr": result["stderr"], "timed_out": result["timed_out"]})
        if result["returncode"] == 0 and preview.exists():
            return {"success": True, "renderer": "pdftoppm", "attempts": attempts}
    elif fmt == "PDF":
        attempts.append({"renderer": "pdftoppm", "success": False, "error": "not installed"})

    gs = shutil.which("gs")
    if gs:
        result = run_process([
            gs, "-dSAFER", "-dBATCH", "-dNOPAUSE", "-dFirstPage=1", "-dLastPage=1",
            "-dEPSCrop", "-sDEVICE=png16m", f"-r{dpi}", f"-sOutputFile={preview}", str(artifact),
        ], timeout)
        attempts.append({"renderer": "ghostscript", "success": result["returncode"] == 0 and preview.exists(), "stderr": result["stderr"], "timed_out": result["timed_out"]})
        if result["returncode"] == 0 and preview.exists():
            return {"success": True, "renderer": "ghostscript", "attempts": attempts}
    else:
        attempts.append({"renderer": "ghostscript", "success": False, "error": "not installed"})
    return {"success": False, "renderer": None, "attempts": attempts}


def convert_cmyk_or_gray(source: Path, destination: Path, req: dict[str, Any]) -> dict[str, Any]:
    gs = shutil.which("gs")
    if not gs:
        raise ArtworkError("PDF/EPS CMYK or grayscale conversion requires ghostscript; capability unavailable")
    strategy = "CMYK" if req["color_mode"] == "CMYK" else "Gray"
    process_model = "/DeviceCMYK" if strategy == "CMYK" else "/DeviceGray"
    device = "pdfwrite" if req["format"] == "PDF" else "eps2write"
    args = [
        gs, "-dSAFER", "-dBATCH", "-dNOPAUSE", f"-sDEVICE={device}",
        "-dCompatibilityLevel=1.6", "-dAutoRotatePages=/None", "-dDeterministicIDs=true",
        f"-sColorConversionStrategy={strategy}", f"-dProcessColorModel={process_model}", "-dOverrideICC",
        "-dEmbedAllFonts=true", "-dSubsetFonts=true", "-dCompressFonts=true",
        "-dDownsampleColorImages=false", "-dDownsampleGrayImages=false", "-dDownsampleMonoImages=false",
    ]
    if req["format"] == "EPS":
        args.append("-dEPSCrop")
    args.extend([f"-sOutputFile={destination}", str(source)])
    env = os.environ.copy()
    env["SOURCE_DATE_EPOCH"] = "946684800"  # 2000-01-01T00:00:00Z
    result = run_process(args, req["timeout_seconds"], env=env)
    if result["returncode"] != 0 or not destination.exists():
        raise ArtworkError(f"ghostscript conversion failed: {result['stderr'][-3000:]}")
    if req["format"] == "PDF":
        # Ghostscript adds time-based XMP UUIDs even with deterministic IDs. Copy
        # only the page/resource graph and fixed metadata; streams, vectors, fonts,
        # images, dimensions, and color operators are preserved and measured below.
        normalized = destination.with_name(destination.stem + "-normalized.pdf")
        reader = PdfReader(str(destination), strict=True)
        writer = PdfWriter()
        writer.append_pages_from_reader(reader)
        writer.add_metadata({
            "/Creator": "scientific-artwork-preflight",
            "/Producer": "scientific-artwork-preflight + Ghostscript",
            "/CreationDate": "D:20000101000000Z",
            "/ModDate": "D:20000101000000Z",
        })
        writer.write(normalized)
        os.replace(normalized, destination)
    return {"renderer": "ghostscript", "strategy": "CMYK" if strategy == "CMYK" else "Gray", "downsampling": False, "deterministic_metadata": True, "stderr": result["stderr"][-3000:]}


def _deref(value: Any) -> Any:
    return value.get_object() if isinstance(value, IndirectObject) else value


def _matrix_multiply(left: tuple[float, ...], right: tuple[float, ...]) -> tuple[float, ...]:
    a, b, c, d, e, f = left
    g, h, i, j, k, l = right
    return (a * g + c * h, b * g + d * h, a * i + c * j, b * i + d * j, a * k + c * l + e, b * k + d * l + f)


def _describe_colorspace(space: Any) -> Any:
    """Return a bounded JSON-safe colorspace summary, never palette bytes."""
    space = _deref(space)
    if isinstance(space, (list, tuple)) and space:
        kind = str(_deref(space[0]))
        if kind in ("/Indexed", "/I") and len(space) >= 3:
            return {"type": kind, "base": str(_deref(space[1])), "palette_entries": int(space[2]) + 1}
        if kind == "/ICCBased" and len(space) > 1:
            profile = _deref(space[1])
            return {"type": kind, "components": int(profile.get("/N", 0)), "alternate": str(_deref(profile.get("/Alternate", "unknown")))}
        return {"type": kind}
    return str(space)


def _as_floats(operands: Any) -> list[float]:
    return [float(value) for value in operands]


def _stream_filter(stream: Any) -> list[str]:
    stream = _deref(stream)
    if not hasattr(stream, "get"):
        return []
    value = _deref(stream.get("/Filter", []))
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        value = [value]
    return [str(item) for item in value]


def inspect_pdf(path: Path) -> dict[str, Any]:
    reader = PdfReader(str(path), strict=True)
    if len(reader.pages) != 1:
        raise ArtworkError(f"expected one PDF page, found {len(reader.pages)}")
    page = reader.pages[0]
    box = page.mediabox
    width_pt = float(box.width)
    height_pt = float(box.height)
    result: dict[str, Any] = {
        "width_inches": width_pt / 72,
        "height_inches": height_pt / 72,
        "widths_points": [],
        "color_operators": set(),
        "color_spaces": set(),
        "path_operator_count": 0,
        "text_operators": False,
        "fonts": [],
        "images": [],
        "content_filters": [],
        "alpha_states": [],
        "painted_alpha_values": [],
        "soft_masks": 0,
        "used_soft_masks": 0,
        "unsupported_transforms": [],
        "content_parse_errors": [],
    }
    font_seen: set[str] = set()
    form_seen: set[str] = set()

    def record_colorspace(space: Any) -> None:
        space = _deref(space)
        if isinstance(space, (list, tuple)) and space:
            kind = str(_deref(space[0]))
            if kind == "/ICCBased" and len(space) > 1:
                profile = _deref(space[1])
                n = int(profile.get("/N", 0))
                result["color_spaces"].add({1: "L", 3: "RGB", 4: "CMYK"}.get(n, f"ICCBased({n})"))
                if profile.get("/Alternate") is not None:
                    record_colorspace(profile.get("/Alternate"))
            else:
                if kind in ("/Indexed", "/I"):
                    # A palette is an encoding, not an additional color family;
                    # measure its base colorspace instead.
                    if len(space) > 1:
                        record_colorspace(space[1])
                else:
                    result["color_spaces"].add(kind)
        elif space is not None:
            name = str(space)
            mapped = {"/DeviceRGB": "RGB", "/DeviceCMYK": "CMYK", "/DeviceGray": "L", "/DeviceGrey": "L"}.get(name, name)
            result["color_spaces"].add(mapped)

    def inspect_resources(resources: Any) -> dict[str, Any]:
        resources = _deref(resources) or {}
        xobjects = _deref(resources.get("/XObject", {})) or {}
        for name, ref in xobjects.items():
            obj = _deref(ref)
            if obj.get("/Subtype") == "/Image":
                record_colorspace(obj.get("/ColorSpace"))
                if obj.get("/SMask") is not None:
                    result["soft_masks"] += 1
            elif obj.get("/Subtype") == "/Form":
                key = str(getattr(ref, "idnum", id(obj)))
                matrix = obj.get("/Matrix")
                if matrix is not None:
                    try:
                        if tuple(float(value) for value in _deref(matrix)) != (1.0, 0.0, 0.0, 1.0, 0.0, 0.0):
                            result["unsupported_transforms"].append({"resource": name, "kind": "form_matrix"})
                    except (TypeError, ValueError):
                        result["unsupported_transforms"].append({"resource": name, "kind": "unparsed_form_matrix"})
                if key not in form_seen:
                    form_seen.add(key)
                    inspect_stream(obj, obj.get("/Resources", resources))
        ext = _deref(resources.get("/ExtGState", {})) or {}
        for ref in ext.values():
            state = _deref(ref)
            for key in ("/ca", "/CA"):
                if key in state:
                    result["alpha_states"].append(float(state[key]))
            if state.get("/SMask") is not None and str(state.get("/SMask")) != "/None":
                result["soft_masks"] += 1
        colorspaces = _deref(resources.get("/ColorSpace", {})) or {}
        for space in colorspaces.values():
            record_colorspace(space)
        fonts = _deref(resources.get("/Font", {})) or {}
        for name, ref in fonts.items():
            font = _deref(ref)
            base = str(font.get("/BaseFont", name))
            if base in font_seen:
                continue
            font_seen.add(base)
            subtype = str(font.get("/Subtype", "unknown"))
            descriptors = []
            if font.get("/FontDescriptor") is not None:
                descriptors.append(_deref(font.get("/FontDescriptor")))
            descendants = _deref(font.get("/DescendantFonts", [])) or []
            for descendant_ref in descendants:
                descendant = _deref(descendant_ref)
                if descendant.get("/FontDescriptor") is not None:
                    descriptors.append(_deref(descendant.get("/FontDescriptor")))
            embedded = subtype == "/Type3" or any(any(key in descriptor for key in ("/FontFile", "/FontFile2", "/FontFile3")) for descriptor in descriptors)
            result["fonts"].append({"name": base, "subtype": subtype, "embedded": embedded})
        return xobjects

    def inspect_stream(stream: Any, resources: Any) -> None:
        xobjects = inspect_resources(resources)
        try:
            content = ContentStream(stream, reader)
        except Exception as exc:
            result["content_parse_errors"].append(str(exc))
            return
        ctm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        current_width = 0.0
        fill_alpha = 1.0
        stroke_alpha = 1.0
        stack: list[tuple[tuple[float, ...], float, float, float]] = []
        stroke_ops = ("S", "s", "B", "B*", "b", "b*")
        fill_ops = ("f", "F", "f*", "B", "B*", "b", "b*")
        for operands, operator in content.operations:
            op = operator.decode("latin1") if isinstance(operator, bytes) else str(operator)
            try:
                if op == "q":
                    stack.append((ctm, current_width, fill_alpha, stroke_alpha))
                elif op == "Q":
                    if stack:
                        ctm, current_width, fill_alpha, stroke_alpha = stack.pop()
                elif op == "cm" and len(operands) == 6:
                    ctm = _matrix_multiply(ctm, tuple(_as_floats(operands)))
                elif op == "w" and operands:
                    current_width = float(operands[0])
                elif op == "gs" and operands:
                    ext = _deref((_deref(resources) or {}).get("/ExtGState", {})) or {}
                    state = _deref(ext.get(str(operands[0]), {}))
                    fill_alpha = float(state.get("/ca", fill_alpha))
                    stroke_alpha = float(state.get("/CA", stroke_alpha))
                elif op in stroke_ops:
                    scale = math.sqrt(abs(ctm[0] * ctm[3] - ctm[1] * ctm[2]))
                    result["widths_points"].append(current_width * (scale or 1.0))
                    result["painted_alpha_values"].append(stroke_alpha)
                elif op in ("rg", "RG"):
                    result["color_operators"].add("RGB")
                elif op in ("k", "K"):
                    result["color_operators"].add("CMYK")
                elif op in ("g", "G"):
                    result["color_operators"].add("L")
                elif op in ("cs", "CS") and operands:
                    name = str(operands[0])
                    colorspaces = _deref((_deref(resources) or {}).get("/ColorSpace", {})) or {}
                    record_colorspace(colorspaces.get(name, name))
                elif op in ("m", "l", "c", "v", "y", "re"):
                    result["path_operator_count"] += 1
                elif op in ("BT", "Tf"):
                    result["text_operators"] = True
                elif op in ("Tj", "TJ", "'", '"'):
                    result["text_operators"] = True
                    result["painted_alpha_values"].append(fill_alpha)
                elif op == "Do" and operands:
                    name = str(operands[0])
                    image = _deref(xobjects.get(name)) if hasattr(xobjects, "get") and name in xobjects else None
                    if image is not None and image.get("/Subtype") == "/Image":
                        if image.get("/SMask") is not None:
                            result["used_soft_masks"] += 1
                        pixels_x = int(image.get("/Width", 0))
                        pixels_y = int(image.get("/Height", 0))
                        width_points = math.hypot(ctm[0], ctm[1])
                        height_points = math.hypot(ctm[2], ctm[3])
                        result["images"].append({
                            "name": name,
                            "pixels": [pixels_x, pixels_y],
                            "effective_dpi": [pixels_x * 72 / width_points if width_points else None, pixels_y * 72 / height_points if height_points else None],
                            "color_space": _describe_colorspace(image.get("/ColorSpace", "unknown")),
                        })
                    elif image is not None and image.get("/Subtype") == "/Form" and ctm != (1.0, 0.0, 0.0, 1.0, 0.0, 0.0):
                        # Form streams are inspected for content, but this bounded
                        # parser does not compose the invoking CTM recursively.
                        result["unsupported_transforms"].append({"resource": name, "kind": "transformed_form_invocation"})
                if op in fill_ops:
                    result["painted_alpha_values"].append(fill_alpha)
            except (ValueError, TypeError, ZeroDivisionError):
                # One malformed graphics operation is also caught by strict parsing/rendering.
                continue

    contents = _deref(page.get("/Contents"))
    content_list = contents if isinstance(contents, (list, tuple)) else [contents]
    for stream in content_list:
        if stream is not None:
            result["content_filters"].append(_stream_filter(stream))
    inspect_stream(page.get("/Contents"), page.get("/Resources"))
    result["widths_points"] = sorted(round(value, 6) for value in result["widths_points"] if math.isfinite(value))
    result["color_operators"] = sorted(result["color_operators"])
    result["color_spaces"] = sorted(result["color_spaces"])
    return result


def inspect_eps(path: Path) -> dict[str, Any]:
    data = path.read_bytes()
    text = data.decode("latin1", errors="replace")
    if not text.startswith("%!PS-Adobe") or "EPSF-" not in text[:200]:
        raise ArtworkError("not an EPSF PostScript file")
    hires = re.search(r"^%%HiResBoundingBox:\s*([-+\d.]+)\s+([-+\d.]+)\s+([-+\d.]+)\s+([-+\d.]+)", text, re.M)
    regular = re.search(r"^%%BoundingBox:\s*([-+\d.]+)\s+([-+\d.]+)\s+([-+\d.]+)\s+([-+\d.]+)", text, re.M)
    match = hires or regular
    if not match:
        raise ArtworkError("EPS BoundingBox is missing")
    x0, y0, x1, y1 = [float(value) for value in match.groups()]
    page_marker = re.search(r"^%%Page:\s*\d+\s+\d+\s*$", text, re.M)
    # Ghostscript's eps2write prolog defines every possible color/image operator;
    # measuring those definitions would falsely report RGB raster content. Measure
    # actual page painting when a DSC page marker is available.
    page_text = text[page_marker.start():] if page_marker else text
    page_text = page_text.split("%%PageTrailer", 1)[0]
    widths = [float(value) for value in re.findall(r"(?<![\d.])([-+]?(?:\d+\.?\d*|\.\d+))\s+(?:w|setlinewidth)\b", page_text)]
    widths = [value for value in widths if math.isfinite(value) and 0 <= value < 1000]
    font_names = sorted(set(re.findall(r"/(?:BaseFont|FontName)\s*/([^\s/>()\[\]]+)", text)))
    fonts = []
    for name in font_names:
        # Bind embedding evidence to this font's own resource definition. A
        # single /sfnts or /FontFile marker elsewhere must not pass every font.
        definition = re.search(
            rf"/FontName\s*/{re.escape(name)}\b(.*?)(?:definefont\b|%%EndFont\b)",
            text,
            re.S,
        )
        if definition:
            block = definition.group(0)
            embedded: bool | None = bool(re.search(r"/FontFile2\b|/FontFile3\b|/FontFile\b|/sfnts\b|/FontType\s+3\b", block))
            evidence = "font-local resource definition"
        else:
            # Ghostscript eps2write can retain PDF-like indirect font and
            # descriptor objects. Follow only this font's descriptor reference;
            # never reuse a marker from another font resource.
            embedded = None
            evidence = "no font-local definition found; embedding unknown"
            base = re.search(rf"/BaseFont\s*/{re.escape(name)}\b", text)
            if base:
                nearby = text[base.start():base.start() + 2000]
                descriptor_ref = re.search(r"/FontDescriptor\s+(\d+)\s+(\d+)\s+R\b", nearby)
                if descriptor_ref:
                    number, generation = descriptor_ref.groups()
                    descriptor = re.search(rf"(?:^|\s){number}\s+{generation}\s+obj\b(.*?)endobj\b", text, re.S)
                    if descriptor and re.search(rf"/FontName\s*/{re.escape(name)}\b", descriptor.group(1)):
                        embedded = bool(re.search(r"/FontFile2\b|/FontFile3\b|/FontFile\b", descriptor.group(1)))
                        evidence = "font-specific indirect FontDescriptor"
        fonts.append({"name": name, "subtype": "PostScript", "embedded": embedded, "evidence": evidence})
    embedded_markers = any(font["embedded"] is True for font in fonts)
    # Right-angle rotations do not change stroke width; arbitrary transforms do.
    unsupported_transforms = bool(re.search(r"\b(?:concat|scale|setmatrix)\b", page_text)) or any(
        float(value) % 90.0 != 0.0
        for value in re.findall(r"([-+]?(?:\d+\.?\d*|\.\d+))\s+rotate\b", page_text)
    )
    color_ops = set()
    if re.search(r"\b(?:setrgbcolor|rg|RG)\b", page_text):
        color_ops.add("RGB")
    if re.search(r"\b(?:setcmykcolor|k|K)\b", page_text):
        color_ops.add("CMYK")
    if re.search(r"\b(?:setgray|g|G)\b", page_text):
        color_ops.add("L")
    raster = bool(re.search(r"/ImageType\s+1\b|\bcolorimage\b|\bimagemask\b", page_text))
    return {
        "width_inches": (x1 - x0) / 72,
        "height_inches": (y1 - y0) / 72,
        "widths_points": sorted(set(round(value, 6) for value in widths)),
        "color_operators": sorted(color_ops),
        "color_spaces": [],
        "path_operator_count": len(re.findall(r"(?:^|\s)(?:m|l|c|re|moveto|lineto|curveto|rectfill|rectstroke)(?:\s|$)", page_text, re.M)),
        "text_operators": bool(re.search(r"\b(?:Tj|TJ|show|glyphshow|ashow|widthshow)\b", page_text)),
        "fonts": fonts,
        "font_embedding_markers": embedded_markers,
        "unsupported_transforms": unsupported_transforms,
        "images": [{"effective_dpi": [None, None]}] if raster else [],
        "content_filters": [["/FlateDecode"]] if "/FlateDecode" in text else ([["/LZWDecode"]] if "/LZWDecode" in text else [[]]),
        "alpha_states": [0.0] if re.search(r"\bsetopacityalpha\b|/ca\s+(?:0\.|0\s)", page_text) else [],
        "soft_masks": 0,
        "eps_unsupported_transparency": True,
    }


def inspect_tiff(path: Path) -> dict[str, Any]:
    with Image.open(path) as image:
        image.load()
        if image.format != "TIFF":
            raise ArtworkError(f"Pillow identified {image.format}, not TIFF")
        dpi_tags = image.tag_v2.get(282), image.tag_v2.get(283)
        dpi = []
        for tag in dpi_tags:
            try:
                value = tag[0] if isinstance(tag, (tuple, list)) else tag
                dpi.append(float(value))
            except (TypeError, ValueError, IndexError):
                dpi.append(0.0)
        alpha = "A" in image.getbands() or "transparency" in image.info
        extrema = None
        transparent_pixels = None
        if "A" in image.getbands():
            channel = image.getchannel("A")
            extrema = channel.getextrema()
            histogram = channel.histogram()
            transparent_pixels = int(sum(histogram[:255]))
        return {
            "mode": image.mode,
            "base_color_mode": {"RGBA": "RGB", "LA": "L"}.get(image.mode, image.mode),
            "pixel_dimensions": list(image.size),
            "dpi": dpi,
            "width_inches": image.size[0] / dpi[0] if dpi[0] else None,
            "height_inches": image.size[1] / dpi[1] if dpi[1] else None,
            "compression_code": int(image.tag_v2.get(259, 1)),
            "alpha_channel": alpha,
            "alpha_extrema": extrema,
            "transparent_pixels": transparent_pixels,
            "widths_points": [],
            "color_operators": [({"RGBA": "RGB", "LA": "L"}.get(image.mode, image.mode))],
            "color_spaces": [],
            "path_operator_count": 0,
            "text_operators": False,
            "fonts": [],
            "images": [{"effective_dpi": dpi}],
            "content_filters": [],
            "alpha_states": [0.0] if transparent_pixels else [],
            "soft_masks": 0,
        }


def check(required: Any, measured: Any, passed: bool | None) -> dict[str, Any]:
    value = {"required": required, "measured": measured, "pass": passed}
    if passed is None:
        value["status"] = "unknown"
    return value


def image_edge_review(preview: Path) -> dict[str, Any]:
    if not preview.exists():
        return {"status": "unavailable", "reason": "preview was not rendered"}
    with Image.open(preview) as source:
        image = source.convert("RGB")
        # Difference from white is only an edge-contact heuristic, not proof of clipping.
        difference = ImageChops.difference(image, Image.new("RGB", image.size, "white")).convert("L")
        mask = difference.point(lambda value: 255 if value > 8 else 0)
        bbox = mask.getbbox()
        width, height = image.size
        edge_count = 0
        if bbox:
            pixels = mask.load()
            edge_count = sum(1 for x in range(width) if pixels[x, 0] or pixels[x, height - 1])
            edge_count += sum(1 for y in range(1, height - 1) if pixels[0, y] or pixels[width - 1, y])
        return {
            "status": "automated_heuristic_only",
            "nonwhite_content_bbox": list(bbox) if bbox else None,
            "nonwhite_edge_pixels": edge_count,
            "content_touches_preview_edge": edge_count > 0,
            "clipping_assessment": "not conclusively measurable automatically; inspect preview visually",
            "missing_glyph_assessment": "based on renderer/export warnings only",
        }


def color_fidelity(source_rgb: Path, preview: Path) -> dict[str, Any]:
    if not source_rgb.exists() or not preview.exists():
        return {"available": False}
    with Image.open(source_rgb) as source, Image.open(preview) as rendered:
        first = source.convert("RGB")
        second = rendered.convert("RGB")
        if first.size != second.size:
            return {"available": False, "reason": f"preview sizes differ: {first.size} versus {second.size}"}
        stats = ImageStat.Stat(ImageChops.difference(first, second))
        return {
            "available": True,
            "mean_absolute_error_0_255": [float(value) for value in stats.mean],
            "rms_error_0_255": [float(value) for value in stats.rms],
            "comparison": "original RGB render versus reopened converted artifact render at equal pixel dimensions",
        }


def make_preflight(artifact: Path, preview: Path, req: dict[str, Any], execution: dict[str, Any], conversion: dict[str, Any] | None, source_rgb: Path, prior_report: dict[str, Any] | None = None) -> dict[str, Any]:
    fmt = req["format"]
    inspection = inspect_tiff(artifact) if fmt == "TIFF" else inspect_pdf(artifact) if fmt == "PDF" else inspect_eps(artifact)
    checks: dict[str, dict[str, Any]] = {}
    checks["file_readability"] = check(True, {"readable": True, "bytes": artifact.stat().st_size, "sha256": _sha256(artifact)}, True)
    checks["format"] = check(fmt, fmt, True)

    measured_dimensions = {
        "width_inches": inspection.get("width_inches"),
        "height_inches": inspection.get("height_inches"),
    }
    if inspection.get("pixel_dimensions") is not None:
        measured_dimensions["pixel_dimensions"] = inspection["pixel_dimensions"]
    dimensions_pass = (
        inspection.get("width_inches") is not None and inspection.get("height_inches") is not None
        and abs(inspection["width_inches"] - req["width_inches"]) <= req["dimension_tolerance_inches"]
        and abs(inspection["height_inches"] - req["height_inches"]) <= req["dimension_tolerance_inches"]
    )
    checks["physical_dimensions"] = check(
        {"width_inches": req["width_inches"], "height_inches": req["height_inches"], "tolerance_inches": req["dimension_tolerance_inches"]},
        measured_dimensions,
        bool(dimensions_pass),
    )

    if fmt == "TIFF":
        expected_pixels = [int(round(req["width_inches"] * req["dpi"])), int(round(req["height_inches"] * req["dpi"]))]
        actual_dpi = inspection["dpi"]
        native_dpi = [
            inspection["pixel_dimensions"][0] / req["width_inches"],
            inspection["pixel_dimensions"][1] / req["height_inches"],
        ]
        dpi_tolerance = max(0.02, req["dpi"] * 0.0001)
        dpi_pass = (
            inspection["pixel_dimensions"] == expected_pixels
            and all(abs(value - req["dpi"]) <= dpi_tolerance for value in actual_dpi + native_dpi)
        )
        checks["raster_resolution"] = check(
            {"x_dpi": req["dpi"], "y_dpi": req["dpi"], "pixel_dimensions": expected_pixels, "tolerance_dpi": dpi_tolerance},
            {"tag_dpi": actual_dpi, "native_effective_dpi": native_dpi, "pixel_dimensions": inspection["pixel_dimensions"], "detail_origin": "FigureCanvasAgg direct rendering; no resize or DPI-tag-only operation"},
            bool(dpi_pass),
        )
    elif req["dpi_explicit"]:
        images = inspection["images"]
        if not images:
            checks["raster_resolution"] = check(req["dpi"], {"applicable": False, "embedded_raster_images": [], "reason": "vector-only artifact has no native raster DPI"}, True)
        elif fmt == "EPS":
            checks["raster_resolution"] = check(req["dpi"], {"applicable": True, "embedded_raster_images": images, "effective_dpi": "unknown from EPS resource parser"}, None)
        else:
            dpis = [value for image in images for value in image.get("effective_dpi", []) if value is not None]
            transform_unknown = bool(inspection.get("unsupported_transforms") or inspection.get("content_parse_errors"))
            checks["raster_resolution"] = check(
                {"minimum_effective_dpi": req["dpi"], "images": images},
                {"minimum_measured_dpi": min(dpis) if dpis else None, "embedded_raster_images": images, "unsupported_transforms": inspection.get("unsupported_transforms", []), "content_parse_errors": inspection.get("content_parse_errors", [])},
                None if transform_unknown else bool(dpis) and min(dpis) >= req["dpi"] * 0.98,
            )

    declared_mode = req["color_mode"]
    if fmt == "TIFF":
        measured_mode: Any = {"declared_family": inspection["base_color_mode"], "pillow_mode": inspection["mode"]}
        mode_pass = inspection["base_color_mode"] == ({"RGBA": "RGB", "LA": "L"}.get(declared_mode, declared_mode))
    else:
        observed = set(inspection["color_operators"]) | set(inspection["color_spaces"])
        observed.discard("unknown")
        measured_mode = {"declared_family": sorted(observed), "color_operators": inspection["color_operators"], "resource_color_spaces": inspection["color_spaces"], "image_color_spaces": [image.get("color_space") for image in inspection["images"]]}
        # DeviceGray is achromatic content, not an additional colorant family. It is
        # compatible with RGB and with K-only rendering in CMYK; colored operators
        # still must belong to the declared family. All observed spaces remain listed.
        allowed = {declared_mode, "L"} if declared_mode in ("RGB", "CMYK") else {declared_mode}
        # An unknown resource name is not silently treated as the requested mode.
        mode_pass = bool(observed) and observed.issubset(allowed)
        if fmt == "EPS" and not observed and not inspection["images"]:
            mode_pass = None
    checks["color_mode"] = check(declared_mode, measured_mode, mode_pass)

    if fmt == "TIFF":
        actual_compression = TIFF_COMPRESSION_CODES.get(inspection["compression_code"], f"unknown({inspection['compression_code']})")
        expected_compression = {"raw": "none", "adobe_deflate": "deflate", "zip": "deflate", "jpg": "jpeg", "ccitt_group4": "group4"}.get(req["compression"], req["compression"])
        compression_pass = actual_compression == expected_compression
        measured_compression: Any = {"tiff_tag_259": inspection["compression_code"], "method": actual_compression}
    elif fmt == "PDF":
        filters = inspection["content_filters"]
        flattened = [item for group in filters for item in group]
        if req["compression"] == "none":
            compression_pass = all(not group for group in filters)
        elif req["compression"] == "deflate":
            compression_pass = bool(filters) and all("/FlateDecode" in group for group in filters)
        else:
            compression_pass = False
        measured_compression = {"content_stream_filters": filters, "all_observed_filters": sorted(set(flattened))}
    else:
        filters = inspection["content_filters"]
        if req["compression"] == "none":
            compression_pass = all(not group for group in filters)
        elif req["compression"] == "deflate":
            compression_pass = any("/FlateDecode" in group for group in filters)
        else:
            compression_pass = False
        measured_compression = {"observed_filters": filters, "note": "EPS compression detection covers Flate/LZW markers; ordinary EPS is uncompressed"}
    checks["compression"] = check(req["compression"], measured_compression, compression_pass)

    if fmt == "TIFF":
        transparency_measured = {"alpha_channel": inspection["alpha_channel"], "alpha_extrema": inspection["alpha_extrema"], "transparent_pixels": inspection["transparent_pixels"], "mode": inspection["mode"]}
        transparency_pass = (not inspection["alpha_channel"]) if not req["transparent"] else bool(inspection["alpha_channel"] and inspection["transparent_pixels"])
    elif fmt == "EPS":
        transparency_measured = {"alpha_graphics_states": inspection["alpha_states"], "eps_supports_transparency": False}
        transparency_pass = not inspection["alpha_states"] if not req["transparent"] else False
    else:
        painted_alpha = inspection.get("painted_alpha_values", [])
        used_soft_masks = inspection.get("used_soft_masks", 0)
        has_transparency = any(value < 1 for value in painted_alpha) or used_soft_masks > 0
        transparency_measured = {
            "painted_alpha_values": sorted(set(painted_alpha)),
            "used_soft_masks": used_soft_masks,
            "available_graphics_states": inspection["alpha_states"],
            "available_soft_masks": inspection["soft_masks"],
            "note": "only alpha applied to actual paint operations counts; unused resources and an unpainted page background do not",
        }
        transparency_pass = None if inspection.get("content_parse_errors") else has_transparency == req["transparent"]
    checks["transparency"] = check(req["transparent"], transparency_measured, transparency_pass)

    if req["font_embedding"] is not None:
        fonts = inspection["fonts"]
        if fmt == "TIFF":
            embedding_measured: Any = {"applicable": False, "status": "no_font_resources", "reason": "flattened raster contains no font resources", "font_count": 0}
            embedding_pass: bool | None = True if not req["font_embedding"] else None
        elif not fonts:
            embedding_measured = {"applicable": False, "status": "no_font_resources", "reason": "no font resources were discovered; a positive embedding requirement is not vacuously satisfied", "font_count": 0, "fonts": []}
            embedding_pass = True if not req["font_embedding"] else None
        else:
            states = [font.get("embedded") for font in fonts]
            embedded = all(state is True for state in states) if all(isinstance(state, bool) for state in states) else None
            embedding_measured = {"applicable": True, "status": "measured" if embedded is not None else "unknown", "font_count": len(fonts), "all_embedded": embedded, "fonts": fonts}
            embedding_pass = None if embedded is None else embedded == req["font_embedding"]
            if fmt == "EPS":
                embedding_measured["font_embedding_markers"] = inspection.get("font_embedding_markers")
                embedding_measured["scope"] = "per-font resource definitions; no global marker inference"
        checks["font_embedding"] = check(req["font_embedding"], embedding_measured, embedding_pass)
    if req["font_editability"] is not None:
        editable = inspection["text_operators"]
        checks["font_editability"] = check(
            req["font_editability"],
            {"editable_text_operators": editable, "font_count": len(inspection["fonts"]), "note": "text operators indicate selectable text, not a guarantee of editor-specific behavior"},
            editable == req["font_editability"],
        )
    path_count = inspection["path_operator_count"]
    raster_count = len(inspection["images"])
    paths_present = path_count > 0
    vector_only_actual = fmt != "TIFF" and paths_present and raster_count == 0
    vector_measured = {
        "vector_paths_present": paths_present,
        "vector_only": vector_only_actual,
        "unexpected_raster": raster_count > 0,
        "path_operator_count": path_count,
        "embedded_raster_image_count": raster_count,
        "note": "one or more paths do not make a raster-mixed or nearly flattened artifact vector-only",
    }
    if req["vector_content"] is not None:
        # Backward-compatible field name, deliberately tightened to the claimed
        # vector-only semantics rather than merely detecting one path operator.
        checks["vector_content"] = check(req["vector_content"], vector_measured, vector_only_actual == req["vector_content"])
    if req["vector_paths_present"] is not None:
        checks["vector_paths_present"] = check(req["vector_paths_present"], vector_measured, paths_present == req["vector_paths_present"])
    if req["vector_only"] is not None:
        checks["vector_only"] = check(req["vector_only"], vector_measured, vector_only_actual == req["vector_only"])
    if req["unexpected_raster"] is not None:
        raster_pass = raster_count == 0 if req["unexpected_raster"] else True
        checks["unexpected_raster"] = check({"forbid_embedded_raster": req["unexpected_raster"]}, vector_measured, raster_pass)
    if req["source_vector_preserved"] is not None:
        checks["source_vector_preserved"] = check(
            req["source_vector_preserved"],
            {"status": "unknown", "reason": "output path counts cannot prove preservation of every source vector; an authoritative source-object comparison is required"},
            None,
        )

    if req["min_line_width_pt"] is not None or req["max_line_width_pt"] is not None:
        widths = inspection["widths_points"]
        if fmt == "TIFF":
            line_pass = None
            line_measured: Any = {"status": "unknown", "reason": "individual source line widths cannot be recovered reliably from a flattened TIFF", "widths_points": []}
        elif inspection.get("unsupported_transforms") or inspection.get("content_parse_errors"):
            line_pass = None
            line_measured = {"status": "unknown", "reason": "unsupported form/PostScript transforms or content parse errors prevent reliable transformed width measurement", "unsupported_transforms": inspection.get("unsupported_transforms", []), "content_parse_errors": inspection.get("content_parse_errors", []), "widths_points": widths}
        else:
            minimum = min(widths) if widths else None
            maximum = max(widths) if widths else None
            line_pass = bool(widths)
            if req["min_line_width_pt"] is not None:
                line_pass = line_pass and minimum is not None and minimum + 1e-5 >= req["min_line_width_pt"]
            if req["max_line_width_pt"] is not None:
                line_pass = line_pass and maximum is not None and maximum <= req["max_line_width_pt"] + 1e-5
            line_measured = {"widths_points": widths, "minimum_points": minimum, "maximum_points": maximum, "source": "stroke-width operators" + (" with CTM scaling" if fmt == "PDF" else "; CTM scaling not inferred for EPS")}
        checks["line_widths"] = check({"minimum_points": req["min_line_width_pt"], "maximum_points": req["max_line_width_pt"]}, line_measured, line_pass)

    actual_bytes = artifact.stat().st_size
    if req["max_bytes"] is not None:
        checks["file_size"] = check({"maximum_bytes": req["max_bytes"]}, {"bytes": actual_bytes}, actual_bytes <= req["max_bytes"])

    render = render_to_preview(artifact, preview, fmt, req["preview_dpi"], req["timeout_seconds"])
    warning_text = "\n".join([execution.get("stderr", ""), execution.get("stdout", "")] + [str(attempt.get("stderr", "")) for attempt in render["attempts"]])
    missing_warnings = sorted(set(MISSING_GLYPH_RE.findall(warning_text)))
    renderer_errors = [attempt for attempt in render["attempts"] if attempt.get("timed_out")]
    checks["render_integrity"] = check(
        {"render_opens": True, "renderer_timeouts": False, "missing_glyph_warnings": False},
        {"render_opens": render["success"], "renderer": render["renderer"], "renderer_timeouts": bool(renderer_errors), "missing_glyph_warnings": missing_warnings, "preview_file": preview.name},
        bool(render["success"] and not renderer_errors and not missing_warnings),
    )

    if conversion:
        fidelity = color_fidelity(source_rgb, preview)
        if fidelity.get("available"):
            mean_error = fidelity["mean_absolute_error_0_255"]
            checks["color_conversion_fidelity"] = check(
                {"maximum_mean_absolute_error_0_255": 20.0, "comparison_at_equal_dimensions": True},
                fidelity,
                max(mean_error) <= 20.0,
            )
        else:
            previous_check = (prior_report or {}).get("checks", {}).get("color_conversion_fidelity")
            previous_hash = (prior_report or {}).get("artifact", {}).get("sha256")
            if previous_check is not None and previous_hash == _sha256(artifact):
                inherited = copy.deepcopy(previous_check)
                inherited.setdefault("measured", {})["final_revalidation_basis"] = "artifact SHA-256 is identical to the originally measured conversion; color-fidelity comparison carried forward without inventing a new measurement"
                checks["color_conversion_fidelity"] = inherited
            else:
                checks["color_conversion_fidelity"] = check({"available": True, "maximum_mean_absolute_error_0_255": 20.0}, fidelity, None)

    all_pass = all(item["pass"] is True for item in checks.values())
    report = {
        "schema_version": SCHEMA_VERSION,
        "all_pass": all_pass,
        "artifact": {"file_name": artifact.name, "format": fmt, "bytes": actual_bytes, "sha256": _sha256(artifact)},
        "requirements": req,
        "checks": checks,
        "preview": {"file_name": preview.name, "exists": preview.exists(), "renderer": render["renderer"], "attempts": render["attempts"]},
        "reviews": {
            "metadata_and_structure": "measured by reopening the exported artifact",
            "automated_visual": image_edge_review(preview),
            "human_visual": "not performed by this CLI; inspect the real preview for clipping, glyph substitution, and layout damage",
            "scientific_content": "not assessed; labels, data, uncertainty, and scientific meaning require domain review",
        },
        "execution": {"returncode": execution.get("returncode"), "timed_out": execution.get("timed_out"), "stderr": execution.get("stderr", "")[-4000:]},
        "deadline": {
            "budget_seconds": round(GLOBAL_DEADLINE.expires - GLOBAL_DEADLINE.started, 6) if GLOBAL_DEADLINE else None,
            "remaining_seconds": round(GLOBAL_DEADLINE.remaining(), 6) if GLOBAL_DEADLINE else None,
            "reserved_finalization_seconds": GLOBAL_DEADLINE.reserve_seconds if GLOBAL_DEADLINE else None,
        },
        "conversion": conversion,
        "unknown_checks": [name for name, item in checks.items() if item["pass"] is None],
        "limitations": [
            "Process isolation and timeouts reduce accidental interference but are not a security sandbox for untrusted figure code.",
            "Automated preview checks do not replace human visual or scientific review.",
            "EPS line-width extraction does not infer every possible user-space transformation.",
            "PDF/EPS font editability means text operators survive; editing behavior depends on the receiving application.",
        ],
    }
    return report


def failure_report(output: Path, stage: str, error: str, execution: dict[str, Any] | None = None) -> None:
    report = {
        "schema_version": SCHEMA_VERSION,
        "all_pass": False,
        "artifact": None,
        "checks": {stage: check("successful completion", {"error": error, "returncode": execution.get("returncode") if execution else None}, False)},
        "preview": {"exists": False},
        "reviews": {"human_visual": "not performed", "scientific_content": "not assessed"},
        "execution": execution or {},
        "unknown_checks": [],
    }
    try:
        output.mkdir(parents=True, exist_ok=True)
        _json_dump(output / "preflight.json", report)
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    global GLOBAL_DEADLINE
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "--render-child":
        if DEPENDENCY_ERROR:
            print(f"export_artwork.py: {DEPENDENCY_ERROR}", file=sys.stderr)
            return 1
        if len(argv) != 5:
            raise ArtworkError("private child expects requirements, figure script, raw output, and source RGB paths")
        render_child(Path(argv[1]), Path(argv[2]), Path(argv[3]), Path(argv[4]))
        return 0
    parser = argparse.ArgumentParser(description="Export and independently preflight a matplotlib TIFF, PDF, or EPS artwork file.")
    parser.add_argument("requirements_json")
    parser.add_argument("figure_script_py")
    parser.add_argument("output_directory")
    args = parser.parse_args(argv)

    requirements_path = Path(args.requirements_json).resolve()
    figure_script = Path(args.figure_script_py).resolve()
    output = Path(args.output_directory).resolve()
    output.mkdir(parents=True, exist_ok=True)
    execution: dict[str, Any] | None = None
    try:
        GLOBAL_DEADLINE = GlobalDeadline(float(os.environ.get("ARTWORK_TOTAL_BUDGET_SECONDS", DEFAULT_TOTAL_BUDGET_SECONDS)))
        if DEPENDENCY_ERROR:
            raise ArtworkError(DEPENDENCY_ERROR)
        req = load_requirements(requirements_path)
        if not figure_script.is_file():
            raise ArtworkError("figure script does not exist")
        original_script_hash = _sha256(figure_script)
        original_requirements_hash = _sha256(requirements_path)
        artifact = output / req["file_name"]
        preview = output / "preview.png"
        if artifact in (requirements_path, figure_script) or preview in (requirements_path, figure_script) or output / "preflight.json" in (requirements_path, figure_script):
            raise ArtworkError("output paths must not overwrite either input file")
        work = Path(tempfile.mkdtemp(prefix=".artwork-preflight-", dir=output))
        try:
            normalized = work / "normalized.json"
            _json_dump(normalized, req)
            raw = work / ("export" + Path(req["file_name"]).suffix)
            source_rgb = work / "source_rgb.png"
            env = os.environ.copy()
            env.update({"PYTHONDONTWRITEBYTECODE": "1", "MPLBACKEND": "Agg", "MPLCONFIGDIR": str(work / "mplconfig"), "SOURCE_DATE_EPOCH": "946684800"})
            child_env_home = work / "home"
            child_env_home.mkdir()
            env["HOME"] = str(child_env_home)
            execution = run_process([
                sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--render-child",
                str(normalized), str(figure_script), str(raw), str(source_rgb),
            ], req["timeout_seconds"], cwd=work, env=env)
            if execution["returncode"] != 0 or not raw.exists():
                raise ArtworkError("figure execution/export failed: " + (execution["stderr"] or execution["stdout"])[-5000:])
            if _sha256(figure_script) != original_script_hash or _sha256(requirements_path) != original_requirements_hash:
                raise ArtworkError("an input file changed during export; refusing to certify the result")
            conversion = None
            if req["format"] == "TIFF" and req["color_mode"] == "CMYK":
                conversion = {"renderer": "Pillow", "strategy": "CMYK", "downsampling": False}
            elif req["format"] in ("PDF", "EPS") and req["color_mode"] in ("CMYK", "L"):
                # Preserve the original RGB render for an actual before/after comparison.
                render_to_preview(raw, source_rgb, req["format"], req["preview_dpi"], req["timeout_seconds"])
                converted = work / ("converted" + Path(req["file_name"]).suffix)
                conversion = convert_cmyk_or_gray(raw, converted, req)
                os.replace(converted, artifact)
            else:
                os.replace(raw, artifact)
            report = make_preflight(artifact, preview, req, execution, conversion, source_rgb)
            _json_dump(output / "preflight.json", report)
            if _sha256(figure_script) != original_script_hash or _sha256(requirements_path) != original_requirements_hash:
                raise ArtworkError("an input file changed during preflight")
        finally:
            shutil.rmtree(work, ignore_errors=True)
        print(json.dumps({"artifact": str(artifact), "preflight": str(output / 'preflight.json'), "preview": str(preview), "all_pass": report["all_pass"]}, sort_keys=True))
        return 0 if report["all_pass"] else 2
    except Exception as exc:
        failure_report(output, "export_execution", str(exc), execution)
        print(f"export_artwork.py: {exc}", file=sys.stderr)
        if os.environ.get("ARTWORK_PREFLIGHT_DEBUG"):
            traceback.print_exc()
        return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ArtworkError as exc:
        print(f"export_artwork.py: {exc}", file=sys.stderr)
        raise SystemExit(1)
