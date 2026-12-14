#!/usr/bin/env python3
"""Scoped, versioned PowerPoint change-set editor with diff and rollback.

Exit 0: success; 2: expected target/precondition/preservation/render failure;
3: unexpected execution failure. No operation overwrites the input deck.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
import xml.etree.ElementTree as ET

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from pptx_ooxml import (P, A, R, REL, CT, RT, EMU, ToolError, require, sha256,
                        load_json, write_json, zip_parts, save_parts, parse, xml,
                        q, read_rels, put_rels, relationship_map, resolve_target,
                        relative_target, inspect_pptx, render_pptx, image_dimensions,
                        contain_bbox, text_shape, picture_shape, content_types_xml,
                        package_version, canonical_xml_hash)

OPS = {"replace_text", "insert_text", "move_resize", "delete_shape",
       "insert_figure", "replace_figure", "add_notes"}


def backend_name(requested):
    try:
        import pptx  # noqa: F401
        available = True
    except ImportError:
        available = False
    if requested == "python-pptx":
        require(available, "python-pptx was requested but is unavailable")
    if requested == "ooxml":
        return "ooxml"
    return "python-pptx" if available else "ooxml-fallback"


def validate_change_set(change, base):
    require(change.get("schema_version") == "1.0", "change_set.schema_version must be '1.0'")
    require(re.fullmatch(r"[0-9a-f]{64}", change.get("base_sha256", "")),
            "change_set.base_sha256 must be lowercase SHA-256")
    require(sha256(base) == change["base_sha256"],
            "Base deck hash differs from change_set; refusing stale edit")
    ops = change.get("operations")
    require(isinstance(ops, list) and ops, "change_set.operations must be nonempty")
    seen = set()
    for i, op in enumerate(ops, 1):
        require(isinstance(op, dict), f"Operation {i} must be an object")
        oid = op.get("id")
        require(isinstance(oid, str) and oid and oid not in seen,
                f"Operation {i} needs a unique nonempty id")
        seen.add(oid)
        require(op.get("op") in OPS, f"Operation {oid} has unsupported op {op.get('op')}")
        require(isinstance(op.get("slide"), int) and op["slide"] >= 1,
                f"Operation {oid} needs a 1-based slide number")
        if op["op"] in {"replace_text", "move_resize", "delete_shape", "replace_figure"}:
            require(isinstance(op.get("shape_id"), int) and op["shape_id"] > 1,
                    f"Operation {oid} needs target shape_id")
        if op["op"] == "replace_text":
            require(isinstance(op.get("expected_text"), str), f"{oid} needs expected_text precondition")
            require(isinstance(op.get("new_text"), str) and op["new_text"],
                    f"{oid} needs nonempty new_text; use delete_shape for deletion")
        if op["op"] == "insert_text":
            require(isinstance(op.get("text"), str) and op["text"], f"{oid} needs text")
            bbox(op)
        if op["op"] == "move_resize":
            bbox(op)
        if op["op"] in {"insert_figure", "replace_figure"}:
            require(op.get("path"), f"{oid} needs original figure path")
            evidence = op.get("evidence")
            require(isinstance(evidence, dict), f"{oid} figure needs evidence linkage")
            require(evidence.get("paper_page") is not None or evidence.get("section"),
                    f"{oid} evidence needs paper_page or section")
            require(any(evidence.get(k) not in (None, "", [], {}) for k in
                        ("original_wording", "data", "figure", "table", "quote")),
                    f"{oid} evidence needs original wording/data/figure/table")
            if op["op"] == "insert_figure":
                bbox(op)
        if op["op"] == "add_notes":
            require(isinstance(op.get("text"), str) and op["text"].strip(),
                    f"{oid} needs nonempty native notes text")


def bbox(op):
    b = op.get("bbox")
    require(isinstance(b, list) and len(b) == 4 and
            all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in b) and
            b[2] > 0 and b[3] > 0,
            f"{op.get('id')} needs bbox [x,y,width,height] inches with positive size")


def parse_fragment(markup):
    wrapper = (f'<root xmlns:p="{P}" xmlns:a="{A}" xmlns:r="{R}">' + markup + '</root>')
    return parse(wrapper.encode())[0]


def slide_parts(parts):
    pres = parse(parts["ppt/presentation.xml"])
    rels = relationship_map(parts, "ppt/presentation.xml")
    result = []
    for sldid in pres.findall(".//" + q(P, "sldId")):
        rid = sldid.get(q(R, "id"))
        result.append(rels[rid]["part"])
    return result


def find_shape(root, shape_id):
    tree = root.find(".//" + q(P, "spTree"))
    require(tree is not None, "Slide has no shape tree")
    found = []
    for node in list(tree):
        cnv = node.find(".//" + q(P, "cNvPr"))
        if cnv is not None and cnv.get("id") == str(shape_id):
            found.append(node)
    require(len(found) == 1, f"Target shape_id {shape_id} missing or not unique")
    return found[0]


def max_shape_id(root):
    ids = [int(n.get("id")) for n in root.findall(".//" + q(P, "cNvPr"))
           if (n.get("id") or "").isdigit()]
    return max(ids or [1])


def shape_text(node):
    tx = node.find("./" + q(P, "txBody"))
    if tx is None:
        return ""
    paras = []
    for p in tx.findall(q(A, "p")):
        pieces = []
        for child in p.iter():
            if child.tag == q(A, "t") and child.text:
                pieces.append(child.text)
            elif child.tag == q(A, "br"):
                pieces.append("\n")
        paras.append("".join(pieces))
    return "\n".join(paras)


def set_shape_text(node, new_text):
    """Splice only the authorized character range; retain unaffected run XML.

    Paragraph/line-break restructuring is rejected instead of flattening runs.
    This preserves superscript/subscript, symbols, hyperlinks and emphasis.
    """
    tx = node.find("./" + q(P, "txBody"))
    require(tx is not None, "Target shape has no editable text body")
    old = shape_text(node)
    prefix = 0
    while prefix < min(len(old), len(new_text)) and old[prefix] == new_text[prefix]:
        prefix += 1
    suffix = 0
    while (suffix < len(old)-prefix and suffix < len(new_text)-prefix and
           old[len(old)-1-suffix] == new_text[len(new_text)-1-suffix]):
        suffix += 1
    start, end = prefix, len(old)-suffix
    replacement = new_text[prefix:len(new_text)-suffix]
    layout, separators = [], []
    cursor = 0
    paragraphs = tx.findall(q(A, "p"))
    for pi, paragraph in enumerate(paragraphs):
        for child in paragraph.iter():
            if child.tag == q(A, "t"):
                text = child.text or ""
                layout.append([child, cursor, cursor+len(text), text])
                cursor += len(text)
            elif child.tag == q(A, "br"):
                separators.append((cursor, cursor+1))
                cursor += 1
        if pi < len(paragraphs)-1:
            separators.append((cursor, cursor+1))
            cursor += 1
    require(cursor == len(old) and layout, "Target text body has no editable text run")
    require("\n" not in replacement and not any(start < b and end > a for a, b in separators),
            "Replacement would restructure paragraphs/line breaks; supply separately scoped runs instead of flattening formatting")
    if start == end:
        candidates = [entry for entry in layout if entry[1] <= start <= entry[2]]
        require(candidates, "Cannot map insertion point to an existing formatted run")
        target = candidates[-1]
        t, left, _right, text = target
        pos = start-left
        t.text = text[:pos] + replacement + text[pos:]
        if t.text[:1].isspace() or t.text[-1:].isspace():
            t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        return
    affected = [entry for entry in layout if entry[2] > start and entry[1] < end]
    require(affected, "Cannot map replacement to an existing formatted run")
    first = True
    for t, left, right, text in affected:
        cut_left, cut_right = max(start, left), min(end, right)
        before = text[:cut_left-left] if cut_left > left else ""
        after = text[cut_right-left:] if cut_right < right else ""
        inserted = replacement if first else ""
        t.text = before + inserted + after
        if t.text[:1].isspace() or t.text[-1:].isspace():
            t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        first = False


def update_notes_tx(tx, text, append=True):
    paragraphs = tx.findall(q(A, "p"))
    old_parts = []
    for p in paragraphs:
        pieces = []
        for child in p.iter():
            if child.tag == q(A, "t") and child.text:
                pieces.append(child.text)
            elif child.tag == q(A, "br"):
                pieces.append("\n")
        old_parts.append("".join(pieces))
    old = "\n".join(old_parts)
    if not append or not old.strip():
        for p in paragraphs:
            tx.remove(p)
    elif old.strip():
        ET.SubElement(tx, q(A, "p"))
    p = ET.SubElement(tx, q(A, "p"))
    r = ET.SubElement(p, q(A, "r"))
    ET.SubElement(r, q(A, "rPr"), {"lang": "en-US", "sz": "1200", "dirty": "0"})
    t = ET.SubElement(r, q(A, "t"))
    t.text = text


def expected_notes_text(before, operations):
    value = before or ""
    for op in operations:
        if op["op"] == "add_notes":
            if op.get("append", True) and value.strip():
                value = value.rstrip() + "\n\n" + op["text"]
            else:
                value = op["text"]
    return value


def set_bbox(node, box):
    xfrm = node.find("./" + q(P, "spPr") + "/" + q(A, "xfrm"))
    if xfrm is None:
        xfrm = node.find("./" + q(P, "xfrm"))
    require(xfrm is not None, "Target has no editable transform")
    off, ext = xfrm.find(q(A, "off")), xfrm.find(q(A, "ext"))
    if off is None:
        off = xfrm.find(q(P, "off"))
    if ext is None:
        ext = xfrm.find(q(P, "ext"))
    require(off is not None and ext is not None, "Target transform is incomplete")
    off.set("x", str(round(box[0]*EM)))
    off.set("y", str(round(box[1]*EM)))
    ext.set("cx", str(round(box[2]*EM)))
    ext.set("cy", str(round(box[3]*EM)))


def get_bbox(node):
    xfrm = node.find("./" + q(P, "spPr") + "/" + q(A, "xfrm"))
    if xfrm is None:
        xfrm = node.find("./" + q(P, "xfrm"))
    require(xfrm is not None, "Target has no transform")
    off, ext = xfrm.find(q(A, "off")), xfrm.find(q(A, "ext"))
    if off is None:
        off = xfrm.find(q(P, "off"))
    if ext is None:
        ext = xfrm.find(q(P, "ext"))
    return [int(off.get("x"))/EM, int(off.get("y"))/EM,
            int(ext.get("cx"))/EM, int(ext.get("cy"))/EM]


# Short alias kept local to make transform arithmetic readable.
EM = EMU


def ensure_image_type(parts, ext):
    root = parse(parts["[Content_Types].xml"])
    defaults = {x.get("Extension", "").lower(): x for x in root.findall(q(CT, "Default"))}
    if ext not in defaults:
        ET.SubElement(root, q(CT, "Default"), {"Extension": ext,
                      "ContentType": "image/png" if ext == "png" else "image/jpeg"})
        parts["[Content_Types].xml"] = content_types_xml(root)


def evidence_descr(evidence):
    return "Evidence: " + json.dumps(evidence, ensure_ascii=False, sort_keys=True)


def apply_ooxml(base, change, output, asset_root):
    parts = zip_parts(base)
    slides = slide_parts(parts)
    records = []
    for op in change["operations"]:
        require(op["slide"] <= len(slides), f"Slide {op['slide']} out of range")
        spart = slides[op["slide"]-1]
        root = parse(parts[spart])
        rec = {"id": op["id"], "op": op["op"], "slide": op["slide"]}
        kind = op["op"]
        if kind in {"replace_text", "move_resize", "delete_shape", "replace_figure"}:
            node = find_shape(root, op["shape_id"])
            rec["shape_id"] = op["shape_id"]
        if kind == "replace_text":
            require(shape_text(node) == op["expected_text"],
                    f"{op['id']}: expected_text differs from exact target text")
            set_shape_text(node, op["new_text"])
            rec["before"] = op["expected_text"]
            rec["after"] = op["new_text"]
        elif kind == "delete_shape":
            if "expected_text" in op:
                require(shape_text(node) == op["expected_text"], f"{op['id']}: delete precondition failed")
            node.getparent().remove(node) if hasattr(node, "getparent") else root.find(".//" + q(P, "spTree")).remove(node)
        elif kind == "move_resize":
            before = get_bbox(node)
            after = list(op["bbox"])
            if op.get("preserve_aspect", True):
                after = contain_bbox((before[2], before[3]), after)
            set_bbox(node, after)
            rec.update({"before_bbox": before, "after_bbox": after})
        elif kind in {"insert_figure", "replace_figure"}:
            path = Path(op["path"])
            if not path.is_absolute():
                path = asset_root / path
            require(path.is_file(), f"Figure missing: {path}")
            data = path.read_bytes()
            ext = path.suffix.lower().lstrip(".")
            ext = "jpg" if ext == "jpeg" else ext
            require(ext in {"png", "jpg"}, "OOXML fallback supports PNG/JPEG original figures")
            ensure_image_type(parts, ext)
            media = f"ppt/media/edit-{op['id']}-{hashlib.sha256(data).hexdigest()[:12]}.{ext}"
            parts[media] = data
            if kind == "insert_figure":
                rid = add_rel(parts, spart, RT+"/image", relative_target(spart, media))
                new_id = max_shape_id(root)+1
                fitted = contain_bbox(image_dimensions(data), op["bbox"])
                frag = parse_fragment(picture_shape(new_id, op.get("name", f"evidenced-figure-{op['id']}"),
                                           fitted, rid,
                                           op.get("alt_text", "Original source figure") + " | " + evidence_descr(op["evidence"])))
                root.find(".//" + q(P, "spTree")).append(frag)
                rec.update({"shape_id": new_id, "bbox": fitted})
            else:
                require(node.tag == q(P, "pic"), f"{op['id']}: replace_figure target is not a picture")
                blip = node.find(".//" + q(A, "blip"))
                rid = blip.get(q(R, "embed"))
                relroot = read_rels(parts, spart)
                target_rel = next((r for r in relroot.findall(q(REL, "Relationship")) if r.get("Id") == rid), None)
                require(target_rel is not None, "Picture relationship missing")
                target_rel.set("Target", relative_target(spart, media))
                put_rels(parts, spart, relroot)
                before = get_bbox(node)
                fitted = contain_bbox(image_dimensions(data), before)
                set_bbox(node, fitted)
                cnv = node.find(".//" + q(P, "cNvPr"))
                cnv.set("descr", op.get("alt_text", "Original source figure") + " | " + evidence_descr(op["evidence"]))
                rec.update({"before_bbox": before, "bbox": fitted})
            rec.update({"source_path": str(path), "source_sha256": sha256(path),
                        "evidence": op["evidence"], "aspect_preserved": True})
        elif kind == "insert_text":
            new_id = max_shape_id(root)+1
            frag = parse_fragment(text_shape(new_id, op.get("name", f"inserted-text-{op['id']}"),
                                    op["bbox"], op["text"], op.get("font_size", 18),
                                    op.get("color", "222222"), bold=op.get("bold", False)))
            root.find(".//" + q(P, "spTree")).append(frag)
            rec.update({"shape_id": new_id, "text": op["text"], "bbox": op["bbox"]})
        elif kind == "add_notes":
            # Notes are modified below, after the slide XML has been serialized.
            pass
        parts[spart] = xml(root)
        if kind == "add_notes":
            srels = relationship_map(parts, spart)
            npart = next((v["part"] for v in srels.values() if v["type"] == RT+"/notesSlide"), None)
            require(npart and npart in parts,
                    f"{op['id']}: OOXML fallback cannot create a missing notes master/part; use python-pptx")
            nr = parse(parts[npart])
            bodies = []
            for sp in nr.findall(".//" + q(P, "sp")):
                ph = sp.find(".//" + q(P, "ph"))
                if ph is not None and ph.get("type", "body") == "body":
                    tx = sp.find(q(P, "txBody"))
                    if tx is not None:
                        bodies.append(tx)
            require(bodies, "Native notes part has no body placeholder")
            tx = bodies[0]
            update_notes_tx(tx, op["text"], op.get("append", True))
            parts[npart] = xml(nr)
            rec.update({"notes_part": npart, "native_notes": True, "append": op.get("append", True)})
        records.append(rec)
    save_parts(output, parts)
    return records


def add_rel(parts, part, typ, target):
    root = read_rels(parts, part)
    used = {r.get("Id") for r in root.findall(q(REL, "Relationship"))}
    n = 1
    while f"rId{n}" in used:
        n += 1
    rid = f"rId{n}"
    ET.SubElement(root, q(REL, "Relationship"), {"Id": rid, "Type": typ, "Target": target})
    put_rels(parts, part, root)
    return rid


def py_find(slide, shape_id):
    found = [s for s in slide.shapes if s.shape_id == shape_id]
    require(len(found) == 1, f"Target shape_id {shape_id} missing or not unique")
    return found[0]


def apply_python_pptx(base, change, output, asset_root):
    from pptx import Presentation
    from pptx.util import Inches, Pt
    prs = Presentation(str(base))
    records = []
    for op in change["operations"]:
        require(op["slide"] <= len(prs.slides), f"Slide {op['slide']} out of range")
        slide = prs.slides[op["slide"]-1]
        kind = op["op"]
        rec = {"id": op["id"], "op": kind, "slide": op["slide"]}
        shape = py_find(slide, op["shape_id"]) if "shape_id" in op else None
        if shape is not None:
            rec["shape_id"] = shape.shape_id
        if kind == "replace_text":
            require(shape.has_text_frame, f"{op['id']}: target has no text frame")
            require(shape.text == op["expected_text"], f"{op['id']}: expected_text differs from exact target text")
            set_shape_text(shape._element, op["new_text"])
            rec.update({"before": op["expected_text"], "after": op["new_text"]})
        elif kind == "delete_shape":
            if "expected_text" in op:
                require(shape.has_text_frame and shape.text == op["expected_text"],
                        f"{op['id']}: delete precondition failed")
            shape._element.getparent().remove(shape._element)
        elif kind == "move_resize":
            before = [shape.left/EM, shape.top/EM, shape.width/EM, shape.height/EM]
            after = list(op["bbox"])
            if op.get("preserve_aspect", True):
                after = contain_bbox((before[2], before[3]), after)
            shape.left, shape.top, shape.width, shape.height = [Inches(v) for v in after]
            rec.update({"before_bbox": before, "after_bbox": after})
        elif kind in {"insert_figure", "replace_figure"}:
            path = Path(op["path"])
            if not path.is_absolute():
                path = asset_root / path
            require(path.is_file(), f"Figure missing: {path}")
            data = path.read_bytes()
            if kind == "insert_figure":
                fitted = contain_bbox(image_dimensions(data), op["bbox"])
                pic = slide.shapes.add_picture(io.BytesIO(data), *[Inches(v) for v in fitted])
                pic.name = op.get("name", f"evidenced-figure-{op['id']}")
                rec["shape_id"] = pic.shape_id
            else:
                require(shape.shape_type == 13, f"{op['id']}: replace_figure target is not a picture")
                before = [shape.left/EM, shape.top/EM, shape.width/EM, shape.height/EM]
                image_part, rid = slide.part.get_or_add_image_part(io.BytesIO(data))
                shape._element.blipFill.blip.embed = rid
                fitted = contain_bbox(image_dimensions(data), before)
                shape.left, shape.top, shape.width, shape.height = [Inches(v) for v in fitted]
                pic = shape
                rec["before_bbox"] = before
            pic._element.nvPicPr.cNvPr.set("descr", op.get("alt_text", "Original source figure") +
                                           " | " + evidence_descr(op["evidence"]))
            rec.update({"source_path": str(path), "source_sha256": sha256(path), "bbox": fitted,
                        "evidence": op["evidence"], "aspect_preserved": True})
        elif kind == "insert_text":
            pic = slide.shapes.add_textbox(*[Inches(v) for v in op["bbox"]])
            pic.name = op.get("name", f"inserted-text-{op['id']}")
            tf = pic.text_frame
            tf.clear()
            for index, line in enumerate(op["text"].split("\n")):
                paragraph = tf.paragraphs[0] if index == 0 else tf.add_paragraph()
                run = paragraph.add_run()
                run.text = line
                run.font.size = Pt(op.get("font_size", 18))
            rec.update({"shape_id": pic.shape_id, "text": op["text"], "bbox": op["bbox"]})
        elif kind == "add_notes":
            tf = slide.notes_slide.notes_text_frame
            require(tf is not None, "Could not create/access native notes")
            update_notes_tx(tf._txBody, op["text"], op.get("append", True))
            rec.update({"native_notes": True, "append": op.get("append", True)})
        records.append(rec)
    prs.save(str(output))
    return records


def shape_snapshot(shape):
    return {k: shape.get(k) for k in ("name", "type", "bbox", "text", "descr",
                                      "image_sha256", "placeholder", "graphic_uri", "table_rows",
                                      "runs", "xml_sha256")}


def diff_decks(before, after):
    require(before["slide_count"] == after["slide_count"], "Slide count changed")
    slides = []
    for b, a in zip(before["slides"], after["slides"]):
        bs = {s["shape_id"]: s for s in b["shapes"]}
        as_ = {s["shape_id"]: s for s in a["shapes"]}
        changed = []
        for sid in sorted(set(bs) & set(as_)):
            x, y = shape_snapshot(bs[sid]), shape_snapshot(as_[sid])
            if x != y:
                changed.append({"shape_id": sid, "before": x, "after": y})
        slides.append({"slide": b["slide"],
                       "unchanged_xml": b["xml_sha256"] == a["xml_sha256"],
                       "unchanged_canonical_xml": b.get("canonical_xml_sha256") == a.get("canonical_xml_sha256"),
                       "framework_preserved": b.get("framework_sha256") == a.get("framework_sha256"),
                       "added_shapes": [{"shape_id": i, "after": shape_snapshot(as_[i])}
                                        for i in sorted(set(as_)-set(bs))],
                       "removed_shapes": [{"shape_id": i, "before": shape_snapshot(bs[i])}
                                          for i in sorted(set(bs)-set(as_))],
                       "changed_shapes": changed,
                       "notes_changed": b.get("notes") != a.get("notes"),
                       "layout_before": b.get("layout"), "layout_after": a.get("layout")})
    preserved = {}
    before_parts = before.get("semantic_parts", before["parts"])
    after_parts = after.get("semantic_parts", after["parts"])
    for prefix in ("ppt/slideMasters/", "ppt/slideLayouts/", "ppt/theme/"):
        preserved[prefix] = all(after_parts.get(n) == h for n, h in before_parts.items()
                                if n.startswith(prefix)) and all(n in before_parts for n in after_parts if n.startswith(prefix))
    return {"slides": slides, "master_layout_theme_preserved": all(preserved.values()),
            "preservation_by_part_group": preserved}


def validate_edit(base, edited, change, report, render_dir=None, asset_root=None):
    before, after = inspect_pptx(base), inspect_pptx(edited)
    diff = diff_decks(before, after)
    errors, operation_checks = [], []
    asset_root = Path(asset_root or Path(report).parent)
    targeted = sorted({op["slide"] for op in change["operations"]})
    before_parts, after_parts = zip_parts(base), zip_parts(edited)
    before_slide_parts = slide_parts(before_parts)
    after_slide_parts = slide_parts(after_parts)
    for slide in diff["slides"]:
        sn = slide["slide"]
        if sn not in targeted and not slide.get("unchanged_canonical_xml"):
            errors.append(f"Unspecified slide {sn} canonical XML changed")
        if not slide.get("framework_preserved"):
            errors.append(f"Slide {sn} non-shape framework/background/timing changed")
        if slide["layout_before"] != slide["layout_after"]:
            errors.append(f"Slide {sn} layout changed during scoped edit")
    if not diff["master_layout_theme_preserved"]:
        errors.append("Master/layout/theme parts were not preserved")
    for sn in range(1, before["slide_count"]+1):
        bslide, aslide = before["slides"][sn-1], after["slides"][sn-1]
        ops = [op for op in change["operations"] if op["slide"] == sn]
        bmap = {s["shape_id"]: s for s in bslide["shapes"]}
        amap = {s["shape_id"]: s for s in aslide["shapes"]}
        if not ops:
            brels = {r.get("Id"): canonical_xml_hash(r) for r in read_rels(before_parts, before_slide_parts[sn-1]).findall(q(REL, "Relationship"))}
            arels = {r.get("Id"): canonical_xml_hash(r) for r in read_rels(after_parts, after_slide_parts[sn-1]).findall(q(REL, "Relationship"))}
            if brels != arels:
                errors.append(f"Unspecified slide {sn} relationships/hyperlinks/media targets changed")
            if bslide.get("notes") != aslide.get("notes"):
                errors.append(f"Unspecified slide {sn} notes changed")
            continue
        broot = parse(before_parts[before_slide_parts[sn-1]])
        aroot = parse(after_parts[after_slide_parts[sn-1]])
        authorized_image_rids = set()
        for op in ops:
            if op["op"] == "replace_figure" and op["shape_id"] in bmap:
                blip = find_shape(broot, op["shape_id"]).find(".//" + q(A, "blip"))
                if blip is not None:
                    authorized_image_rids.add(blip.get(q(R, "embed")))
        brel_nodes = {r.get("Id"): r for r in read_rels(before_parts, before_slide_parts[sn-1]).findall(q(REL, "Relationship"))}
        arel_nodes = {r.get("Id"): r for r in read_rels(after_parts, after_slide_parts[sn-1]).findall(q(REL, "Relationship"))}
        for rid, rel in brel_nodes.items():
            if rid not in arel_nodes:
                errors.append(f"slide {sn} non-target relationship {rid} was removed")
            elif rid not in authorized_image_rids and canonical_xml_hash(rel) != canonical_xml_hash(arel_nodes[rid]):
                errors.append(f"slide {sn} non-target relationship/hyperlink {rid} changed")
        allow_new_image = any(op["op"] == "insert_figure" for op in ops)
        allow_new_notes = any(op["op"] == "add_notes" for op in ops) and not bslide.get("notes_part")
        for rid, rel in arel_nodes.items():
            if rid in brel_nodes:
                continue
            typ = rel.get("Type")
            if not ((allow_new_image and typ == RT+"/image") or (allow_new_notes and typ == RT+"/notesSlide")):
                errors.append(f"slide {sn} unauthorized relationship {rid} was added")
        present = set(bmap)
        insert_assignments, canceled_inserts = {}, set()
        base_deletes = set()
        for op in ops:
            if op["op"] in {"insert_text", "insert_figure"}:
                new_id = max(present or {1})+1
                insert_assignments[op["id"]] = new_id
                present.add(new_id)
            elif op["op"] == "delete_shape":
                sid = op["shape_id"]
                present.discard(sid)
                if sid in bmap:
                    base_deletes.add(sid)
                canceled_inserts.update(oid for oid, assigned in insert_assignments.items() if assigned == sid)
        deleted = base_deletes
        authorized = {op["shape_id"] for op in ops if "shape_id" in op and
                      op["shape_id"] in bmap and op["op"] not in {"insert_figure", "insert_text"}}
        added = set(amap)-set(bmap)
        removed = set(bmap)-set(amap)
        insert_ops = [op for op in ops if op["op"] in {"insert_text", "insert_figure"} and op["id"] not in canceled_inserts]
        expected_added = {insert_assignments[op["id"]] for op in insert_ops}
        if removed != deleted:
            errors.append(f"slide {sn} removed shape IDs {sorted(removed)}; authorized {sorted(deleted)}")
        if added != expected_added:
            errors.append(f"slide {sn} added shape IDs {sorted(added)}; expected {sorted(expected_added)}")
        changed = {s["shape_id"] for s in diff["slides"][sn-1]["changed_shapes"]}
        if changed-authorized:
            errors.append(f"slide {sn} unauthorized targeted-slide shape changes: {sorted(changed-authorized)}")
        for sid in set(bmap)&set(amap):
            if sid not in authorized and bmap[sid].get("xml_sha256") != amap[sid].get("xml_sha256"):
                errors.append(f"slide {sn} non-target shape {sid} was not preserved")
        for sid in sorted(authorized-deleted):
            shape_ops = [op for op in ops if op.get("shape_id") == sid and op["op"] != "delete_shape"]
            if not shape_ops:
                continue
            if sid not in bmap or sid not in amap:
                errors.append(f"slide {sn} authorized target shape {sid} missing")
                continue
            expected = copy.deepcopy(find_shape(broot, sid))
            figure_op = False
            for op in shape_ops:
                kind = op["op"]
                if kind == "replace_text":
                    require(shape_text(expected) == op["expected_text"],
                            f"{op['id']}: expected_text differs while constructing expected post-state")
                    set_shape_text(expected, op["new_text"])
                elif kind == "move_resize":
                    old_box = get_bbox(expected)
                    new_box = contain_bbox((old_box[2], old_box[3]), op["bbox"]) if op.get("preserve_aspect", True) else list(op["bbox"])
                    set_bbox(expected, new_box)
                elif kind == "replace_figure":
                    figure_op = True
                    source = Path(op["path"])
                    if not source.is_absolute():
                        source = asset_root/source
                    require(source.is_file(), f"Figure missing during final validation: {source}")
                    old_box = get_bbox(expected)
                    set_bbox(expected, contain_bbox(image_dimensions(source.read_bytes()), old_box))
                    expected.find(".//" + q(P, "cNvPr")).set(
                        "descr", op.get("alt_text", "Original source figure") + " | " + evidence_descr(op["evidence"]))
            actual_node = find_shape(aroot, sid)
            if figure_op:
                for node in (expected, actual_node):
                    blip = node.find(".//" + q(A, "blip"))
                    if blip is not None:
                        blip.set(q(R, "embed"), "AUTHORIZED_IMAGE_RELATIONSHIP")
            expected_hash, actual_hash = canonical_xml_hash(expected), canonical_xml_hash(actual_node)
            ok = expected_hash == actual_hash
            operation_checks.append({"slide": sn, "shape_id": sid, "kind": "expected_existing_shape_post_state",
                                     "pass": ok, "expected_sha256": expected_hash, "actual_sha256": actual_hash})
            if not ok:
                errors.append(f"slide {sn} shape {sid} differs from operation-level expected post-state")
            for op in shape_ops:
                if op["op"] == "replace_text" and amap[sid].get("text") != op["new_text"]:
                    errors.append(f"{op['id']} final target text is not exact new_text")
                if op["op"] == "replace_figure":
                    source = Path(op["path"])
                    if not source.is_absolute():
                        source = asset_root/source
                    expected_image = sha256(source)
                    if amap[sid].get("image_sha256") != expected_image:
                        errors.append(f"{op['id']} target picture bytes do not equal requested source image")
                    if evidence_descr(op["evidence"]) not in (amap[sid].get("descr") or ""):
                        errors.append(f"{op['id']} evidence is not attached to intended picture {sid}")
        unmatched = set(added)
        for op in insert_ops:
            candidates = []
            for sid in sorted(unmatched):
                if sid != insert_assignments[op["id"]]:
                    continue
                shape = amap[sid]
                if op["op"] == "insert_text":
                    bbox_ok = shape.get("bbox") and all(abs(a-b) < 0.00002 for a, b in zip(shape["bbox"], op["bbox"]))
                    if shape.get("text") == op["text"] and bbox_ok:
                        candidates.append(sid)
                else:
                    source = Path(op["path"])
                    if not source.is_absolute():
                        source = asset_root/source
                    require(source.is_file(), f"Figure missing during final validation: {source}")
                    data = source.read_bytes()
                    expected_box = contain_bbox(image_dimensions(data), op["bbox"])
                    bbox_ok = shape.get("bbox") and all(abs(a-b) < 0.00002 for a, b in zip(shape["bbox"], expected_box))
                    if (shape.get("type") == "picture" and shape.get("image_sha256") == sha256(source) and
                            bbox_ok and evidence_descr(op["evidence"]) in (shape.get("descr") or "")):
                        candidates.append(sid)
            ok = len(candidates) == 1
            operation_checks.append({"id": op["id"], "kind": "expected_inserted_shape", "pass": ok,
                                     "candidate_shape_ids": candidates})
            if not ok:
                errors.append(f"{op['id']} has no unique final shape with exact requested content/hash/evidence/bbox")
            else:
                unmatched.remove(candidates[0])
        notes_ops = [op for op in ops if op["op"] == "add_notes"]
        expected_notes = expected_notes_text(bslide.get("notes"), notes_ops)
        if aslide.get("notes") != expected_notes:
            errors.append(f"slide {sn} final native notes differ from exact requested add_notes post-state")
        if notes_ops and not aslide["native_notes"]:
            errors.append(f"slide {sn} did not create actual nonempty native notes")
    w, h = after["slide_width_in"], after["slide_height_in"]
    for slide in after["slides"]:
        for shape in slide["shapes"]:
            b = shape.get("bbox")
            if not b:
                continue
            x, y, bw, bh = b
            if min(bw, bh) <= 0 or x < -.01 or y < -.01 or x+bw > w+.02 or y+bh > h+.02:
                errors.append(f"Slide {slide['slide']} shape {shape['shape_id']} out of bounds")
            if shape["type"] == "picture" and shape.get("native_size") and bw > 0 and bh > 0:
                native = shape["native_size"][0]/shape["native_size"][1]
                if abs((bw/bh)-native)/native > .025:
                    errors.append(f"Slide {slide['slide']} picture {shape['shape_id']} aspect distortion")
    render_record = {"status": "not_requested"}
    if render_dir:
        render_record = render_pptx(edited, Path(render_dir))
    result = {"all_pass": not errors, "base_sha256": before["sha256"],
              "edited_sha256": after["sha256"], "slide_count": after["slide_count"],
              "targeted_slides": targeted, "errors": errors, "operation_checks": operation_checks,
              "diff": diff, "render": render_record, "scientific_accuracy": "not_certified_by_technical_validation"}
    write_json(report, result)
    require(not errors, "Edit validation failed; see " + str(report))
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
               "changes": "changes", "changerecord": "changes", "diff": "diff", "editdiff": "diff",
               "versionsnapshot": "version_snapshot", "errors": "errors", "issues": "errors",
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
                entry = copy.deepcopy(item)
                entry.setdefault("required", True)
                fields.append(entry)
    elif isinstance(container, dict):
        for name, item in container.items():
            entry = copy.deepcopy(item) if isinstance(item, dict) else {"type": item}
            entry["name"] = name
            entry.setdefault("required", name in required or container is raw.get("required_fields"))
            fields.append(entry)
    else:
        reserved = {"artifacts", "required", "description", "version"}
        for name, item in raw.items():
            if name not in reserved:
                entry = copy.deepcopy(item) if isinstance(item, dict) else {"type": item}
                fields.append({**entry, "name": name, "required": entry.get("required", True)})
    require(fields and len({x["name"] for x in fields}) == len(fields),
            "output_contract must contain uniquely named fields")
    artifacts = raw.get("artifacts", {})
    if isinstance(artifacts, dict):
        for field in fields:
            for key in (field["name"], contract_role(field)):
                item = artifacts.get(key)
                if isinstance(item, str):
                    field.setdefault("path", item)
                elif isinstance(item, dict):
                    for path_key in ("path", "file_name", "output_path", "relative_path"):
                        if path_key in item:
                            field.setdefault("path", item[path_key])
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
    artifact_roles = {"pptx", "validation", "changes", "diff", "version_snapshot", "pdf"}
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
        if role in {"pptx", "validation", "changes", "diff", "version_snapshot", "pdf"} and value is not None:
            raw = value.get("path") if isinstance(value, dict) else value
            try:
                rel = portable_path(raw, name)
                target = out/rel
                exists = target.is_file()
                references[name] = {"path": rel, "exists": exists, "sha256": sha256(target) if exists else None}
                if not exists:
                    errors.append({"field": name, "error": "artifact reference does not resolve to a file"})
            except (ToolError, OSError) as exc:
                errors.append({"field": name, "error": str(exc)})
    return {"all_pass": not errors, "checked_field_count": len(fields), "errors": errors, "references": references}


def next_version(output_dir, stem):
    versions = output_dir/"versions"
    n = 0
    while (versions/f"{stem}.v{n:03d}.pptx").exists():
        n += 1
    return max(1, n)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("inspect")
    p.add_argument("--deck", required=True)
    p.add_argument("--report", required=True)
    p = sub.add_parser("apply")
    p.add_argument("--base", required=True)
    p.add_argument("--change-set", required=True)
    p.add_argument("--output-dir", required=True)
    p.add_argument("--asset-root")
    p.add_argument("--backend", choices=["auto", "python-pptx", "ooxml"], default="auto")
    p.add_argument("--render", action="store_true")
    p.add_argument("--output-name", help="Portable relative PPTX name, including nested directories")
    p.add_argument("--case", help="case.json supplying exact case_id and current output_contract")
    p = sub.add_parser("validate")
    p.add_argument("--base", required=True)
    p.add_argument("--edited", required=True)
    p.add_argument("--change-set", required=True)
    p.add_argument("--report", required=True)
    p.add_argument("--render-dir")
    p.add_argument("--asset-root")
    p = sub.add_parser("rollback")
    p.add_argument("--record", required=True)
    p.add_argument("--to-version", type=int, required=True)
    p.add_argument("--output-dir", required=True)
    args = parser.parse_args(argv)
    out = Path(getattr(args, "output_dir", args.report if hasattr(args, "report") else "."))
    if out.suffix:
        out = out.parent
    known_case_id, fields = None, []
    try:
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
            initial = {"status": "in_progress", "case_id": known_case_id, "artifacts": {}, "sources": [],
                       "evidence": {}, "changes": None, "uncertainty": ["Edit not complete"], "errors": []}
            populate_contract(initial, fields, {"case_id": known_case_id, "status": "in_progress",
                                                "artifacts": {}, "evidence": {}, "errors": []}, out)
            write_json(out/"result.json", initial)
        if args.command == "inspect":
            write_json(args.report, inspect_pptx(args.deck))
            return 0
        if args.command == "rollback":
            record_path = Path(args.record)
            record = load_json(record_path)
            version = args.to_version
            key = f"v{version:03d}"
            require(key in record["versions"], f"Version {key} not recorded")
            snapshot_ref = portable_path(record["versions"][key]["path"], "recorded run-relative snapshot")
            run_root = record_path.parent/record.get("run_root_from_record", ".")
            source = run_root/snapshot_ref
            require(source.is_file(), f"Recorded version snapshot missing after resolving run-relative reference: {snapshot_ref}")
            require(sha256(source) == record["versions"][key]["sha256"], "Recorded snapshot hash mismatch")
            out.mkdir(parents=True, exist_ok=True)
            target = out/f"{Path(record['deck_stem']).stem}.rollback-from-{key}.pptx"
            require(not target.exists(), f"Rollback output already exists: {target}")
            target.write_bytes(source.read_bytes())
            result = {"status": "success", "case_id": record.get("case_id"), "artifacts": {"pptx": target.name},
                      "sources": [{"name": source.name, "sha256": sha256(source)}],
                      "changes": {"rollback_to": key, "restored_sha256": sha256(target)},
                      "uncertainty": [], "errors": []}
            write_json(out/"rollback_record.json", result)
            write_json(out/"result.json", result)
            return 0
        change = load_json(args.change_set)
        change_case_id = change.get("case_id")
        if known_case_id is None:
            known_case_id = change_case_id
        elif change_case_id is not None:
            require(change_case_id == known_case_id, "change_set.case_id differs from case.json case_id")
        base = Path(args.base)
        if args.command == "apply":
            initial = {"status": "in_progress", "case_id": known_case_id, "artifacts": {},
                       "sources": [{"name": base.name, "sha256": sha256(base)}], "evidence": {},
                       "changes": None, "uncertainty": ["Edit not complete"], "errors": []}
            populate_contract(initial, fields, {"case_id": known_case_id, "status": "in_progress", "artifacts": {},
                                                "sources": initial["sources"], "evidence": {}, "errors": []}, out)
            write_json(out/"result.json", initial)
        validate_change_set(change, base)
        if args.command == "validate":
            validate_edit(base, Path(args.edited), change, Path(args.report), args.render_dir,
                          Path(args.asset_root or Path(args.change_set).parent))
            return 0
        stem = base.stem
        version = next_version(out, stem)
        versions = out/"versions"
        versions.mkdir(exist_ok=True)
        v0 = versions/f"{stem}.v000.pptx"
        if not v0.exists():
            v0.write_bytes(base.read_bytes())
        require(sha256(v0) == change["base_sha256"], "Existing v000 snapshot differs from supplied base")
        target = versions/f"{stem}.v{version:03d}.pptx"
        backend = backend_name(args.backend)
        asset_root = Path(args.asset_root or Path(args.change_set).parent)
        if backend == "python-pptx":
            records = apply_python_pptx(base, change, target, asset_root)
        else:
            records = apply_ooxml(base, change, target, asset_root)
        pptx_rel = portable_path(args.output_name, "--output-name") if args.output_name else field_path(fields, "pptx", f"{stem}.v{version:03d}.pptx")
        require(PurePosixPath(pptx_rel).suffix.lower() == ".pptx", "Output PPTX name must end in .pptx")
        validation_name = field_path(fields, "validation", f"validation.v{version:03d}.json")
        change_name = field_path(fields, "changes", f"change_record.v{version:03d}.json")
        diff_name = field_path(fields, "diff", f"diff.v{version:03d}.json")
        pdf_rel = field_path(fields, "pdf", f"rendered-v{version:03d}/preview.pdf")
        final = out/pptx_rel
        require(not final.exists(), f"Versioned output already exists: {final}")
        final.parent.mkdir(parents=True, exist_ok=True)
        final.write_bytes(target.read_bytes())
        snapshot_rel = target.relative_to(out).as_posix()
        version_record = {"deck_stem": stem, "version": version, "case_id": known_case_id, "backend": backend,
                          "operations": records, "run_root_from_record": os.path.relpath(out, (out/change_name).parent),
                          "versions": {"v000": {"path": v0.relative_to(out).as_posix(), "sha256": sha256(v0)},
                                       f"v{version:03d}": {"path": snapshot_rel, "sha256": sha256(target)}},
                          "scientific_values_changed_only_as_explicitly_requested": True,
                          "tool_versions": package_version()}
        write_json(out/change_name, version_record)
        before, after = inspect_pptx(base), inspect_pptx(final)
        write_json(out/diff_name, diff_decks(before, after))
        render_dir = out/f"rendered-v{version:03d}" if args.render else None
        validation = validate_edit(base, final, change, out/validation_name, render_dir, asset_root)
        if args.render and pdf_rel != f"rendered-v{version:03d}/preview.pdf":
            require(pdf_rel.startswith(f"rendered-v{version:03d}/"), "Custom PDF contract path must be under the render directory")
            (out/pdf_rel).parent.mkdir(parents=True, exist_ok=True)
            os.replace(out/f"rendered-v{version:03d}/preview.pdf", out/pdf_rel)
            validation["render"]["pdf"] = pdf_rel
            write_json(out/validation_name, validation)
        artifacts = {"pptx": pptx_rel, "change_record": change_name, "diff": diff_name,
                     "validation": validation_name, "version_snapshot": snapshot_rel}
        if args.render:
            artifacts.update({"pdf": pdf_rel, "png_directory": f"rendered-v{version:03d}"})
        sources = [{"name": base.name, "sha256": sha256(base)}]
        evidence = {r["id"]: r["evidence"] for r in records if "evidence" in r}
        uncertainty = ["Technical diff/render checks do not certify scientific accuracy"]
        values = {"case_id": known_case_id, "status": "success", "pptx": pptx_rel, "changes": change_name,
                  "diff": diff_name, "validation": validation_name, "version_snapshot": snapshot_rel,
                  "pdf": pdf_rel if args.render else None, "sources": sources, "artifacts": artifacts,
                  "evidence": evidence, "errors": [], "backend": backend, "all_pass": validation["all_pass"],
                  "uncertainty": uncertainty}
        result = {"status": "success", "case_id": known_case_id, "artifacts": artifacts, "sources": sources,
                  "evidence": evidence, "changes": change_name, "uncertainty": uncertainty,
                  "errors": [], "backend": backend, "versions": package_version()}
        populate_contract(result, fields, values, out)
        if fields:
            cv = validate_contract(result, fields, out)
            write_json(out/"contract_validation.json", cv)
            for field in fields:
                if contract_role(field) == "contract_validation":
                    result[field["name"]] = cv
            if not cv["all_pass"]:
                result["status"] = "partial"
                result["errors"].append("Current output_contract is not fully satisfied; see contract_validation.json")
                for field in fields:
                    role = contract_role(field)
                    if role == "status":
                        result[field["name"]] = "partial"
                    elif role == "errors":
                        result[field["name"]] = result["errors"]
        write_json(out/"result.json", result)
        write_json(out/f"result.v{version:03d}.json", result)
        for key, item in artifacts.items():
            if key == "png_directory":
                require((out/item).is_dir(), f"result.json references missing directory {item}")
            else:
                require((out/item).is_file(), f"result.json references missing artifact {item}")
        return 0 if result["status"] == "success" else 2
    except ToolError as exc:
        if args.command == "apply":
            try:
                errors = [str(exc)]
                result = {"status": "failed", "case_id": known_case_id, "artifacts": {}, "sources": [],
                          "evidence": {}, "changes": None, "uncertainty": [], "errors": errors}
                populate_contract(result, fields, {"case_id": known_case_id, "status": "failed",
                                                   "errors": errors, "artifacts": {}, "evidence": {}}, out)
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
                result = {"status": "failed", "case_id": known_case_id, "artifacts": {}, "sources": [],
                          "evidence": {}, "changes": None, "uncertainty": ["Unexpected execution failure"],
                          "errors": errors}
                populate_contract(result, fields, {"case_id": known_case_id, "status": "failed",
                                                   "errors": errors, "artifacts": {}, "evidence": {}}, out)
                write_json(out/"result.json", result)
            except Exception:
                pass
        print(f"UNEXPECTED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
