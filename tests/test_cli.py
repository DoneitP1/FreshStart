from __future__ import annotations

import importlib.util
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


class TestFreshStart(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.good = demo.make_wheel(self.root)
        self.bad = demo.make_wheel(self.root, broken=True)

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "freshstart", *map(str, args)],
                              cwd=ROOT, capture_output=True, text=True, timeout=180)

    def test_static_does_not_import(self):
        response = self.cli(self.bad, "--json")
        self.assertEqual(response.returncode, 0, response.stderr)
        report = json.loads(response.stdout)
        self.assertEqual(report["mode"], "inspect")
        self.assertEqual(report["checks"][-1]["status"], "skip")

    def test_normalized_distribution_names(self):
        path = self.good.rename(self.root / "FreshStart.Demo-0.1.0-py3-none-any.whl")
        response = self.cli(path, "--json")
        self.assertEqual(response.returncode, 0, response.stdout + response.stderr)

    def test_renamed_wheel_fails_static_inspection(self):
        path = self.good.rename(self.root / "different_project-0.1.0-py3-none-any.whl")
        response = self.cli(path, "--json")
        self.assertEqual(response.returncode, 1)
        checks = json.loads(response.stdout)["checks"]
        archive = next(c for c in checks if c["phase"] == "archive")
        self.assertEqual(archive["status"], "fail")
        self.assertIn("METADATA Name", archive["detail"])

    def test_invalid_wheel_records_skipped_runtime(self):
        renamed = self.good.rename(self.root / "different_project-0.1.0-py3-none-any.whl")
        malformed = self.root / "malformed-0.1.0-py3-none-any.whl"
        malformed.write_bytes(b"not a zip archive")
        for path, expected_error in ((renamed, "METADATA Name"),
                                     (malformed, "File is not a zip file")):
            with self.subTest(path=path.name):
                response = self.cli(path, "--run", "--import", "freshstart_demo", "--json")
                self.assertEqual(response.returncode, 1, response.stderr)
                report = json.loads(response.stdout)
                self.assertEqual(report["mode"], "consumer")
                checks = {c["phase"]: c for c in report["checks"]}
                self.assertEqual(checks["archive"]["status"], "fail")
                self.assertIn(expected_error, checks["archive"]["detail"])
                self.assertIn("runtime", checks)
                self.assertEqual(checks["runtime"]["status"], "skip")
                self.assertIn("package execution not attempted", checks["runtime"]["detail"])
                self.assertNotIn("venv", checks)
                self.assertNotIn("install", checks)

    def test_mismatched_dist_info_directory(self):
        path = self.root / "freshstart_demo-0.1.0-1-py3-none-any.whl"
        old, new = "freshstart_demo-0.1.0.dist-info", "other-0.1.0.dist-info"
        with zipfile.ZipFile(self.good) as source, zipfile.ZipFile(path, "w") as target:
            for name in source.namelist():
                data = source.read(name)
                if name.endswith("/RECORD"):
                    data = data.replace(old.encode(), new.encode())
                target.writestr(name.replace(old, new), data)
        response = self.cli(path, "--json")
        self.assertEqual(response.returncode, 1)
        self.assertIn("does not match .dist-info directory", response.stdout)

    def _rewrite_wheel_version(self, filename: str, wheel_version: str) -> Path:
        import base64
        import hashlib

        out_dir = self.root / f"wv_{filename.replace('.', '_')}"
        out_dir.mkdir(exist_ok=True)
        path = out_dir / "freshstart_demo-0.1.0-py3-none-any.whl"
        dist_dir = "freshstart_demo-0.1.0.dist-info"
        with zipfile.ZipFile(self.good) as source, zipfile.ZipFile(path, "w") as target:
            entries = []
            for name in source.namelist():
                if name.endswith("/RECORD"):
                    continue
                data = source.read(name)
                if name.endswith("/WHEEL"):
                    data = data.replace(b"Wheel-Version: 1.0", f"Wheel-Version: {wheel_version}".encode("utf-8"))
                target.writestr(name, data)
                digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode("ascii").rstrip("=")
                entries.append(f"{name},sha256={digest},{len(data)}")
            entries.append(f"{dist_dir}/RECORD,,")
            target.writestr(f"{dist_dir}/RECORD", "\n".join(entries) + "\n")
        return path

    def _rewrite_metadata(self, label: str, metadata_version: str, license_entries: list[str],
                          license_files: dict[str, bytes]) -> Path:
        """Rebuild the good wheel with other METADATA headers and license files, keeping RECORD correct."""
        import base64
        import hashlib

        out_dir = self.root / f"lf_{label}"
        out_dir.mkdir(exist_ok=True)
        path = out_dir / "freshstart_demo-0.1.0-py3-none-any.whl"
        dist_dir = "freshstart_demo-0.1.0.dist-info"
        with zipfile.ZipFile(self.good) as source, zipfile.ZipFile(path, "w") as target:
            members = [(name, source.read(name)) for name in source.namelist() if not name.endswith("/RECORD")]
            members += [(f"{dist_dir}/licenses/{name}", data) for name, data in license_files.items()]
            entries = []
            for name, data in members:
                if name.endswith("/METADATA"):
                    headers = b"Metadata-Version: 2.1\nName: freshstart-demo\nVersion: 0.1.0\n"
                    data = data.replace(headers, f"Metadata-Version: {metadata_version}\nName: freshstart-demo\nVersion: 0.1.0\n".encode()
                                        + "".join(f"License-File: {entry}\n" for entry in license_entries).encode())
                target.writestr(name, data)
                digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode("ascii").rstrip("=")
                entries.append(f"{name},sha256={digest},{len(data)}")
            entries.append(f"{dist_dir}/RECORD,,")
            target.writestr(f"{dist_dir}/RECORD", "\n".join(entries) + "\n")
        return path

    def test_declared_license_files_must_exist_for_metadata_2_4(self):
        # Metadata 2.4+ must ship every License-File below .dist-info/licenses/.
        present = self._rewrite_metadata("present", "2.4", ["LICENSE", "licenses/NOTICE.txt"],
                                         {"LICENSE": b"MIT\n", "licenses/NOTICE.txt": b"notice\n"})
        response = self.cli(present, "--json")
        self.assertEqual(response.returncode, 0, response.stdout + response.stderr)
        checks = [c for c in json.loads(response.stdout)["checks"] if c["phase"] == "license files"]
        self.assertEqual([(c["status"], c["detail"]) for c in checks],
                         [("pass", "2 License-File entries present in the licenses/ directory")])

        # A declared file that is not in the wheel fails the inspection; the RECORD itself stays valid.
        missing = self._rewrite_metadata("missing", "2.4", ["LICENSE", "AUTHORS"], {"AUTHORS": b"someone\n"})
        response = self.cli(missing, "--json")
        self.assertEqual(response.returncode, 1, response.stdout)
        payload = json.loads(response.stdout)
        failed = [c for c in payload["checks"] if c["phase"] == "license files"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["status"], "fail")
        self.assertIn("LICENSE", failed[0]["detail"])
        self.assertNotIn("AUTHORS", failed[0]["detail"])
        self.assertTrue(all(c["status"] != "fail" for c in payload["checks"] if c["phase"] != "license files"))

    def test_license_files_are_only_required_from_metadata_2_4(self):
        # Older metadata carried no License-File, or kept the files elsewhere.
        for label, version, declared in (("legacy", "2.1", ["LICENSE"]), ("undeclared", "2.4", [])):
            with self.subTest(metadata_version=version):
                path = self._rewrite_metadata(label, version, declared, {})
                response = self.cli(path, "--json")
                self.assertEqual(response.returncode, 0, response.stdout + response.stderr)
                self.assertFalse(any(c["phase"] == "license files" for c in json.loads(response.stdout)["checks"]))

    def test_wheel_version_rejects_unsupported_major_and_malformed(self):
        for bad in ("99.0", "2.0", "0.9", "1", "1.0.0", "abc"):
            path = self._rewrite_wheel_version(f"bad_{bad}", bad)
            response = self.cli(path, "--json")
            self.assertEqual(response.returncode, 1, f"expected failure for Wheel-Version {bad!r}: {response.stdout}")
            payload = json.loads(response.stdout)
            archive = next(c for c in payload["checks"] if c["phase"] == "archive")
            self.assertEqual(archive["status"], "fail")
            self.assertIn("Wheel-Version", archive["detail"])

    def test_wheel_version_warns_on_newer_minor_and_accepts_1_0(self):
        # 1.0 passes with no wheel-version warning
        ok_resp = self.cli(self.good, "--json")
        self.assertEqual(ok_resp.returncode, 0, ok_resp.stdout)
        ok_payload = json.loads(ok_resp.stdout)
        self.assertFalse(any(c["phase"] == "wheel version" for c in ok_payload["checks"]))

        # 1.1 passes statically with a warning
        minor_path = self._rewrite_wheel_version("minor_1_1", "1.1")
        minor_resp = self.cli(minor_path, "--json")
        self.assertEqual(minor_resp.returncode, 0, minor_resp.stdout)
        minor_payload = json.loads(minor_resp.stdout)
        warn_checks = [c for c in minor_payload["checks"] if c["phase"] == "wheel version"]
        self.assertEqual(len(warn_checks), 1)
        self.assertEqual(warn_checks[0]["status"], "warn")
        self.assertIn("1.1", warn_checks[0]["detail"])

    def test_run_requires_explicit_permission(self):
        response = self.cli(self.good, "--import", "freshstart_demo")
        self.assertEqual(response.returncode, 2)
        self.assertIn("require explicit --run", response.stderr)

    def test_good_install_and_import(self):
        response = self.cli(self.good, "--run", "--import", "freshstart_demo", "--json")
        self.assertEqual(response.returncode, 0, response.stdout + response.stderr)
        phases = {c["phase"]: c["status"] for c in json.loads(response.stdout)["checks"]}
        self.assertEqual(phases["venv"], "pass")
        self.assertEqual(phases["install"], "pass")
        self.assertEqual(phases["import freshstart_demo"], "pass")

    def test_bad_install_succeeds_but_consumer_import_fails(self):
        response = self.cli(self.bad, "--run", "--import", "freshstart_demo", "--json")
        self.assertEqual(response.returncode, 1, response.stdout + response.stderr)
        phases = {c["phase"]: c["status"] for c in json.loads(response.stdout)["checks"]}
        self.assertEqual(phases["install"], "pass")
        self.assertEqual(phases["import freshstart_demo"], "fail")
        self.assertIn("ModuleNotFoundError", response.stdout)

    def test_tampered_record_hash_detected(self):
        path = self.root / "tampered-1.0-py3-none-any.whl"
        with zipfile.ZipFile(self.good) as source, zipfile.ZipFile(path, "w") as target:
            for name in source.namelist():
                data = source.read(name)
                if name.endswith("/__init__.py"):
                    data = b"x" + data[1:]
                target.writestr(name, data)
        response = self.cli(path, "--json")
        self.assertEqual(response.returncode, 1)
        self.assertIn("RECORD hash mismatch", response.stdout)

    def test_record_size_mismatch_detected(self):
        path = self.root / "tampered_size-1.0-py3-none-any.whl"
        with zipfile.ZipFile(self.good) as source, zipfile.ZipFile(path, "w") as target:
            for name in source.namelist():
                data = source.read(name)
                if name.endswith("/__init__.py"):
                    data += b"x"
                target.writestr(name, data)
        response = self.cli(path, "--json")
        self.assertEqual(response.returncode, 1)
        self.assertIn("RECORD size mismatch", response.stdout)

    def test_compare_reports_removed_file_and_console_script_without_running(self):
        response = self.cli(self.bad, "--compare", self.good, "--json")
        self.assertEqual(response.returncode, 0, response.stdout + response.stderr)
        report = json.loads(response.stdout)
        self.assertEqual(report["comparison"]["removed_files"], ["freshstart_demo/core.py"])
        self.assertEqual(report["comparison"]["removed_entrypoints"], ["freshstart-demo"])
        self.assertEqual(report["checks"][-1]["status"], "skip")

    def test_compare_show_files_limits_text_and_preserves_json(self):
        added = [f"synth/new_{i:02}.txt" for i in range(12)]
        previous = self._build_synthetic_wheel(
            "synth-1.0-py3-none-any.whl", "1.0",
            payload={"synth/old.txt": b"removed", "synth/data.txt": b"before"},
        )
        current = self._build_synthetic_wheel(
            "synth-2.0-py3-none-any.whl", "2.0",
            payload={"synth/data.txt": b"after", **dict.fromkeys(reversed(added), b"new")},
        )
        args = (current, "--compare", previous)
        default = self.cli(*args)
        self.assertEqual(default.returncode, 0, default.stderr)
        self.assertIn("removed files: synth/old.txt", default.stdout)
        self.assertNotIn(added[0], default.stdout)
        self.assertNotIn("synth/data.txt", default.stdout)

        human = self.cli(*args, "--show-files")
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertIn("added files: " + ", ".join(added[:10]) + " (+2 more)", human.stdout)
        self.assertNotIn(added[10], human.stdout)
        self.assertEqual(human.stdout.count("removed files: synth/old.txt"), 1)
        self.assertIn("changed files: synth/data.txt", human.stdout)

        response = self.cli(*args, "--show-files", "--json")
        self.assertEqual(response.returncode, 0, response.stderr)
        report = json.loads(response.stdout)
        self.assertEqual(report["mode"], "inspect")
        self.assertEqual(report["comparison"]["added_files"], added)
        self.assertEqual(report["comparison"]["removed_files"], ["synth/old.txt"])
        self.assertEqual(report["comparison"]["changed_files"], ["synth/data.txt"])

    def test_show_files_requires_compare(self):
        response = self.cli(self.good, "--show-files")
        self.assertEqual(response.returncode, 2)
        self.assertIn("--show-files requires --compare", response.stderr)

    def test_compare_metadata_only_target_change(self):
        candidate = demo.make_wheel(self.root, version="0.3.0", target="freshstart_demo.core:greet")
        args = (candidate, "--compare", self.good, "--fail-on-removed-entrypoints")
        response = self.cli(*args, "--json")
        self.assertEqual(response.returncode, 0, response.stdout + response.stderr)
        report = json.loads(response.stdout)
        comparison = report["comparison"]
        self.assertEqual(comparison["changed_entrypoints"], [{
            "name": "freshstart-demo", "previous_target": "freshstart_demo.core:main",
            "current_target": "freshstart_demo.core:greet",
        }])
        for field in ("added_files", "removed_files", "changed_files",
                      "added_entrypoints", "removed_entrypoints"):
            self.assertEqual(comparison[field], [])
        self.assertEqual(report["mode"], "inspect")
        human = self.cli(*args)
        self.assertEqual(human.returncode, 0)
        self.assertIn("WARN", human.stdout)
        self.assertIn("freshstart-demo: freshstart_demo.core:main -> freshstart_demo.core:greet",
                      human.stdout)

    def test_compare_unchanged_entrypoint_target(self):
        candidate = demo.make_wheel(self.root, version="0.3.0")
        response = self.cli(candidate, "--compare", self.good, "--json")
        self.assertEqual(response.returncode, 0, response.stderr)
        report = json.loads(response.stdout)
        self.assertEqual(report["comparison"]["changed_entrypoints"], [])
        self.assertNotIn("entrypoint_targets", report)
        self.assertFalse(any(check["status"] == "warn" for check in report["checks"]))

    def test_compare_strict_fails_on_removed_script(self):
        response = self.cli(self.bad, "--compare", self.good, "--fail-on-removed-entrypoints")
        self.assertEqual(response.returncode, 1)
        self.assertIn("removed entrypoints: freshstart-demo", response.stdout)

    def test_demo_console_script_runs_from_installed_wheel(self):
        response = self.cli(self.good, "--run", "--entrypoint", "freshstart-demo")
        self.assertEqual(response.returncode, 0, response.stdout + response.stderr)
        self.assertIn("entrypoint freshstart-demo: exit 0", response.stdout)

    def test_console_script_receives_custom_argument_vector(self):
        wheel = demo.make_wheel(
            self.root, version="0.3.0",
            command_source=(
                b"\ndef main():\n    import sys\n"
                b"    if sys.argv[1:] != ['--version', 'two words', '; $HOME', '']:\n"
                b"        raise SystemExit(17)\n"
            ),
        )
        custom = self.cli(
            wheel, "--run", "--entrypoint", "freshstart-demo",
            "--entrypoint-args", "freshstart-demo",
            json.dumps(["--version", "two words", "; $HOME", ""]), "--json",
        )
        self.assertEqual(custom.returncode, 0, custom.stdout + custom.stderr)
        checks = {c["phase"]: c for c in json.loads(custom.stdout)["checks"]}
        self.assertEqual(checks["entrypoint freshstart-demo"]["status"], "pass")
        default = self.cli(wheel, "--run", "--entrypoint", "freshstart-demo", "--json")
        self.assertEqual(default.returncode, 1, default.stdout + default.stderr)
        checks = {c["phase"]: c for c in json.loads(default.stdout)["checks"]}
        self.assertIn("exit 17", checks["entrypoint freshstart-demo"]["detail"])

    def test_entrypoint_args_require_runtime_opt_in(self):
        response = self.cli(
            self.good, "--entrypoint-args", "freshstart-demo", '["--version"]',
        )
        self.assertEqual(response.returncode, 2)
        self.assertIn("require explicit --run", response.stderr)

    def test_entrypoint_args_validate_before_execution(self):
        cases = [
            (("other", "[]"), "requires matching --entrypoint"),
            (("freshstart-demo", "{"), "JSON array of argument strings"),
            (("freshstart-demo", '"--version"'), "JSON array of argument strings"),
            (("freshstart-demo", "[1]"), "JSON array of argument strings"),
            (("freshstart-demo", '["\\u0000"]'), "JSON array of argument strings"),
            (("freshstart-demo", '["\\ud800"]'), "JSON array of argument strings"),
            (("freshstart-demo", "[]", "--entrypoint-args", "freshstart-demo", "[]"),
             "duplicate --entrypoint-args"),
        ]
        for extra, reason in cases:
            with self.subTest(extra=extra):
                response = self.cli(
                    self.good, "--run", "--entrypoint", "freshstart-demo",
                    "--entrypoint-args", *extra,
                )
                self.assertEqual(response.returncode, 2)
                self.assertIn(reason, response.stderr)

    def test_undeclared_entrypoint_rejected(self):
        response = self.cli(self.good, "--run", "--entrypoint", "python", "--json")
        self.assertEqual(response.returncode, 1)
        self.assertIn("not declared in target wheel console_scripts", response.stdout)

    def contract(self, data):
        path = self.root / "contract.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_release_contract_passes_without_execution(self):
        contract = self.contract({
            "package": "FreshStart_Demo",
            "version": "0.1.0",
            "required_files": ["freshstart_demo/core.py", "*.dist-info/METADATA"],
            "forbidden_files": ["*.pyc"],
            "required_entrypoints": ["freshstart-demo"],
            "max_size_bytes": 16384,
            "max_uncompressed_bytes": 32768,
        })
        response = self.cli(self.good, "--contract", contract, "--json")
        self.assertEqual(response.returncode, 0, response.stdout + response.stderr)
        report = json.loads(response.stdout)
        self.assertEqual(report["schema_version"], 3)
        self.assertEqual(report["contract"], "contract.json")
        self.assertEqual(report["size_bytes"], self.good.stat().st_size)
        self.assertTrue(all(c["status"] == "pass" for c in report["checks"]
                            if c["phase"].startswith("contract")))
        self.assertEqual(report["checks"][-1]["status"], "skip")
        self.assertNotIn("venv", [c["phase"] for c in report["checks"]])

    def test_contract_missing_data_and_entrypoint_prevents_opted_in_execution(self):
        contract = self.contract({
            "required_files": ["freshstart_demo/core.py"],
            "required_entrypoints": ["freshstart-demo"],
        })
        response = self.cli(self.bad, "--contract", contract, "--run", "--import", "freshstart_demo", "--json")
        self.assertEqual(response.returncode, 1, response.stdout + response.stderr)
        report = json.loads(response.stdout)
        phases = {c["phase"]: c["status"] for c in report["checks"]}
        self.assertEqual(phases["contract required file"], "fail")
        self.assertEqual(phases["contract entrypoint"], "fail")
        self.assertEqual(phases["runtime"], "skip")
        self.assertNotIn("venv", phases)

    def test_contract_rejects_forbidden_files_version_and_size(self):
        contract = self.contract({
            "package": "another-package",
            "version": "99",
            "forbidden_files": ["freshstart_demo/*.py"],
            "max_size_bytes": 1,
            "max_uncompressed_bytes": 1,
        })
        response = self.cli(self.good, "--contract", contract, "--json")
        self.assertEqual(response.returncode, 1)
        phases = {c["phase"]: c for c in json.loads(response.stdout)["checks"]}
        for name in ("contract package", "contract version", "contract forbidden file",
                     "contract wheel size", "contract uncompressed size"):
            self.assertEqual(phases[name]["status"], "fail")
        self.assertIn("freshstart_demo/core.py", phases["contract forbidden file"]["detail"])

    def test_contract_validation_errors_are_argument_errors(self):
        invalid = [
            {"typo_field": True},
            {"required_files": ["../outside"]},
            {"max_size_bytes": True},
            {"required_entrypoints": ["../foo"]},
            {"required_files": []},
            {"package": "space name"},
            {},
        ]
        for data in invalid:
            with self.subTest(data=data):
                response = self.cli(self.good, "--contract", self.contract(data))
                self.assertEqual(response.returncode, 2)
                self.assertIn("invalid release contract", response.stderr)

    def test_duplicate_contract_keys_rejected(self):
        path = self.root / "dupe.json"
        path.write_text('{"package": "a", "package": "b"}')
        response = self.cli(self.good, "--contract", path)
        self.assertEqual(response.returncode, 2)
        self.assertIn("duplicate contract key", response.stderr)

    def test_unsafe_archive_rejected(self):
        path = self.root / "unsafe-1.0-py3-none-any.whl"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("../escaped", "data")
        response = self.cli(path, "--json")
        self.assertEqual(response.returncode, 1)
        self.assertIn("unsafe archive path", response.stdout)

    def test_missing_record_file_rejected(self):
        path = self.root / "norecord-1.0-py3-none-any.whl"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("norecord-1.0.dist-info/METADATA", "Name: norecord\nVersion: 1.0\n")
            z.writestr("norecord-1.0.dist-info/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
        response = self.cli(path)
        self.assertEqual(response.returncode, 1)
        self.assertIn("missing RECORD", response.stdout)


    def _build_synthetic_wheel(self, filename, version, metadata_extra="", *, tags=("py3-none-any",), payload=None, dist_version=None):
        import base64, hashlib
        path = self.root / filename
        dist = f"synth-{version if dist_version is None else dist_version}.dist-info"
        files = {
            "synth/__init__.py": b"VALUE = 1\n",
            f"{dist}/METADATA": (
                f"Metadata-Version: 2.1\nName: synth\nVersion: {version}\n{metadata_extra}"
            ).encode("utf-8"),
            f"{dist}/WHEEL": (
                "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\n"
                + "".join(f"Tag: {tag}\n" for tag in tags)
            ).encode("utf-8"),
        }
        if payload:
            files.update(payload)
        record_lines = []
        for name, data in files.items():
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
            record_lines.append(f"{name},sha256={digest},{len(data)}")
        record_lines.append(f"{dist}/RECORD,,")
        with zipfile.ZipFile(path, "w") as z:
            for name, data in files.items():
                z.writestr(name, data)
            z.writestr(f"{dist}/RECORD", "\n".join(record_lines) + "\n")
        return path

    def test_distribution_version_equivalence(self):
        cases = [
            ("0.1.0", "0.1.0", "0.1.0", "1-"),
            ("1.0rc1", "1.0-RC1", "1.0_rc1", "2b-"),
            ("1.0a0", "v01.0-alpha", "1.0.0a", ""),
            ("1.0.post1.dev0", "1.0-1.dev", "1.0_rev_01.dev0", ""),
            ("1!2.0+abc.1", "01!2.0.0+ABC-01", "1!2.0+abc_1", ""),
            ("2.0", "0!2.0.0", "2.0.0", ""),
        ]
        for filename_version, metadata, dist, build in cases:
            with self.subTest(filename=filename_version, metadata=metadata, dist=dist):
                path = self._build_synthetic_wheel(
                    f"synth-{filename_version}-{build}py3-none-any.whl", metadata,
                    dist_version=dist,
                )
                response = self.cli(path, "--json")
                self.assertEqual(response.returncode, 0, response.stdout + response.stderr)

    def test_distribution_version_mismatch_rejected_statically(self):
        cases = [
            ("9.9.0", "0.1.0", "0.1.0", "METADATA Version"),
            ("0.1.0", "0.1.0", "0.2.0", ".dist-info directory"),
            ("0.1.0_rc1", "0.1.0+RC1", "0.1.0_rc1", "METADATA Version"),
            ("0.1.0+rc1", "0.1.0+RC1", "0.1.0_rc1", ".dist-info directory"),
            ("1!2.0", "12.0", "1!2.0", "METADATA Version"),
            ("1.0+local", "1.0", "1.0+local", "METADATA Version"),
            ("1.0.post0", "1.0", "1.0.post0", "METADATA Version"),
            ("1.0", "not_a_version", "1.0", "invalid distribution version"),
        ]
        for filename_version, metadata, dist, diagnostic in cases:
            with self.subTest(filename=filename_version, metadata=metadata, dist=dist):
                path = self._build_synthetic_wheel(
                    f"synth-{filename_version}-py3-none-any.whl", metadata,
                    dist_version=dist,
                )
                response = self.cli(path, "--json")
                self.assertEqual(response.returncode, 1, response.stdout + response.stderr)
                archive = next(c for c in json.loads(response.stdout)["checks"] if c["phase"] == "archive")
                self.assertEqual(archive["status"], "fail")
                self.assertIn(diagnostic, archive["detail"])

    def test_wheel_tags_match_as_sets(self):
        cases = [
            ("py3-none-any", ["py3-none-any"]),
            ("py3-none-any", ["PY3-none-any", "py3-none-any"]),
            ("2build-py2.py3-none-any", ["py3-none-any", "py2-none-any"]),
            ("cp311-abi3.cp311-linux_x86_64.win_amd64", [
                "cp311-cp311-win_amd64", "cp311-abi3-linux_x86_64",
                "cp311-abi3-win_amd64", "cp311-cp311-linux_x86_64",
            ]),
        ]
        for suffix, tags in cases:
            with self.subTest(suffix=suffix):
                path = self._build_synthetic_wheel(f"synth-1-{suffix}.whl", "1", tags=tags)
                response = self.cli(path, "--json")
                self.assertEqual(response.returncode, 0, response.stdout + response.stderr)

    def test_wheel_tags_reject_mismatches_and_malformed_tags(self):
        cases = [
            ("py3-none-any", ["py2-none-any"], "do not match"),
            ("1-py2.py3-none-any", ["py3-none-any"], "do not match"),
            ("py3-none-any", ["py3-none-any", "py2-none-any"], "do not match"),
            ("py3-none-any", ["py3--any"], "invalid WHEEL Tag"),
            ("py2.py3-none-any", ["py2.py3-none-any"], "invalid WHEEL Tag"),
            ("py3-none-any", ["py3-none-any", "bad"], "invalid WHEEL Tag"),
            ("py2..py3-none-any", ["py2-none-any", "py3-none-any"], "invalid wheel filename"),
            ("py3-none", ["py3-none-any"], "invalid wheel filename"),
            ("3py-none-any", ["py3-none-any"], "invalid wheel filename"),
            ("bad-py3-none-any", ["py3-none-any"], "invalid wheel filename"),
        ]
        for suffix, tags, diagnostic in cases:
            with self.subTest(suffix=suffix, tags=tags):
                path = self._build_synthetic_wheel(f"synth-1-{suffix}.whl", "1", tags=tags)
                response = self.cli(path, "--json")
                self.assertEqual(response.returncode, 1, response.stdout + response.stderr)
                archive = next(c for c in json.loads(response.stdout)["checks"] if c["phase"] == "archive")
                self.assertEqual(archive["status"], "fail")
                self.assertIn(diagnostic, archive["detail"])

    def test_compare_reports_python_and_dependency_requirement_changes(self):
        prev = self._build_synthetic_wheel(
            "synth-0.1.0-py3-none-any.whl",
            "0.1.0",
            "Requires-Python: >=3.10\nRequires-Dist: old-helper>=1\nRequires-Dist: shared>=1\n",
        )
        curr = self._build_synthetic_wheel(
            "synth-0.1.1-py3-none-any.whl",
            "0.1.1",
            "Requires-Python: >=3.12\nRequires-Dist: shared>=1\nRequires-Dist: example-helper>=2\n",
        )
        response = self.cli(curr, "--compare", prev, "--json")
        self.assertEqual(response.returncode, 0, response.stdout + response.stderr)
        data = json.loads(response.stdout)
        comp = data["comparison"]
        self.assertEqual(comp["requires_python_change"], {"previous": ">=3.10", "current": ">=3.12"})
        self.assertEqual(comp["added_requires_dist"], ["example-helper>=2"])
        self.assertEqual(comp["removed_requires_dist"], ["old-helper>=1"])
        phases = {c["phase"]: c["status"] for c in data["checks"]}
        self.assertEqual(phases["requires-python changed"], "warn")
        self.assertEqual(phases["added dependencies"], "warn")
        self.assertEqual(phases["removed dependencies"], "warn")

    def test_compare_ignores_reordered_and_whitespace_identical_requirements(self):
        prev = self._build_synthetic_wheel(
            "synth-0.2.0-py3-none-any.whl",
            "0.2.0",
            "Requires-Python:  >=3.11  \nRequires-Dist: alpha>=1\nRequires-Dist:  beta>=2 \n",
        )
        curr = self._build_synthetic_wheel(
            "synth-0.2.1-py3-none-any.whl",
            "0.2.1",
            "Requires-Python: >=3.11\nRequires-Dist: beta>=2\nRequires-Dist: alpha>=1  \n",
        )
        response = self.cli(curr, "--compare", prev, "--json")
        self.assertEqual(response.returncode, 0, response.stdout + response.stderr)
        data = json.loads(response.stdout)
        comp = data["comparison"]
        self.assertIsNone(comp["requires_python_change"])
        self.assertEqual(comp["added_requires_dist"], [])
        self.assertEqual(comp["removed_requires_dist"], [])
        phases = {c["phase"] for c in data["checks"]}
        self.assertNotIn("requires-python changed", phases)
        self.assertNotIn("added dependencies", phases)
        self.assertNotIn("removed dependencies", phases)


    def test_compare_redacts_direct_reference_urls_in_json_and_text(self):
        secret_old = "private-dep @ https://secret-old-token@internal.example.invalid/old.git"
        secret_new = "private-dep @ https://secret-new-token@internal.example.invalid/new.git"
        prev = self._build_synthetic_wheel(
            "synth-0.3.0-py3-none-any.whl",
            "0.3.0",
            f"Requires-Dist: ordinary>=1\nRequires-Dist: {secret_old}\n",
        )
        curr = self._build_synthetic_wheel(
            "synth-0.3.1-py3-none-any.whl",
            "0.3.1",
            f"Requires-Dist: ordinary>=2\nRequires-Dist: {secret_new}\n",
        )
        for extra in (["--json"], []):
            response = self.cli(curr, "--compare", prev, *extra)
            self.assertEqual(response.returncode, 0, response.stdout + response.stderr)
            combined = response.stdout + response.stderr
            for leak in ("secret-old-token", "secret-new-token", "internal.example.invalid", "private-dep @"):
                self.assertNotIn(leak, combined)
            if extra:
                data = json.loads(response.stdout)
                comp = data["comparison"]
                self.assertTrue(comp["direct_references_changed"])
                self.assertEqual(comp["added_requires_dist"], ["ordinary>=2"])
                self.assertEqual(comp["removed_requires_dist"], ["ordinary>=1"])
                phases = {c["phase"]: c["status"] for c in data["checks"]}
                self.assertEqual(phases["dependencies"], "warn")
                self.assertEqual(phases["direct-reference dependencies changed"], "warn")
            else:
                self.assertIn("direct-reference dependencies changed", response.stdout)


if __name__ == "__main__":
    unittest.main()
