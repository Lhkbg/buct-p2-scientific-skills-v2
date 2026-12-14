#!/usr/bin/env python3
"""Synthetic scoped-edit, preservation, native-notes, and rollback tests."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET

PACKAGE = Path(__file__).resolve().parents[1]
TOOL = PACKAGE / "scripts" / "editor.py"
sys.path.insert(0, str(PACKAGE / "scripts"))
from pptx_ooxml import (P, A, R, REL, RT, q, zip_parts, save_parts, parse, xml,
                        build_ooxml_deck, inspect_pptx, read_rels, put_rels)
ROOT = Path(os.environ.get("SLIDE_EDITOR_TEST_ROOT", "/tmp/academic-slide-editor-tests"))
ROOT.mkdir(parents=True, exist_ok=True)


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run(*args):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run([sys.executable, str(TOOL), *map(str, args)],
                          capture_output=True, text=True, timeout=240, env=env)


def make_image(path, size, color):
    from PIL import Image, ImageDraw
    im = Image.new("RGB", size, "white")
    d = ImageDraw.Draw(im)
    d.rectangle((size[0]//5, size[1]//5, size[0]*4//5, size[1]*4//5), fill=color)
    d.text((20, 20), "SYNTHETIC ORIGINAL", fill="black")
    im.save(path)


class EditorTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="synthetic-", dir=ROOT))
        self.original = self.work / "synthetic-original.png"
        self.replacement = self.work / "synthetic-replacement.png"
        make_image(self.original, (800, 500), "#3973ac")
        make_image(self.replacement, (600, 600), "#bf8f00")
        spec = {"slides": [
            {"id": "one", "title": "Unspecified slide remains byte-identical", "bullets": ["Do not edit this slide."],
             "evidence": [{"id": "e1", "paper_page": 1, "original_wording": "Synthetic source page one."}],
             "notes": "Original transition and caveat.", "transition": "Next.", "caveats": ["Synthetic."]},
            {"id": "two", "title": "The synthetic treatment mean is 42% higher than control",
             "bullets": ["The source reports a 42% difference."],
             "evidence": [{"id": "e2", "paper_page": 2, "section": "Results", "figure": "1",
                           "original_wording": "The simulated treatment mean is 42% higher than the simulated control mean."}],
             "assets": [{"kind": "figure", "path": str(self.original), "evidence_ids": ["e2"]}],
             "notes": "Original interpretation note.", "transition": "End.", "caveats": ["No interval."]}
        ]}
        self.base = self.work / "base.pptx"
        build_ooxml_deck(spec, self.base, self.work)
        self.change = json.loads((PACKAGE / "assets" / "change_set.example.json").read_text(encoding="utf-8"))
        self.change["base_sha256"] = hashlib.sha256(self.base.read_bytes()).hexdigest()
        self.change_path = self.work / "change_set.json"
        save(self.change_path, self.change)

    def test_scoped_edit_diff_render_and_rollback(self):
        backend = os.environ.get("PPT_TEST_BACKEND", "auto")
        made = run("apply", "--base", self.base, "--change-set", self.change_path,
                   "--asset-root", self.work, "--output-dir", self.work / "out",
                   "--backend", backend, "--render")
        self.assertEqual(made.returncode, 0, made.stderr)
        out = self.work / "out"
        edited = out / "base.v001.pptx"
        self.assertTrue(edited.is_file())
        self.assertTrue((out / "rendered-v001" / "preview.pdf").is_file())
        self.assertEqual(len(list((out / "rendered-v001").glob("slide-*.png"))), 2)
        validation = json.loads((out / "validation.v001.json").read_text())
        self.assertTrue(validation["all_pass"], validation["errors"])
        self.assertTrue(validation["diff"]["slides"][0]["unchanged_xml"])
        self.assertFalse(validation["diff"]["slides"][1]["unchanged_xml"])
        self.assertTrue(validation["diff"]["master_layout_theme_preserved"])
        inspected = run("inspect", "--deck", edited, "--report", self.work / "inspection.json")
        self.assertEqual(inspected.returncode, 0, inspected.stderr)
        deck = json.loads((self.work / "inspection.json").read_text())
        self.assertIn("42% higher synthetic", deck["slides"][1]["shapes"][0]["text"])
        self.assertIn("Scoped edit note", deck["slides"][1]["notes"])
        pics = [s for s in deck["slides"][1]["shapes"] if s["type"] == "picture"]
        self.assertEqual(len(pics), 1)
        self.assertEqual(pics[0]["image_sha256"], hashlib.sha256(self.replacement.read_bytes()).hexdigest())
        self.assertIn("Evidence:", pics[0]["descr"])

        rolled = run("rollback", "--record", out / "change_record.v001.json",
                     "--to-version", 0, "--output-dir", self.work / "rollback")
        self.assertEqual(rolled.returncode, 0, rolled.stderr)
        restored = self.work / "rollback" / "base.rollback-from-v000.pptx"
        self.assertEqual(hashlib.sha256(restored.read_bytes()).hexdigest(),
                         hashlib.sha256(self.base.read_bytes()).hexdigest())

        self.change["operations"][0]["expected_text"] = "stale precondition"
        save(self.change_path, self.change)
        bad = run("apply", "--base", self.base, "--change-set", self.change_path,
                  "--output-dir", self.work / "bad", "--backend", backend)
        self.assertEqual(bad.returncode, 2)
        self.assertIn("expected_text", bad.stderr)
        self.assertFalse((self.work / "bad" / "base.v001.pptx").exists())
    def test_insert_move_and_delete_operations(self):
        change = {
            "schema_version": "1.0", "base_sha256": hashlib.sha256(self.base.read_bytes()).hexdigest(),
            "operations": [
                {"id": "add-text", "op": "insert_text", "slide": 1,
                 "bbox": [1, 5.8, 4, .4], "text": "Temporary synthetic annotation"},
                {"id": "move-text", "op": "move_resize", "slide": 1, "shape_id": 5,
                 "bbox": [1, 5.6, 4, .4], "preserve_aspect": False},
                {"id": "delete-text", "op": "delete_shape", "slide": 1, "shape_id": 5,
                 "expected_text": "Temporary synthetic annotation"},
                {"id": "add-figure", "op": "insert_figure", "slide": 1,
                 "bbox": [8, 2, 3, 2], "path": str(self.replacement),
                 "evidence": {"paper_page": 1, "section": "Synthetic",
                              "original_wording": "Synthetic source page one.", "figure": "S1"}}
            ]
        }
        path = self.work / "insert-change.json"
        save(path, change)
        made = run("apply", "--base", self.base, "--change-set", path,
                   "--output-dir", self.work / "insert-out", "--backend", "ooxml")
        self.assertEqual(made.returncode, 0, made.stderr)
        inspected = run("inspect", "--deck", self.work / "insert-out" / "base.v001.pptx",
                        "--report", self.work / "insert-inspection.json")
        self.assertEqual(inspected.returncode, 0, inspected.stderr)
        deck = json.loads((self.work / "insert-inspection.json").read_text())
        self.assertFalse(any(s["text"] == "Temporary synthetic annotation" for s in deck["slides"][0]["shapes"]))
        pics = [s for s in deck["slides"][0]["shapes"] if s["type"] == "picture"]
        self.assertEqual(len(pics), 1)
        self.assertIn("Evidence:", pics[0]["descr"])
    def apply_valid(self, name="new-out"):
        made = run("apply", "--base", self.base, "--change-set", self.change_path,
                   "--asset-root", self.work, "--output-dir", self.work / name, "--backend", "ooxml")
        self.assertEqual(made.returncode, 0, made.stderr)
        return self.work / name / "base.v001.pptx"

    def assert_tamper_rejected(self, label, mutate, expected_error):
        edited = self.apply_valid("tamper-source-" + label)
        tampered = self.work / f"final-tamper-{label}.pptx"
        parts = zip_parts(edited)
        mutate(parts)
        save_parts(tampered, parts)
        report = self.work / f"final-tamper-{label}.json"
        checked = run("validate", "--base", self.base, "--edited", tampered,
                      "--change-set", self.change_path, "--asset-root", self.work, "--report", report)
        self.assertEqual(checked.returncode, 2, label)
        data = json.loads(report.read_text())
        self.assertFalse(data["all_pass"])
        self.assertTrue(any(expected_error in error for error in data["errors"]), data["errors"])

    def test_final_pptx_wrong_notes_image_and_extra_targeted_changes_fail(self):
        def wrong_notes(parts):
            part = "ppt/notesSlides/notesSlide2.xml"
            root = parse(parts[part])
            target = next(t for t in root.findall(".//" + q(A, "t")) if "Scoped edit note" in (t.text or ""))
            target.text = target.text.replace("Scoped edit note", "Wrong pre-existing note")
            parts[part] = xml(root)
        self.assert_tamper_rejected("wrong-notes", wrong_notes, "native notes differ")

        def wrong_image(parts):
            media = next(name for name in parts if name.startswith("ppt/media/edit-figure-01-"))
            parts[media] = self.original.read_bytes()
        self.assert_tamper_rejected("wrong-image", wrong_image, "picture bytes")

        def extra_deletion(parts):
            part = "ppt/slides/slide2.xml"
            root = parse(parts[part])
            tree = root.find(".//" + q(P, "spTree"))
            victim = next(node for node in list(tree)
                          if node.find(".//" + q(P, "cNvPr")) is not None and
                          node.find(".//" + q(P, "cNvPr")).get("name") == "evidence-footer")
            tree.remove(victim)
            parts[part] = xml(root)
        self.assert_tamper_rejected("extra-deletion", extra_deletion, "removed shape IDs")

        def extra_change(parts):
            part = "ppt/slides/slide2.xml"
            root = parse(parts[part])
            body = next(node for node in root.find(".//" + q(P, "spTree"))
                        if node.find(".//" + q(P, "cNvPr")) is not None and
                        node.find(".//" + q(P, "cNvPr")).get("name") == "evidence-body")
            body.find(".//" + q(A, "t")).text = "Unauthorized scientific change"
            parts[part] = xml(root)
        self.assert_tamper_rejected("extra-change", extra_change, "non-target shape")

        def target_change(parts):
            part = "ppt/slides/slide2.xml"
            root = parse(parts[part])
            title = next(node for node in root.find(".//" + q(P, "spTree"))
                         if node.find(".//" + q(P, "cNvPr")) is not None and
                         node.find(".//" + q(P, "cNvPr")).get("name") == "assertion-title")
            title.find(".//" + q(A, "t")).text = "Post-build target tamper"
            parts[part] = xml(root)
        self.assert_tamper_rejected("target-text", target_change, "expected post-state")

    def test_mixed_run_scientific_formatting_and_hyperlink_preserved(self):
        parts = zip_parts(self.base)
        spart = "ppt/slides/slide2.xml"
        root = parse(parts[spart])
        title = next(node for node in root.find(".//" + q(P, "spTree"))
                     if node.find(".//" + q(P, "cNvPr")) is not None and
                     node.find(".//" + q(P, "cNvPr")).get("name") == "assertion-title")
        paragraph = title.find(".//" + q(A, "p"))
        for child in list(paragraph):
            if child.tag in {q(A, "r"), q(A, "br"), q(A, "fld")}:
                paragraph.remove(child)
        end = paragraph.find(q(A, "endParaRPr"))
        insert_at = list(paragraph).index(end) if end is not None else len(paragraph)
        definitions = [("H", {"b": "1"}, None), ("2", {"baseline": "-25000"}, None),
                       ("O ", {}, None), ("α", {"i": "1"}, "Symbol"), (" x", {}, None),
                       ("2", {"baseline": "30000"}, None)]
        for text, attrs, font in definitions:
            run_node = ET.Element(q(A, "r"))
            rpr = ET.SubElement(run_node, q(A, "rPr"), {"lang": "en-US", **attrs})
            if font:
                ET.SubElement(rpr, q(A, "latin"), {"typeface": font})
                ET.SubElement(rpr, q(A, "hlinkClick"), {q(R, "id"): "rIdHyperlink"})
            t = ET.SubElement(run_node, q(A, "t"))
            t.text = text
            paragraph.insert(insert_at, run_node)
            insert_at += 1
        parts[spart] = xml(root)
        relroot = read_rels(parts, spart)
        ET.SubElement(relroot, q(REL, "Relationship"), {"Id": "rIdHyperlink", "Type": RT + "/hyperlink",
                                                        "Target": "https://example.invalid/science", "TargetMode": "External"})
        put_rels(parts, spart, relroot)
        save_parts(self.base, parts)
        change = {"schema_version": "1.0", "case_id": "mixed-run", "base_sha256": hashlib.sha256(self.base.read_bytes()).hexdigest(),
                  "operations": [{"id": "subscript", "op": "replace_text", "slide": 2, "shape_id": 2,
                                  "expected_text": "H2O α x2", "new_text": "H3O α x2"}]}
        save(self.change_path, change)
        edited = self.apply_valid("mixed-out")
        before_runs = inspect_pptx(self.base)["slides"][1]["shapes"][0]["runs"]
        after_runs = inspect_pptx(edited)["slides"][1]["shapes"][0]["runs"]
        self.assertEqual([r["rpr_sha256"] for r in before_runs], [r["rpr_sha256"] for r in after_runs])
        self.assertEqual("".join(r["text"] for r in after_runs), "H3O α x2")
        self.assertEqual([r["text"] for r in after_runs], ["H", "3", "O ", "α", " x", "2"])
        edited_parts = zip_parts(edited)
        rels = read_rels(edited_parts, spart)
        hyperlink = next(r for r in rels.findall(q(REL, "Relationship")) if r.get("Id") == "rIdHyperlink")
        self.assertEqual(hyperlink.get("Target"), "https://example.invalid/science")

    def test_dynamic_contract_failure_case_id_and_moved_output_rollback(self):
        case = {"case_id": self.change["case_id"], "output_contract": {"fields": [
            {"name": "request_id", "role": "case_id", "type": "string"},
            {"name": "execution", "role": "status", "type": "string"},
            {"name": "presentation", "role": "pptx", "type": "string", "path": "delivered/final.pptx"},
            {"name": "checks", "role": "validation", "type": "object", "path": "reports/checks.json"},
            {"name": "history", "role": "changes", "type": "string", "path": "records/history.json"},
            {"name": "object_diff", "role": "diff", "type": "string", "path": "reports/diff.json"},
            {"name": "snapshot", "role": "version_snapshot", "type": "string"},
            {"name": "evidence", "role": "evidence", "type": "object"},
            {"name": "limitations", "role": "uncertainty", "type": "array"},
            {"name": "sources", "role": "sources", "type": "array"},
            {"name": "problems", "role": "errors", "type": "array"}
        ]}}
        case_path = self.work / "case.json"
        save(case_path, case)
        out = self.work / "dynamic"
        made = run("apply", "--base", self.base, "--change-set", self.change_path, "--case", case_path,
                   "--asset-root", self.work, "--output-dir", out, "--backend", "ooxml")
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertTrue((out / "delivered" / "final.pptx").is_file())
        result = json.loads((out / "result.json").read_text())
        self.assertEqual(result["request_id"], self.change["case_id"])
        self.assertEqual(result["presentation"], "delivered/final.pptx")
        self.assertTrue(json.loads((out / "contract_validation.json").read_text())["all_pass"])
        record_path = out / "records" / "history.json"
        record = json.loads(record_path.read_text())
        self.assertEqual(record["versions"]["v000"]["path"], "versions/base.v000.pptx")
        self.assertFalse(Path(record["versions"]["v000"]["path"]).is_absolute())
        moved = self.work / "moved-output"
        shutil.move(str(out), str(moved))
        rolled = run("rollback", "--record", moved / "records" / "history.json",
                     "--to-version", 0, "--output-dir", self.work / "moved-rollback")
        self.assertEqual(rolled.returncode, 0, rolled.stderr)
        restored = self.work / "moved-rollback" / "base.rollback-from-v000.pptx"
        self.assertEqual(hashlib.sha256(restored.read_bytes()).hexdigest(), hashlib.sha256(self.base.read_bytes()).hexdigest())
        bad = json.loads(json.dumps(self.change))
        bad["operations"][0]["expected_text"] = "known-id stale precondition"
        save(self.change_path, bad)
        failed = run("apply", "--base", self.base, "--change-set", self.change_path, "--case", case_path,
                     "--output-dir", self.work / "dynamic-failure", "--backend", "ooxml")
        self.assertEqual(failed.returncode, 2)
        failure = json.loads((self.work / "dynamic-failure" / "result.json").read_text())
        self.assertEqual(failure["case_id"], self.change["case_id"])
        self.assertEqual(failure["request_id"], self.change["case_id"])
        self.assertEqual(failure["execution"], "failed")


if __name__ == "__main__":
    print(f"Synthetic test artifacts: {ROOT}")
    unittest.main()
