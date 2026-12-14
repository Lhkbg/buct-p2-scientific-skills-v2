#!/usr/bin/env python3
"""End-to-end synthetic tests; synthetic content is never a scientific answer."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

PACKAGE = Path(__file__).resolve().parents[1]
TOOL = PACKAGE / "scripts" / "deck.py"
sys.path.insert(0, str(PACKAGE / "scripts"))
from pptx_ooxml import (A, P, R, REL, RT, q, zip_parts, save_parts, parse, xml,
                        put_rels, build_ooxml_deck)
ROOT = Path(os.environ.get("PAPER_SLIDES_TEST_ROOT", "/tmp/paper-to-academic-slides-tests"))
ROOT.mkdir(parents=True, exist_ok=True)


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run(*args):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run([sys.executable, str(TOOL), *map(str, args)],
                          capture_output=True, text=True, timeout=240, env=env)


def simple_pdf(path, texts):
    """Small standards-based synthetic PDF, with no third-party dependency."""
    objects = []
    page_count = len(texts)
    kids = " ".join(f"{4+i*2} 0 R" for i in range(page_count))
    objects += [b"<< /Type /Catalog /Pages 2 0 R >>",
                f"<< /Type /Pages /Kids [{kids}] /Count {page_count} >>".encode(),
                b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    for i, text in enumerate(texts):
        page_obj = 4+i*2
        content_obj = page_obj+1
        safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 14 Tf 72 700 Td ({safe}) Tj ET".encode()
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> /Contents {content_obj} 0 R >>".encode())
        objects.append(b"<< /Length "+str(len(stream)).encode()+b" >>\nstream\n"+stream+b"\nendstream")
    data = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += f"{i} 0 obj\n".encode()+obj+b"\nendobj\n"
    xref = len(data)
    data += f"xref\n0 {len(objects)+1}\n0000000000 65535 f \n".encode()
    for off in offsets[1:]:
        data += f"{off:010d} 00000 n \n".encode()
    data += f"trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(data)


class PaperSlidesTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="synthetic-", dir=ROOT))
        self.paper = self.work / "synthetic-paper.pdf"
        simple_pdf(self.paper, [
            "This synthetic study compares two explicitly simulated conditions.",
            "The simulated treatment mean is 42% higher than the simulated control mean.",
            "No inference beyond these simulated conditions is supported."])
        try:
            from PIL import Image, ImageDraw
        except ImportError as exc:
            self.skipTest("Pillow required for synthetic original figure")
        image = Image.new("RGB", (800, 500), "white")
        draw = ImageDraw.Draw(image)
        draw.line((80, 400, 740, 400), fill="black", width=3)
        draw.rectangle((200, 250, 320, 400), fill="blue")
        draw.rectangle((480, 110, 600, 400), fill="orange")
        draw.text((200, 420), "Control", fill="black")
        draw.text((480, 420), "Treatment", fill="black")
        self.figure = self.work / "synthetic-original.png"
        image.save(self.figure)
        self.spec = json.loads((PACKAGE / "assets" / "deck_spec.example.json").read_text(encoding="utf-8"))
        self.spec["source"]["sha256"] = hashlib.sha256(self.paper.read_bytes()).hexdigest()
        self.spec_path = self.work / "deck_spec.json"
        save(self.spec_path, self.spec)

    def test_source_build_render_native_notes_and_failure(self):
        extracted = run("extract", "--paper", self.paper, "--output-dir", self.work / "source")
        self.assertEqual(extracted.returncode, 0, extracted.stderr)
        inventory = json.loads((self.work / "source" / "source_pages.json").read_text())
        self.assertEqual(len(inventory["pages"]), 3)
        crop = run("crop", "--paper", self.paper, "--page", 2,
                   "--bbox", .1, .1, .8, .4, "--output", self.work / "page-crop.png")
        self.assertEqual(crop.returncode, 0, crop.stderr)
        backend = os.environ.get("PPT_TEST_BACKEND", "auto")
        made = run("build", "--spec", self.spec_path, "--output-dir", self.work / "out",
                   "--backend", backend, "--render")
        self.assertEqual(made.returncode, 0, made.stderr)
        out = self.work / "out"
        self.assertTrue((out / "academic-slides.pptx").is_file())
        self.assertTrue((out / "rendered" / "preview.pdf").is_file())
        self.assertEqual(len(list((out / "rendered").glob("slide-*.png"))), 3)
        report = json.loads((out / "validation.json").read_text())
        self.assertTrue(report["all_pass"])
        self.assertTrue(all(p["native_notes"] for p in report["page_checks"]))
        with zipfile.ZipFile(out / "academic-slides.pptx") as z:
            names = z.namelist()
            self.assertTrue(any(n.startswith("ppt/notesSlides/notesSlide") for n in names))
            self.assertIn(b"Evidence mapping:", z.read("ppt/notesSlides/notesSlide2.xml"))
            media = [n for n in names if n.startswith("ppt/media/")]
            self.assertEqual(len(media), 1)
            self.assertEqual(hashlib.sha256(z.read(media[0])).hexdigest(),
                             hashlib.sha256(self.figure.read_bytes()).hexdigest())
        checked = run("validate", "--deck", out / "academic-slides.pptx", "--spec", self.spec_path,
                      "--report", self.work / "revalidation.json")
        self.assertEqual(checked.returncode, 0, checked.stderr)

        self.spec["slides"][1]["title"] = "An unsupported 99% claim"
        save(self.spec_path, self.spec)
        bad = run("build", "--spec", self.spec_path, "--output-dir", self.work / "bad",
                  "--backend", backend)
        self.assertEqual(bad.returncode, 2)
        self.assertIn("numeric token", bad.stderr)
        self.assertFalse((self.work / "bad" / "academic-slides.pptx").exists())
        self.assertEqual(json.loads((self.work / "bad" / "result.json").read_text())["status"], "failed")
    def test_native_science_and_final_deck_tamper_detection(self):
        assets = self.spec["slides"][1]["assets"]
        assets.extend([
            {"kind": "table", "rows": [["Group", "Difference"], ["Treatment", "42%"]],
             "caption": "Native transcription; 42% difference.", "bbox": [6.65, 1.5, 5.95, 1.4]},
            {"kind": "equation", "text": "Δ = 42%", "caption": "Literal equation; 42% difference.",
             "bbox": [6.65, 3.1, 5.95, .8]}
        ])
        save(self.spec_path, self.spec)
        made = run("build", "--spec", self.spec_path, "--output-dir", self.work / "native-out",
                   "--asset-root", self.work, "--backend", "ooxml")
        self.assertEqual(made.returncode, 0, made.stderr)
        source_deck = self.work / "native-out" / "academic-slides.pptx"
        wrong_image = self.work / "wrong.png"
        from PIL import Image
        Image.new("RGB", (800, 500), "red").save(wrong_image)
        for label in ("table", "equation", "caption", "image"):
            tampered = self.work / f"tampered-{label}.pptx"
            parts = zip_parts(source_deck)
            if label == "image":
                media = next(n for n in parts if n.startswith("ppt/media/"))
                parts[media] = wrong_image.read_bytes()
            else:
                spart = "ppt/slides/slide2.xml"
                root = parse(parts[spart])
                prefix = {"table": "source-table-2", "equation": "source-equation-3",
                          "caption": "source-caption-2"}[label]
                shape = next(node for node in root.find(".//" + q(P, "spTree"))
                             if (node.find(".//" + q(P, "cNvPr")) is not None and
                                 node.find(".//" + q(P, "cNvPr")).get("name") == prefix))
                text = next(t for t in shape.findall(".//" + q(A, "t")) if "42%" in (t.text or ""))
                text.text = text.text.replace("42%", "43%")
                parts[spart] = xml(root)
            save_parts(tampered, parts)
            report = self.work / f"tampered-{label}.json"
            checked = run("validate", "--deck", tampered, "--spec", self.spec_path,
                          "--asset-root", self.work, "--report", report)
            self.assertEqual(checked.returncode, 2, label)
            data = json.loads(report.read_text())
            self.assertFalse(data["all_pass"])
            self.assertTrue(any({ "table": "native table", "equation": "visible text",
                                  "caption": "visible text", "image": "hash" }[label] in e
                                for e in data["errors"]), data["errors"])

    def test_exact_numeric_boundaries_units_and_scanned_status(self):
        bad = json.loads(json.dumps(self.spec))
        bad["slides"][1]["title"] = "Unsupported 42% is not licensed by 142%"
        bad["slides"][1]["evidence"][0]["original_wording"] = "The value is 142%."
        # The visible 42% cannot borrow a substring from the evidence's 142%.
        save(self.spec_path, bad)
        failed = run("build", "--spec", self.spec_path, "--output-dir", self.work / "number-bad",
                     "--backend", "ooxml")
        self.assertEqual(failed.returncode, 2)
        self.assertIn("exact boundary/unit/context", failed.stderr)
        scanned = self.work / "scanned.pdf"
        simple_pdf(scanned, [""])
        extracted = run("extract", "--paper", scanned, "--output-dir", self.work / "scanned-source")
        self.assertEqual(extracted.returncode, 2)
        inventory = json.loads((self.work / "scanned-source" / "source_pages.json").read_text())
        self.assertEqual(inventory["status"], "partial")
        self.assertTrue(inventory["pages"][0]["requires_ocr"])
        self.assertEqual(json.loads((self.work / "scanned-source" / "result.json").read_text())["status"], "partial")
        ocr = run("extract", "--paper", scanned, "--output-dir", self.work / "scanned-ocr", "--ocr")
        self.assertEqual(ocr.returncode, 2)
        self.assertNotEqual(json.loads((self.work / "scanned-ocr" / "result.json").read_text())["status"], "success")

    def test_dynamic_output_contract_and_failure_case_id(self):
        case = {"case_id": self.spec["case_id"], "output_contract": {"properties": {
            "identifier": {"type": "string", "role": "case_id"},
            "run_state": {"type": "string", "role": "status"},
            "deck_file": {"type": "string", "role": "pptx", "path": "nested/custom-name.pptx"},
            "science_validation": {"type": "object", "role": "validation", "path": "reports/final.json"},
            "lineage": {"type": "string", "role": "evidence", "path": "reports/lineage.json"},
            "edits": {"type": "string", "role": "changes", "path": "reports/changes.json"},
            "resolved": {"type": "string", "role": "resolved_spec", "path": "reports/resolved.json"},
            "source_record": {"type": "string", "role": "source_record", "path": "reports/source.json"},
            "limitations": {"type": "array", "role": "uncertainty"},
            "provenance": {"type": "array", "role": "sources"},
            "issues": {"type": "array", "role": "errors"}
        }, "required": list(["identifier", "run_state", "deck_file", "science_validation", "lineage",
                              "edits", "resolved", "source_record", "limitations", "provenance", "issues"])}}
        case_path = self.work / "case.json"
        save(case_path, case)
        made = run("build", "--spec", self.spec_path, "--case", case_path, "--asset-root", self.work,
                   "--output-dir", self.work / "dynamic", "--backend", "ooxml")
        self.assertEqual(made.returncode, 0, made.stderr)
        out = self.work / "dynamic"
        self.assertTrue((out / "nested" / "custom-name.pptx").is_file())
        result = json.loads((out / "result.json").read_text())
        self.assertEqual(result["identifier"], self.spec["case_id"])
        self.assertEqual(result["deck_file"], "nested/custom-name.pptx")
        self.assertEqual(result["science_validation"]["path"], "reports/final.json")
        self.assertTrue(json.loads((out / "contract_validation.json").read_text())["all_pass"])
        self.assertTrue(all(not str(v).startswith("/") for v in result["artifacts"].values()))
        bad = json.loads(json.dumps(self.spec))
        bad["slides"][0]["title"] = "Unsupported 999% claim"
        save(self.spec_path, bad)
        failed = run("build", "--spec", self.spec_path, "--case", case_path,
                     "--output-dir", self.work / "dynamic-failure", "--backend", "ooxml")
        self.assertEqual(failed.returncode, 2)
        failure = json.loads((self.work / "dynamic-failure" / "result.json").read_text())
        self.assertEqual(failure["case_id"], self.spec["case_id"])
        self.assertEqual(failure["identifier"], self.spec["case_id"])
        self.assertEqual(failure["run_state"], "failed")

    def test_append_allows_legacy_slides_without_notes(self):
        legacy_item = self.spec["slides"][0]
        new_item = self.spec["slides"][1]
        legacy_spec = {**self.spec, "slide_count": 1, "slides": [legacy_item],
                       "starting_deck": None, "starting_deck_mode": "replace"}
        legacy = self.work / "legacy.pptx"
        build_ooxml_deck(legacy_spec, legacy, self.work)
        combined_spec = {**self.spec, "slide_count": 2, "slides": [legacy_item, new_item]}
        combined = self.work / "combined.pptx"
        build_ooxml_deck(combined_spec, combined, self.work)
        for deck in (legacy, combined):
            parts = zip_parts(deck)
            relname = "ppt/slides/_rels/slide1.xml.rels"
            relroot = parse(parts[relname])
            for rel in list(relroot.findall(q(REL, "Relationship"))):
                if rel.get("Type") == RT + "/notesSlide":
                    relroot.remove(rel)
            put_rels(parts, "ppt/slides/slide1.xml", relroot)
            parts.pop("ppt/notesSlides/notesSlide1.xml", None)
            save_parts(deck, parts)
        append_spec = {**self.spec, "slide_count": 1, "slides": [new_item],
                       "starting_deck": str(legacy), "starting_deck_mode": "append"}
        save(self.spec_path, append_spec)
        report = self.work / "append-validation.json"
        checked = run("validate", "--deck", combined, "--spec", self.spec_path,
                      "--asset-root", self.work, "--report", report)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        data = json.loads(report.read_text())
        self.assertTrue(data["all_pass"])
        self.assertTrue(data["page_checks"][0]["legacy"])
        self.assertFalse(data["page_checks"][0]["native_notes"])


if __name__ == "__main__":
    print(f"Synthetic test artifacts: {ROOT}")
    unittest.main()
