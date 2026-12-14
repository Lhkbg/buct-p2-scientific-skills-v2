#!/usr/bin/env python3
"""Synthetic end-to-end tests for series_tool.py; no scientific answer content."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
TOOL = PACKAGE / "scripts" / "series_tool.py"
ASSETS = PACKAGE / "assets"
TEST_ROOT = Path(os.environ.get(
    "SERIES_TEST_ROOT",
    "/tmp/scientific-series-styler-tests"))
TEST_ROOT.mkdir(parents=True, exist_ok=True)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run(*args):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run([sys.executable, str(TOOL), *map(str, args)],
                          capture_output=True, text=True, timeout=90, env=env)


class SeriesToolTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="synthetic-", dir=TEST_ROOT))
        for name in ("synthetic-stage-a.svg", "synthetic-stage-b.svg"):
            shutil.copyfile(ASSETS / name, self.work / name)
        self.spec = json.loads((ASSETS / "series-spec.example.json").read_text(encoding="utf-8"))
        self.asset_map = json.loads((ASSETS / "asset-map.example.json").read_text(encoding="utf-8"))
        self.style = json.loads((ASSETS / "style-config.example.json").read_text(encoding="utf-8"))
        for asset in self.asset_map["assets"]:
            asset["sha256"] = digest(self.work / asset["path"])
        self.spec_path = self.work / "series.json"
        self.assets_path = self.work / "assets.json"
        self.style_path = self.work / "style.json"
        save(self.spec_path, self.spec)
        save(self.assets_path, self.asset_map)
        save(self.style_path, self.style)
        self.source_hashes = {p.name: digest(p) for p in self.work.glob("*.svg")}

    def test_compose_preview_validate_and_replace_diff(self):
        first = self.work / "first"
        result = run("compose", "--spec", self.spec_path, "--assets", self.assets_path,
                     "--style", self.style_path, "--output-dir", first, "--preview")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((first / "series.svg").is_file())
        self.assertTrue((first / "series.png").is_file())
        svg = (first / "series.svg").read_text(encoding="utf-8")
        self.assertIn("Stage A", svg)
        self.assertIn("data-from=\"stage_a\"", svg)
        self.assertNotIn("<image", svg)
        validation = json.loads((first / "validation.json").read_text(encoding="utf-8"))
        self.assertTrue(validation["all_pass"])
        audit = run("validate", "--spec", self.spec_path, "--assets", self.assets_path,
                    "--style", self.style_path, "--figure", first / "series.svg",
                    "--report", self.work / "reaudit.json")
        self.assertEqual(audit.returncode, 0, audit.stderr)

        previous = self.work / "previous.json"
        shutil.copyfile(self.spec_path, previous)
        # Synthetic replacement: same native counts and scientific labels, changed geometry/color role.
        replacement = self.work / "synthetic-stage-b.svg"
        replacement.write_text(replacement.read_text(encoding="utf-8").replace('r="30"', 'r="28"'), encoding="utf-8")
        for asset in self.asset_map["assets"]:
            if asset["id"] == "synthetic_stage_b":
                asset["sha256"] = digest(replacement)
        save(self.assets_path, self.asset_map)
        self.spec["change"] = {"operation": "replace", "reason": "synthetic allowed-asset replacement test"}
        save(self.spec_path, self.spec)
        diff_path = self.work / "revise-diff.json"
        diff = run("diff", "--before-spec", previous, "--after-spec", self.spec_path,
                   "--output", diff_path)
        self.assertEqual(diff.returncode, 0, diff.stderr)
        self.assertEqual(json.loads(diff_path.read_text())["change"]["operation"], "replace")
        second = self.work / "second"
        replaced = run("compose", "--spec", self.spec_path, "--assets", self.assets_path,
                       "--style", self.style_path, "--output-dir", second,
                       "--previous-spec", previous, "--preview")
        self.assertEqual(replaced.returncode, 0, replaced.stderr)
        self.assertEqual(json.loads((second / "validation.json").read_text())["actual_stage_order"],
                         ["stage_a", "stage_b"])
        self.assertEqual(json.loads((second / "change_record.json").read_text())["change"]["operation"],
                         "replace")
        for name, value in self.source_hashes.items():
            if name != "synthetic-stage-b.svg":
                self.assertEqual(digest(self.work / name), value)

    def test_object_count_failure_is_loud(self):
        broken = self.work / "synthetic-stage-a.svg"
        text = broken.read_text(encoding="utf-8")
        start = text.index('    <rect id="a2"')
        end = text.index("\n", start)
        broken.write_text(text[:start] + text[end + 1:], encoding="utf-8")
        for asset in self.asset_map["assets"]:
            if asset["id"] == "synthetic_stage_a":
                asset["sha256"] = digest(broken)
        save(self.assets_path, self.asset_map)
        result = run("compose", "--spec", self.spec_path, "--assets", self.assets_path,
                     "--style", self.style_path, "--output-dir", self.work / "broken")
        self.assertEqual(result.returncode, 2)
        self.assertIn("object counts", result.stderr)
        self.assertFalse((self.work / "broken" / "result.json").exists())

    def test_validate_detects_scientific_text_tampering(self):
        output = self.work / "tamper"
        made = run("compose", "--spec", self.spec_path, "--assets", self.assets_path,
                   "--style", self.style_path, "--output-dir", output)
        self.assertEqual(made.returncode, 0, made.stderr)
        figure = output / "series.svg"
        figure.write_text(figure.read_text(encoding="utf-8").replace(">Input<", ">Changed<"),
                          encoding="utf-8")
        report = self.work / "tamper-validation.json"
        result = run("validate", "--spec", self.spec_path, "--assets", self.assets_path,
                     "--style", self.style_path, "--figure", figure, "--report", report)
        self.assertEqual(result.returncode, 2)
        self.assertIn("Required scientific text", report.read_text(encoding="utf-8"))


if __name__ == "__main__":
    print(f"Synthetic test artifacts: {TEST_ROOT}")
    unittest.main()
