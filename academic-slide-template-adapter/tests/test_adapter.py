#!/usr/bin/env python3
"""Same-master and independently produced real cross-master adaptation tests."""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

PACKAGE = Path(__file__).resolve().parents[1]
TOOL = PACKAGE / "scripts" / "adapter.py"
sys.path.insert(0, str(PACKAGE / "scripts"))
from pptx_ooxml import (build_ooxml_deck, zip_parts, save_parts, parse, xml,
                        P, A, R, RT, REL, q, add_relationship)
ROOT = Path(os.environ.get("TEMPLATE_ADAPTER_TEST_ROOT", "/tmp/academic-slide-template-adapter-tests"))
ROOT.mkdir(parents=True, exist_ok=True)


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run(*args, system_python=False):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    executable = "/usr/bin/python3" if system_python else sys.executable
    return subprocess.run([executable, "-B", *map(str, args)], capture_output=True, text=True, timeout=240, env=env)


def fragment(markup):
    return parse((f'<root xmlns:p="{P}" xmlns:a="{A}" xmlns:r="{R}">' + markup + "</root>").encode())[0]


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="synthetic-", dir=ROOT))
        from PIL import Image, ImageDraw
        image = self.work / "figure.png"
        im = Image.new("RGB", (800, 500), "white")
        d = ImageDraw.Draw(im)
        d.rectangle((100, 100, 700, 400), fill="#2e75b6")
        d.text((20, 20), "SYNTHETIC ORIGINAL", fill="black")
        im.save(image)
        self.image = image
        self.spec = {"slides": [
            {"id": "one", "title": "Unspecified science remains exactly unchanged", "bullets": ["Keep this wording and note."],
             "evidence": [{"id": "e1", "paper_page": 1, "original_wording": "Synthetic source page one."}],
             "notes": "Original transition and caveat.", "transition": "Next.", "caveats": ["Synthetic."]},
            {"id": "two", "title": "The synthetic treatment mean is 42% higher than control",
             "bullets": ["The source reports a 42% difference."],
             "evidence": [{"id": "e2", "paper_page": 2, "section": "Results", "figure": "1",
                            "original_wording": "The simulated treatment mean is 42% higher than the simulated control mean."}],
             "assets": [{"kind": "figure", "path": str(image), "evidence_ids": ["e2"]}],
             "notes": "Original interpretation note.", "transition": "End.", "caveats": ["No interval."]}
        ]}
        self.starting = self.work / "starting.pptx"
        self.template = self.work / "same-template.pptx"
        build_ooxml_deck(self.spec, self.starting, self.work)
        build_ooxml_deck(self.spec, self.template, self.work)
        # Deliberately distort the starting picture; adaptation must restore its
        # original aspect ratio without changing image bytes or scientific text.
        parts = zip_parts(self.starting)
        root = parse(parts["ppt/slides/slide2.xml"])
        ext = root.find(".//" + q(P, "pic") + "/" + q(P, "spPr") + "/" + q(A, "xfrm") + "/" + q(A, "ext"))
        ext.set("cx", str(4*914400))
        ext.set("cy", str(4*914400))
        parts["ppt/slides/slide2.xml"] = xml(root)
        save_parts(self.starting, parts)
        self.mapping = json.loads((PACKAGE / "assets" / "template_map.example.json").read_text(encoding="utf-8"))
        self.refresh_hashes()
        self.map_path = self.work / "template_map.json"
        save(self.map_path, self.mapping)

    def refresh_hashes(self, starting=None, template=None):
        self.mapping["base_sha256"] = hashlib.sha256((starting or self.starting).read_bytes()).hexdigest()
        self.mapping["template_sha256"] = hashlib.sha256((template or self.template).read_bytes()).hexdigest()

    def make_independent_template(self):
        template = self.work / "independent-libreoffice-template.pptx"
        made = run(PACKAGE / "tests" / "independent_template_uno.py", template, system_python=True)
        if made.returncode != 0:
            self.skipTest("Independent LibreOffice UNO producer unavailable: " + made.stderr[-1000:])
        return template

    def dynamic_case(self, case_id="case-cross-master-Δ42"):
        case = json.loads((PACKAGE / "assets" / "case.example.json").read_text(encoding="utf-8"))
        case["case_id"] = case_id
        path = self.work / "case.json"
        save(path, case)
        return path

    def test_same_master_layout_typography_figure_footer_render_and_failure(self):
        inspected = run(TOOL, "inspect", "--deck", self.template, "--report", self.work / "template-inspection.json")
        self.assertEqual(inspected.returncode, 0, inspected.stderr)
        report = json.loads((self.work / "template-inspection.json").read_text())
        self.assertGreaterEqual(len(report["layouts"]), 2)
        self.assertTrue(report["themes"][0]["major_font"])
        backend = os.environ.get("PPT_TEST_BACKEND", "auto")
        made = run(TOOL, "apply", "--template", self.template, "--starting-deck", self.starting,
                   "--map", self.map_path, "--output-dir", self.work / "out", "--backend", backend, "--render")
        self.assertEqual(made.returncode, 0, made.stderr)
        out = self.work / "out"
        self.assertTrue((out / "adapted-deck.pptx").is_file())
        self.assertTrue((out / "rendered" / "preview.pdf").is_file())
        self.assertEqual(len(list((out / "rendered").glob("slide-*.png"))), 2)
        validation = json.loads((out / "validation.json").read_text())
        self.assertTrue(validation["all_pass"], validation["errors"])
        self.assertTrue(validation["scientific_text_and_notes_preserved"])
        self.assertTrue(validation["original_image_bytes_preserved"])
        final = run(TOOL, "inspect", "--deck", out / "adapted-deck.pptx", "--report", self.work / "final-inspection.json")
        self.assertEqual(final.returncode, 0, final.stderr)
        deck = json.loads((self.work / "final-inspection.json").read_text())
        self.assertTrue(all(s["layout"] == "Blank" for s in deck["slides"]))
        for i, slide in enumerate(deck["slides"], 1):
            names = {s["name"]: s for s in slide["shapes"]}
            self.assertEqual(names["adapter-page-number"]["text"], str(i))
            self.assertEqual(names["adapter-footer"]["text"], self.mapping["footer"]["text"])
        pic = next(s for s in deck["slides"][1]["shapes"] if s["type"] == "picture")
        self.assertLess(abs((pic["bbox"][2]/pic["bbox"][3])-(800/500))/(800/500), .025)
        checked = run(TOOL, "validate", "--template", self.template, "--starting-deck", self.starting,
                      "--map", self.map_path, "--output", out / "adapted-deck.pptx",
                      "--report", self.work / "revalidation.json")
        self.assertEqual(checked.returncode, 0, checked.stderr)

        self.mapping["slides"][1]["layout"] = "Missing Layout"
        save(self.map_path, self.mapping)
        bad = run(TOOL, "apply", "--template", self.template, "--starting-deck", self.starting,
                  "--map", self.map_path, "--output-dir", self.work / "bad", "--backend", backend)
        self.assertEqual(bad.returncode, 2)
        self.assertIn("missing template layout", bad.stderr)
        self.assertFalse((self.work / "bad" / "adapted-deck.pptx").exists())
        failure = json.loads((self.work / "bad" / "result.json").read_text())
        self.assertEqual(failure["case_id"], self.mapping["case_id"])

    def test_real_cross_master_native_table_dynamic_contract_render_and_image_tamper(self):
        # A third native-table slide makes text/picture/table coverage explicit.
        self.spec["slides"].append({
            "id": "three", "title": "Native table α = 0.05 ± 0.01", "bullets": ["Cell provenance stays exact."],
            "assets": [{"kind": "table", "bbox": [1.0, 2.6, 10.8, 2.0],
                        "rows": [["Group", "Δ (%)", "95% CI"], ["Treatment", "42", "[38, 46]"]]}],
            "evidence": [{"id": "e3", "paper_page": 3, "section": "Results", "table": "1",
                          "original_wording": "Treatment Δ = 42%; 95% CI [38, 46]."}],
            "notes": "Native table note: do not recompute Δ or confidence limits."})
        build_ooxml_deck(self.spec, self.starting, self.work)
        # Detached real body placeholders need source-role retention even when
        # their arbitrary object names do not contain the word "body".
        renamed_parts = zip_parts(self.starting)
        for slide_name in ("ppt/slides/slide1.xml", "ppt/slides/slide2.xml", "ppt/slides/slide3.xml"):
            slide_root = parse(renamed_parts[slide_name])
            for cnv in slide_root.findall(".//" + q(P, "cNvPr")):
                if cnv.get("name") == "evidence-body":
                    cnv.set("name", "Text Placeholder 7")
            renamed_parts[slide_name] = xml(slide_root)
        save_parts(self.starting, renamed_parts)
        independent = self.make_independent_template()
        self.mapping["case_id"] = "case-cross-master-Δ42"
        self.mapping["slides"].append({"slide": 3, "layout": "Default", "inherit_placeholder_geometry": True,
            "fit_figures": True, "title_style": {"font": "Liberation Serif", "font_size": 24, "min_font_size": 22, "color": "7B1E3B"},
            "body_style": {"font": "Liberation Serif", "font_size": 18, "min_font_size": 16, "color": "222222"},
            "evidence": self.spec["slides"][2]["evidence"]})
        for item in self.mapping["slides"]:
            item["layout"] = "Default"
        self.refresh_hashes(template=independent)
        save(self.map_path, self.mapping)
        case = self.dynamic_case()
        out = self.work / "cross-output"
        made = run(TOOL, "apply", "--template", independent, "--starting-deck", self.starting,
                   "--map", self.map_path, "--case", case, "--output-dir", out, "--backend", "ooxml", "--render")
        self.assertEqual(made.returncode, 0, made.stderr)
        deck_path = out / "nested/delivery/final adapted.pptx"
        self.assertTrue(deck_path.is_file())
        validation = json.loads((out / "reports/final validation.json").read_text())
        self.assertTrue(validation["all_pass"], validation["errors"])
        self.assertEqual(validation["adaptation_mode"], "cross_master")
        self.assertTrue(validation["original_image_bytes_preserved"])
        self.assertTrue(validation["scientific_text_and_notes_preserved"])
        self.assertTrue(validation["template_master_layout_theme_preserved"])
        self.assertTrue(validation["evidence_mapping_complete"])
        self.assertEqual(len(validation["render"]["pages"]), 3)
        self.assertTrue(any(x["role"] == "table_cell" for x in validation["final_overflow"]))
        result = json.loads((out / "result.json").read_text())
        self.assertEqual(result["identifier"], "case-cross-master-Δ42")
        self.assertEqual(result["run_state"], "success")
        self.assertTrue(result["contract_check"]["all_pass"], result["contract_check"]["errors"])
        resolved = json.loads((out / "template_map.resolved.json").read_text())
        self.assertTrue(all(any(s["role"] == "body" for s in rec["styled_shapes"])
                            for rec in resolved["resolved_slides"]))
        for role in ("pptx", "validation", "evidence_map", "change_record", "resolved_template_map", "pdf"):
            ref = result["artifacts"][role]
            self.assertFalse(Path(ref).is_absolute())
            self.assertNotIn("..", Path(ref).parts)
            self.assertTrue((out / ref).exists(), ref)
        source_inspect = self.work / "cross-source-inspect.json"
        final_inspect = self.work / "cross-final-inspect.json"
        self.assertEqual(run(TOOL, "inspect", "--deck", self.starting, "--report", source_inspect).returncode, 0)
        self.assertEqual(run(TOOL, "inspect", "--deck", deck_path, "--report", final_inspect).returncode, 0)
        source, final = json.loads(source_inspect.read_text()), json.loads(final_inspect.read_text())
        self.assertNotEqual(source["masters"][0]["sha256"], final["masters"][0]["sha256"])
        self.assertNotEqual(source["themes"][0]["sha256"], final["themes"][0]["sha256"])
        self.assertNotEqual({x["name"] for x in source["layouts"]}, {x["name"] for x in final["layouts"]})
        self.assertNotEqual((source["slide_width_in"], source["slide_height_in"]),
                            (final["slide_width_in"], final["slide_height_in"]))
        self.assertEqual((final["slide_width_in"], final["slide_height_in"]), (10.0, 7.5))
        self.assertEqual(final["slide_count"], 3)
        all_text = "\n".join(s["text"] for sl in final["slides"] for s in sl["shapes"])
        self.assertNotIn("INDEPENDENT TEMPLATE EXEMPLAR", all_text)
        table = next(s for s in final["slides"][2]["shapes"] if s.get("graphic_uri", "").endswith("/table"))
        self.assertIn("Treatment\n42\n[38, 46]", table["text"])
        self.assertEqual(final["slides"][2]["notes"], source["slides"][2]["notes"])
        self.assertEqual(final["slides"][2]["notes_xml_sha256"], source["slides"][2]["notes_xml_sha256"])

        # Final artifact tamper: substitute valid pixels of the same dimensions,
        # so only the source-bound image hash can detect the scientific change.
        from PIL import Image
        tampered = self.work / "tampered-image.pptx"
        parts = zip_parts(deck_path)
        media = next(n for n in parts if n.startswith("ppt/media/adapter-slide2-image"))
        replacement = self.work / "replacement.png"
        Image.new("RGB", (800, 500), "#aa0000").save(replacement)
        parts[media] = replacement.read_bytes()
        save_parts(tampered, parts)
        bad = run(TOOL, "validate", "--template", independent, "--starting-deck", self.starting,
                  "--map", self.map_path, "--output", tampered, "--report", self.work / "tampered-validation.json",
                  "--render-dir", self.work / "tampered-render")
        self.assertEqual(bad.returncode, 2, bad.stderr)
        tamper_report = json.loads((self.work / "tampered-validation.json").read_text())
        self.assertFalse(tamper_report["all_pass"])
        self.assertFalse(tamper_report["original_image_bytes_preserved"])
        self.assertTrue(any("original image bytes" in e for e in tamper_report["errors"]))
        self.assertEqual(len(tamper_report["render"]["pages"]), 3)

        # Same-length table text tamper must not evade exact scientific comparison.
        text_tampered = self.work / "tampered-table-text.pptx"
        parts = zip_parts(deck_path)
        table_part = "ppt/slides/adapterSlide3.xml"
        table_root = parse(parts[table_part])
        cell42 = next(t for t in table_root.findall(".//" + q(A, "t")) if t.text == "42")
        cell42.text = "43"
        parts[table_part] = xml(table_root)
        save_parts(text_tampered, parts)
        bad_text = run(TOOL, "validate", "--template", independent, "--starting-deck", self.starting,
                       "--map", self.map_path, "--output", text_tampered, "--report", self.work / "tampered-text.json")
        self.assertEqual(bad_text.returncode, 2, bad_text.stderr)
        self.assertFalse(json.loads((self.work / "tampered-text.json").read_text())["scientific_text_and_notes_preserved"])

        # Native notes and page count are independently protected on final files.
        notes_tampered = self.work / "tampered-notes.pptx"
        parts = zip_parts(deck_path)
        notes_part = "ppt/notesSlides/adapterSlide3-notes.xml"
        notes_root = parse(parts[notes_part])
        note_text = next(t for t in notes_root.findall(".//" + q(A, "t")) if "Native table note" in (t.text or ""))
        note_text.text = note_text.text.replace("do not recompute", "recompute")
        parts[notes_part] = xml(notes_root)
        save_parts(notes_tampered, parts)
        bad_notes = run(TOOL, "validate", "--template", independent, "--starting-deck", self.starting,
                        "--map", self.map_path, "--output", notes_tampered, "--report", self.work / "tampered-notes.json")
        self.assertEqual(bad_notes.returncode, 2, bad_notes.stderr)
        self.assertTrue(any("notes" in e for e in json.loads((self.work / "tampered-notes.json").read_text())["errors"]))

        missing_slide = self.work / "tampered-page-count.pptx"
        parts = zip_parts(deck_path)
        pres = parse(parts["ppt/presentation.xml"])
        slide_list = pres.find(q(P, "sldIdLst"))
        slide_list.remove(list(slide_list)[-1])
        parts["ppt/presentation.xml"] = xml(pres)
        save_parts(missing_slide, parts)
        bad_count = run(TOOL, "validate", "--template", independent, "--starting-deck", self.starting,
                        "--map", self.map_path, "--output", missing_slide, "--report", self.work / "tampered-count.json")
        self.assertEqual(bad_count.returncode, 2, bad_count.stderr)
        self.assertTrue(any("Slide count changed" in e for e in json.loads((self.work / "tampered-count.json").read_text())["errors"]))

    def test_unresolved_overflow_fails_without_indiscriminate_shrinking(self):
        parts = zip_parts(self.starting)
        spart = "ppt/slides/slide1.xml"
        root = parse(parts[spart])
        body = next(s for s in root.findall(".//" + q(P, "sp")) if "evidence-body" in (s.find(".//" + q(P, "cNvPr")).get("name", "")))
        text = body.find(".//" + q(A, "t"))
        text.text = "Exact wording must remain readable " * 80
        parts[spart] = xml(root)
        save_parts(self.starting, parts)
        self.refresh_hashes()
        save(self.map_path, self.mapping)
        out = self.work / "overflow-output"
        failed = run(TOOL, "apply", "--template", self.template, "--starting-deck", self.starting,
                     "--map", self.map_path, "--output-dir", out, "--backend", "ooxml")
        self.assertEqual(failed.returncode, 2, failed.stderr)
        self.assertIn("no tiny-font or clipping fallback", failed.stderr)
        self.assertFalse((out / "adapted-deck.pptx").exists())
        self.assertEqual(json.loads((out / "result.json").read_text())["case_id"], self.mapping["case_id"])

    def test_cross_master_complex_inventory_and_failure_case_id(self):
        independent = self.make_independent_template()
        complex_deck = self.work / "complex-source.pptx"
        parts = zip_parts(self.starting)
        spart = "ppt/slides/slide2.xml"
        root = parse(parts[spart])
        tree = root.find(".//" + q(P, "spTree"))
        definitions = [
            (20, "chart", "http://schemas.openxmlformats.org/drawingml/2006/chart", "chart1.xml"),
            (21, "SmartArt", "http://schemas.openxmlformats.org/drawingml/2006/diagram", "diagram1.xml"),
            (22, "OLE", "http://schemas.openxmlformats.org/presentationml/2006/ole", "ole1.bin")]
        for sid, name, uri, target in definitions:
            rid = add_relationship(parts, spart, RT + "/" + ("diagramData" if name == "SmartArt" else "oleObject" if name == "OLE" else "chart"),
                                   "../" + ("diagrams/" if name == "SmartArt" else "embeddings/" if name == "OLE" else "charts/") + target)
            tree.append(fragment(f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="{sid}" name="{name}"/><p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr><p:xfrm><a:off x="0" y="0"/><a:ext cx="1000" cy="1000"/></p:xfrm><a:graphic><a:graphicData uri="{uri}" r:id="{rid}"/></a:graphic></p:graphicFrame>'))
        tree.append(fragment('<p:grpSp><p:nvGrpSpPr><p:cNvPr id="23" name="Scientific group"/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/></p:grpSp>'))
        add_relationship(parts, spart, RT + "/video", "../media/movie.mp4")
        parts[spart] = xml(root)
        save_parts(complex_deck, parts)
        for item in self.mapping["slides"]:
            item["layout"] = "Default"
        self.mapping["case_id"] = "case-complex-Ω17"
        self.refresh_hashes(starting=complex_deck, template=independent)
        save(self.map_path, self.mapping)
        case = self.dynamic_case("case-complex-Ω17")
        out = self.work / "complex-output"
        failed = run(TOOL, "apply", "--template", independent, "--starting-deck", complex_deck,
                     "--map", self.map_path, "--case", case, "--output-dir", out, "--backend", "ooxml")
        self.assertEqual(failed.returncode, 2, failed.stderr)
        self.assertFalse((out / "nested/delivery/final adapted.pptx").exists())
        result = json.loads((out / "result.json").read_text())
        self.assertEqual(result["case_id"], "case-complex-Ω17")
        self.assertEqual(result["identifier"], "case-complex-Ω17")
        self.assertEqual(result["run_state"], "failed")
        inventory_ref = result["artifacts"]["unsupported_inventory"]
        self.assertEqual(inventory_ref, "unsupported_inventory.json")
        inventory = json.loads((out / inventory_ref).read_text())["unsupported"]
        kinds = {x["kind"] for x in inventory}
        self.assertTrue({"chart", "SmartArt", "OLE", "group", "video_relationship"}.issubset(kinds), kinds)
        self.assertTrue(all(x["slide"] == 2 for x in inventory))


if __name__ == "__main__":
    print(f"Synthetic test artifacts: {ROOT}")
    unittest.main()
