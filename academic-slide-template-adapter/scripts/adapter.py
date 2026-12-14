#!/usr/bin/env python3
"""Adapt native PPTX slides to real same- or cross-master templates.

Exit 0: success; 2: expected template/map/complex-object/overflow/preservation/
render/contract failure; 3: unexpected execution failure. Inputs are read-only.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import sys
import xml.etree.ElementTree as ET

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from pptx_ooxml import (P, A, R, REL, RT, CT, EMU, ToolError, require, sha256,
                        load_json, write_json, zip_parts, save_parts, parse, xml,
                        q, read_rels, put_rels, relationship_map, relative_target,
                        inspect_pptx, render_pptx, contain_bbox, text_shape,
                        package_version, rels_name, add_relationship,
                        content_types_xml, image_dimensions)

GENERATED = {"adapter-footer", "adapter-page-number"}
TABLE_URI = "http://schemas.openxmlformats.org/drawingml/2006/table"
ALLOWED_SLIDE_RELS = {RT + "/slideLayout", RT + "/notesSlide", RT + "/image", RT + "/hyperlink"}
ALLOWED_NOTES_RELS = {RT + "/slide", RT + "/notesMaster"}


class InventoryError(ToolError):
    def __init__(self, inventory):
        self.inventory = inventory
        summary = "; ".join(
            f"slide {x['slide']}: {x['kind']} ({x.get('name') or x.get('relationship_type') or x.get('part') or 'unspecified'})"
            for x in inventory[:12])
        super().__init__("Cross-master simple-native transplant cannot safely clone "
                         f"{len(inventory)} unsupported object(s)/relationship(s): {summary}. "
                         "See unsupported_inventory.json; no source objects were silently dropped")


def backend_name(requested):
    try:
        import pptx  # noqa: F401
        available = True
    except ImportError:
        available = False
    if requested == "python-pptx":
        require(available, "python-pptx requested but unavailable")
    if requested == "ooxml":
        return "ooxml"
    return "python-pptx" if available else "ooxml-fallback"


def signature(deck):
    return {n: h for n, h in deck["parts"].items()
            if n.startswith(("ppt/slideMasters/", "ppt/slideLayouts/", "ppt/theme/"))}


def is_cross_master(starting, template):
    return signature(starting) != signature(template)


def validate_map(mapping, starting, template):
    require(mapping.get("schema_version") == "1.0", "template_map.schema_version must be '1.0'")
    require(re.fullmatch(r"[0-9a-f]{64}", mapping.get("base_sha256", "")),
            "template_map.base_sha256 must be lowercase SHA-256")
    require(sha256(starting) == mapping["base_sha256"], "Starting deck differs from template_map base hash")
    if mapping.get("template_sha256"):
        require(sha256(template) == mapping["template_sha256"], "Template differs from template_map hash")
    sdeck, tdeck = inspect_pptx(starting), inspect_pptx(template)
    for slide in sdeck["slides"]:
        collisions = [s["shape_id"] for s in slide["shapes"] if s.get("name") in GENERATED]
        require(not collisions,
                f"Slide {slide['slide']} uses reserved generated footer/page-number shape names: {collisions}")
    slides = mapping.get("slides")
    require(isinstance(slides, list) and len(slides) == sdeck["slide_count"],
            "template_map.slides must map every starting-deck slide exactly once")
    numbers = [x.get("slide") for x in slides]
    require(sorted(numbers) == list(range(1, sdeck["slide_count"]+1)),
            "Slide mappings must be unique and cover 1..slide_count")
    layout_names = [x["name"] for x in tdeck["layouts"]]
    require(len(layout_names) == len(set(layout_names)),
            "Template layout names are ambiguous; use a template with unique layout names")
    for item in slides:
        require(item.get("layout") in layout_names,
                f"Slide {item.get('slide')} requests missing template layout {item.get('layout')}")
        evidence = item.get("evidence")
        require(isinstance(evidence, list) and evidence,
                f"Slide {item['slide']} needs carried-forward page-level evidence")
        for ev in evidence:
            require(ev.get("paper_page") is not None or ev.get("section"),
                    f"Slide {item['slide']} evidence needs paper_page or section")
            require(any(ev.get(k) not in (None, "", [], {}) for k in
                        ("original_wording", "data", "figure", "table", "quote")),
                    f"Slide {item['slide']} evidence needs original wording/data/figure/table")
        for style_name in ("title_style", "body_style"):
            style = item.get(style_name, {})
            if style:
                require(style.get("font_size", 18) > 0, "Style font size must be positive")
                require(0 < style.get("min_font_size", style.get("font_size", 18)) <= style.get("font_size", 18),
                        f"{style_name} min_font_size must be positive and no larger than font_size")
        require(item.get("slide_size", {}).get("mode", "contain") == "contain",
                "Only aspect-preserving 'contain' slide-size reconciliation is supported")
    return sdeck, tdeck


def slide_parts(parts):
    pres = parse(parts["ppt/presentation.xml"])
    rels = relationship_map(parts, "ppt/presentation.xml")
    return [rels[x.get(q(R, "id"))]["part"] for x in pres.findall(".//" + q(P, "sldId"))]


def cnv_id(node):
    cnv = node.find(".//" + q(P, "cNvPr"))
    return int(cnv.get("id")) if cnv is not None and (cnv.get("id") or "").isdigit() else None


def cnv_name(node):
    cnv = node.find(".//" + q(P, "cNvPr"))
    return cnv.get("name", "") if cnv is not None else ""


def shape_role(node):
    ph = node.find(".//" + q(P, "ph"))
    typ = ph.get("type", "body") if ph is not None else None
    name = cnv_name(node).lower()
    if typ in {"title", "ctrTitle"} or "title" in name:
        return "title"
    if typ in {"body", "object"} or "body" in name:
        return "body"
    return "other"


def set_xfrm(node, box):
    xfrm = node.find("./" + q(P, "spPr") + "/" + q(A, "xfrm"))
    if xfrm is None:
        xfrm = node.find("./" + q(P, "xfrm"))
    if xfrm is None:
        return False
    off, ext = xfrm.find(q(A, "off")), xfrm.find(q(A, "ext"))
    if off is None:
        off = xfrm.find(q(P, "off"))
    if ext is None:
        ext = xfrm.find(q(P, "ext"))
    if off is not None and ext is not None:
        off.set("x", str(round(box[0]*EMU)))
        off.set("y", str(round(box[1]*EMU)))
        ext.set("cx", str(round(box[2]*EMU)))
        ext.set("cy", str(round(box[3]*EMU)))
        return True
    return False


def get_xfrm(node):
    xfrm = node.find("./" + q(P, "spPr") + "/" + q(A, "xfrm"))
    if xfrm is None:
        xfrm = node.find("./" + q(P, "xfrm"))
    if xfrm is None:
        return None
    off, ext = xfrm.find(q(A, "off")), xfrm.find(q(A, "ext"))
    if off is None:
        off = xfrm.find(q(P, "off"))
    if ext is None:
        ext = xfrm.find(q(P, "ext"))
    if off is None or ext is None:
        return None
    return [int(off.get("x"))/EMU, int(off.get("y"))/EMU,
            int(ext.get("cx"))/EMU, int(ext.get("cy"))/EMU]


def ensure_xfrm(node, box):
    if set_xfrm(node, box):
        return
    if node.tag == q(P, "graphicFrame"):
        xfrm = ET.Element(q(P, "xfrm"))
        ET.SubElement(xfrm, q(A, "off"), {"x": str(round(box[0]*EMU)), "y": str(round(box[1]*EMU))})
        ET.SubElement(xfrm, q(A, "ext"), {"cx": str(round(box[2]*EMU)), "cy": str(round(box[3]*EMU))})
        node.insert(1, xfrm)
        return
    sppr = node.find("./" + q(P, "spPr"))
    if sppr is None:
        sppr = ET.Element(q(P, "spPr"))
        nv = node.find("./" + q(P, "nvSpPr")) or node.find("./" + q(P, "nvPicPr"))
        node.insert(list(node).index(nv)+1 if nv is not None else 0, sppr)
    xfrm = ET.Element(q(A, "xfrm"))
    ET.SubElement(xfrm, q(A, "off"), {"x": str(round(box[0]*EMU)), "y": str(round(box[1]*EMU))})
    ET.SubElement(xfrm, q(A, "ext"), {"cx": str(round(box[2]*EMU)), "cy": str(round(box[3]*EMU))})
    sppr.insert(0, xfrm)


def style_xml(node, style, actual_size=None):
    if not style:
        return
    size = actual_size or style.get("font_size")
    props = (node.findall(".//" + q(A, "rPr")) + node.findall(".//" + q(A, "endParaRPr")) +
             node.findall(".//" + q(A, "defRPr")))
    for prop in props:
        if size:
            prop.set("sz", str(round(size*100)))
        for tag in ("latin", "ea"):
            el = prop.find(q(A, tag))
            if el is None:
                el = ET.SubElement(prop, q(A, tag))
            el.set("typeface", style.get("font", "Aptos"))
        if style.get("color"):
            fill = prop.find(q(A, "solidFill"))
            if fill is None:
                fill = ET.SubElement(prop, q(A, "solidFill"))
            for child in list(fill):
                fill.remove(child)
            ET.SubElement(fill, q(A, "srgbClr"), {"val": style["color"].lstrip("#")})


def remap_layout(parts, spart, layout_part):
    root = read_rels(parts, spart)
    rels = [r for r in root.findall(q(REL, "Relationship")) if r.get("Type") == RT+"/slideLayout"]
    require(len(rels) == 1, f"Slide {spart} does not have exactly one layout relationship")
    rels[0].set("Target", relative_target(spart, layout_part))
    put_rels(parts, spart, root)


def parse_fragment(markup):
    return parse(f'<root xmlns:p="{P}" xmlns:a="{A}" xmlns:r="{R}">'.encode() + markup.encode() + b'</root>')[0]


def add_generated_text(root, name, text, box, size, color):
    tree = root.find(".//" + q(P, "spTree"))
    for node in list(tree):
        if cnv_name(node) == name:
            tree.remove(node)
    ids = [int(c.get("id")) for c in root.findall(".//" + q(P, "cNvPr")) if (c.get("id") or "").isdigit()]
    new_id = max(ids or [1])+1
    tree.append(parse_fragment(text_shape(new_id, name, box, text, size=size, color=color)))
    return new_id


def estimate_lines(text, width_in, font_size):
    capacity = max(1.0, width_in*72/(font_size*.53))
    count = 0
    for raw in str(text).split("\n"):
        weight = sum(2.0 if ord(ch) > 0x2E7F else 1.0 for ch in raw)
        count += max(1, math.ceil(weight/capacity))
    return count


def overflow_check(node, font_size, min_size, allow_reduction):
    box = get_xfrm(node)
    if not box or box[2] <= 0 or box[3] <= 0:
        return {"status": "not_measurable"}
    tx = node.find("./" + q(P, "txBody"))
    if tx is None:
        return {"status": "not_text"}
    texts = ["\n".join("".join(t.text or "" for t in p.findall(".//" + q(A, "t"))).split("\n"))
             for p in tx.findall(q(A, "p"))]
    text = "\n".join(texts)
    if not text:
        return {"status": "empty"}
    attempts = []
    sizes = [font_size-i for i in range(0, int(round(font_size-min_size))+1)] if allow_reduction else [font_size]
    for size in sizes:
        needed = estimate_lines(text, box[2], size)
        available = box[3]*72/(size*1.18)
        attempts.append({"font_size": size, "estimated_lines": needed, "available_lines": round(available, 2)})
        if needed <= available:
            return {"status": "fit" if size == font_size else "reduced",
                    "selected_font_size": size, "attempts": attempts}
    return {"status": "unresolved", "selected_font_size": font_size, "attempts": attempts,
            "message": "Text needs rewrite, larger box, or another layout; no clipping/tiny-font fallback applied"}


def shape_font_size(node, default=18):
    for prop in node.findall(".//" + q(A, "rPr")) + node.findall(".//" + q(A, "defRPr")):
        raw = prop.get("sz")
        if raw and raw.isdigit() and int(raw) > 0:
            return int(raw)/100
    return default


def table_overflow_check(node, slide, shape_id):
    records = []
    widths = [int(x.get("w"))/EMU for x in node.findall(".//" + q(A, "gridCol"))]
    rows = node.findall(".//" + q(A, "tr"))
    for ri, row in enumerate(rows):
        height = int(row.get("h", "0"))/EMU
        for ci, cell in enumerate(row.findall(q(A, "tc"))):
            if ci >= len(widths):
                continue
            texts = ["".join(t.text or "" for t in p.findall(".//" + q(A, "t")))
                     for p in cell.findall(".//" + q(A, "p"))]
            text = "\n".join(texts)
            if not text:
                continue
            size = shape_font_size(cell, 16)
            props = cell.find(q(A, "tcPr"))
            margins = [int(props.get(k, "45720" if k in {"marL", "marR"} else "27432"))/EMU
                       for k in ("marL", "marR", "marT", "marB")] if props is not None else [.05, .05, .03, .03]
            width = max(.01, widths[ci]-margins[0]-margins[1])
            available = max(0, height-margins[2]-margins[3])*72/(size*1.18)
            needed = estimate_lines(text, width, size)
            records.append({"slide": slide, "shape_id": shape_id, "role": "table_cell",
                            "row": ri+1, "column": ci+1, "font_size": size,
                            "estimated_lines": needed, "available_lines": round(available, 2),
                            "status": "fit" if needed <= available else "unresolved"})
    return records


def unsupported_inventory(starting, template):
    """Fail the affected cross-master deck with a precise, portable inventory."""
    parts = zip_parts(starting)
    tparts = zip_parts(template)
    deck = inspect_pptx(starting)
    bad = []

    def add(slide, kind, node=None, **extra):
        rec = {"slide": slide, "kind": kind}
        if node is not None:
            rec.update({"shape_id": cnv_id(node), "name": cnv_name(node)})
        rec.update(extra)
        bad.append(rec)

    for slide in deck["slides"]:
        sn, spart = slide["slide"], slide["part"]
        root = parse(parts[spart])
        tree = root.find(".//" + q(P, "spTree"))
        for feature in ("timing", "transition", "controls"):
            if root.find(q(P, feature)) is not None:
                add(sn, "slide_" + feature, part=spart)
        for node in list(tree):
            local = node.tag.rsplit("}", 1)[-1]
            if local in {"nvGrpSpPr", "grpSpPr"}:
                continue
            if cnv_name(node) in GENERATED:
                add(sn, "reserved_generated_shape_name_collision", node)
            elif local == "sp":
                if node.find(q(P, "txBody")) is None:
                    add(sn, "non_text_autoshape", node)
                if node.find(".//" + q(A, "blip")) is not None:
                    add(sn, "text_shape_with_image_fill", node)
            elif local == "pic":
                blip = node.find(".//" + q(A, "blip"))
                rid = blip.get(q(R, "embed")) if blip is not None else None
                rel = relationship_map(parts, spart).get(rid)
                if not rid or not rel or rel["type"] != RT + "/image" or rel.get("target_mode") == "External":
                    add(sn, "linked_or_missing_picture", node, relationship_id=rid)
            elif local == "graphicFrame":
                gd = node.find(".//" + q(A, "graphicData"))
                uri = gd.get("uri") if gd is not None else None
                if uri != TABLE_URI:
                    kind = "native_table_required"
                    if uri and "chart" in uri:
                        kind = "chart"
                    elif uri and "diagram" in uri:
                        kind = "SmartArt"
                    elif node.find(".//" + q(P, "oleObj")) is not None or (uri and "ole" in uri.lower()):
                        kind = "OLE"
                    add(sn, kind, node, graphic_uri=uri)
                elif node.find(".//" + q(A, "blip")) is not None:
                    add(sn, "table_with_embedded_image", node)
                elif not node.findall(".//" + q(A, "gridCol")) or not node.findall(".//" + q(A, "tr")):
                    add(sn, "malformed_native_table", node)
            elif local == "grpSp":
                add(sn, "group", node)
            else:
                add(sn, "unsupported_shape_" + local, node)
        for rid, rel in relationship_map(parts, spart).items():
            if rel["type"] not in ALLOWED_SLIDE_RELS:
                kind = "unsupported_relationship"
                tail = rel["type"].rsplit("/", 1)[-1]
                if tail in {"chart", "oleObject", "video", "audio", "media", "diagramData", "diagramLayout"}:
                    kind = tail + "_relationship"
                add(sn, kind, relationship_id=rid, relationship_type=rel["type"],
                    target=rel["target"], target_mode=rel.get("target_mode"), part=spart)
            elif rel["type"] == RT + "/hyperlink" and rel.get("target_mode") != "External":
                add(sn, "internal_hyperlink_relationship", relationship_id=rid,
                    relationship_type=rel["type"], target=rel["target"], part=spart)
        npart = slide.get("notes_part")
        if npart:
            nroot = parse(parts[npart])
            for node in nroot.findall(".//" + q(P, "spTree") + "/*"):
                local = node.tag.rsplit("}", 1)[-1]
                if local not in {"nvGrpSpPr", "grpSpPr", "sp"}:
                    add(sn, "unsupported_notes_" + local, node, part=npart)
            for rid, rel in relationship_map(parts, npart).items():
                if rel["type"] not in ALLOWED_NOTES_RELS:
                    add(sn, "unsupported_notes_relationship", relationship_id=rid,
                        relationship_type=rel["type"], target=rel["target"], part=npart)
            if not any(r["type"] == RT + "/notesMaster" for r in relationship_map(tparts, "ppt/presentation.xml").values()):
                add(sn, "template_lacks_notesMaster_for_native_notes", part=npart)
    return bad


def content_type(parts, part):
    root = parse(parts["[Content_Types].xml"])
    for item in root.findall(q(CT, "Override")):
        if item.get("PartName", "").lstrip("/") == part:
            return item.get("ContentType")
    ext = part.rsplit(".", 1)[-1].lower()
    for item in root.findall(q(CT, "Default")):
        if item.get("Extension", "").lower() == ext:
            return item.get("ContentType")
    return "application/octet-stream"


def add_content_override(parts, part, mime):
    root = parse(parts["[Content_Types].xml"])
    for item in root.findall(q(CT, "Override")):
        if item.get("PartName", "").lstrip("/") == part:
            item.set("ContentType", mime)
            break
    else:
        ET.SubElement(root, q(CT, "Override"), {"PartName": "/" + part, "ContentType": mime})
    parts["[Content_Types].xml"] = content_types_xml(root)


def remove_content_override(parts, part):
    root = parse(parts["[Content_Types].xml"])
    for item in list(root.findall(q(CT, "Override"))):
        if item.get("PartName", "").lstrip("/") == part:
            root.remove(item)
    parts["[Content_Types].xml"] = content_types_xml(root)


def add_external_relationship(parts, part, rel_type, target):
    root = read_rels(parts, part)
    used = {r.get("Id") for r in root.findall(q(REL, "Relationship"))}
    n = 1
    while f"rId{n}" in used:
        n += 1
    rid = f"rId{n}"
    ET.SubElement(root, q(REL, "Relationship"), {"Id": rid, "Type": rel_type,
                                                  "Target": target, "TargetMode": "External"})
    put_rels(parts, part, root)
    return rid


def placeholder_match(source_ph, targets):
    stype = source_ph.get("type", "body")
    sidx = source_ph.get("idx")
    compatible = []
    for target in targets:
        tph = target.get("placeholder") or {}
        ttype = tph.get("type", "body")
        groups = ({"title", "ctrTitle"} if stype in {"title", "ctrTitle"} else
                  {"body", "object"} if stype in {"body", "object"} else {stype})
        if ttype in groups:
            compatible.append(target)
    return next((x for x in compatible if (x.get("placeholder") or {}).get("idx") == sidx),
                compatible[0] if compatible else None)


def transform_box(box, transform):
    s, dx, dy = transform["scale"], transform["offset_x_in"], transform["offset_y_in"]
    return [box[0]*s+dx, box[1]*s+dy, box[2]*s, box[3]*s]


def bounded_template_box(box, width, height):
    """Keep inherited geometry on the actual template canvas without scaling text."""
    x, y, w, h = map(float, box)
    x, y = max(0.0, x), max(0.0, y)
    w, h = min(w, max(0.01, width-x)), min(h, max(0.01, height-y))
    return [x, y, w, h]


def cross_master_parts(starting, template, mapping):
    """Build a new deck from the actual template, never from the source master."""
    bad = unsupported_inventory(starting, template)
    if bad:
        raise InventoryError(bad)
    sparts_source = zip_parts(starting)
    parts = zip_parts(template)
    sdeck, tdeck = inspect_pptx(starting), inspect_pptx(template)
    old_slides = slide_parts(parts)
    old_notes = set()
    for old in old_slides:
        for rel in relationship_map(parts, old).values():
            if rel["type"] == RT + "/notesSlide":
                old_notes.add(rel["part"])
    for part in old_slides + sorted(old_notes):
        parts.pop(part, None)
        parts.pop(rels_name(part), None)
        remove_content_override(parts, part)

    pres = parse(parts["ppt/presentation.xml"])
    prels = read_rels(parts, "ppt/presentation.xml")
    for rel in list(prels.findall(q(REL, "Relationship"))):
        if rel.get("Type") == RT + "/slide":
            prels.remove(rel)
    sldlist = pres.find(q(P, "sldIdLst"))
    if sldlist is None:
        sldlist = ET.Element(q(P, "sldIdLst"))
        anchor = pres.find(q(P, "notesMasterIdLst"))
        pres.insert(list(pres).index(anchor)+1 if anchor is not None else 1, sldlist)
    for child in list(sldlist):
        sldlist.remove(child)
    used_rids = {r.get("Id") for r in prels.findall(q(REL, "Relationship"))}
    used_slide_ids = {int(x.get("id")) for x in pres.findall(".//" + q(P, "sldId")) if (x.get("id") or "").isdigit()}
    template_notes_master = next((r["part"] for r in relationship_map(parts, "ppt/presentation.xml").values()
                                  if r["type"] == RT + "/notesMaster"), None)
    sw, sh = sdeck["slide_width_in"], sdeck["slide_height_in"]
    tw, th = tdeck["slide_width_in"], tdeck["slide_height_in"]
    require(sw > 0 and sh > 0 and tw > 0 and th > 0, "Slide sizes must be positive and measurable")
    scale = min(tw/sw, th/sh)
    transform = {"mode": "contain", "scale": scale,
                 "offset_x_in": (tw-sw*scale)/2, "offset_y_in": (th-sh*scale)/2,
                 "source_width_in": sw, "source_height_in": sh,
                 "template_width_in": tw, "template_height_in": th}
    layout_by_name = {x["name"]: x for x in tdeck["layouts"]}
    transplant_records = {}

    for item in sorted(mapping["slides"], key=lambda x: x["slide"]):
        sn = item["slide"]
        source_slide = sdeck["slides"][sn-1]
        source_part = source_slide["part"]
        n = 1
        while f"ppt/slides/adapterSlide{n}.xml" in parts:
            n += 1
        new_spart = f"ppt/slides/adapterSlide{n}.xml"
        source_root = parse(sparts_source[source_part])
        source_tree = source_root.find(".//" + q(P, "spTree"))
        new_root = ET.Element(q(P, "sld"))
        csld = ET.SubElement(new_root, q(P, "cSld"), {"name": source_root.find(q(P, "cSld")).get("name", "")})
        new_tree = ET.SubElement(csld, q(P, "spTree"))
        for base in list(source_tree)[:2]:
            new_tree.append(copy.deepcopy(base))
        parts[new_spart] = xml(new_root)  # establishes relationship part name
        add_relationship(parts, new_spart, RT + "/slideLayout",
                         relative_target(new_spart, layout_by_name[item["layout"]]["part"]))
        rid_map, media_records, placeholder_records = {}, [], []
        source_rels = relationship_map(sparts_source, source_part)

        for old in list(source_tree)[2:]:
            node = copy.deepcopy(old)
            original_box = get_xfrm(node)
            if original_box:
                ensure_xfrm(node, transform_box(original_box, transform))
            if node.tag == q(P, "graphicFrame"):
                for col in node.findall(".//" + q(A, "gridCol")):
                    col.set("w", str(round(int(col.get("w"))*scale)))
                for row in node.findall(".//" + q(A, "tr")):
                    row.set("h", str(round(int(row.get("h"))*scale)))
            ph = node.find(".//" + q(P, "ph"))
            if ph is not None:
                before = dict(ph.attrib)
                match = placeholder_match(ph, layout_by_name[item["layout"]].get("placeholders", []))
                if match is None:
                    # No compatible real target placeholder: retain explicit geometry.
                    for parent in node.iter():
                        if ph in list(parent):
                            parent.remove(ph)
                            break
                    if original_box:
                        ensure_xfrm(node, transform_box(original_box, transform))
                    placeholder_records.append({"shape_id": cnv_id(node), "source": before,
                                                "target": None, "action": "detached_explicit_geometry"})
                else:
                    tph = dict(match.get("placeholder") or {})
                    ph.attrib.clear()
                    ph.attrib.update(tph)
                    action = "remapped"
                    if item.get("inherit_placeholder_geometry", True) and match.get("bbox"):
                        effective_box = bounded_template_box(match["bbox"], tw, th)
                        ensure_xfrm(node, effective_box)
                        action += "+template_geometry"
                    placeholder_records.append({"shape_id": cnv_id(node), "source": before,
                                                "target": tph, "action": action})
            for el in node.iter():
                if el.tag == q(A, "blip"):
                    old_rid = el.get(q(R, "embed"))
                    if old_rid and old_rid in source_rels:
                        rel = source_rels[old_rid]
                        if old_rid not in rid_map:
                            data = sparts_source[rel["part"]]
                            ext = rel["part"].rsplit(".", 1)[-1].lower()
                            index = len(media_records)+1
                            media_part = f"ppt/media/adapter-slide{sn}-image{index}.{ext}"
                            while media_part in parts:
                                index += 1
                                media_part = f"ppt/media/adapter-slide{sn}-image{index}.{ext}"
                            parts[media_part] = data
                            add_content_override(parts, media_part, content_type(sparts_source, rel["part"]))
                            rid_map[old_rid] = add_relationship(parts, new_spart, RT + "/image",
                                                                relative_target(new_spart, media_part))
                            media_records.append({"source_part": rel["part"], "output_part": media_part,
                                                  "sha256": hashlib.sha256(data).hexdigest(),
                                                  "source_relationship": old_rid,
                                                  "output_relationship": rid_map[old_rid]})
                for attr in list(el.attrib):
                    if attr.startswith("{"+R+"}") and el.get(attr) in source_rels:
                        old_rid = el.get(attr)
                        rel = source_rels[old_rid]
                        if rel["type"] == RT + "/hyperlink":
                            if old_rid not in rid_map:
                                rid_map[old_rid] = add_external_relationship(parts, new_spart, rel["type"], rel["target"])
                            el.set(attr, rid_map[old_rid])
                        elif old_rid in rid_map:
                            el.set(attr, rid_map[old_rid])
            new_tree.append(node)
        override = ET.SubElement(new_root, q(P, "clrMapOvr"))
        ET.SubElement(override, q(A, "masterClrMapping"))
        parts[new_spart] = xml(new_root)
        add_content_override(parts, new_spart,
                             "application/vnd.openxmlformats-officedocument.presentationml.slide+xml")

        notes_record = None
        if source_slide.get("notes_part"):
            old_npart = source_slide["notes_part"]
            new_npart = new_spart.replace("ppt/slides/", "ppt/notesSlides/").replace(".xml", "-notes.xml")
            parts[new_npart] = sparts_source[old_npart]  # native notes XML is byte-identical
            nrels = read_rels(sparts_source, old_npart)
            for rel in list(nrels.findall(q(REL, "Relationship"))):
                if rel.get("Type") == RT + "/slide":
                    rel.set("Target", relative_target(new_npart, new_spart))
                elif rel.get("Type") == RT + "/notesMaster":
                    rel.set("Target", relative_target(new_npart, template_notes_master))
            parts[rels_name(new_npart)] = xml(nrels)
            add_content_override(parts, new_npart,
                                 "application/vnd.openxmlformats-officedocument.presentationml.notesSlide+xml")
            add_relationship(parts, new_spart, RT + "/notesSlide", relative_target(new_spart, new_npart))
            notes_record = {"source_part": old_npart, "output_part": new_npart,
                            "xml_sha256": hashlib.sha256(sparts_source[old_npart]).hexdigest(),
                            "notes_master_part": template_notes_master}
        rid = 1
        while f"rId{rid}" in used_rids:
            rid += 1
        prid = f"rId{rid}"
        used_rids.add(prid)
        ET.SubElement(prels, q(REL, "Relationship"), {"Id": prid, "Type": RT + "/slide",
                                                       "Target": relative_target("ppt/presentation.xml", new_spart)})
        slide_id = max(used_slide_ids or {255})+1
        used_slide_ids.add(slide_id)
        ET.SubElement(sldlist, q(P, "sldId"), {"id": str(slide_id), q(R, "id"): prid})
        transplant_records[sn] = {"source_slide_part": source_part, "output_slide_part": new_spart,
                                  "slide_size_transform": transform, "placeholders": placeholder_records,
                                  "media": media_records, "notes": notes_record,
                                  "layout_part": layout_by_name[item["layout"]]["part"],
                                  "master_part": layout_by_name[item["layout"]]["master_part"]}
    parts["ppt/presentation.xml"] = xml(pres)
    put_rels(parts, "ppt/presentation.xml", prels)
    return parts, transplant_records


def apply_ooxml(starting, template, mapping, output):
    cross = is_cross_master(inspect_pptx(starting), inspect_pptx(template))
    if cross:
        parts, transplants = cross_master_parts(starting, template, mapping)
    else:
        parts, transplants = zip_parts(starting), {}
    tdeck = inspect_pptx(template)
    layout_by_name = {x["name"]: x for x in tdeck["layouts"]}
    sparts = slide_parts(parts)
    records, overflow_records = [], []
    footer = mapping.get("footer", {})
    global_overflow = mapping.get("text_overflow", {})
    for item in mapping["slides"]:
        sn = item["slide"]
        spart = sparts[sn-1]
        layout = layout_by_name[item["layout"]]
        remap_layout(parts, spart, layout["part"])
        root = parse(parts[spart])
        tree = root.find(".//" + q(P, "spTree"))
        rec = {"slide": sn, "layout": item["layout"], "layout_part": layout["part"],
               "master_part": layout["master_part"], "adaptation_mode": "cross_master" if cross else "same_master",
               "styled_shapes": [], "fitted_figures": [], "placeholder_geometry": []}
        if cross:
            rec["transplant"] = transplants[sn]
        target_ph = {}
        for ph in layout.get("placeholders", []):
            p = ph.get("placeholder") or {}
            typ = p.get("type", "body")
            if ph.get("bbox") and typ not in target_ph:
                target_ph[typ] = ph["bbox"]
        source_placeholder_roles = {}
        if cross:
            for phrec in transplants[sn]["placeholders"]:
                source_type = (phrec.get("source") or {}).get("type", "body")
                if source_type in {"title", "ctrTitle"}:
                    source_placeholder_roles[phrec["shape_id"]] = "title"
                elif source_type in {"body", "object"}:
                    source_placeholder_roles[phrec["shape_id"]] = "body"
        for node in list(tree):
            role = shape_role(node)
            if cross and role == "other":
                role = source_placeholder_roles.get(cnv_id(node), role)
            style = item.get(role+"_style", {}) if role in {"title", "body"} else {}
            if style:
                style_xml(node, style)
                rec["styled_shapes"].append({"shape_id": cnv_id(node), "role": role,
                                             "font_size": style.get("font_size")})
            if not cross and item.get("inherit_placeholder_geometry", True):
                ph = node.find(".//" + q(P, "ph"))
                typ = ph.get("type", "body") if ph is not None else None
                if typ in target_ph:
                    set_xfrm(node, target_ph[typ])
                    rec["placeholder_geometry"].append({"shape_id": cnv_id(node), "bbox": target_ph[typ]})
            if node.tag == q(P, "pic") and item.get("fit_figures", True):
                box = get_xfrm(node)
                blip = node.find(".//" + q(A, "blip"))
                rid = blip.get(q(R, "embed")) if blip is not None else None
                rels = relationship_map(parts, spart)
                if box and rid in rels:
                    data = parts[rels[rid]["part"]]
                    fitted = contain_bbox(image_dimensions(data), box)
                    set_xfrm(node, fitted)
                    rec["fitted_figures"].append({"shape_id": cnv_id(node), "bbox": fitted})
            if global_overflow.get("enabled", True):
                if node.tag == q(P, "graphicFrame"):
                    gd = node.find(".//" + q(A, "graphicData"))
                    if gd is not None and gd.get("uri") == TABLE_URI:
                        overflow_records.extend(table_overflow_check(node, sn, cnv_id(node)))
                elif node.tag == q(P, "sp"):
                    default = 28 if role == "title" else shape_font_size(node, 18)
                    size = style.get("font_size", default) if style else default
                    minimum = style.get("min_font_size", global_overflow.get("min_font_size", 16)) if style else global_overflow.get("min_font_size", 16)
                    check = overflow_check(node, size, minimum,
                                           global_overflow.get("allow_reduction", True) and role == "body")
                    check.update({"slide": sn, "shape_id": cnv_id(node), "role": role})
                    if check["status"] == "reduced":
                        style_xml(node, style or {"font": "Aptos"}, check["selected_font_size"])
                    overflow_records.append(check)
        if footer.get("text"):
            add_generated_text(root, "adapter-footer", footer["text"],
                               [0.65, tdeck["slide_height_in"]-.72, tdeck["slide_width_in"]-2.0, .22],
                               footer.get("font_size", 9), footer.get("color", "667788"))
        if footer.get("include_page_numbers", True):
            add_generated_text(root, "adapter-page-number", str(sn),
                               [tdeck["slide_width_in"]-.85, tdeck["slide_height_in"]-.72, .3, .22],
                               footer.get("font_size", 9), footer.get("color", "667788"))
        parts[spart] = xml(root)
        records.append(rec)
    unresolved = [x for x in overflow_records if x["status"] in {"unresolved", "not_measurable"}]
    require(not unresolved, "Unresolved or unmeasurable text overflow; no tiny-font or clipping fallback applied: " +
            ", ".join(f"slide {x['slide']} shape {x['shape_id']}" for x in unresolved))
    save_parts(output, parts)
    return records, overflow_records


def apply_python_pptx(starting, template, mapping, output):
    """Same-master native editing; cross-master uses the safe OOXML transplant."""
    require(not is_cross_master(inspect_pptx(starting), inspect_pptx(template)),
            "python-pptx native-edit backend is same-master only; use OOXML cross-master transplant")
    from pptx import Presentation
    from pptx.util import Inches, Pt
    from pptx.dml.color import RGBColor
    prs = Presentation(str(starting))
    records = []
    for item in mapping["slides"]:
        slide = prs.slides[item["slide"]-1]
        rec = {"slide": item["slide"], "layout": item["layout"], "styled_shapes": [], "fitted_figures": []}
        for shape in slide.shapes:
            role = "other"
            if shape.is_placeholder:
                typ = str(shape.placeholder_format.type)
                if "TITLE" in typ:
                    role = "title"
                elif "BODY" in typ or "OBJECT" in typ:
                    role = "body"
            if "title" in shape.name.lower():
                role = "title"
            elif "body" in shape.name.lower():
                role = "body"
            style = item.get(role+"_style", {}) if role in {"title", "body"} else {}
            if style and shape.has_text_frame:
                for p in shape.text_frame.paragraphs:
                    for run in p.runs:
                        run.font.name = style.get("font", "Aptos")
                        run.font.size = Pt(style.get("font_size", 18))
                        if style.get("color"):
                            run.font.color.rgb = RGBColor.from_string(style["color"].lstrip("#"))
                rec["styled_shapes"].append({"shape_id": shape.shape_id, "role": role})
            if shape.shape_type == 13 and item.get("fit_figures", True):
                box = [shape.left/EMU, shape.top/EMU, shape.width/EMU, shape.height/EMU]
                fitted = contain_bbox(image_dimensions(shape.image.blob), box)
                shape.left, shape.top, shape.width, shape.height = [Inches(v) for v in fitted]
                rec["fitted_figures"].append({"shape_id": shape.shape_id, "bbox": fitted})
        records.append(rec)
    prs.save(str(output))
    return apply_ooxml(output, template, mapping, output)


def scientific_snapshot(deck):
    result = []
    for slide in deck["slides"]:
        shapes = [{"shape_id": s["shape_id"], "name": s["name"], "type": s["type"], "text": s["text"]}
                  for s in slide["shapes"] if s["name"] not in GENERATED]
        pictures = [{"shape_id": s["shape_id"], "name": s["name"], "sha256": s.get("image_sha256")}
                    for s in slide["shapes"] if s["type"] == "picture" and s["name"] not in GENERATED]
        result.append({"slide": slide["slide"], "shapes": shapes, "pictures": pictures,
                       "notes": slide.get("notes"), "notes_part_present": bool(slide.get("notes_part")),
                       "notes_xml_sha256": slide.get("notes_xml_sha256")})
    return result


def collect_output_overflow(parts, mapping):
    sparts = slide_parts(parts)
    records = []
    settings = mapping.get("text_overflow", {})
    if not settings.get("enabled", True):
        return records
    for item in mapping["slides"]:
        root = parse(parts[sparts[item["slide"]-1]])
        for node in root.find(".//" + q(P, "spTree")):
            role = shape_role(node)
            if node.tag == q(P, "graphicFrame"):
                gd = node.find(".//" + q(A, "graphicData"))
                if gd is not None and gd.get("uri") == TABLE_URI:
                    records.extend(table_overflow_check(node, item["slide"], cnv_id(node)))
                continue
            if node.tag != q(P, "sp"):
                continue
            style = item.get(role+"_style", {}) if role in {"title", "body"} else {}
            size = style.get("font_size", 28 if role == "title" else shape_font_size(node, 18))
            minimum = style.get("min_font_size", settings.get("min_font_size", 16))
            check = overflow_check(node, size, minimum, False)
            check.update({"slide": item["slide"], "shape_id": cnv_id(node), "role": role})
            records.append(check)
    return records


def validate_adaptation(starting, template, mapping, output, report, render_dir=None):
    base, tdeck, adapted = inspect_pptx(starting), inspect_pptx(template), inspect_pptx(output)
    cross = is_cross_master(base, tdeck)
    errors = []
    if base["slide_count"] != adapted["slide_count"]:
        errors.append("Slide count changed")
    btext, atext = scientific_snapshot(base), scientific_snapshot(adapted)
    for b, a in zip(btext, atext):
        if b["shapes"] != a["shapes"]:
            errors.append(f"Slide {b['slide']} scientific text/object IDs/types/order changed during template adaptation")
        if b["pictures"] != a["pictures"]:
            errors.append(f"Slide {b['slide']} original image bytes or picture identity changed")
        if b["notes"] != a["notes"] or b["notes_part_present"] != a["notes_part_present"]:
            errors.append(f"Slide {b['slide']} native speaker notes changed")
        if cross and b["notes_part_present"] and b["notes_xml_sha256"] != a["notes_xml_sha256"]:
            errors.append(f"Slide {b['slide']} cross-master native notes XML is not byte-identical")
    expected_signature = signature(tdeck)
    if signature(adapted) != expected_signature:
        errors.append("Output master/layout/theme parts are not exactly those of the actual template")
    if not cross and signature(base) != signature(adapted):
        errors.append("Same-master adaptation changed source master/layout/theme parts")
    if (adapted["slide_width_in"], adapted["slide_height_in"]) != (tdeck["slide_width_in"], tdeck["slide_height_in"]):
        errors.append("Output slide size/aspect ratio does not equal the actual template")
    layout_names = {x["name"]: x for x in tdeck["layouts"]}
    master_parts = {x["part"] for x in adapted["masters"]}
    w, h = adapted["slide_width_in"], adapted["slide_height_in"]
    usage = []
    for item in mapping["slides"]:
        if item["slide"] > len(adapted["slides"]):
            errors.append(f"Slide {item['slide']} is missing from final output")
            continue
        slide = adapted["slides"][item["slide"]-1]
        layout = layout_names[item["layout"]]
        if slide["layout_part"] != layout["part"]:
            errors.append(f"Slide {item['slide']} does not use mapped real template layout")
        if layout["master_part"] not in master_parts or layout["part"] not in adapted["parts"]:
            errors.append(f"Slide {item['slide']} layout/master inheritance is not present in output")
        usage.append({"slide": item["slide"], "layout_part": slide["layout_part"],
                      "master_part": layout["master_part"],
                      "theme_part": next((m.get("theme_part") for m in adapted["masters"]
                                          if m["part"] == layout["master_part"]), None)})
        if usage[-1]["theme_part"] not in {x["part"] for x in tdeck["themes"]}:
            errors.append(f"Slide {item['slide']} selected layout master has no actual template theme relationship")
        names = {s["name"]: s for s in slide["shapes"]}
        footer = mapping.get("footer", {})
        if footer.get("text") and names.get("adapter-footer", {}).get("text") != footer["text"]:
            errors.append(f"Slide {item['slide']} footer missing or inconsistent")
        if footer.get("include_page_numbers", True) and names.get("adapter-page-number", {}).get("text") != str(item["slide"]):
            errors.append(f"Slide {item['slide']} page number missing or inconsistent")
        for shape in slide["shapes"]:
            b = shape.get("bbox")
            if b:
                x, y, bw, bh = b
                if min(bw, bh) <= 0 or x < -.01 or y < -.01 or x+bw > w+.02 or y+bh > h+.02:
                    errors.append(f"Slide {item['slide']} shape {shape['shape_id']} out of bounds")
                if shape["type"] == "picture" and shape.get("native_size") and bw > 0 and bh > 0:
                    native = shape["native_size"][0]/shape["native_size"][1]
                    if abs(bw/bh-native)/native > .025:
                        errors.append(f"Slide {item['slide']} picture {shape['shape_id']} aspect distortion")
        generated = [s for s in slide["shapes"] if s["name"] in GENERATED and s.get("bbox")]
        ordinary = [s for s in slide["shapes"] if s["name"] not in GENERATED and s.get("bbox")]
        for foot in generated:
            fx, fy, fw, fh = foot["bbox"]
            for other in ordinary:
                ox, oy, ow, oh = other["bbox"]
                overlap = max(0, min(fx+fw, ox+ow)-max(fx, ox)) * max(0, min(fy+fh, oy+oh)-max(fy, oy))
                if overlap > .005:
                    errors.append(f"Slide {item['slide']} generated footer/page number overlaps shape {other['shape_id']}")
    overflow = collect_output_overflow(zip_parts(output), mapping) if base["slide_count"] == adapted["slide_count"] else []
    unresolved = [x for x in overflow if x["status"] in {"unresolved", "not_measurable"}]
    if unresolved:
        errors.append("Final output has unresolved or unmeasurable text overflow: " +
                      ", ".join(f"slide {x['slide']} shape {x['shape_id']}" for x in unresolved))
    render_record = {"status": "not_requested"}
    if render_dir:
        render_record = render_pptx(output, Path(render_dir))
        if render_record.get("status") != "rendered" or len(render_record.get("pages", [])) != base["slide_count"]:
            errors.append("Not every output slide was rendered")
    evidence = [{"slide": x["slide"], "evidence": x["evidence"]} for x in mapping["slides"]]
    result = {"all_pass": not errors, "adaptation_mode": "cross_master" if cross else "same_master",
              "base_sha256": base["sha256"], "template_sha256": tdeck["sha256"],
              "output_sha256": adapted["sha256"], "slide_count": adapted["slide_count"],
              "errors": errors, "scientific_text_and_notes_preserved":
                  all(b["shapes"] == a["shapes"] and b["notes"] == a["notes"] for b, a in zip(btext, atext)),
              "original_image_bytes_preserved": all(b["pictures"] == a["pictures"] for b, a in zip(btext, atext)),
              "template_master_layout_theme_preserved": signature(adapted) == expected_signature,
              "template_usage": usage, "evidence_map": evidence, "evidence_mapping_complete": len(evidence) == base["slide_count"],
              "final_overflow": overflow, "render": render_record,
              "scientific_accuracy": "not_certified_by_technical_validation"}
    write_json(report, result)
    require(not errors, "Template adaptation validation failed; see " + str(report))
    return result


# Dynamic output_contract support: field-list, mapping, and JSON-Schema-like forms.
def contract_role(field):
    explicit = field.get("role", field.get("source"))
    if isinstance(explicit, str) and explicit:
        return explicit.lower().replace("-", "_")
    name = re.sub(r"[^a-z0-9]", "", field["name"].lower())
    aliases = {"caseid": "case_id", "identifier": "case_id", "status": "status", "runstate": "status",
               "deck": "pptx", "pptx": "pptx", "artifact": "pptx", "outputdeck": "pptx", "deckfile": "pptx",
               "validation": "validation", "validationreport": "validation", "evidence": "evidence",
               "evidencemap": "evidence", "changes": "changes", "changerecord": "changes",
               "resolvedmap": "resolved_map", "errors": "errors", "issues": "errors",
               "uncertainty": "uncertainty", "limitations": "uncertainty", "sources": "sources",
               "provenance": "sources", "artifacts": "artifacts", "backend": "backend", "pdf": "pdf",
               "preview": "pdf", "contractvalidation": "contract_validation", "allpass": "all_pass"}
    return aliases.get(name, "unknown")


def normalize_contract(raw):
    require(isinstance(raw, dict), "output_contract must be an object")
    container = raw.get("fields", raw.get("required_fields", raw.get("properties")))
    required = set(raw.get("required", [])) if isinstance(raw.get("required"), list) else set()
    fields = []
    if isinstance(container, list):
        for item in container:
            if isinstance(item, str):
                fields.append({"name": item, "required": True})
            else:
                require(isinstance(item, dict) and isinstance(item.get("name"), str),
                        "Each output_contract field needs a string name")
                spec = copy.deepcopy(item)
                spec.setdefault("required", True)
                fields.append(spec)
    elif isinstance(container, dict):
        for name, item in container.items():
            spec = copy.deepcopy(item) if isinstance(item, dict) else {"type": item}
            spec["name"] = name
            spec.setdefault("required", name in required or container is raw.get("required_fields"))
            fields.append(spec)
    else:
        reserved = {"artifacts", "required", "description", "version"}
        for name, item in raw.items():
            if name not in reserved:
                spec = copy.deepcopy(item) if isinstance(item, dict) else {"type": item}
                fields.append({**spec, "name": name, "required": spec.get("required", True)})
    require(fields and len({x["name"] for x in fields}) == len(fields),
            "output_contract must contain uniquely named fields")
    return fields


def portable_path(raw, label):
    require(isinstance(raw, str) and raw.strip(), f"{label} must be a nonempty relative path")
    value = raw.replace("\\", "/")
    path = PurePosixPath(value)
    require(not path.is_absolute() and ".." not in path.parts and not value.startswith("/"),
            f"{label} must be portable and remain below output directory")
    return path.as_posix()


def field_path(fields, role, default):
    for field in fields:
        if contract_role(field) == role:
            for key in ("path", "output_path", "relative_path", "file_name"):
                if key in field:
                    return portable_path(field[key], field["name"] + "." + key)
    return default


def contract_type_matches(value, expected):
    if expected in (None, "", "any", "null") or value is None:
        return True
    types = expected if isinstance(expected, list) else [expected]
    for item in types:
        name = str(item).lower()
        if name in {"string", "str", "path", "uri"} and isinstance(value, str):
            return True
        if name in {"object", "dict", "json"} and isinstance(value, dict):
            return True
        if name in {"array", "list"} and isinstance(value, list):
            return True
        if name in {"boolean", "bool"} and isinstance(value, bool):
            return True
        if name in {"number", "integer", "float"} and isinstance(value, (int, float)) and not isinstance(value, bool):
            return True
    return False


def populate_contract(result, fields, values, out):
    artifact_roles = {"pptx", "validation", "evidence", "changes", "resolved_map", "pdf"}
    for field in fields:
        name, role = field["name"], contract_role(field)
        value = copy.deepcopy(values.get(role))
        if role in artifact_roles and isinstance(value, str):
            target = out/value
            if field.get("type") in {"object", "dict"}:
                value = {"path": value, "sha256": sha256(target) if target.is_file() else None}
        result[name] = value
    result["case_id"] = values.get("case_id")
    result["status"] = values.get("status")


def validate_contract(result, fields, out):
    errors, references = [], {}
    for field in fields:
        name, role = field["name"], contract_role(field)
        if name not in result:
            errors.append({"field": name, "error": "dynamic contract field omitted"})
            continue
        value = result[name]
        if role != "contract_validation" and field.get("required", False) and value is None:
            errors.append({"field": name, "error": "required field is null or unsupported"})
        if not contract_type_matches(value, field.get("type")):
            errors.append({"field": name, "error": f"value does not match declared type {field.get('type')!r}"})
        if role in {"pptx", "validation", "evidence", "changes", "resolved_map", "pdf"} and value is not None:
            raw = value.get("path") if isinstance(value, dict) else value
            try:
                rel = portable_path(raw, name)
                target = out/rel
                exists = target.is_file()
                references[name] = {"path": rel, "exists": exists,
                                    "sha256": sha256(target) if exists else None}
                if not exists:
                    errors.append({"field": name, "error": "artifact reference does not resolve to a file"})
            except (ToolError, OSError) as exc:
                errors.append({"field": name, "error": str(exc)})
    return {"all_pass": not errors, "checked_field_count": len(fields), "errors": errors, "references": references}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("inspect")
    p.add_argument("--deck", required=True)
    p.add_argument("--report", required=True)
    p = sub.add_parser("apply")
    p.add_argument("--template", required=True)
    p.add_argument("--starting-deck", required=True)
    p.add_argument("--map", dest="mapping", required=True)
    p.add_argument("--output-dir", required=True)
    p.add_argument("--backend", choices=["auto", "python-pptx", "ooxml"], default="auto")
    p.add_argument("--render", action="store_true")
    p.add_argument("--output-name", help="Portable relative PPTX name, including nested directories")
    p.add_argument("--case", help="case.json supplying exact case_id and current output_contract")
    p = sub.add_parser("validate")
    p.add_argument("--template", required=True)
    p.add_argument("--starting-deck", required=True)
    p.add_argument("--map", dest="mapping", required=True)
    p.add_argument("--output", required=True)
    p.add_argument("--report", required=True)
    p.add_argument("--render-dir")
    args = parser.parse_args(argv)
    out = Path(getattr(args, "output_dir", args.report if hasattr(args, "report") else "."))
    if out.suffix:
        out = out.parent
    mapping, fields = {}, []
    known_case_id = None
    failure_artifacts = {}
    try:
        if args.command == "inspect":
            write_json(args.report, inspect_pptx(args.deck))
            return 0
        if args.command == "apply":
            out.mkdir(parents=True, exist_ok=True)
            if args.case:
                case = load_json(args.case)
                known_case_id = case.get("case_id")
                require(known_case_id is not None, "case.json is missing exact case_id")
                raw_contract = case.get("output_contract")
                if raw_contract is None and isinstance(case.get("task"), dict):
                    raw_contract = case["task"].get("output_contract")
                fields = normalize_contract(raw_contract)
        mapping = load_json(args.mapping)
        map_case_id = mapping.get("case_id")
        if known_case_id is None:
            known_case_id = map_case_id
        elif map_case_id is not None:
            require(map_case_id == known_case_id, "template_map.case_id differs from case.json case_id")
        if args.command == "apply":
            initial = {"status": "in_progress", "case_id": known_case_id, "artifacts": {}, "sources": [],
                       "changes": None, "uncertainty": ["Adaptation not complete"], "errors": []}
            populate_contract(initial, fields, {"case_id": known_case_id, "status": "in_progress", "errors": []}, out)
            write_json(out/"result.json", initial)
        sdeck, tdeck = validate_map(mapping, Path(args.starting_deck), Path(args.template))
        if args.command == "validate":
            validate_adaptation(Path(args.starting_deck), Path(args.template), mapping,
                                Path(args.output), Path(args.report), args.render_dir)
            return 0
        pptx_rel = portable_path(args.output_name, "--output-name") if args.output_name else field_path(fields, "pptx", "adapted-deck.pptx")
        require(PurePosixPath(pptx_rel).suffix.lower() == ".pptx", "Output PPTX name must end in .pptx")
        validation_rel = field_path(fields, "validation", "validation.json")
        evidence_rel = field_path(fields, "evidence", "evidence_map.json")
        changes_rel = field_path(fields, "changes", "change_record.json")
        resolved_rel = field_path(fields, "resolved_map", "template_map.resolved.json")
        pdf_rel = field_path(fields, "pdf", "rendered/preview.pdf")
        target = out/pptx_rel
        require(target.resolve() not in {Path(args.starting_deck).resolve(), Path(args.template).resolve()},
                "Refusing to overwrite starting deck or template")
        require(not target.exists(), f"Output already exists: {target}")
        cross = is_cross_master(sdeck, tdeck)
        require(not (cross and args.backend == "python-pptx"),
                "Explicit python-pptx backend supports same-master editing only; use --backend ooxml/auto for cross-master")
        backend = backend_name(args.backend)
        if cross:
            # Template-based relationship-safe OOXML cloning is the tested path;
            # auto never routes real cross-master work through private pptx clones.
            records, overflow = apply_ooxml(Path(args.starting_deck), Path(args.template), mapping, target)
            backend = "ooxml-cross-master" if args.backend == "auto" else "ooxml"
        elif backend == "python-pptx":
            records, overflow = apply_python_pptx(Path(args.starting_deck), Path(args.template), mapping, target)
        else:
            records, overflow = apply_ooxml(Path(args.starting_deck), Path(args.template), mapping, target)
        resolved = {**mapping, "adaptation_mode": "cross_master" if cross else "same_master",
                    "resolved_slides": records, "text_overflow": overflow,
                    "template_inspection": {k: v for k, v in tdeck.items() if k != "parts"},
                    "builder_backend": backend}
        write_json(out/resolved_rel, resolved)
        write_json(out/evidence_rel, {"slides": [{"slide": x["slide"], "evidence": x["evidence"]}
                                                   for x in mapping["slides"]]})
        changes = {"version": 1, "operation": "cross_master_native_transplant" if cross else "same_master_layout_and_typography",
                   "base_sha256": sdeck["sha256"], "template_sha256": tdeck["sha256"],
                   "output_sha256": sha256(target), "slide_records": records,
                   "scientific_text_changed": False, "speaker_notes_changed": False, "image_bytes_changed": False,
                   "tool_versions": package_version(), "backend": backend}
        write_json(out/changes_rel, changes)
        # Rendering is part of validation of the actual final nested/renamed PPTX.
        render_dir = out/"rendered" if args.render else None
        validation = validate_adaptation(Path(args.starting_deck), Path(args.template), mapping, target,
                                         out/validation_rel, render_dir)
        if args.render and pdf_rel != "rendered/preview.pdf":
            require(pdf_rel.startswith("rendered/"), "Custom PDF contract path must be under rendered/; no unsafe post-render copy")
            # Rename before the final artifact reference/hash check, then revalidate
            # the unchanged PPTX and existing complete page set.
            (out/pdf_rel).parent.mkdir(parents=True, exist_ok=True)
            os.replace(out/"rendered/preview.pdf", out/pdf_rel)
            validation["render"]["pdf"] = pdf_rel
            write_json(out/validation_rel, validation)
        artifacts = {"pptx": pptx_rel, "resolved_template_map": resolved_rel,
                     "evidence_map": evidence_rel, "change_record": changes_rel, "validation": validation_rel}
        if args.render:
            artifacts.update({"pdf": pdf_rel, "png_directory": "rendered"})
        sources = [{"role": "starting_deck", "name": Path(args.starting_deck).name, "sha256": sdeck["sha256"]},
                   {"role": "template", "name": Path(args.template).name, "sha256": tdeck["sha256"]}]
        values = {"case_id": known_case_id, "status": "success", "pptx": pptx_rel,
                  "resolved_map": resolved_rel, "evidence": evidence_rel, "changes": changes_rel,
                  "validation": validation_rel, "pdf": pdf_rel if args.render else None,
                  "sources": sources, "artifacts": artifacts, "errors": [], "backend": backend,
                  "all_pass": validation["all_pass"],
                  "uncertainty": ["Text overflow is estimated; every emitted render still requires visual review",
                                  "Technical checks do not certify scientific content"]}
        result = {"status": "success", "case_id": known_case_id, "artifacts": artifacts,
                  "sources": sources, "evidence": evidence_rel, "changes": changes_rel,
                  "uncertainty": values["uncertainty"], "errors": [], "backend": backend,
                  "versions": package_version()}
        populate_contract(result, fields, values, out)
        if fields:
            cv = validate_contract(result, fields, out)
            write_json(out/"contract_validation.json", cv)
            for field in fields:
                if contract_role(field) == "contract_validation":
                    result[field["name"]] = cv
            if not cv["all_pass"]:
                result["status"] = "partial"
                for field in fields:
                    if contract_role(field) == "status":
                        result[field["name"]] = "partial"
                result["errors"].append("Current output_contract is not fully satisfied; see contract_validation.json")
                for field in fields:
                    if contract_role(field) == "errors":
                        result[field["name"]] = result["errors"]
        write_json(out/"result.json", result)
        for value in artifacts.values():
            require((out/value).exists(), f"result.json references missing artifact {value}")
        return 0 if result["status"] == "success" else 2
    except ToolError as exc:
        if args.command == "apply":
            try:
                if isinstance(exc, InventoryError):
                    inventory = {"base_sha256": sha256(args.starting_deck), "unsupported": exc.inventory,
                                 "action": "No output PPTX emitted; simple-native slides remain supported independently"}
                    write_json(out/"unsupported_inventory.json", inventory)
                    failure_artifacts["unsupported_inventory"] = "unsupported_inventory.json"
                errors = [str(exc)]
                result = {"status": "failed", "case_id": known_case_id, "artifacts": failure_artifacts,
                          "sources": [], "evidence": None, "changes": None, "uncertainty": [], "errors": errors}
                populate_contract(result, fields, {"case_id": known_case_id, "status": "failed", "errors": errors,
                                                   "artifacts": failure_artifacts}, out)
                if fields:
                    cv = validate_contract(result, fields, out)
                    write_json(out/"contract_validation.json", cv)
                    for field in fields:
                        if contract_role(field) == "contract_validation":
                            result[field["name"]] = cv
                write_json(out/"result.json", result)
            except Exception:
                pass
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        if args.command == "apply":
            try:
                errors = [f"{type(exc).__name__}: {exc}"]
                result = {"status": "failed", "case_id": known_case_id, "artifacts": failure_artifacts,
                          "sources": [], "evidence": None, "changes": None,
                          "uncertainty": ["Unexpected execution failure"], "errors": errors}
                populate_contract(result, fields, {"case_id": known_case_id, "status": "failed", "errors": errors,
                                                   "artifacts": failure_artifacts}, out)
                write_json(out/"result.json", result)
            except Exception:
                pass
        print(f"UNEXPECTED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
