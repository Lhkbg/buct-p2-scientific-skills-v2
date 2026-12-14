#!/usr/bin/env python3
"""Source-evidenced academic deck inspection, extraction, build, and validation.

Exit 0: success; 2: expected input/evidence/geometry/render failure; 3: unexpected.
The helper result.json is not a substitute for the task's current output_contract.
"""
from __future__ import annotations

import argparse
import copy
from decimal import Decimal, InvalidOperation
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from pptx_ooxml import (ToolError, require, sha256, load_json, write_json,
                        build_ooxml_deck, inspect_pptx, render_pptx,
                        contain_bbox, image_dimensions, package_version)

NUMBER_CORE = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:(?:[eE][+-]?\d+)|(?:\s*[×xX]\s*10\s*\^?\s*[-+−]?\d+))?"
UNIT = (r"‰|%|ppm|ppb|ppt|mol(?:\s*/\s*L)?|molar|[kMmnµμu]?mol(?:\s*/\s*L)?|"
        r"[kMmnµμu]?[gLs](?:\s*[/·^-]\s*[a-zA-Z0-9µμ]+)?|"
        r"[kMmunµμ]?[m](?:\s*[/·^-]\s*[a-zA-Z0-9µμ]+)?|"
        r"(?:[kMmunµμ])?(?:Pa|Hz|W|V|A|N|J|K|Da)|°[CFK]|"
        r"(?:cells?|replicates?|fold|cycles?|years?|months?|weeks?|days?|hours?|hrs?|min|sec)")
NUMBER = re.compile(r"(?<![A-Za-z_0-9.])(" + NUMBER_CORE + r")(?![\d.])(?:\s*(" + UNIT + r"))?")
ROLES = {"title", "outline", "background", "methods", "results", "discussion",
         "conclusion", "limitations", "references", "summary", "transition"}


def backend_name(requested="auto"):
    available = False
    try:
        import pptx  # noqa: F401
        available = True
    except ImportError:
        pass
    if requested == "python-pptx":
        require(available, "python-pptx was requested but is not importable")
    if requested == "ooxml":
        return "ooxml"
    return "python-pptx" if available else "ooxml-fallback"


def evidence_text(slide):
    chunks = list(slide.get("allowed_numbers", []))
    for ev in slide.get("evidence", []):
        for key in ("original_wording", "data", "quote", "locator", "figure", "table"):
            value = ev.get(key)
            if isinstance(value, (dict, list)):
                chunks.append(json.dumps(value, ensure_ascii=False))
            elif value is not None:
                chunks.append(str(value))
    return " ".join(map(str, chunks))


def normalized_number(token):
    """Canonicalize a complete numeric token, never a substring of a number."""
    value = re.sub(r"\s+", "", token).replace("−", "-").rstrip(".")
    scientific = re.fullmatch(r"(.+?)[×xX]10\^?([-+]?\d+)", value)
    if scientific:
        value = scientific.group(1) + "e" + scientific.group(2)
    try:
        return str(Decimal(value).normalize())
    except InvalidOperation:
        return value


def normalized_unit(unit):
    return re.sub(r"\s+", "", unit or "").replace("μ", "µ").replace("hours", "h").replace("hrs", "h")


def numeric_tokens(text):
    tokens = []
    for match in NUMBER.finditer(str(text)):
        number, unit = match.group(1), match.group(2) or ""
        tokens.append({"token": match.group(0), "number": normalized_number(number),
                       "unit": normalized_unit(unit), "start": match.start(), "end": match.end()})
    return tokens


def evidence_chunks(slide):
    chunks = []
    for i, value in enumerate(slide.get("allowed_numbers", []), 1):
        chunks.append((f"allowed_numbers[{i}]", str(value)))
    for ev in slide.get("evidence", []):
        eid = ev.get("id", "evidence")
        for key in ("original_wording", "data", "quote", "locator", "figure", "table"):
            value = ev.get(key)
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False)
            if value is not None:
                chunks.append((f"{eid}.{key}", str(value)))
    return chunks


def scientific_text_entries(slide):
    """Every author-supplied visible scientific string, including native cells."""
    entries = [("title", slide.get("title", ""))]
    entries += [(f"bullet[{i}]", value) for i, value in enumerate(slide.get("bullets", []), 1)]
    for ai, asset in enumerate(slide.get("assets", []), 1):
        if not isinstance(asset, dict):
            continue
        if asset.get("caption"):
            entries.append((f"asset[{ai}].caption", asset["caption"]))
        if asset.get("kind") == "equation":
            entries.append((f"asset[{ai}].equation", asset.get("text", "")))
        if asset.get("kind") == "table":
            for ri, row in enumerate(asset.get("rows", []), 1):
                for ci, value in enumerate(row, 1):
                    entries.append((f"asset[{ai}].table[{ri},{ci}]", str(value)))
    return entries


def numeric_token_audit(slide, prefix):
    errors, records = [], []
    chunks = evidence_chunks(slide)
    support = []
    for context, text in chunks:
        for token in numeric_tokens(text):
            support.append((token["number"], token["unit"], context, token["token"]))
    for context, text in scientific_text_entries(slide):
        for token in numeric_tokens(text):
            matches = [{"context": scontext, "evidence_token": stoken}
                       for number, unit, scontext, stoken in support
                       if number == token["number"] and unit == token["unit"]]
            records.append({"field": context, "token": token["token"],
                            "canonical_number": token["number"], "unit": token["unit"],
                            "supported": bool(matches), "evidence_matches": matches})
            if not matches:
                shown = token["number"] + ((" " + token["unit"]) if token["unit"] else "")
                errors.append(f"{prefix} {context} numeric token {shown!r} lacks an exact boundary/unit/context match in evidence or allowed_numbers")
    return errors, records


def validate_spec(spec: dict, source_base: Path | None = None, check_assets=True):
    errors, warnings = [], []
    slides = spec.get("slides")
    if not isinstance(slides, list) or not slides:
        errors.append("deck_spec.slides must be a nonempty array")
        return errors, warnings
    declared = spec.get("slide_count", len(slides))
    if declared != len(slides):
        errors.append(f"slide_count={declared} but slides has {len(slides)} entries")
    if not isinstance(spec.get("audience"), str) or not spec.get("audience", "").strip():
        errors.append("audience is required")
    if not isinstance(spec.get("time_minutes"), (int, float)) or spec.get("time_minutes", 0) <= 0:
        errors.append("time_minutes must be positive")
    elif spec["time_minutes"] < len(slides) * 0.4:
        warnings.append("Allocated time is under 24 seconds per slide; narrative feasibility needs review")
    ids = set()
    for i, slide in enumerate(slides, 1):
        prefix = f"slide {i}"
        if not isinstance(slide, dict):
            errors.append(prefix + " must be an object")
            continue
        sid = slide.get("id")
        if not isinstance(sid, str) or not sid.strip() or sid in ids:
            errors.append(prefix + " needs a unique nonempty id")
        ids.add(sid)
        if slide.get("role") not in ROLES:
            errors.append(prefix + f" role must be one of {sorted(ROLES)}")
        if not isinstance(slide.get("title"), str) or not slide.get("title", "").strip():
            errors.append(prefix + " needs an assertion-evidence title")
        if slide.get("role") not in {"title", "references", "transition"} and not slide.get("claim", "").strip():
            errors.append(prefix + " needs an explicit claim")
        evidence = slide.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            errors.append(prefix + " needs page-level evidence")
            evidence = []
        eids = set()
        for j, ev in enumerate(evidence, 1):
            if not isinstance(ev, dict):
                errors.append(f"{prefix} evidence {j} must be an object")
                continue
            eid = ev.get("id")
            if not isinstance(eid, str) or not eid or eid in eids:
                errors.append(f"{prefix} evidence {j} needs a unique id")
            eids.add(eid)
            if ev.get("paper_page") is None and not ev.get("section"):
                errors.append(f"{prefix} evidence {eid} needs paper_page or section")
            if ev.get("paper_page") is not None and (not isinstance(ev["paper_page"], int) or ev["paper_page"] < 1):
                errors.append(f"{prefix} evidence {eid} paper_page must be a positive integer")
            if not any(ev.get(k) not in (None, "", [], {}) for k in
                       ("original_wording", "data", "figure", "table", "quote")):
                errors.append(f"{prefix} evidence {eid} needs original wording/data/figure/table")
        notes = slide.get("notes", "")
        if not isinstance(notes, str) or not notes.strip():
            errors.append(prefix + " needs native speaker-note source text")
        visible = " ".join([slide.get("title", "")] + slide.get("bullets", []))
        if notes.strip() and notes.strip() == visible.strip():
            errors.append(prefix + " notes merely duplicate visible text")
        if not slide.get("transition") and i < len(slides):
            warnings.append(prefix + " has no explicit transition")
        if slide.get("role") in {"results", "discussion", "limitations"} and not slide.get("caveats"):
            warnings.append(prefix + " should state source-bounded caveats in notes")
        numeric_errors, _numeric_records = numeric_token_audit(slide, prefix)
        errors.extend(numeric_errors)
        for asset in slide.get("assets", []):
            if not isinstance(asset, dict):
                errors.append(prefix + " asset must be an object")
                continue
            kind = asset.get("kind", "figure")
            if kind not in {"figure", "table", "equation"}:
                errors.append(prefix + f" unsupported asset kind {kind}")
            for eid in asset.get("evidence_ids", []):
                if eid not in eids:
                    errors.append(prefix + f" asset links unknown evidence id {eid}")
            if kind == "figure":
                if not asset.get("evidence_ids"):
                    errors.append(prefix + " figure needs evidence_ids")
                path = Path(asset.get("path", ""))
                if source_base and not path.is_absolute():
                    path = source_base / path
                if check_assets and (not asset.get("path") or not path.is_file()):
                    errors.append(prefix + f" figure file missing: {path}")
            elif kind == "table":
                rows = asset.get("rows")
                if not isinstance(rows, list) or not rows or not all(isinstance(r, list) for r in rows):
                    errors.append(prefix + " native table needs nonempty rows")
            elif kind == "equation" and not asset.get("text"):
                errors.append(prefix + " equation needs literal source text; use kind=figure for an original source crop")
    source = spec.get("source", {})
    if not isinstance(source, dict) or not source.get("citation"):
        warnings.append("source.citation is missing; do not invent one")
    return errors, warnings


def _set_run(run, size, color, bold=False, font="Aptos"):
    from pptx.util import Pt
    from pptx.dml.color import RGBColor
    run.font.name = font
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.color.rgb = RGBColor.from_string(color)


def _add_text(slide, name, bbox, paragraphs, size=20, color="222222", bold=False,
              bullet=False, font="Aptos"):
    from pptx.util import Inches
    box = slide.shapes.add_textbox(*[Inches(v) for v in bbox])
    box.name = name
    tf = box.text_frame
    tf.clear()
    tf.word_wrap = True
    if isinstance(paragraphs, str):
        paragraphs = [paragraphs]
    for i, item in enumerate(paragraphs):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        if isinstance(item, dict):
            text, psz, pbold = item["text"], item.get("font_size", size), item.get("bold", bold)
            pbullet = item.get("bullet", bullet)
        else:
            text, psz, pbold, pbullet = item, size, bold, bullet
        p.text = str(text)
        p.level = 0
        if pbullet:
            # python-pptx has no public bullet API; use a literal bullet rather than
            # pretending that paragraph formatting is a native list.
            p.text = "• " + str(text)
        for run in p.runs:
            _set_run(run, psz, color, pbold, font)
    return box


def _layout(prs, name=None):
    layouts = list(prs.slide_layouts)
    if name:
        for layout in layouts:
            if layout.name == name:
                return layout
        raise ToolError(f"Template layout not found: {name}")
    for preferred in ("Blank", "Title and Content"):
        for layout in layouts:
            if layout.name == preferred:
                return layout
    require(layouts, "Template has no slide layouts")
    return layouts[0]


def build_python_pptx(spec, output, asset_root):
    from pptx import Presentation
    from pptx.util import Inches, Pt
    template = spec.get("starting_deck") or spec.get("template")
    if template:
        tpath = Path(template)
        if not tpath.is_absolute():
            tpath = asset_root / tpath
        require(tpath.is_file(), f"Template/starting deck missing: {tpath}")
        prs = Presentation(str(tpath))
    else:
        prs = Presentation()
        prs.slide_width = Inches(spec.get("slide_width_in", 13.333333))
        prs.slide_height = Inches(spec.get("slide_height_in", 7.5))
    if spec.get("starting_deck"):
        require(spec.get("starting_deck_mode") in {"replace", "append"},
                "starting_deck_mode must explicitly be replace or append")
        if spec["starting_deck_mode"] == "replace":
            for sldid in list(prs.slides._sldIdLst):
                prs.part.drop_rel(sldid.rId)
                prs.slides._sldIdLst.remove(sldid)
    start = len(prs.slides)
    resolved = []
    for offset, item in enumerate(spec["slides"], 1):
        sn = start + offset
        slide = prs.slides.add_slide(_layout(prs, item.get("layout")))
        shapes = []
        box = _add_text(slide, "assertion-title", item.get("title_bbox", [0.65, 0.38, 12.0, 0.85]),
                        item["title"], item.get("title_font_size", 28), "17365D", True)
        shapes.append({"shape_id": box.shape_id, "name": box.name, "role": "title"})
        bullets = item.get("bullets", [])
        if bullets:
            bbox = item.get("body_bbox", [0.72, 1.48, 5.65, 4.95] if item.get("assets") else [0.8, 1.55, 11.75, 4.8])
            paras = [{"text": b, "bullet": True, "font_size": item.get("body_font_size", 20)} for b in bullets]
            box = _add_text(slide, "evidence-body", bbox, paras, item.get("body_font_size", 20))
            shapes.append({"shape_id": box.shape_id, "name": box.name, "role": "body"})
        for ai, asset in enumerate(item.get("assets", [])):
            bbox = asset.get("bbox", [6.65, 1.5, 5.95, 4.6])
            kind = asset.get("kind", "figure")
            if kind == "figure":
                path = Path(asset["path"])
                if not path.is_absolute():
                    path = asset_root / path
                data = path.read_bytes()
                fitted = contain_bbox(image_dimensions(data), bbox)
                pic = slide.shapes.add_picture(io.BytesIO(data), *[Inches(v) for v in fitted])
                pic.name = f"original-figure-{ai+1}"
                pic._element.nvPicPr.cNvPr.set("descr", asset.get("alt_text", "Original source figure") +
                    " | evidence: " + ",".join(asset.get("evidence_ids", [])))
                shapes.append({"shape_id": pic.shape_id, "name": pic.name, "role": "figure",
                               "source_path": str(path), "source_sha256": sha256(path),
                               "bbox": fitted, "native_size": image_dimensions(data)})
            elif kind == "table":
                rows = asset["rows"]
                frame = slide.shapes.add_table(len(rows), len(rows[0]), *[Inches(v) for v in bbox])
                frame.name = f"source-table-{ai+1}"
                for r, row in enumerate(rows):
                    for c, value in enumerate(row):
                        frame.table.cell(r, c).text = str(value)
                        for p in frame.table.cell(r, c).text_frame.paragraphs:
                            for run in p.runs:
                                run.font.size = Pt(asset.get("font_size", 15))
                shapes.append({"shape_id": frame.shape_id, "name": frame.name, "role": "table"})
            else:
                require(asset.get("text"), "python-pptx equation path requires literal source text; use a source crop otherwise")
                box = _add_text(slide, f"source-equation-{ai+1}", bbox, asset["text"],
                                asset.get("font_size", 20), font="Cambria Math")
                shapes.append({"shape_id": box.shape_id, "name": box.name, "role": "equation",
                               "literal_source_text": asset["text"]})
            if asset.get("caption"):
                cap = [bbox[0], min(float(spec.get("slide_height_in", 7.5)) - 0.65,
                                    bbox[1] + bbox[3] + 0.06), bbox[2], 0.45]
                box = _add_text(slide, f"source-caption-{ai+1}", cap, asset["caption"], 12, "44546A")
                shapes.append({"shape_id": box.shape_id, "name": box.name, "role": "caption"})
        labels = []
        for ev in item["evidence"]:
            bits = ([f"p.{ev['paper_page']}"] if ev.get("paper_page") is not None else [])
            bits += [str(ev[k]) for k in ("section",) if ev.get(k)]
            bits += [("Fig. " if k == "figure" else "Table ") + str(ev[k]) for k in ("figure", "table") if ev.get(k)]
            labels.append("; ".join(bits) or ev.get("source_id", "source"))
        footer = f"{sn} | " + " | ".join(labels)
        box = _add_text(slide, "evidence-footer", [0.65, prs.slide_height/914400 - 0.42,
                        prs.slide_width/914400 - 1.3, 0.25], footer, 9, "667788")
        shapes.append({"shape_id": box.shape_id, "name": box.name, "role": "evidence_footer"})
        notes = [item["notes"]]
        if item.get("transition"):
            notes.append("Transition: " + item["transition"])
        if item.get("caveats"):
            notes.append("Caveats: " + " ".join(item["caveats"]))
        notes.append("Evidence mapping:\n" + json.dumps(item["evidence"], ensure_ascii=False, indent=2))
        tf = slide.notes_slide.notes_text_frame
        require(tf is not None, "python-pptx could not access a native notes text frame")
        tf.text = "\n\n".join(notes)
        resolved.append({"slide": sn, "id": item["id"], "layout": slide.slide_layout.name,
                         "shapes": shapes, "native_notes": True, "evidence": item["evidence"]})
    require(output.resolve() != (Path(template).resolve() if template else None),
            "Refusing to overwrite template/starting deck")
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(output))
    return resolved


def source_record(spec, asset_root):
    record = {"citation": spec.get("source", {}).get("citation"),
              "source_id": spec.get("source", {}).get("source_id"), "inputs": []}
    source = spec.get("source", {})
    require(source.get("path"), "deck_spec.source.path must identify the actual read paper/source")
    if source.get("path"):
        path = Path(source["path"])
        if not path.is_absolute():
            path = asset_root / path
        require(path.is_file(), f"Actual paper/source is required but unavailable: {path}")
        digest = sha256(path)
        if source.get("sha256"):
            require(digest == source["sha256"], "Paper/source SHA-256 differs from deck_spec")
        record["inputs"].append({"role": "paper", "path": str(path), "sha256": digest})
    for key in ("template", "starting_deck"):
        if spec.get(key):
            path = Path(spec[key])
            if not path.is_absolute():
                path = asset_root / path
            require(path.is_file(), f"{key} missing: {path}")
            record["inputs"].append({"role": key, "path": str(path), "sha256": sha256(path)})
    return record


def geometry_and_notes(deck, require_notes=True, authored_start=0):
    errors, warnings, page_checks = [], [], []
    w, h = deck["slide_width_in"], deck["slide_height_in"]
    for slide in deck["slides"]:
        sn = slide["slide"]
        legacy = sn <= authored_start
        if not legacy and require_notes and not slide["native_notes"]:
            errors.append(f"new slide {sn} has no actual nonempty native notes part")
        elif not legacy and require_notes and "Evidence mapping:" not in slide.get("notes", ""):
            errors.append(f"new slide {sn} native notes lack Evidence mapping")
        checks = []
        for shape in slide["shapes"]:
            b = shape.get("bbox")
            if not b:
                continue
            x, y, bw, bh = b
            if not legacy and (min(bw, bh) <= 0 or x < -0.01 or y < -0.01 or x+bw > w+0.02 or y+bh > h+0.02):
                errors.append(f"new slide {sn} shape {shape['shape_id']} out of bounds: {b}")
            item = {"shape_id": shape["shape_id"], "bbox": b}
            if shape["type"] == "picture" and shape.get("native_size") and bw > 0 and bh > 0:
                native = shape["native_size"][0]/shape["native_size"][1]
                actual = bw/bh
                ratio_error = abs(actual-native)/native
                item["aspect_relative_error"] = ratio_error
                if not legacy and ratio_error > 0.025 and "allow-distort" not in (shape.get("descr") or ""):
                    errors.append(f"new slide {sn} picture {shape['shape_id']} aspect ratio differs by {ratio_error:.1%}")
            checks.append(item)
        page_checks.append({"slide": sn, "legacy": legacy, "layout": slide.get("layout"),
                            "shapes": checks, "native_notes": slide["native_notes"]})
    return errors, warnings, page_checks


def expected_footer(slide, slide_number):
    labels = []
    for ev in slide["evidence"]:
        bits = ([f"p.{ev['paper_page']}"] if ev.get("paper_page") is not None else [])
        bits += [str(ev[k]) for k in ("section",) if ev.get(k)]
        bits += [("Fig. " if k == "figure" else "Table ") + str(ev[k])
                 for k in ("figure", "table") if ev.get(k)]
        labels.append("; ".join(bits) or ev.get("source_id", "source"))
    return f"{slide_number} | " + " | ".join(labels)


def expected_notes(slide):
    sections = [slide["notes"]]
    if slide.get("transition"):
        sections.append("Transition: " + slide["transition"])
    if slide.get("caveats"):
        sections.append("Caveats: " + " ".join(slide["caveats"]))
    sections.append("Evidence mapping:\n" + json.dumps(slide["evidence"], ensure_ascii=False, indent=2))
    return "\n\n".join(sections)


def resolve_asset(value, asset_root):
    path = Path(value)
    return path if path.is_absolute() else Path(asset_root)/path


def final_scientific_validation(deck, spec, asset_root, authored_start):
    """Compare actual final OOXML content, not merely the authoring spec."""
    errors, records = [], []
    for offset, item in enumerate(spec.get("slides", []), 1):
        sn = authored_start + offset
        if sn > len(deck["slides"]):
            errors.append(f"Authored slide {item.get('id')} is missing at final position {sn}")
            continue
        actual = deck["slides"][sn-1]
        shapes = actual["shapes"]
        by_name = {}
        for shape in shapes:
            by_name.setdefault(shape.get("name"), []).append(shape)
        expected_names = {"assertion-title", "evidence-footer"}
        if item.get("bullets"):
            expected_names.add("evidence-body")
        for ai, asset in enumerate(item.get("assets", []), 1):
            kind = asset.get("kind", "figure")
            expected_names.add({"figure": f"original-figure-{ai}", "table": f"source-table-{ai}",
                                "equation": f"source-equation-{ai}"}[kind])
            if asset.get("caption"):
                expected_names.add(f"source-caption-{ai}")
        generated = {s.get("name") for s in shapes if s.get("name") in expected_names or
                     re.match(r"^(?:assertion-title|evidence-body|evidence-footer|original-figure-\d+|source-(?:table|equation|caption)-\d+)$", s.get("name") or "")}
        missing = sorted(expected_names-generated)
        extra = sorted(generated-expected_names)
        if missing or extra:
            errors.append(f"slide {sn} generated-shape mismatch; missing={missing}, extra={extra}")
        unexpected_objects = [s.get("name") for s in shapes if s.get("name") not in generated and
                              not (s.get("type") == "text" and s.get("placeholder") and not (s.get("text") or "").strip())]
        if unexpected_objects:
            errors.append(f"slide {sn} has unexpected visible/non-placeholder objects absent from deck_spec: {unexpected_objects}")
        slide_record = {"slide": sn, "id": item.get("id"), "checks": []}

        def check_text(name, expected, normalize=None):
            found = by_name.get(name, [])
            if len(found) != 1:
                errors.append(f"slide {sn} expected exactly one {name}, found {len(found)}")
                return
            observed = found[0].get("text") or ""
            if normalize:
                observed = normalize(observed)
            ok = observed == expected
            slide_record["checks"].append({"shape": name, "kind": "visible_text", "pass": ok,
                                           "expected_sha256": hashlib.sha256(str(expected).encode()).hexdigest(),
                                           "actual_sha256": hashlib.sha256(observed.encode()).hexdigest()})
            if not ok:
                errors.append(f"slide {sn} {name} visible text differs from deck_spec")

        check_text("assertion-title", item["title"])
        check_text("evidence-footer", expected_footer(item, sn))
        if item.get("bullets"):
            check_text("evidence-body", "\n".join(item["bullets"]),
                       lambda value: "\n".join(re.sub(r"^• ", "", line) for line in value.split("\n")))
        for ai, asset in enumerate(item.get("assets", []), 1):
            kind = asset.get("kind", "figure")
            if kind == "table":
                name = f"source-table-{ai}"
                found = by_name.get(name, [])
                expected = [[str(v) for v in row] for row in asset.get("rows", [])]
                observed = found[0].get("table_rows") if len(found) == 1 else None
                ok = observed == expected
                slide_record["checks"].append({"shape": name, "kind": "native_table_cells", "pass": ok,
                                               "expected_rows": expected, "actual_rows": observed})
                if not ok:
                    errors.append(f"slide {sn} {name} native table cells differ from deck_spec")
            elif kind == "equation":
                check_text(f"source-equation-{ai}", asset.get("text", ""))
            else:
                name = f"original-figure-{ai}"
                found = by_name.get(name, [])
                expected_hash = asset.get("sha256")
                source = resolve_asset(asset.get("path", ""), asset_root)
                if source.is_file():
                    actual_source_hash = sha256(source)
                    if expected_hash and expected_hash != actual_source_hash:
                        errors.append(f"slide {sn} {name} source bytes differ from declared sha256")
                    expected_hash = actual_source_hash
                if not expected_hash:
                    errors.append(f"slide {sn} {name} cannot establish source hash: {source}")
                observed = found[0].get("image_sha256") if len(found) == 1 else None
                ok = bool(expected_hash and observed == expected_hash)
                slide_record["checks"].append({"shape": name, "kind": "embedded_media_sha256", "pass": ok,
                                               "expected_sha256": expected_hash, "actual_sha256": observed})
                if not ok:
                    errors.append(f"slide {sn} {name} embedded image/media hash differs from original source")
                if len(found) == 1:
                    for eid in asset.get("evidence_ids", []):
                        if eid not in (found[0].get("descr") or ""):
                            errors.append(f"slide {sn} {name} lacks evidence ID {eid} on intended picture")
            if asset.get("caption"):
                check_text(f"source-caption-{ai}", asset["caption"])
        notes_ok = actual.get("notes") == expected_notes(item)
        slide_record["checks"].append({"kind": "native_notes_exact", "pass": notes_ok})
        if not notes_ok:
            errors.append(f"slide {sn} native speaker notes/evidence mapping differ from deck_spec")
        _numeric_errors, numeric_records = numeric_token_audit(item, f"slide {sn}")
        slide_record["numeric_tokens"] = numeric_records
        records.append(slide_record)
    return errors, records


def legacy_preservation_errors(starting, final):
    errors = []
    if starting["slide_count"] > final["slide_count"]:
        return ["Append output has fewer slides than the starting deck"]
    if (starting["slide_width_in"], starting["slide_height_in"]) != (final["slide_width_in"], final["slide_height_in"]):
        errors.append("Append changed legacy slide dimensions")
    for old, new in zip(starting["slides"], final["slides"]):
        sn = old["slide"]
        old_shapes = {s["shape_id"]: (s.get("xml_sha256"), s.get("image_sha256")) for s in old["shapes"]}
        new_shapes = {s["shape_id"]: (s.get("xml_sha256"), s.get("image_sha256")) for s in new["shapes"]}
        if (old_shapes != new_shapes or old.get("notes") != new.get("notes") or
                old.get("layout_part") != new.get("layout_part") or
                old.get("framework_sha256") != new.get("framework_sha256")):
            errors.append(f"legacy slide {sn} objects, notes, media, or layout were not preserved")
    return errors


def validate_deck(deck_path, spec, report_path, render_dir=None, render=False, asset_root=None):
    deck = inspect_pptx(deck_path)
    asset_root = Path(asset_root or Path(report_path).parent)
    errors, warnings = validate_spec(spec, source_base=asset_root, check_assets=False)
    authored_start = 0
    if spec.get("starting_deck_mode") == "append":
        require(spec.get("starting_deck"), "Append mode requires starting_deck")
        starting_path = resolve_asset(spec["starting_deck"], asset_root)
        require(starting_path.is_file(), f"Starting deck missing for append preservation validation: {starting_path}")
        starting = inspect_pptx(starting_path)
        authored_start = starting["slide_count"]
        errors.extend(legacy_preservation_errors(starting, deck))
    expected_count = authored_start + len(spec.get("slides", []))
    if deck["slide_count"] != expected_count:
        errors.append(f"PPTX has {deck['slide_count']} slides; expected {expected_count} including legacy slides")
    e, w, pages = geometry_and_notes(deck, require_notes=True, authored_start=authored_start)
    errors += e
    warnings += w
    scientific_errors, scientific_checks = final_scientific_validation(deck, spec, asset_root, authored_start)
    errors.extend(scientific_errors)
    for i, slide in enumerate(deck["slides"]):
        if not slide.get("layout_part"):
            errors.append(f"slide {i+1} has no master/layout relationship")
    render_record = {"status": "not_requested"}
    if render or render_dir:
        target = Path(render_dir) if render_dir else report_path.parent / "rendered"
        render_record = render_pptx(deck_path, target)
        if len(render_record["pages"]) != deck["slide_count"]:
            errors.append("Render page count differs from slide count")
    report = {"all_pass": not errors, "deck_sha256": deck["sha256"],
              "slide_count": deck["slide_count"], "authored_start": authored_start,
              "errors": errors, "warnings": warnings, "page_checks": pages,
              "scientific_content_checks": scientific_checks, "render": render_record,
              "scientific_accuracy": "not_certified_by_technical_validation"}
    write_json(report_path, report)
    require(not errors, "Deck validation failed; see " + str(report_path))
    return report


def ocr_pdf_page(paper, page_number):
    tesseract = shutil.which("tesseract")
    require(tesseract, "OCR was required but tesseract is unavailable; source remains inability-to-read/partial")
    with tempfile.TemporaryDirectory(prefix="paper-ocr-") as tmp:
        image = Path(tmp)/"page.png"
        try:
            import fitz
            doc = fitz.open(str(paper))
            pix = doc[page_number-1].get_pixmap(matrix=fitz.Matrix(2.5, 2.5), alpha=False)
            pix.save(str(image))
        except ImportError:
            renderer = shutil.which("pdftoppm")
            require(renderer, "OCR requires PyMuPDF or pdftoppm to render the scanned page")
            prefix = Path(tmp)/"rendered"
            proc = subprocess.run([renderer, "-f", str(page_number), "-l", str(page_number),
                                   "-singlefile", "-r", "180", "-png", str(paper), str(prefix)],
                                  capture_output=True, text=True, timeout=90)
            require(proc.returncode == 0, f"OCR page rendering failed: {proc.stderr}")
            image = prefix.with_suffix(".png")
        proc = subprocess.run([tesseract, str(image), "stdout"], capture_output=True,
                              text=True, timeout=90)
        require(proc.returncode == 0, f"tesseract OCR failed on page {page_number}: {proc.stderr}")
        return proc.stdout


def extract_source(paper, output_dir, ocr=False, min_chars=20):
    paper = Path(paper)
    require(paper.is_file() and paper.suffix.lower() == ".pdf", "extract requires an existing PDF")
    require(isinstance(min_chars, int) and min_chars >= 0, "min_chars must be a nonnegative integer")
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    record = {"source_path": str(paper), "source_sha256": sha256(paper), "status": "in_progress",
              "method": None, "pages": [], "limitations": [], "errors": [],
              "minimum_nonwhitespace_alphanumeric_characters": min_chars}
    try:
        import fitz
        doc = fitz.open(str(paper))
        for i, page in enumerate(doc, 1):
            text = page.get_text("text")
            name = f"page-{i:03d}.txt"
            (output_dir / name).write_text(text, encoding="utf-8")
            record["pages"].append({"page": i, "text_file": name, "characters": len(text),
                                    "readable_characters": sum(c.isalnum() for c in text),
                                    "page_rect": list(page.rect)})
        record["method"] = "PyMuPDF " + getattr(fitz, "__version__", "unknown")
    except ImportError:
        pdftotext = shutil.which("pdftotext")
        require(pdftotext, "Neither PyMuPDF nor pdftotext is available for source extraction")
        target = output_dir / "source-layout.txt"
        proc = subprocess.run([pdftotext, "-layout", str(paper), str(target)],
                              capture_output=True, text=True, timeout=90)
        require(proc.returncode == 0, f"pdftotext failed: {proc.stderr}")
        pages = target.read_text(encoding="utf-8").split("\f")
        if len(pages) > 1 and not pages[-1].strip():
            pages.pop()
        for i, text in enumerate(pages, 1):
            name = f"page-{i:03d}.txt"
            (output_dir / name).write_text(text, encoding="utf-8")
            record["pages"].append({"page": i, "text_file": name, "characters": len(text),
                                    "readable_characters": sum(c.isalnum() for c in text)})
        record["method"] = "pdftotext -layout"
        record["limitations"].append("Fallback text coordinates and embedded-image inventory unavailable")
    require(record["pages"], "PDF extraction produced no pages; inability to read source")
    for page in record["pages"]:
        low = page["readable_characters"] < min_chars
        page["read_status"] = "low_text_requires_ocr" if low else "text_layer_read"
        page["requires_ocr"] = low
        if low and ocr:
            try:
                text = ocr_pdf_page(paper, page["page"])
                (output_dir/page["text_file"]).write_text(text, encoding="utf-8")
                page["characters"] = len(text)
                page["readable_characters"] = sum(c.isalnum() for c in text)
                page["ocr_attempted"] = True
                page["ocr_succeeded"] = page["readable_characters"] >= min_chars
                page["read_status"] = "ocr_read" if page["ocr_succeeded"] else "ocr_insufficient"
                page["requires_ocr"] = not page["ocr_succeeded"]
                record["method"] += " + tesseract OCR"
            except ToolError as exc:
                page["ocr_attempted"] = True
                page["ocr_succeeded"] = False
                page["ocr_error"] = str(exc)
                page["read_status"] = "inability_to_read"
    blocked = [p["page"] for p in record["pages"] if p["requires_ocr"]]
    if blocked:
        record["status"] = "partial"
        record["errors"].append("Empty/low-text/scanned PDF pages require OCR or explicit inability-to-read handling: " +
                                ", ".join(map(str, blocked)))
        record["limitations"].append("Do not author scientific slide content from unread pages; supply OCR or verified original-page evidence")
    else:
        record["status"] = "success"
    write_json(output_dir / "source_pages.json", record)
    write_json(output_dir / "result.json", {"status": record["status"], "artifacts": {
        "source_inventory": "source_pages.json"}, "sources": [record["source_sha256"]],
        "errors": record["errors"], "uncertainty": record["limitations"]})
    return record


def crop_source(paper, page, bbox, dpi, output):
    require(len(bbox) == 4 and all(0 <= float(v) <= 1 for v in bbox),
            "crop bbox must be normalized x,y,width,height within [0,1]")
    x, y, w, h = map(float, bbox)
    require(x+w <= 1.00001 and y+h <= 1.00001 and w > 0 and h > 0,
            "crop bbox exceeds page or has nonpositive size")
    paper = Path(paper)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        import fitz
        doc = fitz.open(str(paper))
        require(1 <= page <= len(doc), "PDF page out of range")
        p = doc[page-1]
        rect = p.rect
        clip = fitz.Rect(rect.x0+x*rect.width, rect.y0+y*rect.height,
                         rect.x0+(x+w)*rect.width, rect.y0+(y+h)*rect.height)
        pix = p.get_pixmap(matrix=fitz.Matrix(dpi/72, dpi/72), clip=clip, alpha=False)
        pix.save(str(output))
        method = "PyMuPDF source-page crop"
    except ImportError:
        ppm = shutil.which("pdftoppm")
        require(ppm, "Neither PyMuPDF nor pdftoppm is available for source cropping")
        from PIL import Image
        with tempfile.TemporaryDirectory(prefix="source-crop-") as tmp:
            prefix = Path(tmp)/"page"
            proc = subprocess.run([ppm, "-f", str(page), "-l", str(page), "-singlefile",
                                   "-r", str(dpi), "-png", str(paper), str(prefix)],
                                  capture_output=True, text=True, timeout=90)
            require(proc.returncode == 0, f"pdftoppm crop rendering failed: {proc.stderr}")
            with Image.open(str(prefix)+".png") as im:
                crop = im.crop((round(x*im.width), round(y*im.height),
                                round((x+w)*im.width), round((y+h)*im.height)))
                crop.save(output)
        method = "pdftoppm source-page crop + Pillow; no redraw/resampling after crop"
    record = {"paper": str(paper), "paper_sha256": sha256(paper), "page": page,
              "normalized_bbox": [x, y, w, h], "dpi": dpi, "method": method,
              "output_sha256": sha256(output)}
    write_json(output.with_suffix(output.suffix+".json"), record)
    return record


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
               "resolvedspec": "resolved_spec", "sourcerecord": "source_record", "errors": "errors",
               "issues": "errors", "uncertainty": "uncertainty", "limitations": "uncertainty",
               "sources": "sources", "provenance": "sources", "artifacts": "artifacts", "backend": "backend",
               "pdf": "pdf", "preview": "pdf", "contractvalidation": "contract_validation", "allpass": "all_pass"}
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
    artifact_roles = {"pptx", "validation", "evidence", "changes", "resolved_spec", "source_record", "pdf"}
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
        if role in {"pptx", "validation", "evidence", "changes", "resolved_spec", "source_record", "pdf"} and value is not None:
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


def prepare_output(path, overwrite=False):
    path = Path(path)
    if path.exists() and any(path.iterdir()):
        require(overwrite, f"Output directory is nonempty: {path}; use --overwrite")
    path.mkdir(parents=True, exist_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("inspect", help="Inspect PPTX slides, objects, layouts, notes, and geometry")
    p.add_argument("--deck", required=True)
    p.add_argument("--report", required=True)
    p = sub.add_parser("extract", help="Extract page-indexed source text without authoring claims")
    p.add_argument("--paper", required=True)
    p.add_argument("--output-dir", required=True)
    p.add_argument("--ocr", action="store_true", help="Attempt local tesseract OCR for empty/low-text pages")
    p.add_argument("--min-page-chars", type=int, default=20)
    p = sub.add_parser("crop", help="Crop original PDF page pixels; never generatively redraw")
    p.add_argument("--paper", required=True)
    p.add_argument("--page", required=True, type=int)
    p.add_argument("--bbox", required=True, nargs=4, type=float, metavar=("X", "Y", "W", "H"))
    p.add_argument("--dpi", type=int, default=220)
    p.add_argument("--output", required=True)
    p = sub.add_parser("build", help="Build native editable slides from an authored deck_spec")
    p.add_argument("--spec", required=True)
    p.add_argument("--output-dir", required=True)
    p.add_argument("--asset-root")
    p.add_argument("--backend", choices=["auto", "python-pptx", "ooxml"], default="auto")
    p.add_argument("--render", action="store_true")
    p.add_argument("--overwrite", action="store_true")
    p.add_argument("--output-name", help="Portable relative PPTX name, including nested directories")
    p.add_argument("--case", help="case.json supplying exact case_id and current output_contract")
    p = sub.add_parser("validate", help="Validate an actual built deck and optionally render it")
    p.add_argument("--deck", required=True)
    p.add_argument("--spec", required=True)
    p.add_argument("--report", required=True)
    p.add_argument("--asset-root")
    p.add_argument("--render-dir")
    p.add_argument("--render", action="store_true")
    args = parser.parse_args(argv)
    out = Path(args.output_dir) if args.command == "build" else Path(getattr(args, "output_dir", getattr(args, "report", "result.json"))).parent
    known_case_id, fields = None, []
    try:
        if args.command == "build":
            out.mkdir(parents=True, exist_ok=True)
            if args.case:
                case = load_json(args.case)
                known_case_id = case.get("case_id")
                require(known_case_id is not None, "case.json is missing exact case_id")
                raw_contract = case.get("output_contract")
                if raw_contract is None and isinstance(case.get("task"), dict):
                    raw_contract = case["task"].get("output_contract")
                fields = normalize_contract(raw_contract)
            spec = load_json(args.spec)
            if known_case_id is None:
                known_case_id = spec.get("case_id")
            prepare_output(out, args.overwrite)
            initial = {"status": "in_progress", "case_id": known_case_id, "artifacts": {}, "sources": [],
                       "evidence": None, "changes": None, "uncertainty": ["Build has not completed"], "errors": []}
            populate_contract(initial, fields, {"case_id": known_case_id, "status": "in_progress",
                                                "artifacts": {}, "errors": []}, out)
            write_json(out/"result.json", initial)
        if args.command == "inspect":
            write_json(args.report, inspect_pptx(args.deck))
            return 0
        if args.command == "extract":
            extracted = extract_source(args.paper, args.output_dir, args.ocr, args.min_page_chars)
            return 0 if extracted["status"] == "success" else 2
        if args.command == "crop":
            crop_source(args.paper, args.page, args.bbox, args.dpi, args.output)
            return 0
        spec = load_json(args.spec)
        spec_case_id = spec.get("case_id")
        if known_case_id is None:
            known_case_id = spec_case_id
        elif spec_case_id is not None:
            require(spec_case_id == known_case_id, "deck_spec.case_id differs from case.json case_id")
        root = Path(args.asset_root or Path(args.spec).parent)
        if args.command == "validate":
            validate_deck(Path(args.deck), spec, Path(args.report), args.render_dir, args.render, root)
            return 0
        errors, warnings = validate_spec(spec, root)
        require(not errors, "Invalid deck_spec:\n- " + "\n- ".join(errors))
        sources = source_record(spec, root)
        backend = backend_name(args.backend)
        pptx_rel = portable_path(args.output_name, "--output-name") if args.output_name else field_path(fields, "pptx", "academic-slides.pptx")
        require(PurePosixPath(pptx_rel).suffix.lower() == ".pptx", "Output PPTX name must end in .pptx")
        validation_rel = field_path(fields, "validation", "validation.json")
        evidence_rel = field_path(fields, "evidence", "evidence_map.json")
        changes_rel = field_path(fields, "changes", "change_record.json")
        resolved_rel = field_path(fields, "resolved_spec", "deck_spec.resolved.json")
        source_rel = field_path(fields, "source_record", "source_record.json")
        pdf_rel = field_path(fields, "pdf", "rendered/preview.pdf")
        deck_path = out/pptx_rel
        require(deck_path.resolve() != Path(args.spec).resolve(), "Refusing to overwrite input")
        if backend == "python-pptx":
            resolved = build_python_pptx(spec, deck_path, root)
        else:
            require(not spec.get("template") and not spec.get("starting_deck"),
                    "OOXML fallback cannot safely adopt an external master; install python-pptx for template/starting-deck builds")
            resolved = build_ooxml_deck(spec, deck_path, root)
        write_json(out/source_rel, sources)
        write_json(out/resolved_rel, {**spec, "resolved_slides": resolved, "builder_backend": backend})
        write_json(out/evidence_rel, {"slides": resolved,
                   "mapping_granularity": "paper page/section/figure/table/original wording/data as supplied"})
        write_json(out/changes_rel, {"version": 1, "operation": "source_spec_to_deck",
                   "backend": backend, "transformations": ["native text/table creation", "original-image aspect-preserving contain fit", "native notes evidence append"],
                   "scientific_values_changed": False, "warnings": warnings, "versions": package_version()})
        report = validate_deck(deck_path, spec, out/validation_rel,
                               out/"rendered" if args.render else None, args.render, root)
        if args.render and pdf_rel != "rendered/preview.pdf":
            require(pdf_rel.startswith("rendered/"), "Custom PDF contract path must be under rendered/")
            (out/pdf_rel).parent.mkdir(parents=True, exist_ok=True)
            os.replace(out/"rendered/preview.pdf", out/pdf_rel)
            report["render"]["pdf"] = pdf_rel
            write_json(out/validation_rel, report)
        artifacts = {"pptx": pptx_rel, "resolved_deck_spec": resolved_rel, "evidence_map": evidence_rel,
                     "source_record": source_rel, "change_record": changes_rel, "validation": validation_rel}
        if args.render:
            artifacts.update({"pdf": pdf_rel, "png_directory": "rendered"})
        uncertainty = warnings + ["Technical checks do not certify scientific accuracy or replace visual render review"]
        portable_sources = [{"role": item["role"], "name": Path(item["path"]).name,
                             "sha256": item["sha256"]} for item in sources["inputs"]]
        values = {"case_id": known_case_id, "status": "success", "pptx": pptx_rel,
                  "resolved_spec": resolved_rel, "evidence": evidence_rel, "changes": changes_rel,
                  "source_record": source_rel, "validation": validation_rel,
                  "pdf": pdf_rel if args.render else None, "sources": portable_sources,
                  "artifacts": artifacts, "errors": [], "backend": backend,
                  "all_pass": report["all_pass"], "uncertainty": uncertainty}
        result = {"status": "success", "case_id": known_case_id, "artifacts": artifacts,
                  "sources": portable_sources, "evidence": evidence_rel, "uncertainty": uncertainty,
                  "changes": changes_rel, "errors": [], "builder_backend": backend, "versions": package_version()}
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
        for key, value in artifacts.items():
            if key == "png_directory":
                require((out/value).is_dir(), f"result.json references missing directory {value}")
            else:
                require((out/value).is_file(), f"result.json references missing artifact {value}")
        return 0 if result["status"] == "success" else 2
    except ToolError as exc:
        if args.command == "build":
            try:
                errors = [str(exc)]
                result = {"status": "failed", "case_id": known_case_id, "artifacts": {}, "sources": [],
                          "evidence": None, "uncertainty": [], "changes": None, "errors": errors}
                populate_contract(result, fields, {"case_id": known_case_id, "status": "failed",
                                                   "errors": errors, "artifacts": {}}, out)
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
        if args.command == "build":
            try:
                errors = [f"{type(exc).__name__}: {exc}"]
                result = {"status": "failed", "case_id": known_case_id, "artifacts": {}, "sources": [],
                          "evidence": None, "uncertainty": ["Unexpected execution failure"],
                          "changes": None, "errors": errors}
                populate_contract(result, fields, {"case_id": known_case_id, "status": "failed",
                                                   "errors": errors, "artifacts": {}}, out)
                write_json(out/"result.json", result)
            except Exception:
                pass
        print(f"UNEXPECTED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
