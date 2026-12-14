#!/usr/bin/env python3
"""Deterministic exact-label editing for native SVG and raster originals.

Target strings are copied only from an authoritative manifest; no translation or
OCR-based label inference is performed. Raster editing uses decoded Pillow
pixels, authoritative masks, local font files, bounded fitting and deterministic
background reconstruction. Exit 0: full pass; exit 2: expected failure or
incomplete required verification; exit 3: unexpected failure.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET

SVG = "http://www.w3.org/2000/svg"
XML = "http://www.w3.org/XML/1998/namespace"
ET.register_namespace("", SVG)
GENERATED = {
    "labelled.svg", "labelled.png", "labelled.tiff", "preview.png",
    "original.png", "label_manifest.resolved.json", "change_record.json",
    "audit.json", "result.json",
}
RASTER_SUFFIXES = {".png", ".tif", ".tiff", ".jpg", ".jpeg"}


class ToolError(Exception):
    pass


def q(tag: str) -> str:
    return f"{{{SVG}}}{tag}"


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def load_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ToolError(f"Cannot read JSON {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ToolError(f"JSON root must be an object: {path}")
    return value


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2,
                               sort_keys=True) + "\n", encoding="utf-8")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def bytes_sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ToolError(message)


def number(value, name: str, positive: bool = False, nonnegative: bool = False) -> float:
    require(isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value), f"{name} must be finite numeric")
    if positive:
        require(value > 0, f"{name} must be > 0")
    if nonnegative:
        require(value >= 0, f"{name} must be >= 0")
    return float(value)


def fmt(value: float) -> str:
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return f"{value:.4f}".rstrip("0").rstrip(".")


def text_content(element: ET.Element) -> str:
    """Extract exact text; positioned tspans represent explicit line breaks."""
    pieces: list[str] = []

    def walk(node: ET.Element) -> None:
        if node.text:
            pieces.append(node.text)
        positioned_seen = False
        for child in list(node):
            positioned = local(child.tag) == "tspan" and any(
                key in child.attrib for key in ("x", "y", "dy"))
            if positioned and positioned_seen:
                pieces.append("\n")
            walk(child)
            if positioned:
                positioned_seen = True
            if child.tail:
                pieces.append(child.tail)
    walk(element)
    return "".join(pieces)


def canvas_viewbox(root: ET.Element) -> tuple[float, float, float, float]:
    if root.get("viewBox"):
        fields = root.get("viewBox").replace(",", " ").split()
        require(len(fields) == 4, "SVG viewBox must contain four numbers")
        try:
            values = tuple(float(v) for v in fields)
        except ValueError as exc:
            raise ToolError("SVG viewBox contains a non-number") from exc
    else:
        values = (0.0, 0.0, number(root.get("width"), "SVG width", True),
                  number(root.get("height"), "SVG height", True))
    require(values[2] > 0 and values[3] > 0, "SVG viewBox dimensions must be positive")
    return values


def is_raster_source(path: Path) -> bool:
    return path.suffix.lower() in RASTER_SUFFIXES


def rectangle(value: dict, name: str) -> dict:
    require(isinstance(value, dict), f"{name} must be an object")
    result = {"type": "rectangle"}
    for key in ("x", "y", "width", "height"):
        result[key] = number(value.get(key), f"{name}.{key}",
                             positive=key in {"width", "height"})
    return result


def polygon(value, name: str) -> dict:
    points = value.get("points") if isinstance(value, dict) else value
    require(isinstance(points, list) and len(points) >= 3,
            f"{name} must contain at least three points")
    parsed = []
    for index, point in enumerate(points):
        if isinstance(point, dict):
            x, y = point.get("x"), point.get("y")
        else:
            require(isinstance(point, list) and len(point) == 2,
                    f"{name}[{index}] must be [x,y]")
            x, y = point
        parsed.append([number(x, f"{name}[{index}].x"),
                       number(y, f"{name}[{index}].y")])
    require(parsed[0] != parsed[-1] or len(parsed) >= 4,
            f"{name} has fewer than three distinct vertices")
    if parsed[0] == parsed[-1]:
        parsed.pop()
    require(len(set(map(tuple, parsed))) >= 3, f"{name} has fewer than three distinct vertices")
    return {"type": "polygon", "points": parsed}


def label_shapes(label: dict, raster: bool = False) -> list[dict]:
    """Return the complete authoritative pixel-edit authorization for one label."""
    shapes = []
    if label.get("edit_mask") is not None:
        mask = label["edit_mask"]
        if isinstance(mask, dict) and "points" in mask:
            shapes.append(polygon(mask, f"{label.get('id')} edit_mask"))
        else:
            shapes.append(rectangle(mask, f"{label.get('id')} edit_mask"))
    for index, value in enumerate(label.get("edit_rectangles", [])):
        shapes.append(rectangle(value, f"{label.get('id')} edit_rectangles[{index}]"))
    for key in ("edit_polygon",):
        if key in label:
            shapes.append(polygon(label[key], f"{label.get('id')} {key}"))
    for index, value in enumerate(label.get("edit_polygons", [])):
        shapes.append(polygon(value, f"{label.get('id')} edit_polygons[{index}]"))
    require(shapes, f"Label {label.get('id')} needs an authoritative edit_mask/polygon")
    if not raster:
        require(len(shapes) == 1 and shapes[0]["type"] == "rectangle",
                "Native SVG replacement currently requires one rectangular edit_mask")
    return shapes


def shape_bbox(shapes: list[dict]) -> dict:
    boxes = []
    for shape in shapes:
        if shape["type"] == "rectangle":
            boxes.append((shape["x"], shape["y"], shape["x"] + shape["width"],
                          shape["y"] + shape["height"]))
        else:
            xs, ys = [p[0] for p in shape["points"]], [p[1] for p in shape["points"]]
            boxes.append((min(xs), min(ys), max(xs), max(ys)))
    x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    x1, y1 = max(b[2] for b in boxes), max(b[3] for b in boxes)
    require(x1 > x0 and y1 > y0, "Combined edit mask has no area")
    return {"x": x0, "y": y0, "width": x1 - x0, "height": y1 - y0}


def point_in_polygon(x: float, y: float, points: list[list[float]]) -> bool:
    inside = False
    j = len(points) - 1
    for i, (xi, yi) in enumerate(points):
        xj, yj = points[j]
        if ((yi > y) != (yj > y)) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def point_authorized(x: float, y: float, shapes: list[dict]) -> bool:
    for shape in shapes:
        if shape["type"] == "rectangle":
            if shape["x"] - 1e-7 <= x <= shape["x"] + shape["width"] + 1e-7 and \
                    shape["y"] - 1e-7 <= y <= shape["y"] + shape["height"] + 1e-7:
                return True
        elif point_in_polygon(x, y, shape["points"]):
            return True
    return False


def validate_manifest(manifest: dict, source: Path, raster: bool | None = None) -> None:
    raster = is_raster_source(source) if raster is None else raster
    require(re.fullmatch(r"[0-9a-f]{64}", manifest.get("source_sha256", "")),
            "manifest.source_sha256 must be a lowercase SHA-256")
    require(sha256(source) == manifest["source_sha256"],
            "Source figure hash differs from manifest; regenerate/confirm the manifest")
    language = manifest.get("target_language")
    require(isinstance(language, str) and re.fullmatch(
        r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", language or ""),
        "target_language must be one BCP-47-like language tag, not a list")
    font = manifest.get("font")
    require(isinstance(font, dict), "manifest.font is required")
    require(isinstance(font.get("family"), str) and font["family"].strip(), "font.family required")
    require(isinstance(font.get("file"), str) and Path(font["file"]).is_file(),
            "font.file must name an existing local font")
    number(font.get("size"), "font.size", True)
    number(font.get("min_size"), "font.min_size", True)
    require(font["min_size"] <= font["size"], "font.min_size cannot exceed font.size")
    number(font.get("line_spacing", 1.2), "font.line_spacing", True)
    require(isinstance(font.get("fill", "#000000"), str), "font.fill must be a string")
    labels = manifest.get("labels")
    require(isinstance(labels, list) and labels, "manifest.labels must be a nonempty list")
    ids, objects = set(), set()
    for label in labels:
        require(isinstance(label, dict), "Each label must be an object")
        required = ("id", "original", "target", "language_version") if raster else (
            "id", "original", "target", "object_id", "language_version")
        for key in required:
            require(isinstance(label.get(key), str) and label[key] != "",
                    f"Label needs nonempty string {key}")
        require(label["id"] not in ids, f"Duplicate label id: {label['id']}")
        ids.add(label["id"])
        if not raster:
            require(label["object_id"] not in objects,
                    f"Duplicate object_id: {label['object_id']}")
            objects.add(label["object_id"])
        require(label["language_version"] == language,
                f"Label {label['id']} language_version differs from requested target_language")
        require("\r" not in label["target"] and "\x00" not in label["target"],
                f"Label {label['id']} contains unsupported control characters")
        shapes = label_shapes(label, raster)
        bbox = shape_bbox(shapes)
        location = label.get("location")
        require(isinstance(location, dict), f"Label {label['id']} needs original object location")
        x = number(location.get("x"), f"{label['id']} location.x")
        y = number(location.get("y"), f"{label['id']} location.y")
        require(bbox["x"] <= x <= bbox["x"] + bbox["width"] and
                bbox["y"] <= y <= bbox["y"] + bbox["height"],
                f"Label {label['id']} original location is outside its allowed edit region")
        require(label.get("anchor", "start") in {"start", "middle", "end"}, "Invalid text anchor")
        require(label.get("vertical_align", "middle") in {"top", "middle"}, "Invalid vertical_align")
        number(label.get("rotation", 0), f"{label['id']} rotation")
        if not raster:
            require(float(label.get("rotation", 0)) == 0,
                    "rotation is supported by the raster path only")
        if "font" in label:
            require(isinstance(label["font"], dict), f"Label {label['id']} font override must be an object")
        if raster:
            background = label.get("background", manifest.get("background"))
            require(isinstance(background, dict),
                    f"Raster label {label['id']} needs declared/sampled background configuration")
            require(background.get("mode") in {"solid", "sample", "edge_median"},
                    f"Unsupported background mode for {label['id']}")
            if background["mode"] == "solid":
                require(isinstance(background.get("color"), str), "Solid background needs color")
            if background["mode"] == "sample":
                require(background.get("sample_rect") or background.get("sample_rects"),
                        "Sample background needs sample_rect/sample_rects")


def find_texts(root: ET.Element) -> dict[str, list[ET.Element]]:
    found: dict[str, list[ET.Element]] = {}
    for node in root.iter(q("text")):
        if node.get("id"):
            found.setdefault(node.get("id"), []).append(node)
    return found


def load_font(label: dict, manifest: dict):
    try:
        from PIL import ImageFont
        from fontTools.ttLib import TTFont
    except ImportError as exc:
        raise ToolError("Pillow and fontTools are required for deterministic font metrics") from exc
    config = dict(manifest["font"])
    config.update(label.get("font", {}))
    for key in ("size", "min_size"):
        number(config.get(key), f"{label['id']} font.{key}", True)
    require(config["min_size"] <= config["size"], f"{label['id']} min_size exceeds size")
    number(config.get("line_spacing", 1.2), "line_spacing", True)
    font_path = Path(config.get("file", ""))
    require(font_path.is_file(), f"Font file missing for {label['id']}: {font_path}")
    index = int(config.get("index", 0))
    require(index >= 0, "Font collection index must be nonnegative")
    try:
        ttfont = TTFont(str(font_path), fontNumber=index, lazy=True)
        cmap = ttfont.getBestCmap() or {}
    except Exception as exc:
        raise ToolError(f"Cannot inspect font {font_path}: {exc}") from exc
    finally:
        try:
            ttfont.close()
        except (NameError, AttributeError):
            pass
    missing = sorted({ch for ch in label["target"] if ch not in "\n\t" and ord(ch) not in cmap})
    require(not missing, f"Font {font_path} lacks glyphs for {label['id']}: " +
            " ".join(f"U+{ord(ch):04X}({ch})" for ch in missing))
    return config, font_path, index, ImageFont.truetype


def fit_label(label: dict, manifest: dict, raster: bool = False) -> dict:
    config, font_path, index, truetype = load_font(label, manifest)
    shapes = label_shapes(label, raster)
    mask = shape_bbox(shapes)
    if label.get("layout_box") is not None:
        layout = rectangle(label["layout_box"], f"{label['id']} layout_box")
        mask = {key: layout[key] for key in ("x", "y", "width", "height")}
        for x, y in ((mask["x"], mask["y"]), (mask["x"] + mask["width"], mask["y"]),
                     (mask["x"], mask["y"] + mask["height"]),
                     (mask["x"] + mask["width"], mask["y"] + mask["height"])):
            require(point_authorized(x, y, shapes),
                    f"Label {label['id']} layout_box is not wholly authorized")
    lines = label["target"].split("\n")
    maximum, minimum = float(config["size"]), float(config["min_size"])
    steps = int(math.floor((maximum - minimum) * 2 + 1e-8))
    sizes = [maximum - step * 0.5 for step in range(steps + 1)]
    if not sizes or abs(sizes[-1] - minimum) > 1e-8:
        sizes.append(minimum)
    rotation = float(label.get("rotation", 0))
    radians = math.radians(rotation)
    attempts, last = [], None
    for size in sizes:
        font = truetype(str(font_path), size=max(1, round(size * 4)), index=index)
        widths = [float(font.getlength(line)) / 4 for line in lines]
        ascent, descent = font.getmetrics()
        ascent, descent = ascent / 4, descent / 4
        line_height = size * float(config.get("line_spacing", 1.2))
        width = max(widths, default=0.0)
        height = ascent + descent + (len(lines) - 1) * line_height
        rotated_width = abs(width * math.cos(radians)) + abs(height * math.sin(radians))
        rotated_height = abs(width * math.sin(radians)) + abs(height * math.cos(radians))
        last = {"font_size": size, "width": width, "height": height,
                "rotated_width": rotated_width, "rotated_height": rotated_height,
                "ascent": ascent, "descent": descent, "line_height": line_height,
                "line_widths": widths}
        attempts.append({"font_size": size, "width": round(width, 3), "height": round(height, 3),
                         "rotated_width": round(rotated_width, 3),
                         "rotated_height": round(rotated_height, 3)})
        if rotated_width <= mask["width"] + 1e-6 and rotated_height <= mask["height"] + 1e-6:
            anchor = label.get("anchor", "start")
            if rotation:
                # Rotated labels are centered in the authorized/layout rectangle.
                cx, cy = mask["x"] + mask["width"] / 2, mask["y"] + mask["height"] / 2
                x = cx if anchor == "middle" else (
                    mask["x"] if anchor == "start" else mask["x"] + mask["width"])
                # Baseline origin for the unrotated block whose visual center is cx/cy.
                if anchor == "start":
                    x = cx - width / 2
                elif anchor == "end":
                    x = cx + width / 2
                top = cy - height / 2
            else:
                if anchor == "start":
                    x = mask["x"]
                elif anchor == "end":
                    x = mask["x"] + mask["width"]
                else:
                    x = mask["x"] + mask["width"] / 2
                top = mask["y"] if label.get("vertical_align", "middle") == "top" else (
                    mask["y"] + (mask["height"] - height) / 2)
                cx, cy = x, top + height / 2
            corners = []
            for dx, dy in ((-width / 2, -height / 2), (width / 2, -height / 2),
                           (width / 2, height / 2), (-width / 2, height / 2)):
                px = (mask["x"] + mask["width"] / 2) + dx * math.cos(radians) - dy * math.sin(radians)
                py = (mask["y"] + mask["height"] / 2) + dx * math.sin(radians) + dy * math.cos(radians)
                corners.append((px, py))
            if raster and not all(point_authorized(px, py, shapes) for px, py in corners):
                continue
            last.update({"status": "fits", "x": x, "first_baseline": top + ascent,
                         "block_center_x": mask["x"] + mask["width"] / 2,
                         "block_center_y": mask["y"] + mask["height"] / 2,
                         "rotation": rotation, "font_file": str(font_path),
                         "font_sha256": sha256(font_path), "font_index": index,
                         "font_family": config["family"], "font_fill": config.get("fill", "#000000"),
                         "layout_box": mask, "attempts": attempts})
            return last
    require(False, f"Label {label['id']} overflows its allowed edit mask at minimum font size; "
                   f"mask={mask['width']}x{mask['height']}, "
                   f"required={last['rotated_width']:.2f}x{last['rotated_height']:.2f}. "
                   "Provide authoritative explicit line breaks, a larger allowed mask, or a smaller min_size; text was not clipped.")


def replace_text(node: ET.Element, label: dict, fit: dict, language: str) -> None:
    for child in list(node):
        node.remove(child)
    node.text = None
    node.set("id", label["object_id"])
    node.set("x", fmt(fit["x"]))
    node.set("y", fmt(fit["first_baseline"]))
    node.set("text-anchor", label.get("anchor", "start"))
    node.set("font-family", fit["font_family"])
    node.set("font-size", fmt(fit["font_size"]))
    node.set("fill", fit["font_fill"])
    node.set(f"{{{XML}}}space", "preserve")
    node.set("data-label-id", label["id"])
    node.set("data-language-version", language)
    node.set("data-font-sha256", fit["font_sha256"])
    lines = label["target"].split("\n")
    if len(lines) == 1:
        node.text = label["target"]
    else:
        for index, line in enumerate(lines):
            tspan = ET.SubElement(node, q("tspan"), {
                "x": fmt(fit["x"]),
                "y": fmt(fit["first_baseline"] + index * fit["line_height"]),
            })
            tspan.text = line


def stripped_c14n(root: ET.Element, object_ids: set[str]) -> bytes:
    copied = copy.deepcopy(root)
    parents = {child: parent for parent in copied.iter() for child in list(parent)}
    targets = [node for node in copied.iter(q("text")) if node.get("id") in object_ids]
    require(len(targets) == len(object_ids), "Cannot audit all target text objects")
    for node in targets:
        parents[node].remove(node)
    return ET.canonicalize(xml_data=ET.tostring(copied, encoding="unicode")).encode("utf-8")


def transformed_targets(root: ET.Element, object_ids: set[str]) -> bool:
    def visit(node, transformed=False):
        now = transformed or bool(node.get("transform"))
        if node.get("id") in object_ids and now:
            return True
        return any(visit(child, now) for child in list(node))
    return visit(root)


def audit_replacement(original: Path, edited: Path, manifest: dict) -> dict:
    errors: list[str] = []
    try:
        source_root = ET.parse(original).getroot()
        edited_root = ET.parse(edited).getroot()
    except (OSError, ET.ParseError) as exc:
        return {"all_pass": False, "errors": [f"SVG parse failure: {exc}"]}
    if sha256(original) != manifest["source_sha256"]:
        errors.append("Original source hash differs from manifest")
    source_texts, edited_texts = find_texts(source_root), find_texts(edited_root)
    object_ids = {label["object_id"] for label in manifest["labels"]}
    replacement_records = []
    for label in manifest["labels"]:
        oid = label["object_id"]
        if len(source_texts.get(oid, [])) != 1:
            errors.append(f"Original target {oid} is missing or not unique")
            continue
        if len(edited_texts.get(oid, [])) != 1:
            errors.append(f"Edited target {oid} is missing or not unique")
            continue
        original_actual = text_content(source_texts[oid][0])
        edited_actual = text_content(edited_texts[oid][0])
        if original_actual != label["original"]:
            errors.append(f"Original text mismatch for {oid}: {original_actual!r}")
        if edited_actual != label["target"]:
            errors.append(f"Target text mismatch for {oid}: {edited_actual!r}")
        if edited_texts[oid][0].get("data-language-version") != manifest["target_language"]:
            errors.append(f"Target language marker mismatch for {oid}")
        replacement_records.append({"id": label["id"], "object_id": oid,
                                    "original_exact": original_actual == label["original"],
                                    "target_exact": edited_actual == label["target"],
                                    "language_version": edited_texts[oid][0].get("data-language-version")})
    try:
        source_other = stripped_c14n(source_root, object_ids)
        edited_other = stripped_c14n(edited_root, object_ids)
        other_equal = source_other == edited_other
        if not other_equal:
            errors.append("Non-target SVG XML structure/content changed")
        other_hash = hashlib.sha256(source_other).hexdigest()
        edited_other_hash = hashlib.sha256(edited_other).hexdigest()
    except ToolError as exc:
        other_equal = False
        other_hash = edited_other_hash = None
        errors.append(str(exc))
    return {
        "all_pass": not errors, "errors": errors, "warnings": [],
        "target_language": manifest["target_language"],
        "source_sha256": sha256(original), "edited_sha256": sha256(edited),
        "replacements": replacement_records,
        "non_target_svg": {"canonical_equal": other_equal,
                           "original_sha256": other_hash, "edited_sha256": edited_other_hash},
        "preexisting_raster_elements_preserved": len(source_root.findall(".//" + q("image"))),
        "transformed_target_coordinates": transformed_targets(source_root, object_ids),
        "limitations": ["Exact XML/source-text and non-target XML checks are not OCR or scientific review."],
    }


def render_preview(svg: Path, png: Path) -> dict:
    png.parent.mkdir(parents=True, exist_ok=True)
    rsvg, convert = shutil.which("rsvg-convert"), shutil.which("convert")
    if rsvg:
        command, renderer = [rsvg, "-f", "png", "-o", str(png), str(svg)], "rsvg-convert"
    elif convert:
        command = [convert, "-background", "white", str(svg), "-strip", f"PNG32:{png}"]
        renderer = "ImageMagick convert"
    else:
        raise ToolError("PNG requested but neither rsvg-convert nor ImageMagick convert is available")
    completed = subprocess.run(command, capture_output=True, text=True, timeout=60)
    if completed.returncode != 0 or not png.is_file():
        raise ToolError(f"Preview render failed ({renderer}): {completed.stderr.strip()}")
    data = png.read_bytes()
    require(data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) > 33, "Invalid rendered PNG")
    width, height = struct.unpack(">II", data[16:24])
    require(width > 0 and height > 0, "Rendered PNG has invalid dimensions")
    return {"renderer": renderer, "command": command, "width": width, "height": height,
            "sha256": sha256(png)}


def compare_pixels(original_svg: Path, original_png: Path, edited_png: Path,
                   manifest: dict) -> dict:
    try:
        from PIL import Image, ImageChops, ImageDraw
    except ImportError as exc:
        raise ToolError("Pillow is required for pixel comparison") from exc
    root = ET.parse(original_svg).getroot()
    ids = {label["object_id"] for label in manifest["labels"]}
    if transformed_targets(root, ids):
        return {"status": "not_feasible", "required": True,
                "reason": "Target coordinates are under SVG transforms; independent review is required"}
    vx, vy, vw, vh = canvas_viewbox(root)
    first, second = Image.open(original_png).convert("RGB"), Image.open(edited_png).convert("RGB")
    require(first.size == second.size, "Original/edited preview dimensions differ")
    allowed = Image.new("L", first.size, 0)
    draw = ImageDraw.Draw(allowed)
    sx, sy = first.width / vw, first.height / vh
    for label in manifest["labels"]:
        mask = label["edit_mask"]
        pad = 2
        box = (math.floor((mask["x"] - vx) * sx) - pad,
               math.floor((mask["y"] - vy) * sy) - pad,
               math.ceil((mask["x"] + mask["width"] - vx) * sx) + pad,
               math.ceil((mask["y"] + mask["height"] - vy) * sy) + pad)
        draw.rectangle(box, fill=255)
    inverse = ImageChops.invert(allowed)
    difference = ImageChops.difference(first, second)
    outside = Image.new("RGB", first.size, (0, 0, 0))
    outside.paste(difference, (0, 0), inverse)
    changed = sum(1 for pixel in outside.getdata() if pixel != (0, 0, 0))
    return {"status": "passed" if changed == 0 else "failed", "required": True,
            "changed_pixels_outside_allowed_masks": changed,
            "mask_padding_pixels": 2, "antialias_boundary_test": "2 px for SVG renderer antialiasing only",
            "preview_size": list(first.size)}


def validate_independent_review(review_path: str | None, original_png: Path,
                                edited_png: Path) -> dict | None:
    if not review_path:
        return None
    path = Path(review_path)
    review = load_json(path)
    require(review.get("status") == "approved", "Independent review status must be approved")
    require(isinstance(review.get("reviewer"), str) and review["reviewer"].strip(),
            "Independent review needs reviewer identity")
    require(review.get("scope") in {"transformed_non_target_pixels", "rendered_label_and_preservation"},
            "Independent review scope does not cover transformed non-target pixels")
    require(review.get("original_png_sha256") == sha256(original_png) and
            review.get("edited_png_sha256") == sha256(edited_png),
            "Independent review preview hashes do not match this audit")
    evidence = review.get("evidence")
    require(isinstance(evidence, str) and evidence.strip(), "Independent review needs evidence reference")
    require((path.parent / evidence).exists() or Path(evidence).exists(),
            "Independent review evidence reference does not exist")
    return review


def apply_pixel_tristate(audit: dict, review: dict | None = None) -> None:
    pixels = audit.get("non_target_pixels")
    if not pixels:
        return
    if pixels.get("status") == "failed":
        audit["errors"].append("Pixels changed outside allowed edit masks")
    elif pixels.get("status") == "not_feasible":
        if review is not None:
            pixels["independent_review"] = review
            pixels["verification_status"] = "independently_reviewed"
        else:
            pixels["verification_status"] = "pending_independent_review"
            audit["warnings"].append("Required non-target pixel comparison is not feasible; independent review pending")
            audit["verification_pending"] = True


def renderer_font_audit(manifest: dict) -> list[dict]:
    """Report family-to-file substitution risk; optionally enforce it in manifest."""
    records = []
    seen = set()
    configs = [manifest["font"]] + [x.get("font", {}) for x in manifest["labels"]]
    for override in configs:
        config = dict(manifest["font"])
        config.update(override)
        key = (config["family"], config["file"])
        if key in seen:
            continue
        seen.add(key)
        record = {"requested_family": config["family"], "measured_font_file": config["file"],
                  "measured_font_sha256": sha256(Path(config["file"]))}
        exe = shutil.which("fc-match")
        if exe:
            completed = subprocess.run([exe, "-f", "%{file}", config["family"]],
                                       capture_output=True, text=True, timeout=15)
            actual = completed.stdout.strip() if completed.returncode == 0 else ""
            record["fontconfig_file"] = actual or None
            record["match"] = bool(actual) and os.path.realpath(actual) == os.path.realpath(config["file"])
            record["status"] = "matched" if record["match"] else "substitution_risk"
        else:
            record.update({"status": "not_verifiable", "match": None,
                           "reason": "fontconfig fc-match unavailable; SVG renderer receives family, not font file"})
        records.append(record)
    return records


def normalized_ocr(value: str) -> str:
    return " ".join(value.replace("\r", "").split())


def run_ocr(png: Path, language: str, labels: list[dict]) -> dict:
    exe = shutil.which("tesseract")
    require(exe is not None, "OCR requested but tesseract is unavailable")
    completed = subprocess.run([exe, str(png), "stdout", "-l", language, "--psm", "6"],
                               capture_output=True, text=True, timeout=90)
    require(completed.returncode == 0, f"OCR failed: {completed.stderr.strip()}")
    observed = completed.stdout
    haystack = normalized_ocr(observed)
    records = []
    for label in labels:
        expected = normalized_ocr(label["target"])
        exact = expected in haystack
        records.append({"id": label["id"], "expected": label["target"],
                        "whitespace_normalized_exact_substring": exact})
    return {"status": "passed" if all(r["whitespace_normalized_exact_substring"] for r in records) else "failed",
            "engine": "tesseract", "language": language, "observed": observed,
            "labels": records,
            "limitation": "OCR whitespace normalization does not relax punctuation, qualifiers, or symbols."}


def prepare_output(directory: Path, overwrite: bool, extra_names: set[str] | None = None) -> None:
    if directory.exists() and not directory.is_dir():
        raise ToolError(f"Output path is not a directory: {directory}")
    directory.mkdir(parents=True, exist_ok=True)
    if not overwrite:
        generated = GENERATED | (extra_names or set())
        conflicts = sorted(str(p.relative_to(directory)) for p in directory.rglob("*")
                           if p.is_file() and (p.name in generated or str(p.relative_to(directory)) in generated))
        require(not conflicts, f"Refusing to overwrite generated outputs: {conflicts}; use --overwrite")


def safe_output_path(directory: Path, value: str, default: str) -> Path:
    value = value or default
    require(not Path(value).is_absolute(), f"Output filename must be relative: {value}")
    target = (directory / value).resolve()
    require(target == directory.resolve() or directory.resolve() in target.parents,
            "Output filename escapes output-dir")
    require(target.suffix.lower() in {".svg", ".png", ".tif", ".tiff"},
            "Output filename must end in SVG, PNG, TIF, or TIFF")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def resolved_fit(fit: dict) -> dict:
    keys = ("font_size", "width", "height", "rotated_width", "rotated_height",
            "line_widths", "line_height", "x", "first_baseline", "rotation",
            "font_file", "font_sha256", "font_index", "attempts", "layout_box")
    return {key: fit[key] for key in keys if key in fit}


def command_replace_svg(args, source: Path, manifest: dict) -> int:
    source_hash = sha256(source)
    root = ET.parse(source).getroot()
    viewbox = canvas_viewbox(root)
    texts = find_texts(root)
    resolved = copy.deepcopy(manifest)
    for index, label in enumerate(manifest["labels"]):
        matches = texts.get(label["object_id"], [])
        require(len(matches) == 1, f"Unknown or duplicate target SVG text object: {label['object_id']}")
        actual = text_content(matches[0])
        require(actual == label["original"],
                f"Original text mismatch for {label['object_id']}: expected {label['original']!r}, found {actual!r}")
        mask = label["edit_mask"]
        require(mask["x"] >= viewbox[0] and mask["y"] >= viewbox[1] and
                mask["x"] + mask["width"] <= viewbox[0] + viewbox[2] and
                mask["y"] + mask["height"] <= viewbox[1] + viewbox[3],
                f"Edit mask for {label['id']} exceeds SVG viewBox")
        fit = fit_label(label, manifest)
        replace_text(matches[0], label, fit, manifest["target_language"])
        resolved["labels"][index]["resolved_layout"] = resolved_fit(fit)
    output = Path(args.output_dir)
    edited = safe_output_path(output, args.output_name, "labelled.svg")
    require(edited.suffix.lower() == ".svg", "SVG replacement output-name must end in .svg")
    prepare_output(output, args.overwrite, {args.output_name or "labelled.svg"})
    tree = ET.ElementTree(root)
    tree.write(edited, encoding="utf-8", xml_declaration=True, short_empty_elements=True)
    require(sha256(source) == source_hash, "Source SVG changed during editing")
    audit = audit_replacement(source, edited, manifest)
    original_preview = output / "original.png"
    edited_preview = output / "labelled.png"
    if args.preview:
        audit["original_preview"] = render_preview(source, original_preview)
        audit["edited_preview"] = render_preview(edited, edited_preview)
        audit["non_target_pixels"] = compare_pixels(source, original_preview, edited_preview, manifest)
        review = validate_independent_review(args.independent_review, original_preview, edited_preview) \
            if audit["non_target_pixels"]["status"] == "not_feasible" else None
        apply_pixel_tristate(audit, review)
        if args.ocr_lang:
            audit["rendered_text_ocr"] = run_ocr(edited_preview, args.ocr_lang, manifest["labels"])
            if audit["rendered_text_ocr"]["status"] == "failed":
                audit["errors"].append("OCR did not reproduce all exact target strings")
    elif args.ocr_lang:
        raise ToolError("--ocr-lang requires --preview")
    audit["renderer_fonts"] = renderer_font_audit(manifest)
    if manifest.get("require_renderer_font_match") and any(
            r.get("match") is not True for r in audit["renderer_fonts"]):
        audit["errors"].append("SVG renderer/fontconfig font file does not match measured local font")
    audit["all_pass"] = None if audit.get("verification_pending") and not audit["errors"] else not audit["errors"]
    write_json(output / "label_manifest.resolved.json", resolved)
    write_json(output / "change_record.json", {
        "operation": "exact_label_replacement", "mode": "native_svg", "source_sha256": source_hash,
        "target_language": manifest["target_language"],
        "changes": [{"id": x["id"], "object_id": x["object_id"], "original": x["original"],
                     "target": x["target"], "language_version": x["language_version"],
                     "edit_mask": x["edit_mask"]} for x in manifest["labels"]]})
    write_json(output / "audit.json", audit)
    status = "success" if audit["all_pass"] is True else ("partial" if audit["all_pass"] is None else "failed")
    artifacts = {"edited_svg": str(edited.relative_to(output)),
                 "label_manifest": "label_manifest.resolved.json",
                 "change_record": "change_record.json", "audit": "audit.json"}
    if args.preview:
        artifacts.update({"preview_png": "labelled.png", "original_preview_png": "original.png"})
    result = {"status": status, "target_language": manifest["target_language"],
              "artifacts": artifacts, "all_pass": audit["all_pass"],
              "warnings": audit.get("warnings", []),
              "limitations": ["No translation was performed; all target strings came from the manifest.",
                              "Inspect the actual preview for readability; source/XML checks are not scientific certification.",
                              "OCR was not requested; rendered exact text remains visually unverified by OCR." if not args.ocr_lang else "OCR limitations and observed text are recorded in audit.json.",
                              "SVG preview renderers select a family; measured font-file matching is reported and can be made mandatory."]}
    write_json(output / "result.json", result)
    require(all((output / name).is_file() for name in artifacts.values()), "Referenced output missing")
    print(json.dumps({"status": status, "output_dir": str(output),
                      "target_language": manifest["target_language"], "preview": args.preview,
                      "all_pass": audit["all_pass"]}))
    if audit["all_pass"] is False:
        raise ToolError("Replacement audit failed: " + "; ".join(audit["errors"]))
    return 0 if audit["all_pass"] is True else 2


def raster_dependencies():
    try:
        from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageFont
    except ImportError as exc:
        raise ToolError("Pillow is required for deterministic raster label editing") from exc
    return Image, ImageChops, ImageColor, ImageDraw, ImageFont


def mask_image(size: tuple[int, int], labels: list[dict]):
    Image, _, _, ImageDraw, _ = raster_dependencies()
    result = Image.new("L", size, 0)
    draw = ImageDraw.Draw(result)
    for label in labels:
        for shape in label_shapes(label, True):
            if shape["type"] == "rectangle":
                # Pixel authorization uses integer decoded-image coordinates.
                box = (math.floor(shape["x"]), math.floor(shape["y"]),
                       math.ceil(shape["x"] + shape["width"]) - 1,
                       math.ceil(shape["y"] + shape["height"]) - 1)
                draw.rectangle(box, fill=255)
            else:
                draw.polygon([tuple(p) for p in shape["points"]], fill=255)
    return result


def validate_raster_geometry(manifest: dict, size: tuple[int, int]) -> None:
    width, height = size
    combined = mask_image(size, [])
    for label in manifest["labels"]:
        bbox = shape_bbox(label_shapes(label, True))
        require(bbox["x"] >= 0 and bbox["y"] >= 0 and
                bbox["x"] + bbox["width"] <= width and
                bbox["y"] + bbox["height"] <= height,
                f"Raster edit mask for {label['id']} exceeds decoded image bounds")
        current = mask_image(size, [label])
        overlap = raster_dependencies()[1].multiply(combined, current)
        require(overlap.getbbox() is None,
                f"Raster edit mask for {label['id']} overlaps another authorized label; ordering would be ambiguous")
        combined = raster_dependencies()[1].lighter(combined, current)


def sample_background(source, label: dict, manifest: dict, all_labels: list[dict]):
    Image, _, ImageColor, _, _ = raster_dependencies()
    config = dict(manifest.get("background", {}))
    config.update(label.get("background", {}))
    mode = config["mode"]
    bands = source.convert("RGBA").getbands()
    if mode == "solid":
        return ImageColor.getcolor(config["color"], "RGBA"), config
    rects = config.get("sample_rects") or [config.get("sample_rect")]
    samples = []
    if mode == "edge_median":
        width = int(config.get("sample_width", 2))
        require(width > 0 and width <= 64, "edge_median sample_width must be 1..64")
        bbox = shape_bbox(label_shapes(label, True))
        x0, y0 = math.floor(bbox["x"]) - width, math.floor(bbox["y"]) - width
        x1 = math.ceil(bbox["x"] + bbox["width"]) + width
        y1 = math.ceil(bbox["y"] + bbox["height"]) + width
        rects = [{"x": x0, "y": y0, "width": x1 - x0, "height": y1 - y0}]
    allowed = mask_image(source.size, all_labels)
    rgba = source.convert("RGBA")
    for index, value in enumerate(rects):
        rect = rectangle(value, f"background sample_rect[{index}]")
        x0, y0 = max(0, math.floor(rect["x"])), max(0, math.floor(rect["y"]))
        x1 = min(source.width, math.ceil(rect["x"] + rect["width"]))
        y1 = min(source.height, math.ceil(rect["y"] + rect["height"]))
        for y in range(y0, y1):
            for x in range(x0, x1):
                if mode != "edge_median" or allowed.getpixel((x, y)) == 0:
                    samples.append(rgba.getpixel((x, y)))
    require(samples, f"No decoded background samples available for {label['id']}")
    channels = []
    for channel in range(4):
        values = sorted(p[channel] for p in samples)
        n = len(values)
        channels.append(round((values[(n - 1) // 2] + values[n // 2]) / 2))
    record = dict(config)
    record.update({"sample_count": len(samples), "median_rgba": channels})
    return tuple(channels), record


def draw_fitted_text(base, label: dict, fit: dict, allowed):
    Image, ImageChops, ImageColor, ImageDraw, ImageFont = raster_dependencies()
    scale = 4
    layout = fit["layout_box"]
    pad = max(4, math.ceil(fit["height"]))
    tile_box = (math.floor(layout["x"]) - pad, math.floor(layout["y"]) - pad,
                math.ceil(layout["x"] + layout["width"]) + pad,
                math.ceil(layout["y"] + layout["height"]) + pad)
    tw, th = tile_box[2] - tile_box[0], tile_box[3] - tile_box[1]
    tile = Image.new("RGBA", (tw * scale, th * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(tile)
    font = ImageFont.truetype(fit["font_file"], size=max(1, round(fit["font_size"] * scale)),
                              index=fit["font_index"])
    fill = ImageColor.getcolor(fit["font_fill"], "RGBA")
    anchor = {"start": "l", "middle": "m", "end": "r"}[label.get("anchor", "start")]
    x = (fit["x"] - tile_box[0]) * scale
    first = (fit["first_baseline"] - tile_box[1]) * scale
    for index, line in enumerate(label["target"].split("\n")):
        draw.text((x, first + index * fit["line_height"] * scale), line,
                  font=font, fill=fill, anchor=anchor + "s")
    if fit["rotation"]:
        tile = tile.rotate(fit["rotation"], resample=Image.Resampling.BICUBIC,
                           expand=True)
        cx = (fit["block_center_x"] - tile_box[0]) * scale
        cy = (fit["block_center_y"] - tile_box[1]) * scale
        # Expanded rotation is centered on the original tile center, not text origin.
        old_cx, old_cy = tile_box[0] + tw / 2, tile_box[1] + th / 2
        px = round(fit["block_center_x"] - tile.width / (2 * scale) +
                   (old_cx - fit["block_center_x"]))
        py = round(fit["block_center_y"] - tile.height / (2 * scale) +
                   (old_cy - fit["block_center_y"]))
        tile = tile.resize((max(1, round(tile.width)), max(1, round(tile.height))))
        position = (px, py)
        if tile.size != (tw * scale, th * scale):
            # Keep the expanded high-resolution tile; placement is its visual center.
            position = (round(fit["block_center_x"] - tile.width / (2 * scale)),
                        round(fit["block_center_y"] - tile.height / (2 * scale)))
        tile = tile.resize((max(1, tile.width // scale), max(1, tile.height // scale)),
                           resample=Image.Resampling.LANCZOS)
    else:
        tile = tile.resize((tw, th), resample=Image.Resampling.LANCZOS)
        position = (tile_box[0], tile_box[1])
    alpha = tile.getchannel("A")
    local_allowed = Image.new("L", tile.size, 0)
    local_allowed.paste(allowed.crop((position[0], position[1],
                                    position[0] + tile.width, position[1] + tile.height)), (0, 0))
    # Paste handles negative/off-canvas positions; all fitted labels are in bounds.
    clipped_alpha = ImageChops.multiply(alpha, local_allowed)
    base.paste(tile, position, clipped_alpha)


def build_raster_edit(source_path: Path, manifest: dict):
    Image, ImageChops, _, _, _ = raster_dependencies()
    try:
        handle = Image.open(source_path)
        handle.load()
        original = handle.copy()
        source_info = dict(handle.info)
        source_format = handle.format
        handle.close()
    except Exception as exc:
        raise ToolError(f"Cannot decode raster original {source_path}: {exc}") from exc
    require(original.width > 0 and original.height > 0, "Raster original is empty")
    require(original.mode in {"RGB", "RGBA", "L", "LA"},
            f"Unsupported raster color mode {original.mode}; convert authoritatively to RGB/RGBA/L/LA first")
    validate_raster_geometry(manifest, original.size)
    rgba_original = original.convert("RGBA")
    edited = rgba_original.copy()
    all_allowed = mask_image(original.size, manifest["labels"])
    resolved = copy.deepcopy(manifest)
    background_records, text_records = [], []
    for index, label in enumerate(manifest["labels"]):
        fit = fit_label(label, manifest, True)
        color, background = sample_background(rgba_original, label, manifest, manifest["labels"])
        allowed = mask_image(original.size, [label])
        background_layer = Image.new("RGBA", original.size, color)
        edited = Image.composite(background_layer, edited, allowed)
        draw_fitted_text(edited, label, fit, allowed)
        # A final mask composite makes non-target decoded pixels exactly source pixels.
        edited = Image.composite(edited, rgba_original, all_allowed)
        resolved["labels"][index]["resolved_layout"] = resolved_fit(fit)
        resolved["labels"][index]["resolved_background"] = background
        background_records.append({"id": label["id"], **background})
        text_records.append({"id": label["id"], "target": label["target"],
                             "language_version": label["language_version"],
                             "font_sha256": fit["font_sha256"]})
    # Convert back to source mode without changing decoded non-target values.
    if original.mode == "RGBA":
        final = edited
    elif original.mode == "RGB":
        final = edited.convert("RGB")
    else:
        final = edited.convert(original.mode)
    return {"original": original, "edited": final, "source_info": source_info,
            "source_format": source_format, "allowed": all_allowed,
            "resolved": resolved, "background_records": background_records,
            "text_records": text_records}


def output_raster_format(args, output_name: str | None) -> str:
    requested = (args.output_format or "").lower() or None
    if requested in {"tif", "tiff"}:
        requested = "tiff"
    if requested:
        require(requested in {"png", "tiff"},
                "JPEG output is intentionally unsupported: recompression changes pixels outside masks; choose lossless PNG/TIFF")
        return requested
    if output_name:
        suffix = Path(output_name).suffix.lower()
        if suffix in {".tif", ".tiff"}:
            return "tiff"
        require(suffix == ".png", "Raster output-name must be PNG/TIFF; JPEG recompression is not lossless")
    return "png"


def save_raster(image, path: Path, fmt: str, source_info: dict, manifest: dict) -> dict:
    from PIL import PngImagePlugin
    path.parent.mkdir(parents=True, exist_ok=True)
    options = {}
    dpi = manifest.get("output_dpi", source_info.get("dpi"))
    if dpi is not None:
        if isinstance(dpi, (int, float)):
            dpi = (float(dpi), float(dpi))
        require(isinstance(dpi, (tuple, list)) and len(dpi) == 2 and all(v > 0 for v in dpi),
                "DPI must be a positive number or pair")
        options["dpi"] = tuple(float(v) for v in dpi)
    if source_info.get("icc_profile"):
        options["icc_profile"] = source_info["icc_profile"]
    if fmt == "png":
        options["compress_level"] = 9
        text = PngImagePlugin.PngInfo()
        for key, value in source_info.items():
            if isinstance(value, str) and key not in {"dpi", "icc_profile", "exif"}:
                text.add_text(key, value)
        options["pnginfo"] = text
        if source_info.get("exif"):
            options["exif"] = source_info["exif"]
        image.save(path, format="PNG", **options)
    else:
        options["compression"] = "tiff_lzw"
        if source_info.get("exif"):
            options["exif"] = source_info["exif"]
        image.save(path, format="TIFF", **options)
    return {"format": fmt, "lossless": True, "sha256": sha256(path),
            "dpi": list(options["dpi"]) if "dpi" in options else None,
            "icc_profile_preserved": bool(source_info.get("icc_profile"))}


def changed_pixels(first, second, allowed=None) -> int:
    _, ImageChops, _, _, _ = raster_dependencies()
    require(first.size == second.size and first.mode == second.mode,
            "Raster dimensions/color mode differ")
    difference = ImageChops.difference(first, second)
    if allowed is not None:
        difference = ImageChops.multiply(difference, allowed.convert(difference.mode))
    return sum(1 for pixel in difference.getdata()
               if (any(pixel) if isinstance(pixel, tuple) else pixel != 0))


def audit_raster(original: Path, edited: Path, manifest: dict) -> dict:
    Image, ImageChops, _, _, _ = raster_dependencies()
    errors = []
    if sha256(original) != manifest["source_sha256"]:
        errors.append("Original source hash differs from manifest")
    expected = build_raster_edit(original, manifest)
    try:
        actual_handle = Image.open(edited)
        actual_handle.load()
        actual = actual_handle.copy()
        actual_info = dict(actual_handle.info)
        actual_handle.close()
    except Exception as exc:
        return {"all_pass": False, "errors": [f"Cannot decode edited raster: {exc}"]}
    dimensions_equal = actual.size == expected["original"].size
    mode_equal = actual.mode == expected["original"].mode
    if not dimensions_equal:
        errors.append("Edited raster dimensions differ from original")
    if not mode_equal:
        errors.append(f"Edited raster color mode differs: {actual.mode} vs {expected['original'].mode}")
    deterministic_equal = outside_equal = False
    outside_count = deterministic_count = None
    if dimensions_equal and mode_equal:
        deterministic_count = changed_pixels(expected["edited"], actual)
        deterministic_equal = deterministic_count == 0
        outside = ImageChops.invert(expected["allowed"])
        outside_count = changed_pixels(expected["original"], actual, outside)
        outside_equal = outside_count == 0
        if not deterministic_equal:
            errors.append("Edited pixels differ from deterministic manifest/font/background reconstruction")
        if not outside_equal:
            errors.append("Pixels changed outside authoritative raster masks")
    source_dpi = expected["source_info"].get("dpi")
    actual_dpi = actual_info.get("dpi")
    dpi_preserved = source_dpi is None or (actual_dpi is not None and
        len(actual_dpi) == len(source_dpi) and
        all(abs(float(a) - float(b)) < 0.02 for a, b in zip(actual_dpi, source_dpi)))
    if manifest.get("output_dpi") is not None:
        required_dpi = manifest["output_dpi"]
        required_pair = (required_dpi, required_dpi) if isinstance(required_dpi, (int, float)) else tuple(required_dpi)
        actual_dpi = actual_info.get("dpi")
        dpi_preserved = actual_dpi is not None and all(abs(float(a) - float(b)) < 0.02 for a, b in zip(actual_dpi, required_pair))
    if not dpi_preserved:
        errors.append("Required raster DPI metadata was not preserved")
    icc_required = bool(expected["source_info"].get("icc_profile"))
    icc_equal = not icc_required or actual_info.get("icc_profile") == expected["source_info"].get("icc_profile")
    if not icc_equal:
        errors.append("Source ICC profile was not preserved")
    replacements = [{"id": r["id"], "target": r["target"],
                     "target_exact_by_deterministic_rerender": deterministic_equal,
                     "language_version": r["language_version"]} for r in expected["text_records"]]
    return {"all_pass": not errors, "errors": errors, "warnings": [],
            "mode": "raster", "source_sha256": sha256(original), "edited_sha256": sha256(edited),
            "source_format": expected["source_format"], "decoded_size": list(actual.size),
            "color_mode": actual.mode, "dimensions_preserved": dimensions_equal,
            "color_mode_preserved": mode_equal,
            "deterministic_rerender": {"pixel_equal": deterministic_equal,
                                       "changed_pixels": deterministic_count},
            "non_target_pixels": {"status": "passed" if outside_equal else "failed",
                                  "required": True,
                                  "changed_pixels_outside_allowed_masks": outside_count,
                                  "antialias_boundary": "inside masks only"},
            "metadata": {"dpi_preserved": dpi_preserved, "icc_profile_preserved": icc_equal},
            "replacements": replacements,
            "limitations": ["Exact target identity is established by deterministic rerender from authoritative strings, not inferred by OCR.",
                            "Raster science remains non-editable; inspect the preview visually for scientific/readability approval."]}


def command_replace_raster(args, source: Path, manifest: dict) -> int:
    output = Path(args.output_dir)
    fmt = output_raster_format(args, args.output_name)
    default_name = "labelled.png" if fmt == "png" else "labelled.tiff"
    edited = safe_output_path(output, args.output_name, default_name)
    require((edited.suffix.lower() == ".png") == (fmt == "png"),
            "Raster output-name extension and output-format disagree")
    preview = safe_output_path(output, args.preview_name, "preview.png")
    require(preview.suffix.lower() == ".png", "preview-name must end in .png")
    require(preview != edited, "Preview and edited raster must be separate files")
    prepare_output(output, args.overwrite, {str(edited.relative_to(output)), str(preview.relative_to(output))})
    built = build_raster_edit(source, manifest)
    save_record = save_raster(built["edited"], edited, fmt, built["source_info"], manifest)
    # Preview is always a real decoded-pixel PNG, never a placeholder.
    save_raster(built["edited"], preview, "png", built["source_info"], manifest)
    save_raster(built["original"], output / "original.png", "png", built["source_info"], manifest)
    audit = audit_raster(source, edited, manifest)
    audit["output_encoding"] = save_record
    audit["background_reconstruction"] = built["background_records"]
    if args.ocr_lang:
        audit["rendered_text_ocr"] = run_ocr(preview, args.ocr_lang, manifest["labels"])
        if audit["rendered_text_ocr"]["status"] == "failed":
            audit["errors"].append("OCR did not reproduce all exact target strings")
            audit["all_pass"] = False
    editable_requirement = manifest.get("editable_output_required", False)
    unmet = editable_requirement in {True, "full", "fully_editable", "fully_editable_vector"}
    if unmet:
        if audit["all_pass"] is not False:
            audit["all_pass"] = None
        audit["warnings"].append("Fully editable scientific raster output is unmet; only native JSON label/layout source is supplied")
    write_json(output / "label_manifest.resolved.json", built["resolved"])
    write_json(output / "change_record.json", {
        "operation": "exact_label_replacement", "mode": "raster",
        "source_sha256": sha256(source), "source_format": built["source_format"],
        "target_language": manifest["target_language"],
        "background_policy": "declared/sampled deterministic reconstruction inside masks only; no generative labels",
        "changes": [{"id": x["id"], "original": x["original"], "target": x["target"],
                     "language_version": x["language_version"],
                     "edit_shapes": label_shapes(x, True), "rotation": x.get("rotation", 0)}
                    for x in manifest["labels"]]})
    write_json(output / "audit.json", audit)
    status = "success" if audit["all_pass"] is True else ("partial" if audit["all_pass"] is None else "failed")
    artifacts = {"edited_raster": str(edited.relative_to(output)), "preview_png": str(preview.relative_to(output)),
                 "original_preview_png": "original.png", "label_manifest": "label_manifest.resolved.json",
                 "native_label_layout_source": "label_manifest.resolved.json",
                 "change_record": "change_record.json", "audit": "audit.json"}
    result = {"status": status, "all_pass": audit["all_pass"], "target_language": manifest["target_language"],
              "editability": "raster_non_editable + native_label_layout_json",
              "editable_output_requirement_unmet": unmet, "artifacts": artifacts,
              "warnings": audit.get("warnings", []),
              "limitations": ["Raster scientific pixels are not editable vector objects.",
                              "JPEG originals are decoded and re-encoded only to lossless PNG/TIFF; original JPEG compression noise remains in the decoded source.",
                              "No generative background repair or generative label rendering is performed.",
                              "Visual inspection remains required even when exact deterministic pixel audits pass."]}
    write_json(output / "result.json", result)
    require(all((output / name).is_file() for name in artifacts.values()), "Referenced raster output missing")
    print(json.dumps({"status": status, "output_dir": str(output), "all_pass": audit["all_pass"],
                      "edited_raster": str(edited.relative_to(output)), "preview": str(preview.relative_to(output))}))
    if audit["all_pass"] is False:
        raise ToolError("Raster replacement audit failed: " + "; ".join(audit["errors"]))
    return 0 if audit["all_pass"] is True else 2


def command_replace(args) -> int:
    source, manifest_path = Path(args.input), Path(args.manifest)
    manifest = load_json(manifest_path)
    raster = is_raster_source(source)
    validate_manifest(manifest, source, raster)
    if raster:
        require(args.output_format is None or args.output_format.lower() in {"png", "tif", "tiff"},
                "Raster originals require lossless PNG/TIFF output")
        return command_replace_raster(args, source, manifest)
    require(args.output_format in {None, "svg"}, "--output-format svg is required for SVG input")
    return command_replace_svg(args, source, manifest)


def command_audit(args) -> int:
    original, edited, manifest_path = Path(args.original), Path(args.edited), Path(args.manifest)
    manifest = load_json(manifest_path)
    raster = is_raster_source(original)
    validate_manifest(manifest, original, raster)
    if raster:
        report = audit_raster(original, edited, manifest)
        if args.ocr_lang:
            require(args.pixel_edited, "--ocr-lang requires --pixel-edited for raster OCR")
            report["rendered_text_ocr"] = run_ocr(Path(args.pixel_edited), args.ocr_lang, manifest["labels"])
            if report["rendered_text_ocr"]["status"] == "failed":
                report["errors"].append("OCR did not reproduce all exact target strings")
                report["all_pass"] = False
    else:
        report = audit_replacement(original, edited, manifest)
        if args.pixel_original or args.pixel_edited:
            require(args.pixel_original and args.pixel_edited, "Both pixel preview paths are required")
            report["non_target_pixels"] = compare_pixels(original, Path(args.pixel_original),
                                                         Path(args.pixel_edited), manifest)
            review = validate_independent_review(args.independent_review, Path(args.pixel_original),
                                                 Path(args.pixel_edited)) \
                if report["non_target_pixels"]["status"] == "not_feasible" else None
            apply_pixel_tristate(report, review)
        if args.ocr_lang:
            require(args.pixel_edited, "--ocr-lang requires --pixel-edited pointing to the rendered edited PNG")
            report["rendered_text_ocr"] = run_ocr(Path(args.pixel_edited), args.ocr_lang, manifest["labels"])
            if report["rendered_text_ocr"]["status"] == "failed":
                report["errors"].append("OCR did not reproduce all exact target strings")
        report["renderer_fonts"] = renderer_font_audit(manifest)
        if manifest.get("require_renderer_font_match") and any(
                r.get("match") is not True for r in report["renderer_fonts"]):
            report["errors"].append("SVG renderer/fontconfig font file does not match measured local font")
        report["all_pass"] = None if report.get("verification_pending") and not report["errors"] else not report["errors"]
    if args.report:
        write_json(Path(args.report), report)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["all_pass"] is True else 2


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    r = sub.add_parser("replace", help="Replace exact SVG text or raster labels using an authoritative manifest")
    r.add_argument("--input", required=True)
    r.add_argument("--manifest", required=True)
    r.add_argument("--output-dir", required=True)
    r.add_argument("--preview", action="store_true", help="Render SVG previews (raster previews are always written)")
    r.add_argument("--ocr-lang", help="Tesseract language; fails on mismatch")
    r.add_argument("--output-name", help="Relative requested edited filename; nested paths allowed")
    r.add_argument("--preview-name", help="Relative requested raster preview filename")
    r.add_argument("--output-format", choices=["svg", "png", "tif", "tiff"], help="Explicit lossless output format")
    r.add_argument("--independent-review", help="Approved transformed-preview review JSON with preview hashes")
    r.add_argument("--overwrite", action="store_true")
    r.set_defaults(func=command_replace)
    a = sub.add_parser("audit", help="Audit original/edited SVG or raster against the authoritative manifest")
    a.add_argument("--original", required=True)
    a.add_argument("--edited", required=True)
    a.add_argument("--manifest", required=True)
    a.add_argument("--report")
    a.add_argument("--pixel-original")
    a.add_argument("--pixel-edited")
    a.add_argument("--ocr-lang")
    a.add_argument("--independent-review")
    a.set_defaults(func=command_audit)
    return p


def main() -> int:
    args = parser().parse_args()
    try:
        return args.func(args)
    except (ToolError, OSError, ET.ParseError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"UNEXPECTED ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
