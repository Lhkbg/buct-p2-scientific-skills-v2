#!/usr/bin/env python3
"""Synthetic CLI tests for exact multilingual SVG label replacement."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

PACKAGE = Path(__file__).resolve().parents[1]
TOOL = PACKAGE / "scripts" / "label_editor.py"
ASSETS = PACKAGE / "assets"
TEST_ROOT = Path(os.environ.get(
    "LABEL_TEST_ROOT", "/tmp/scientific-figure-label-editor-tests"))
TEST_ROOT.mkdir(parents=True, exist_ok=True)
FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run(*args):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run([sys.executable, str(TOOL), *map(str, args)],
                          capture_output=True, text=True, timeout=90, env=env)


class LabelEditorTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="synthetic-", dir=TEST_ROOT))
        self.source = self.work / "original.svg"
        shutil.copyfile(ASSETS / "synthetic-labels.svg", self.source)
        self.manifest = json.loads((ASSETS / "label-manifest.example.json").read_text(encoding="utf-8"))
        self.manifest["source_sha256"] = digest(self.source)
        font = next((p for p in FONT_CANDIDATES if Path(p).is_file()), None)
        if font is None:
            self.skipTest("No local test font available")
        self.manifest["font"]["file"] = font
        self.manifest["font"]["index"] = 2 if font.endswith(".ttc") else 0
        self.manifest_path = self.work / "manifest.json"
        save(self.manifest_path, self.manifest)

    def replace(self, name, preview=False):
        args = ["replace", "--input", self.source, "--manifest", self.manifest_path,
                "--output-dir", self.work / name]
        if preview:
            args.append("--preview")
        return run(*args)

    def test_multilingual_symbol_replacement_preview_and_audit(self):
        self.manifest["labels"][0]["target"] = "线粒体膜电位\n（ΔΨm）"
        save(self.manifest_path, self.manifest)
        made = self.replace("chinese", preview=True)
        self.assertEqual(made.returncode, 0, made.stderr)
        output = self.work / "chinese"
        self.assertTrue((output / "labelled.svg").is_file())
        self.assertTrue((output / "labelled.png").is_file())
        audit = json.loads((output / "audit.json").read_text(encoding="utf-8"))
        self.assertTrue(audit["all_pass"])
        self.assertTrue(audit["replacements"][0]["target_exact"])
        self.assertTrue(audit["non_target_svg"]["canonical_equal"])
        self.assertEqual(audit["non_target_pixels"]["status"], "passed")
        root = ET.parse(output / "labelled.svg").getroot()
        ns = {"s": "http://www.w3.org/2000/svg"}
        self.assertEqual(root.find(".//s:text[@id='fixed-note']", ns).text, "Synthetic control")
        self.assertEqual(root.find(".//s:path[@id='non-target-arrow']", ns).get("d"),
                         "M90 250 L520 250")
        again = run("audit", "--original", self.source, "--edited", output / "labelled.svg",
                    "--manifest", self.manifest_path, "--report", self.work / "reaudit.json",
                    "--pixel-original", output / "original.png",
                    "--pixel-edited", output / "labelled.png")
        self.assertEqual(again.returncode, 0, again.stderr)

        # A separate, explicitly requested English-only output with scientific symbols.
        self.manifest["target_language"] = "en"
        self.manifest["labels"][0]["language_version"] = "en"
        self.manifest["labels"][0]["target"] = "Mitochondrial membrane potential (ΔΨm)"
        save(self.manifest_path, self.manifest)
        english = self.replace("english")
        self.assertEqual(english.returncode, 0, english.stderr)
        english_audit = json.loads((self.work / "english" / "audit.json").read_text(encoding="utf-8"))
        self.assertEqual(english_audit["target_language"], "en")
        self.assertTrue(english_audit["replacements"][0]["target_exact"])
        self.assertNotIn("线粒体", (self.work / "english" / "labelled.svg").read_text(encoding="utf-8"))

    def test_unknown_label_fails_without_success_artifact(self):
        self.manifest["labels"][0]["object_id"] = "not-present"
        save(self.manifest_path, self.manifest)
        result = self.replace("unknown")
        self.assertEqual(result.returncode, 2)
        self.assertIn("Unknown or duplicate", result.stderr)
        self.assertFalse((self.work / "unknown" / "result.json").exists())

    def test_overflow_fails_without_clipping_or_hiding(self):
        label = self.manifest["labels"][0]
        label["target"] = "线粒体膜电位" * 8
        label["edit_mask"] = {"x": 45, "y": 35, "width": 90, "height": 60}
        label["location"] = {"x": 60, "y": 80}
        save(self.manifest_path, self.manifest)
        result = self.replace("overflow")
        self.assertEqual(result.returncode, 2)
        self.assertIn("overflows", result.stderr)
        self.assertIn("not clipped", result.stderr)
        self.assertFalse((self.work / "overflow" / "labelled.svg").exists())

    def test_non_target_tampering_is_detected(self):
        made = self.replace("preservation")
        self.assertEqual(made.returncode, 0, made.stderr)
        edited = self.work / "preservation" / "labelled.svg"
        edited.write_text(edited.read_text(encoding="utf-8").replace(
            "M90 250 L520 250", "M90 250 L500 250"), encoding="utf-8")
        report = self.work / "tampered-audit.json"
        result = run("audit", "--original", self.source, "--edited", edited,
                     "--manifest", self.manifest_path, "--report", report)
        self.assertEqual(result.returncode, 2)
        self.assertIn("Non-target SVG", report.read_text(encoding="utf-8"))


if __name__ == "__main__":
    print(f"Synthetic test artifacts: {TEST_ROOT}")
    unittest.main()
