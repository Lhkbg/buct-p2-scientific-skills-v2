#!/usr/bin/env python3
"""Deterministically compose and audit native or mixed scientific figure series.

Native-only mode keeps every source object editable. Mixed mode embeds approved
PNG/JPEG/raster-in-SVG science as hash-locked raster layers while labels,
connectors, frames and stage tags remain native SVG. Raster scientific object
counts come only from authoritative manifests, never pixels. Exit 0: success;
exit 2: expected validation/render failure; exit 3: unexpected failure.
"""
from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import io
import json
import math
import mimetypes
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import Counter

SVG = "http://www.w3.org/2000/svg"
XLINK = "http://www.w3.org/1999/xlink"
ET.register_namespace("", SVG)
ET.register_namespace("xlink", XLINK)
GENERATED = {
    "series.svg", "series.png", "asset_map.resolved.json",
    "style.resolved.json", "source_record.json", "change_record.json",
    "validation.json", "result.json", "revise-diff.json",
    "series-set-result.json",
}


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


def data_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ToolError(message)


def unique(items: list, field: str, context: str) -> None:
    values = [item.get(field) for item in items]
    require(all(isinstance(v, str) and v for v in values),
            f"Every {context} entry needs a nonempty {field}")
    require(len(values) == len(set(values)), f"Duplicate {field} in {context}")


def number(value, name: str, positive: bool = False) -> float:
    require(isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value), f"{name} must be finite numeric")
    if positive:
        require(value > 0, f"{name} must be > 0")
    return float(value)


def fmt(value: float) -> str:
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return f"{value:.4f}".rstrip("0").rstrip(".")


def parse_length(value, name: str) -> float:
    require(isinstance(value, (str, int, float)), f"Missing {name}")
    match = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*(?:px)?\s*", str(value))
    require(match is not None, f"{name} must be unitless or px")
    return float(match.group(1))


def text_content(element: ET.Element) -> str:
    """Return visible text, inserting breaks for explicitly positioned tspans."""
    pieces: list[str] = []

    def walk(node: ET.Element) -> None:
        if node.text:
            pieces.append(node.text)
        positioned_seen = False
        for child in list(node):
            if local(child.tag) == "tspan" and positioned_seen and (
                    "x" in child.attrib or "y" in child.attrib or "dy" in child.attrib):
                pieces.append("\n")
            walk(child)
            if local(child.tag) == "tspan" and (
                    "x" in child.attrib or "y" in child.attrib or "dy" in child.attrib):
                positioned_seen = True
            if child.tail:
                pieces.append(child.tail)
    walk(element)
    return "".join(pieces)


def object_counts(element: ET.Element) -> Counter:
    """Native structural tag counts only; never scientific counts inside pixels."""
    ignored = {"defs", "marker", "metadata", "title", "desc", "svg", "g", "clipPath"}
    return Counter(local(node.tag) for node in element.iter()
                   if local(node.tag) not in ignored)


def validate_style(style: dict) -> None:
    palette = style.get("palette")
    require(isinstance(palette, dict) and palette, "style.palette must be nonempty")
    for key, value in palette.items():
        require(isinstance(key, str) and re.fullmatch(r"[A-Za-z][\w-]*", key or ""),
                f"Invalid palette key: {key!r}")
        require(isinstance(value, str) and re.fullmatch(r"#[0-9A-Fa-f]{6}", value),
                f"Palette {key} must be #RRGGBB")
    typography = style.get("typography", {})
    require(isinstance(typography.get("font_family"), str)
            and typography["font_family"].strip(), "style typography.font_family required")
    for key in ("font_size", "stage_label_size", "connector_label_size"):
        number(typography.get(key), f"typography.{key}", positive=True)
    number(typography.get("line_height", 1.2), "typography.line_height", positive=True)
    strokes = style.get("strokes", {})
    for key in ("default_width", "arrow_width", "icon_width"):
        number(strokes.get(key), f"strokes.{key}", positive=True)
    require(strokes.get("linecap") in {"butt", "round", "square"}, "Invalid stroke linecap")
    require(strokes.get("linejoin") in {"miter", "round", "bevel"}, "Invalid stroke linejoin")
    for field in ("color_map", "allowed_literal_colors"):
        require(isinstance(style.get(field, {} if field == "color_map" else []),
                           dict if field == "color_map" else list),
                f"style.{field} has wrong type")


def resolve_color(value: str, style: dict, context: str) -> str:
    value = value.strip()
    if value in {"none", "currentColor", "transparent", "inherit"} or value.startswith("url("):
        return value
    mapped = style.get("color_map", {}).get(value, value)
    if mapped in style["palette"]:
        return style["palette"][mapped]
    allowed = set(style.get("allowed_literal_colors", [])) | set(style["palette"].values())
    if value in allowed:
        return value
    raise ToolError(f"Unmapped color {value!r} in {context}; add an explicit color_map or allowance")


def decode_raster(data: bytes, context: str) -> dict:
    require(data[:8] == b"\x89PNG\r\n\x1a\n" or data[:3] == b"\xff\xd8\xff",
            f"{context} must contain actual PNG or JPEG bytes")
    try:
        from PIL import Image
    except ImportError as exc:
        raise ToolError("Pillow is required to decode and verify mixed raster assets") from exc
    try:
        handle = Image.open(io.BytesIO(data))
        handle.load()
        fmt = handle.format
        size = list(handle.size)
        mode = handle.mode
        pixel_hash = hashlib.sha256(handle.tobytes()).hexdigest()
        handle.close()
    except Exception as exc:
        raise ToolError(f"Cannot decode {context}: {exc}") from exc
    require(fmt in {"PNG", "JPEG"}, f"{context} decoded as unsupported {fmt}")
    return {"format": fmt, "width": size[0], "height": size[1], "mode": mode,
            "decoded_pixels_sha256": pixel_hash, "byte_sha256": data_sha256(data)}


def image_data_uri(data: bytes, info: dict) -> str:
    mime = "image/png" if info["format"] == "PNG" else "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def embed_raster_images(container: ET.Element, source_path: Path, prefix: str) -> list[dict]:
    records = []
    for index, node in enumerate(n for n in container.iter() if local(n.tag) == "image"):
        href_key = f"{{{XLINK}}}href" if node.get(f"{{{XLINK}}}href") is not None else "href"
        href = node.get(href_key)
        require(isinstance(href, str) and href, f"Raster image in {source_path} has no href")
        if href.startswith("data:"):
            match = re.fullmatch(r"data:(image/(?:png|jpeg));base64,([A-Za-z0-9+/=\s]+)", href)
            require(match is not None, f"Only base64 PNG/JPEG data URIs are supported in {source_path}")
            try:
                data = base64.b64decode(match.group(2), validate=False)
            except Exception as exc:
                raise ToolError(f"Invalid raster data URI in {source_path}: {exc}") from exc
            origin = "embedded_data_uri"
        else:
            require(not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", href),
                    f"Remote/non-file raster reference is not allowed: {href}")
            raster_path = (source_path.parent / href).resolve()
            require(raster_path.is_file(), f"Referenced raster not found: {raster_path}")
            data = raster_path.read_bytes()
            origin = os.path.basename(href)
        info = decode_raster(data, f"raster layer {prefix}-{index + 1}")
        node.attrib.pop(f"{{{XLINK}}}href", None)
        node.set("href", image_data_uri(data, info))
        node.set("data-raster-layer-id", f"{prefix}-raster-{index + 1}")
        node.set("data-raster-source-sha256", info["byte_sha256"])
        node.set("data-decoded-pixels-sha256", info["decoded_pixels_sha256"])
        records.append({"id": f"{prefix}-raster-{index + 1}", "origin": origin,
                        **info, "placement": {key: node.get(key) for key in
                        ("x", "y", "width", "height", "preserveAspectRatio", "transform")
                        if node.get(key) is not None}})
    require(records, f"Raster SVG {source_path} contains no raster image")
    return records


def prepare_asset(root: ET.Element, prefix: str, style: dict, source_path: Path,
                  allow_raster: bool = False) -> tuple[ET.Element, Counter, list[dict]]:
    require(root.tag == q("svg"), "Asset root must be SVG")
    for node in root.iter():
        require(local(node.tag) not in {"script", "foreignObject", "style"},
                f"Assets cannot contain {local(node.tag)}")
        if local(node.tag) == "image":
            require(allow_raster, "Editable native-only assets cannot contain image; use mixed asset_mode")
    container = ET.Element(q("g"))
    container.extend(copy.deepcopy(list(root)))
    id_map: dict[str, str] = {}
    for node in container.iter():
        old = node.get("id")
        if old:
            require(old not in id_map, f"Duplicate XML id {old} in asset")
            id_map[old] = f"{prefix}-{old}"
    for node in container.iter():
        if node.get("id"):
            node.set("id", id_map[node.get("id")])
        for key, value in list(node.attrib.items()):
            for old, new in id_map.items():
                value = value.replace(f"url(#{old})", f"url(#{new})")
            if key in {f"{{{XLINK}}}href", "href"} and value.startswith("#"):
                value = "#" + id_map.get(value[1:], value[1:])
            node.set(key, value)
        if "style" in node.attrib:
            declarations = {}
            for item in node.get("style", "").split(";"):
                if item.strip():
                    require(":" in item, f"Malformed inline style in {prefix}")
                    key, value = item.split(":", 1)
                    declarations[key.strip()] = value.strip()
            for key, value in declarations.items():
                node.set(key, value)
            del node.attrib["style"]
        for key in ("fill", "stroke", "color", "stop-color", "flood-color"):
            if key in node.attrib:
                node.set(key, resolve_color(node.get(key), style, prefix))
        if node.get("stroke") not in (None, "none") and "stroke-width" not in node.attrib:
            node.set("stroke-width", fmt(style["strokes"]["icon_width"]))
        if local(node.tag) in {"text", "tspan"}:
            node.set("font-family", style["typography"]["font_family"])
            if local(node.tag) == "text" and "font-size" not in node.attrib:
                node.set("font-size", fmt(style["typography"]["font_size"]))
    rasters = embed_raster_images(container, source_path, prefix) if allow_raster and any(
        local(n.tag) == "image" for n in container.iter()) else []
    return container, object_counts(container), rasters


def add_text(parent: ET.Element, text: str, x: float, y: float, size: float,
             style: dict, element_id: str, anchor: str = "start",
             extra: dict | None = None) -> ET.Element:
    require(isinstance(text, str) and text != "", f"Empty text for {element_id}")
    require(anchor in {"start", "middle", "end"}, f"Invalid anchor for {element_id}")
    node = ET.SubElement(parent, q("text"), {
        "id": element_id, "x": fmt(x), "y": fmt(y),
        "fill": style["palette"]["text"], "font-family": style["typography"]["font_family"],
        "font-size": fmt(size), "font-weight": str(style["typography"].get("font_weight", "400")),
        "text-anchor": anchor, "data-exact-text": text,
    })
    if extra:
        for key, value in extra.items():
            node.set(key, str(value))
    lines = text.split("\n")
    if len(lines) == 1:
        node.text = text
    else:
        line_height = size * float(style["typography"].get("line_height", 1.2))
        for index, line in enumerate(lines):
            tspan = ET.SubElement(node, q("tspan"), {
                "x": fmt(x), "dy": "0" if index == 0 else fmt(line_height)
            })
            tspan.text = line
    return node


def asset_viewbox(root: ET.Element) -> tuple[float, float, float, float]:
    if root.get("viewBox"):
        fields = root.get("viewBox").replace(",", " ").split()
        require(len(fields) == 4, "Asset viewBox must have four fields")
        values = [number(float(v), "asset viewBox") for v in fields]
    else:
        values = [0.0, 0.0, parse_length(root.get("width"), "asset width"),
                  parse_length(root.get("height"), "asset height")]
    require(values[2] > 0 and values[3] > 0, "Asset viewBox dimensions must be positive")
    return tuple(values)


def asset_crop(stage: dict, viewbox: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    crop = stage.get("crop")
    if crop is None:
        return viewbox
    require(isinstance(crop, dict), f"Stage {stage['id']} crop must be an object")
    x, y = number(crop.get("x"), "crop.x"), number(crop.get("y"), "crop.y")
    width, height = number(crop.get("width"), "crop.width", True), number(crop.get("height"), "crop.height", True)
    vx, vy, vw, vh = viewbox
    require(x >= vx and y >= vy and x + width <= vx + vw and y + height <= vy + vh,
            f"Stage {stage['id']} crop exceeds source bounds")
    return x, y, width, height


def crop_direct_raster(loaded: dict, stage: dict) -> tuple[float, float, float, float]:
    """Crop decoded direct raster once, embed a lossless derivative, and hash-lock both."""
    require(loaded["kind"] == "raster", "crop is currently supported for direct PNG/JPEG assets only")
    crop = stage["crop"]
    values = [number(crop.get(k), f"crop.{k}", positive=k in {"width", "height"})
              for k in ("x", "y", "width", "height")]
    require(all(float(v).is_integer() for v in values), "Direct raster crop coordinates must be integer pixels")
    x, y, width, height = map(int, values)
    vx, vy, vw, vh = loaded["viewbox"]
    require(x >= vx and y >= vy and x + width <= vx + vw and y + height <= vy + vh,
            f"Stage {stage['id']} crop exceeds source bounds")
    try:
        from PIL import Image
    except ImportError as exc:
        raise ToolError("Pillow is required for deterministic raster crop") from exc
    handle = Image.open(loaded["path"])
    handle.load()
    require(handle.format in {"PNG", "JPEG"}, "Only PNG/JPEG can be cropped")
    cropped = handle.crop((x, y, x + width, y + height))
    buffer = io.BytesIO()
    cropped.save(buffer, format="PNG", compress_level=9)
    data = buffer.getvalue()
    info = decode_raster(data, f"cropped asset {loaded['asset']['id']}")
    handle.close()
    image = next(n for n in loaded["prepared"].iter() if local(n.tag) == "image")
    image.set("href", image_data_uri(data, info))
    image.set("width", str(width))
    image.set("height", str(height))
    image.set("data-cropped-raster-sha256", info["byte_sha256"])
    image.set("data-decoded-pixels-sha256", info["decoded_pixels_sha256"])
    loaded["raster_layers"][0].update({"crop_source_pixels": [x, y, width, height],
                                      "cropped_png_sha256": info["byte_sha256"],
                                      "cropped_decoded_pixels_sha256": info["decoded_pixels_sha256"]})
    loaded["viewbox"] = (0.0, 0.0, float(width), float(height))
    return loaded["viewbox"]


def full_editability_required(spec: dict) -> bool:
    return bool(spec.get("require_full_editability")) or spec.get("editability_required") in {
        "native_only", "fully_editable", "fully_editable_vector", "all_objects_editable"}


def load_configuration(spec_path: Path, assets_path: Path, style_path: Path):
    spec, asset_map, style = (load_json(p) for p in (spec_path, assets_path, style_path))
    validate_style(style)
    require(spec.get("asset_mode", "native_only") in {"native_only", "mixed"},
            "spec.asset_mode must be native_only or mixed")
    stages = spec.get("stages")
    require(isinstance(stages, list) and stages, "spec.stages must be a nonempty list")
    unique(stages, "id", "stages")
    connectors = spec.get("connectors", [])
    labels = spec.get("labels", [])
    require(isinstance(connectors, list) and isinstance(labels, list), "connectors/labels must be lists")
    unique(connectors, "id", "connectors")
    unique(labels, "id", "labels")
    assets = asset_map.get("assets")
    require(isinstance(assets, list) and assets, "asset_map.assets must be a nonempty list")
    unique(assets, "id", "assets")
    by_id = {a["id"]: a for a in assets}
    for asset in assets:
        require(asset.get("role") in {"stage", "reference_only"}, f"Invalid role for {asset['id']}")
        require(isinstance(asset.get("source"), str) and asset["source"], f"Asset {asset['id']} needs source")
        require(isinstance(asset.get("allowed_stages"), list), f"Asset {asset['id']} needs allowed_stages")
        require(isinstance(asset.get("path"), str) and asset["path"], f"Asset {asset['id']} needs path")
        require(re.fullmatch(r"[0-9a-f]{64}", asset.get("sha256", "")),
                f"Asset {asset['id']} needs a SHA-256")
        if "kind" in asset:
            require(asset["kind"] in {"native_svg", "raster", "raster_svg"},
                    f"Invalid kind for {asset['id']}")
    canvas = spec.get("canvas", {})
    width = number(canvas.get("width"), "canvas.width", positive=True)
    height = number(canvas.get("height"), "canvas.height", positive=True)
    orientation = canvas.get("orientation")
    require(orientation in {"landscape", "portrait", "square"}, "Invalid canvas orientation")
    actual = "square" if width == height else ("landscape" if width > height else "portrait")
    require(actual == orientation, f"Canvas dimensions are {actual}, not {orientation}")
    require(canvas.get("background") in style["palette"], "canvas.background must name a palette entry")
    stage_ids = [s["id"] for s in stages]
    invariants = spec.get("invariants", {})
    require(invariants.get("stage_order") == stage_ids,
            "invariants.stage_order must exactly match declared stage order")
    require(invariants.get("stage_count", len(stages)) == len(stages), "Stage count invariant failed")
    for stage in stages:
        aid = stage.get("asset_id")
        require(aid in by_id, f"Unknown asset {aid} for stage {stage['id']}")
        require(stage["id"] in by_id[aid]["allowed_stages"],
                f"Asset {aid} is not allowed for stage {stage['id']}")
        require(by_id[aid]["role"] == "stage", f"Asset {aid} is reference-only")
        for key in ("x", "y"):
            number(stage.get(key), f"stage {stage['id']} {key}")
        for key in ("width", "height"):
            number(stage.get(key), f"stage {stage['id']} {key}", positive=True)
        require(stage["x"] >= 0 and stage["y"] >= 0 and
                stage["x"] + stage["width"] <= width and
                stage["y"] + stage["height"] <= height,
                f"Stage {stage['id']} exceeds canvas")
        if "frame" in stage:
            require(isinstance(stage["frame"], (bool, dict)), f"Invalid frame for {stage['id']}")
    for connector in connectors:
        require(connector.get("from") in stage_ids and connector.get("to") in stage_ids,
                f"Connector {connector['id']} has unknown endpoint")
        require(connector["from"] != connector["to"], f"Connector {connector['id']} is a self-loop")
        require(connector.get("route", "straight") in {"straight", "elbow"}, "Invalid connector route")
    expected_connectors = invariants.get("connector_ids", [c["id"] for c in connectors])
    require(expected_connectors == [c["id"] for c in connectors], "Connector invariant failed")
    expected_assets = invariants.get("asset_use_counts", {})
    actual_assets = Counter(s["asset_id"] for s in stages)
    require(all(actual_assets[k] == v for k, v in expected_assets.items()), "Asset-use count invariant failed")
    return spec, asset_map, style, by_id


def load_stage_asset(stage: dict, asset: dict, assets_path: Path, style: dict,
                     prefix: str, spec: dict) -> dict:
    path = (assets_path.parent / asset["path"]).resolve()
    require(path.is_file(), f"Asset file not found: {path}")
    actual_hash = sha256(path)
    require(actual_hash == asset["sha256"], f"Hash mismatch for asset {asset['id']}")
    suffix = path.suffix.lower()
    if suffix in {".png", ".jpg", ".jpeg"}:
        kind = "raster"
        data = path.read_bytes()
        info = decode_raster(data, f"asset {asset['id']}")
        viewbox = (0.0, 0.0, float(info["width"]), float(info["height"]))
        prepared = ET.Element(q("g"))
        image = ET.SubElement(prepared, q("image"), {
            "id": f"{prefix}-raster-1", "x": "0", "y": "0",
            "width": str(info["width"]), "height": str(info["height"]),
            "href": image_data_uri(data, info), "data-raster-layer-id": f"{prefix}-raster-1",
            "data-raster-source-sha256": actual_hash,
            "data-decoded-pixels-sha256": info["decoded_pixels_sha256"],
        })
        counts = Counter({"image": 1})
        raster_records = [{"id": f"{prefix}-raster-1", "origin": asset["path"], **info,
                           "placement": {"x": "0", "y": "0", "width": str(info["width"]),
                                         "height": str(info["height"])}}]
    else:
        require(suffix == ".svg", f"Asset {asset['id']} must be approved PNG/JPEG/SVG")
        try:
            source_root = ET.parse(path).getroot()
        except ET.ParseError as exc:
            raise ToolError(f"Invalid SVG asset {path}: {exc}") from exc
        has_raster = any(local(n.tag) == "image" for n in source_root.iter())
        kind = "raster_svg" if has_raster else "native_svg"
        viewbox = asset_viewbox(source_root)
        prepared, counts, raster_records = prepare_asset(
            source_root, prefix, style, path, allow_raster=has_raster and spec.get("asset_mode") == "mixed")
        if has_raster and any(r["origin"] != "embedded_data_uri" for r in raster_records):
            expected_layers = asset.get("raster_layer_sha256")
            require(isinstance(expected_layers, list) and
                    expected_layers == [r["byte_sha256"] for r in raster_records],
                    f"Raster-in-SVG asset {asset['id']} with external images needs ordered raster_layer_sha256 hash locks")
    if "kind" in asset:
        require(asset["kind"] == kind,
                f"Asset {asset['id']} declared kind {asset['kind']} but decoded as {kind}")
    if kind != "native_svg":
        require(spec.get("asset_mode") == "mixed",
                f"Raster asset {asset['id']} requires spec.asset_mode=mixed")
        require(not full_editability_required(spec),
                "Full editability is required but raster science is present; supply native sources or relax that requirement explicitly")
        count = asset.get("scientific_object_count")
        require(isinstance(count, int) and not isinstance(count, bool) and count >= 0,
                f"Raster asset {asset['id']} needs authoritative nonnegative scientific_object_count")
        require(isinstance(asset.get("scientific_object_count_authority"), str)
                and asset["scientific_object_count_authority"].strip(),
                f"Raster asset {asset['id']} needs scientific_object_count_authority")
        expected = spec["invariants"].get("scientific_object_counts", {}).get(stage["id"])
        require(expected == count,
                f"Authoritative scientific object count mismatch for {stage['id']}: expected {expected}, asset declares {count}")
    return {"asset": asset, "path": path, "kind": kind, "sha256": actual_hash,
            "viewbox": viewbox, "prepared": prepared, "counts": counts,
            "raster_layers": raster_records}


def compose_svg(spec_path: Path, assets_path: Path, style_path: Path):
    spec, asset_map, style, by_id = load_configuration(spec_path, assets_path, style_path)
    canvas = spec["canvas"]
    root = ET.Element(q("svg"), {
        "width": fmt(canvas["width"]), "height": fmt(canvas["height"]),
        "viewBox": f"0 0 {fmt(canvas['width'])} {fmt(canvas['height'])}",
        "role": "img", "aria-label": spec.get("title", "Scientific figure series"),
        "data-case-id": str(spec.get("case_id", "unspecified")),
        "data-asset-mode": spec.get("asset_mode", "native_only"),
    })
    ET.SubElement(root, q("rect"), {"id": "background", "x": "0", "y": "0",
                                    "width": fmt(canvas["width"]), "height": fmt(canvas["height"]),
                                    "fill": style["palette"][canvas["background"]]})
    source_records = []
    stage_boxes = {s["id"]: s for s in spec["stages"]}
    mixed = False
    for index, stage in enumerate(spec["stages"]):
        asset = by_id[stage["asset_id"]]
        loaded = load_stage_asset(stage, asset, assets_path, style, f"asset-{index + 1}", spec)
        kind, counts = loaded["kind"], loaded["counts"]
        mixed = mixed or kind != "native_svg"
        expected_asset_counts = asset.get("object_counts", {})
        require(all(counts[k] == v for k, v in expected_asset_counts.items()),
                f"Asset object counts differ for {asset['id']}: expected {expected_asset_counts}, got {dict(counts)}")
        expected_stage_counts = spec["invariants"].get("object_counts", {}).get(stage["id"], {})
        require(all(counts[k] == v for k, v in expected_stage_counts.items()),
                f"Stage object-count invariant failed for {stage['id']}: {dict(counts)}")
        group = ET.Element(q("g"), {"data-stage-id": stage["id"], "data-stage-index": str(index),
                                    "data-asset-id": asset["id"], "data-asset-kind": kind,
                                    "data-asset-source-sha256": loaded["sha256"]})
        par = stage.get("preserveAspectRatio", "xMidYMid meet")
        require(par == "none" or re.fullmatch(
            r"x(?:Min|Mid|Max)Y(?:Min|Mid|Max) meet", par),
            f"Unsupported preserveAspectRatio for {stage['id']}: {par}")
        crop = crop_direct_raster(loaded, stage) if stage.get("crop") is not None else loaded["viewbox"]
        if par == "none":
            sx, sy = stage["width"] / crop[2], stage["height"] / crop[3]
            tx = stage["x"] - crop[0] * sx
            ty = stage["y"] - crop[1] * sy
        else:
            sx = sy = min(stage["width"] / crop[2], stage["height"] / crop[3])
            align_x = {"Min": 0.0, "Mid": 0.5, "Max": 1.0}[par[1:4]]
            align_y = {"Min": 0.0, "Mid": 0.5, "Max": 1.0}[par[5:8]]
            tx = stage["x"] + (stage["width"] - crop[2] * sx) * align_x - crop[0] * sx
            ty = stage["y"] + (stage["height"] - crop[3] * sy) * align_y - crop[1] * sy
        loaded["prepared"].set("transform", f"translate({fmt(tx)} {fmt(ty)}) scale({fmt(sx)} {fmt(sy)})")
        group.append(loaded["prepared"])
        root.append(group)
        frame = stage.get("frame", False)
        if frame:
            frame = {} if frame is True else frame
            color_key = frame.get("color", "primary")
            require(color_key in style["palette"], f"Unknown frame palette color {color_key}")
            ET.SubElement(root, q("rect"), {
                "id": f"stage-frame-{index + 1}", "data-stage-frame-for": stage["id"],
                "x": fmt(stage["x"]), "y": fmt(stage["y"]),
                "width": fmt(stage["width"]), "height": fmt(stage["height"]),
                "fill": "none", "stroke": style["palette"][color_key],
                "stroke-width": fmt(number(frame.get("width", style["strokes"]["default_width"]),
                                             "frame width", True))})
        if stage.get("label"):
            add_text(root, stage["label"], stage["x"] + stage["width"] / 2, stage["y"] - 12,
                     style["typography"]["stage_label_size"], style, f"stage-label-{index + 1}",
                     "middle", {"data-stage-id": stage["id"]})
        placement = {"x": stage["x"], "y": stage["y"], "width": stage["width"],
                     "height": stage["height"], "preserveAspectRatio": par,
                     "source_viewBox": list(loaded["viewbox"]), "crop_viewBox": list(crop),
                     "translate": [tx, ty], "scale": [sx, sy]}
        source_records.append({"stage_id": stage["id"], "asset_id": asset["id"],
                               "source": asset["source"], "path": asset["path"],
                               "sha256": loaded["sha256"], "kind": kind,
                               "native_object_tag_counts": dict(sorted(counts.items())),
                               "scientific_object_count": asset.get("scientific_object_count"),
                               "scientific_object_count_authority": asset.get("scientific_object_count_authority"),
                               "crop_placement_transform": placement,
                               "raster_layers": loaded["raster_layers"]})
    for index, connector in enumerate(spec["connectors"]):
        a, b = stage_boxes[connector["from"]], stage_boxes[connector["to"]]
        acx, acy = a["x"] + a["width"] / 2, a["y"] + a["height"] / 2
        bcx, bcy = b["x"] + b["width"] / 2, b["y"] + b["height"] / 2
        if abs(bcx - acx) >= abs(bcy - acy):
            if bcx >= acx:
                x1, y1, x2, y2 = a["x"] + a["width"], acy, b["x"], bcy
            else:
                x1, y1, x2, y2 = a["x"], acy, b["x"] + b["width"], bcy
        elif bcy >= acy:
            x1, y1, x2, y2 = acx, a["y"] + a["height"], bcx, b["y"]
        else:
            x1, y1, x2, y2 = acx, a["y"], bcx, b["y"] + b["height"]
        if connector.get("route") == "elbow":
            midx = (x1 + x2) / 2
            d = f"M {fmt(x1)} {fmt(y1)} L {fmt(midx)} {fmt(y1)} L {fmt(midx)} {fmt(y2)} L {fmt(x2)} {fmt(y2)}"
        else:
            d = f"M {fmt(x1)} {fmt(y1)} L {fmt(x2)} {fmt(y2)}"
        attrs = {"id": connector["id"], "d": d, "fill": "none",
                 "stroke": style["palette"][connector.get("color", "primary")],
                 "stroke-width": fmt(style["strokes"]["arrow_width"]),
                 "stroke-linecap": style["strokes"]["linecap"],
                 "stroke-linejoin": style["strokes"]["linejoin"],
                 "data-from": connector["from"], "data-to": connector["to"]}
        ET.SubElement(root, q("path"), attrs)
        if connector.get("directed", True):
            previous_x, previous_y = (midx, y2) if connector.get("route") == "elbow" else (x1, y1)
            dx, dy = x2 - previous_x, y2 - previous_y
            length = math.hypot(dx, dy)
            require(length > 0, f"Connector {connector['id']} has a zero-length final segment")
            ux, uy = dx / length, dy / length
            head_length = 8 + 2 * float(style["strokes"]["arrow_width"])
            head_half = head_length * 0.45
            bx, by = x2 - ux * head_length, y2 - uy * head_length
            px, py = -uy * head_half, ux * head_half
            head_d = (f"M {fmt(x2)} {fmt(y2)} L {fmt(bx + px)} {fmt(by + py)} "
                      f"L {fmt(bx - px)} {fmt(by - py)} Z")
            ET.SubElement(root, q("path"), {"id": connector["id"] + "-arrowhead", "d": head_d,
                                             "fill": style["palette"][connector.get("color", "primary")],
                                             "data-arrowhead-for": connector["id"]})
        if connector.get("label"):
            add_text(root, connector["label"], (x1 + x2) / 2, (y1 + y2) / 2 - 8,
                     style["typography"]["connector_label_size"], style,
                     f"connector-label-{index + 1}", "middle", {"data-connector-id": connector["id"]})
    for index, label in enumerate(spec.get("labels", [])):
        add_text(root, label["text"], number(label.get("x"), "label x"),
                 number(label.get("y"), "label y"),
                 number(label.get("font_size", style["typography"]["font_size"]), "label font_size", True),
                 style, label["id"], label.get("anchor", "start"), {"data-label-id": label["id"]})
    editability = "native_overlay + embedded_raster" if mixed else "native_editable_vector"
    return root, spec, asset_map, style, source_records, editability


def canonical_svg(root: ET.Element) -> bytes:
    """Semantic XML canonicalization; ignore only pretty-print whitespace outside text."""
    copied = copy.deepcopy(root)
    for node in copied.iter():
        if local(node.tag) not in {"text", "tspan"} and node.text is not None and not node.text.strip():
            node.text = None
        if node.tail is not None and not node.tail.strip():
            node.tail = None
    return ET.canonicalize(xml_data=ET.tostring(copied, encoding="unicode")).encode("utf-8")


def audit_svg(figure: Path, spec: dict, source_records: list[dict],
              expected_root: ET.Element | None = None, editability: str | None = None) -> dict:
    errors: list[str] = []
    try:
        root = ET.parse(figure).getroot()
    except (OSError, ET.ParseError) as exc:
        return {"all_pass": False, "errors": [f"Cannot parse composed SVG: {exc}"], "checks": []}
    forbidden = [local(n.tag) for n in root.iter()
                 if local(n.tag) in {"script", "foreignObject", "style"}]
    images = [n for n in root.iter(q("image"))]
    if spec.get("asset_mode", "native_only") == "native_only" and images:
        errors.append("Raster image present in native-only composition")
    if forbidden:
        errors.append(f"Forbidden elements: {forbidden}")
    groups = [n for n in root.iter(q("g")) if n.get("data-stage-id")]
    stage_order = [n.get("data-stage-id") for n in groups]
    if stage_order != spec["invariants"]["stage_order"]:
        errors.append(f"Stage order changed: {stage_order}")
    record_by_stage = {r["stage_id"]: r for r in source_records}
    for group in groups:
        sid = group.get("data-stage-id")
        counts = object_counts(group)
        expected = spec["invariants"].get("object_counts", {}).get(sid, {})
        for key, value in expected.items():
            if counts[key] != value:
                errors.append(f"{sid} {key} count {counts[key]} != {value}")
        record = record_by_stage.get(sid, {})
        if group.get("data-asset-id") != record.get("asset_id"):
            errors.append(f"Asset mapping changed for {sid}")
        if group.get("data-asset-source-sha256") != record.get("sha256"):
            errors.append(f"Asset source hash marker changed for {sid}")
    texts = [text_content(n) for n in root.iter(q("text"))]
    required = spec["invariants"].get("required_text", [])
    remaining = Counter(texts)
    for value in required:
        if remaining[value] <= 0:
            errors.append(f"Required scientific text missing or changed: {value!r}")
        else:
            remaining[value] -= 1
    connector_ids = [n.get("id") for n in root.iter(q("path")) if n.get("data-from")]
    if connector_ids != spec["invariants"].get("connector_ids", [c["id"] for c in spec.get("connectors", [])]):
        errors.append("Connector IDs/order changed")
    for node in root.iter(q("text")):
        if node.get("data-exact-text") is not None and text_content(node) != node.get("data-exact-text"):
            errors.append(f"Exact text mismatch in {node.get('id')}")
    canvas = spec["canvas"]
    canvas_exact = root.get("width") == fmt(canvas["width"]) and root.get("height") == fmt(canvas["height"]) and \
        root.get("viewBox") == f"0 0 {fmt(canvas['width'])} {fmt(canvas['height'])}"
    if not canvas_exact:
        errors.append("Canvas dimensions/viewBox changed")
    expected_hash = actual_canonical_hash = None
    canonical_equal = None
    if expected_root is not None:
        expected_texts = [(n.get("id"), text_content(n)) for n in expected_root.iter(q("text"))]
        actual_texts = [(n.get("id"), text_content(n)) for n in root.iter(q("text"))]
        if expected_texts != actual_texts:
            errors.append("Complete scientific/native text sequence differs from current composition")
        expected_bytes = canonical_svg(expected_root)
        actual_bytes = canonical_svg(root)
        expected_hash, actual_canonical_hash = data_sha256(expected_bytes), data_sha256(actual_bytes)
        canonical_equal = expected_bytes == actual_bytes
        if not canonical_equal:
            errors.append("Delivered SVG differs from expected current spec/asset-map/style canonical composition")
    checks = [
        {"name": "allowed_asset_editability", "pass": not forbidden and not (spec.get("asset_mode", "native_only") == "native_only" and images)},
        {"name": "stage_order_and_counts", "pass": not any("Stage" in e or "count" in e for e in errors)},
        {"name": "scientific_text", "pass": not any("text" in e.lower() for e in errors)},
        {"name": "connectors", "pass": not any("Connector" in e for e in errors)},
        {"name": "canvas", "pass": canvas_exact},
        {"name": "full_current_spec_map_style_comparison", "pass": canonical_equal},
    ]
    return {"all_pass": not errors, "errors": errors, "checks": checks,
            "editability": editability or spec.get("editability", "native_overlay + embedded_raster" if images else "native_editable_vector"),
            "actual_stage_order": stage_order, "actual_text": texts,
            "native_text_count": len(texts), "embedded_raster_count": len(images),
            "raster_scientific_counts_authoritative_not_inferred": True,
            "expected_canonical_sha256": expected_hash,
            "actual_canonical_sha256": actual_canonical_hash,
            "canonical_current_configuration_equal": canonical_equal}


def render_preview(svg: Path, png: Path) -> dict:
    png.parent.mkdir(parents=True, exist_ok=True)
    rsvg = shutil.which("rsvg-convert")
    convert = shutil.which("convert")
    if rsvg:
        command = [rsvg, "-f", "png", "-o", str(png), str(svg)]
        renderer = "rsvg-convert"
    elif convert:
        command = [convert, "-background", "white", str(svg), "-strip", f"PNG32:{png}"]
        renderer = "ImageMagick convert"
    else:
        raise ToolError("PNG requested but neither rsvg-convert nor ImageMagick convert is available")
    completed = subprocess.run(command, capture_output=True, text=True, timeout=60)
    if completed.returncode != 0 or not png.is_file():
        raise ToolError(f"Preview render failed ({renderer}): {completed.stderr.strip()}")
    data = png.read_bytes()
    require(data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) > 33, "Preview is not a valid PNG")
    width, height = struct.unpack(">II", data[16:24])
    require(width > 0 and height > 0, "Preview has invalid dimensions")
    return {"renderer": renderer, "command": command, "width": width, "height": height,
            "sha256": sha256(png)}


def safe_output_path(directory: Path, value: str | None, default: str, suffixes: set[str]) -> Path:
    value = value or default
    require(not Path(value).is_absolute(), f"Output filename must be relative: {value}")
    require(Path(value).suffix.lower() in suffixes, f"Output filename {value} has wrong suffix")
    target = (directory / value).resolve()
    require(directory.resolve() in target.parents, "Output filename escapes output-dir")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def prepare_output(directory: Path, overwrite: bool, dynamic_names: set[str] | None = None) -> None:
    if directory.exists() and not directory.is_dir():
        raise ToolError(f"Output path is not a directory: {directory}")
    directory.mkdir(parents=True, exist_ok=True)
    if not overwrite:
        names = GENERATED | (dynamic_names or set())
        conflicts = sorted(str(p.relative_to(directory)) for p in directory.rglob("*")
                           if p.is_file() and (p.name in GENERATED or str(p.relative_to(directory)) in names))
        require(not conflicts, f"Refusing to overwrite generated outputs: {conflicts}; use --overwrite")


def changed_fields(before: dict, after: dict) -> dict:
    return {key: {"before": before.get(key), "after": after.get(key)}
            for key in sorted(set(before) | set(after)) if before.get(key) != after.get(key)}


def diff_records(before: list, after: list) -> dict:
    b = {x["id"]: x for x in before}
    a = {x["id"]: x for x in after}
    return {"added": sorted(set(a) - set(b)), "removed": sorted(set(b) - set(a)),
            "changed": {key: changed_fields(b[key], a[key]) for key in sorted(set(a) & set(b))
                        if b[key] != a[key]}}


def build_diff(before_spec_path: Path, after_spec_path: Path,
               before_assets_path: Path | None = None, after_assets_path: Path | None = None,
               before_style_path: Path | None = None, after_style_path: Path | None = None) -> dict:
    before, after = load_json(before_spec_path), load_json(after_spec_path)
    result = {
        "before_sha256": sha256(before_spec_path), "after_sha256": sha256(after_spec_path),
        "stages": diff_records(before.get("stages", []), after.get("stages", [])),
        "connectors": diff_records(before.get("connectors", []), after.get("connectors", [])),
        "labels": diff_records(before.get("labels", []), after.get("labels", [])),
        "canvas": changed_fields(before.get("canvas", {}), after.get("canvas", {})),
        "invariants": changed_fields(before.get("invariants", {}), after.get("invariants", {})),
        "asset_mode": changed_fields({"asset_mode": before.get("asset_mode", "native_only")},
                                     {"asset_mode": after.get("asset_mode", "native_only")}),
        "change": after.get("change"),
        "note": "Revision aid only; compose and validate the new actual SVG and inspect its preview.",
    }
    if before_assets_path or after_assets_path:
        require(before_assets_path and after_assets_path, "Both before/after asset maps are required")
        bmap, amap = load_json(before_assets_path), load_json(after_assets_path)
        result["asset_map"] = diff_records(bmap.get("assets", []), amap.get("assets", []))
        result["asset_map_content_sha256"] = {"before": sha256(before_assets_path), "after": sha256(after_assets_path)}
        result["asset_content_hashes"] = {
            "before": {x["id"]: x.get("sha256") for x in bmap.get("assets", [])},
            "after": {x["id"]: x.get("sha256") for x in amap.get("assets", [])}}
    if before_style_path or after_style_path:
        require(before_style_path and after_style_path, "Both before/after style configs are required")
        bstyle, astyle = load_json(before_style_path), load_json(after_style_path)
        result["style"] = changed_fields(bstyle, astyle)
        result["style_content_sha256"] = {"before": sha256(before_style_path), "after": sha256(after_style_path)}
    return result


def command_compose(args) -> int:
    spec_path, assets_path, style_path = map(Path, (args.spec, args.assets, args.style))
    output = Path(args.output_dir)
    input_hashes = {p.name: sha256(p) for p in (spec_path, assets_path, style_path)}
    root, spec, asset_map, style, records, editability = compose_svg(spec_path, assets_path, style_path)
    output_name = args.output_name or spec.get("output_filename") or "series.svg"
    preview_name = args.preview_name or spec.get("preview_filename") or "series.png"
    svg = safe_output_path(output, output_name, "series.svg", {".svg"})
    png = safe_output_path(output, preview_name, "series.png", {".png"})
    prepare_output(output, args.overwrite, {output_name, preview_name})
    tree = ET.ElementTree(root)
    ET.indent(tree, space="  ")
    tree.write(svg, encoding="utf-8", xml_declaration=True, short_empty_elements=True)
    report = audit_svg(svg, spec, records, root, editability)
    preview = render_preview(svg, png) if args.preview else None
    report["preview"] = preview
    report["figure_sha256"] = sha256(svg)
    report["configuration_content_sha256"] = {"spec": sha256(spec_path), "asset_map": sha256(assets_path),
                                                "style": sha256(style_path)}
    for record in records:
        record["required_output_figure"] = str(svg.relative_to(output))
        if args.preview:
            record["required_output_preview"] = str(png.relative_to(output))
    write_json(output / "asset_map.resolved.json", asset_map)
    write_json(output / "style.resolved.json", style)
    write_json(output / "source_record.json", {"inputs": input_hashes, "assets": records,
                                                "required_output_filenames": {"figure": str(svg.relative_to(output)),
                                                "preview": str(png.relative_to(output)) if args.preview else None},
                                                "note": "Inputs were read only; hashes are SHA-256. Pixel object counts are never inferred."})
    change = spec.get("change", {"operation": "initial", "reason": "Initial deterministic composition"})
    change_record = {"change": change, "previous_spec": Path(args.previous_spec).name if args.previous_spec else None,
                     "previous_spec_sha256": sha256(Path(args.previous_spec)) if args.previous_spec else None,
                     "editability": editability}
    if args.previous_spec:
        diff = build_diff(Path(args.previous_spec), spec_path,
                          Path(args.previous_assets) if args.previous_assets else None,
                          assets_path if args.previous_assets else None,
                          Path(args.previous_style) if args.previous_style else None,
                          style_path if args.previous_style else None)
        write_json(output / "revise-diff.json", diff)
        change_record["revise_diff"] = "revise-diff.json"
    write_json(output / "change_record.json", change_record)
    write_json(output / "validation.json", report)
    require(report["all_pass"], "Composed SVG failed audit: " + "; ".join(report["errors"]))
    require(all(sha256(p) == h for p, h in zip((spec_path, assets_path, style_path), input_hashes.values())),
            "An input configuration changed during composition")
    artifacts = {"figure_svg": str(svg.relative_to(output)), "asset_map": "asset_map.resolved.json",
                 "style_config": "style.resolved.json", "source_record": "source_record.json",
                 "change_record": "change_record.json", "validation": "validation.json"}
    if (output / "revise-diff.json").is_file():
        artifacts["revise_diff"] = "revise-diff.json"
    if preview:
        artifacts["preview_png"] = str(png.relative_to(output))
    result = {"status": "success", "case_id": spec.get("case_id"), "artifacts": artifacts,
              "all_pass": True, "editability": editability,
              "asset_mode": spec.get("asset_mode", "native_only"),
              "limitations": [
                  "Automated SVG checks do not certify scientific meaning or visual readability.",
                  "Embedded raster science is not editable as native vector objects." if editability == "native_overlay + embedded_raster" else "Native-only mode contains no embedded raster science.",
                  "PNG preview requires separate visual inspection when requested." if preview else "No PNG preview was requested."
              ]}
    write_json(output / "result.json", result)
    require(all((output / p).is_file() for p in artifacts.values()), "A referenced output artifact is missing")
    print(json.dumps({"status": "success", "output_dir": str(output), "preview": bool(preview),
                      "figure": str(svg.relative_to(output)), "editability": editability}))
    return 0


def command_validate(args) -> int:
    spec_path, assets_path, style_path = map(Path, (args.spec, args.assets, args.style))
    expected, spec, _, _, records, editability = compose_svg(spec_path, assets_path, style_path)
    report = audit_svg(Path(args.figure), spec, records, expected, editability)
    report["configuration_content_sha256"] = {"spec": sha256(spec_path), "asset_map": sha256(assets_path),
                                                "style": sha256(style_path)}
    report["figure_sha256"] = sha256(Path(args.figure)) if Path(args.figure).is_file() else None
    if args.report:
        write_json(Path(args.report), report)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["all_pass"] else 2


def command_diff(args) -> int:
    result = build_diff(Path(args.before_spec), Path(args.after_spec),
                        Path(args.before_assets) if args.before_assets else None,
                        Path(args.after_assets) if args.after_assets else None,
                        Path(args.before_style) if args.before_style else None,
                        Path(args.after_style) if args.after_style else None)
    write_json(Path(args.output), result)
    print(json.dumps({"status": "success", "output": args.output}))
    return 0


def command_compose_set(args) -> int:
    set_path = Path(args.set)
    configuration = load_json(set_path)
    figures = configuration.get("figures")
    require(isinstance(figures, list) and figures, "Set configuration needs nonempty figures list")
    output = Path(args.output_dir)
    output.mkdir(parents=True, exist_ok=True)
    records = []
    for index, entry in enumerate(figures):
        require(isinstance(entry, dict), f"figures[{index}] must be an object")
        for key in ("spec", "assets", "style"):
            require(isinstance(entry.get(key), str), f"figures[{index}] needs {key}")
        child = output / entry.get("output_dir", f"figure-{index + 1}")
        namespace = argparse.Namespace(
            spec=str((set_path.parent / entry["spec"]).resolve()),
            assets=str((set_path.parent / entry["assets"]).resolve()),
            style=str((set_path.parent / entry["style"]).resolve()),
            output_dir=str(child), output_name=entry.get("output_name"),
            preview_name=entry.get("preview_name"), previous_spec=None,
            previous_assets=None, previous_style=None,
            preview=bool(args.preview or entry.get("preview")), overwrite=args.overwrite)
        command_compose(namespace)
        helper = load_json(child / "result.json")
        records.append({"index": index, "output_dir": entry.get("output_dir", f"figure-{index + 1}"),
                        "artifacts": helper["artifacts"], "editability": helper["editability"]})
    result = {"status": "success", "all_pass": True, "figure_count": len(records), "figures": records,
              "limitation": "Helper set result is not the task-level dynamic output_contract result."}
    write_json(output / "series-set-result.json", result)
    print(json.dumps({"status": "success", "figure_count": len(records), "output_dir": str(output)}))
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    c = sub.add_parser("compose", help="Compose native or explicitly mixed approved assets")
    c.add_argument("--spec", required=True)
    c.add_argument("--assets", required=True)
    c.add_argument("--style", required=True)
    c.add_argument("--output-dir", required=True)
    c.add_argument("--output-name", help="Requested relative SVG filename; nested paths supported")
    c.add_argument("--preview-name", help="Requested relative PNG filename; nested paths supported")
    c.add_argument("--previous-spec")
    c.add_argument("--previous-assets")
    c.add_argument("--previous-style")
    c.add_argument("--preview", action="store_true")
    c.add_argument("--overwrite", action="store_true")
    c.set_defaults(func=command_compose)
    v = sub.add_parser("validate", help="Compare an actual SVG with current spec/map/style canonical composition")
    for name in ("spec", "assets", "style", "figure"):
        v.add_argument("--" + name, required=True)
    v.add_argument("--report")
    v.set_defaults(func=command_validate)
    d = sub.add_parser("diff", help="Diff specs and optional asset maps/style configs with content hashes")
    d.add_argument("--before-spec", required=True)
    d.add_argument("--after-spec", required=True)
    d.add_argument("--before-assets")
    d.add_argument("--after-assets")
    d.add_argument("--before-style")
    d.add_argument("--after-style")
    d.add_argument("--output", required=True)
    d.set_defaults(func=command_diff)
    s = sub.add_parser("compose-set", help="Compose multiple figures from a portable set JSON")
    s.add_argument("--set", required=True)
    s.add_argument("--output-dir", required=True)
    s.add_argument("--preview", action="store_true")
    s.add_argument("--overwrite", action="store_true")
    s.set_defaults(func=command_compose_set)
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
