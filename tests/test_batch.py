"""Static batch inspection on synthetic local wheels only."""
import base64
import csv
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("make_wheels", ROOT / "demo" / "make_wheels.py")
demo = importlib.util.module_from_spec(spec)
spec.loader.exec_module(demo)


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.good = demo.make_wheel(self.root)

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "freshstart", *map(str, args)],
                              cwd=ROOT, capture_output=True, text=True, timeout=180)

    def variant(self):
        path = self.root / "freshstart_demo-0.1.0-py3-none-linux_x86_64.whl"
        with zipfile.ZipFile(self.good) as source:
            files = {name: source.read(name) for name in source.namelist()}
        record = next(name for name in files if name.endswith("/RECORD"))
        header = next(name for name in files if name.endswith("/WHEEL"))
        files[header] = files[header].replace(b"Tag: py3-none-any", b"Tag: py3-none-linux_x86_64")
        out = io.StringIO(newline="")
        writer = csv.writer(out, lineterminator="\n")
        for name, data in files.items():
            if name != record:
                digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
                writer.writerow([name, "sha256=" + digest, len(data)])
        writer.writerow([record, "", ""])
        files[record] = out.getvalue().encode()
        with zipfile.ZipFile(path, "w") as target:
            for name, data in files.items():
                target.writestr(name, data)
        return path

    def test_batch_mixed_results_are_sorted_and_static(self):
        variant = self.variant()
        bad = self.root / "aaa-0.1.0-py3-none-any.whl"
        bad.write_bytes(b"not a wheel")
        (self.root / "notes.txt").write_text("ignored", encoding="utf-8")
        nested = self.root / "nested"
        nested.mkdir()
        demo.make_wheel(nested)
        contract = self.root / "contract.json"
        contract.write_text(json.dumps({"package": "freshstart-demo", "version": "0.1.0"}))
        response = self.cli("--batch", self.root, "--contract", contract, "--json")
        self.assertEqual(response.returncode, 1, response.stderr)
        payload = json.loads(response.stdout)
        self.assertEqual(payload["mode"], "batch")
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["summary"], {"total": 3, "passed": 2, "failed": 1})
        self.assertEqual([r["artifact"] for r in payload["results"]],
                         sorted([self.good.name, variant.name, bad.name]))
        for result in payload["results"]:
            checks = {c["phase"]: c["status"] for c in result["checks"]}
            self.assertEqual(checks["runtime"], "skip")
            self.assertNotIn("venv", checks)
            self.assertNotIn("install", checks)
            if result["passed"]:
                self.assertEqual(checks["contract package"], "pass")
                self.assertEqual(checks["contract version"], "pass")
        text = self.cli("--batch", self.root)
        self.assertEqual(text.returncode, 1)
        self.assertIn("Batch: 2/3 passed; 1 failed", text.stdout)

    def test_batch_success_and_contract_failure(self):
        self.variant()
        response = self.cli("--batch", self.root, "--json")
        self.assertEqual(response.returncode, 0)
        payload = json.loads(response.stdout)
        self.assertTrue(payload["passed"])
        self.assertEqual(payload["summary"]["passed"], 2)
        contract = self.root / "contract.json"
        contract.write_text(json.dumps({"required_files": ["missing.txt"]}))
        response = self.cli("--batch", self.root, "--contract", contract, "--json")
        self.assertEqual(response.returncode, 1)
        payload = json.loads(response.stdout)
        self.assertEqual(payload["summary"]["failed"], 2)
        self.assertTrue(all(any(c["phase"] == "contract required file" and c["status"] == "fail"
                                for c in r["checks"]) for r in payload["results"]))

    def test_batch_rejects_invalid_inputs_and_runtime_options(self):
        empty = self.root / "empty"
        empty.mkdir()
        for args in (
            (), (self.good, "--batch", self.root), ("--batch", self.good),
            ("--batch", empty), ("--batch", self.root / "missing"),
            ("--batch", self.root, "--run", "--import", "freshstart_demo"),
            ("--batch", self.root, "--import", "freshstart_demo"),
            ("--batch", self.root, "--entrypoint", "freshstart-demo"),
            ("--batch", self.root, "--entrypoint-args", "freshstart-demo", '["--version"]'),
            ("--batch", self.root, "--wheelhouse", self.root),
            ("--batch", self.root, "--compare", self.good),
            ("--batch", self.root, "--fail-on-removed-entrypoints"),
            ("--batch", self.root, "--timeout", "90"),
        ):
            with self.subTest(args=args):
                response = self.cli(*args)
                self.assertEqual(response.returncode, 2, response.stdout + response.stderr)

    def test_batch_refuses_symlinks_without_following_them(self):
        link = self.root / "linked-0.1.0-py3-none-any.whl"
        try:
            link.symlink_to(self.good)
        except (OSError, NotImplementedError):
            self.skipTest("symbolic links unavailable in this environment")
        response = self.cli("--batch", self.root, "--json")
        self.assertEqual(response.returncode, 2)
        self.assertIn("symbolic links", response.stderr)
