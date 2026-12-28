"""Read-only wheel inspection and explicitly opted-in consumer smoke tests."""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import csv
import configparser
import email.parser
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import signal
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
import zlib
from dataclasses import asdict, dataclass, field

from . import __version__
from .contract import evaluate, load_contract

MAX_METADATA = 2 * 1024 * 1024
MAX_MEMBERS = 100_000
MAX_UNCOMPRESSED = 512 * 1024 * 1024
MAX_COMPRESSED = 512 * 1024 * 1024
HASH_ALGORITHMS = {"sha256", "sha384", "sha512", "sha3_256", "sha3_384", "sha3_512", "blake2b", "blake2s"}
IMPORT_NAME = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\Z", re.ASCII)
ENTRYPOINT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z", re.ASCII)


@dataclass
class Check:
    phase: str
    status: str
    detail: str
    seconds: float | None = None
    hint: str | None = None


@dataclass
class Report:
    artifact: str
    mode: str
    checks: list[Check] = field(default_factory=list)
    package: str | None = None
    entrypoints: list[str] = field(default_factory=list)
    version: str | None = None
    comparison: dict | None = None
    contract: str | None = None
    size_bytes: int | None = None
    uncompressed_bytes: int | None = None
    archive_paths: list[str] = field(default_factory=list, repr=False)
    inventory: dict[str, str] = field(default_factory=dict, repr=False)
    entrypoint_targets: dict[str, str] = field(default_factory=dict, repr=False)
    requires_python: str | None = field(default=None, repr=False)
    requires_dist: list[str] = field(default_factory=list, repr=False)
    direct_references: list[str] = field(default_factory=list, repr=False)

    @property
    def passed(self) -> bool:
        return not any(check.status == "fail" for check in self.checks)

    def add(self, phase: str, status: str, detail: str, seconds=None, hint=None):
        self.checks.append(Check(phase, status, detail, seconds, hint))

    def data(self):
        data = asdict(self)
        data.pop("inventory")
        data.pop("entrypoint_targets")
        data.pop("archive_paths")
        data.pop("requires_python")
        data.pop("requires_dist")
        data.pop("direct_references")
        return {"schema_version": 3, **data, "passed": self.passed}


def safe_member(name: str) -> bool:
    parts = PurePosixPath(name).parts
    return bool(parts) and not name.startswith("/") and not "\\" in name and not any(
        p in {"", "..", "."} or ":" in p for p in name.rstrip("/").split("/")
    ) and not any(ord(char) < 32 or ord(char) == 127 for char in name)


def read_small(z: zipfile.ZipFile, name: str) -> str:
    info = z.getinfo(name)
    if info.file_size > MAX_METADATA:
        raise ValueError(f"metadata exceeds {MAX_METADATA} bytes")
    with z.open(info) as f:
        data = f.read(MAX_METADATA + 1)
    if len(data) > MAX_METADATA:
        raise ValueError("metadata exceeds size limit")
    return data.decode("utf-8")


def verify_record(z: zipfile.ZipFile, records: list[list[str]], base: str, report: Report):
    verified = 0
    record_path = f"{base}/RECORD"
    for path, digest, size in records:
        if path == record_path:
            if digest or size:
                raise ValueError("RECORD must not contain its own digest or size")
            continue
        if not digest or not size:
            raise ValueError(f"RECORD missing digest or size: {path}")
        algorithm, separator, expected = digest.partition("=")
        if not separator or algorithm not in HASH_ALGORITHMS or not re.fullmatch(r"[A-Za-z0-9_-]+", expected):
            raise ValueError(f"unsupported or missing RECORD digest: {path}")
        if not size.isascii() or not size.isdecimal():
            raise ValueError(f"invalid RECORD size: {path}")
        info = z.getinfo(path)
        if int(size) != info.file_size:
            raise ValueError(f"RECORD size mismatch: {path}")
        hasher = hashlib.new(algorithm)
        stable_hasher = hashlib.sha256()
        remaining = info.file_size
        with z.open(info) as file:
            while remaining:
                chunk = file.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise ValueError(f"unexpected end of archive member: {path}")
                hasher.update(chunk)
                stable_hasher.update(chunk)
                remaining -= len(chunk)
            if file.read(1):
                raise ValueError(f"archive member larger than declared size: {path}")
        actual = base64.urlsafe_b64encode(hasher.digest()).decode("ascii").rstrip("=")
        if not hmac.compare_digest(expected, actual):
            raise ValueError(f"RECORD hash mismatch: {path}")
        # Normalize versioned .data directory; omit metadata-only changes.
        if not path.startswith(base + "/"):
            data_prefix = base.removesuffix(".dist-info") + ".data/"
            normalized = "{wheel}.data/" + path[len(data_prefix):] if path.startswith(data_prefix) else path
            if normalized in report.inventory:
                raise ValueError(f"ambiguous normalized wheel path: {normalized}")
            report.inventory[normalized] = stable_hasher.hexdigest()
        verified += 1
    report.add("integrity", "pass", f"verified {verified} RECORD digests and sizes")


def is_direct_reference(req: str) -> bool:
    return "@" in req or bool(re.search(r"(?:https?|file|git\+\w+)://", req, re.I))


def canonical_package(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def canonical_wheel_version(version: str) -> str:
    """Return a PEP 440 equality key without adding a runtime dependency."""
    # The wheel specification uses PEP 440 normalization, not generic escaping.
    # In particular, an epoch (!) or local version (+) is semantically significant.
    match = re.fullmatch(
        r"v?(?:(?P<epoch>[0-9]+)!)?(?P<release>[0-9]+(?:\.[0-9]+)*)"
        r"(?:[-_.]?(?P<pre>alpha|beta|preview|pre|rc|a|b|c)[-_.]?(?P<pre_n>[0-9]+)?)?"
        r"(?:-(?P<implicit_post>[0-9]+)|[-_.]?(?P<post>post|rev|r)[-_.]?(?P<post_n>[0-9]+)?)?"
        r"(?:[-_.]?(?P<dev>dev)[-_.]?(?P<dev_n>[0-9]+)?)?"
        r"(?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?",
        version.strip(), flags=re.ASCII | re.IGNORECASE,
    )
    if match is None:
        raise ValueError("invalid distribution version (expected PEP 440)")

    def number(value: str | None) -> str:
        return (value or "0").lstrip("0") or "0"

    # Release segments compare with trailing zero padding (1.0 == 1.0.0).
    release = [number(part) for part in match["release"].split(".")]
    while len(release) > 1 and release[-1] == "0":
        release.pop()
    result = ".".join(release)
    epoch = number(match["epoch"])
    if epoch != "0":
        result = epoch + "!" + result
    if match["pre"]:
        pre = match["pre"].lower()
        pre = {"alpha": "a", "beta": "b", "c": "rc", "pre": "rc", "preview": "rc"}.get(pre, pre)
        result += pre + number(match["pre_n"])
    if match["implicit_post"] or match["post"]:
        result += ".post" + number(match["implicit_post"] or match["post_n"])
    if match["dev"]:
        result += ".dev" + number(match["dev_n"])
    if match["local"]:
        segments = re.split(r"[-_.]", match["local"].lower())
        result += "+" + ".".join(number(part) if part.isdecimal() else part for part in segments)
    return result


def verify_wheel_tags(wheel: Path, tags: list[str]) -> None:
    """Compare the filename's compressed tag set with the expanded WHEEL headers."""
    fields = wheel.stem.split("-")
    if len(fields) not in (5, 6) or (len(fields) == 6 and not re.match(r"[0-9]", fields[2])):
        raise ValueError("invalid wheel filename: expected an optional build number and three tags")
    if any(not re.fullmatch(r"\w+(?:\.\w+)*", field, re.ASCII) for field in fields[-3:]):
        raise ValueError("invalid wheel filename compatibility tags")
    interpreters, abis, platforms = (set(field.lower().split(".")) for field in fields[-3:])
    if not all(name.isidentifier() for name in interpreters):
        raise ValueError("invalid wheel filename Python tag")

    declared = set()
    for tag in tags:
        tag = tag.strip()
        if not re.fullmatch(r"[A-Za-z_]\w*-\w+-\w+", tag, re.ASCII):
            raise ValueError("invalid WHEEL Tag: expected an expanded python-abi-platform triple")
        declared.add(tuple(tag.lower().split("-")))

    # Check cardinality and membership without materializing the Cartesian product.
    if len(declared) != len(interpreters) * len(abis) * len(platforms) or any(
        py not in interpreters or abi not in abis or platform not in platforms
        for py, abi, platform in declared
    ):
        raise ValueError("wheel filename compatibility tags do not match WHEEL Tag headers")


def file_summary(paths: list[str]) -> str:
    shown = paths[:10]
    remaining = len(paths) - len(shown)
    return ", ".join(shown) + (f" (+{remaining} more)" if remaining else "")


def compare_releases(previous: Report, current: Report, strict: bool):
    if not previous.passed:
        current.add("compare", "fail", "previous wheel failed its own archive verification")
        return
    if canonical_package(previous.package or "") != canonical_package(current.package or ""):
        current.add("compare", "fail", "wheel distributions differ; comparison requires the same package")
        return
    old, new = previous.inventory, current.inventory
    added = sorted(new.keys() - old.keys())
    removed = sorted(old.keys() - new.keys())
    changed = sorted(path for path in old.keys() & new.keys() if old[path] != new[path])
    removed_entrypoints = sorted(set(previous.entrypoints) - set(current.entrypoints))
    added_entrypoints = sorted(set(current.entrypoints) - set(previous.entrypoints))
    before, after = previous.entrypoint_targets, current.entrypoint_targets
    changed_entrypoints = [
        {"name": name, "previous_target": before[name], "current_target": after[name]}
        for name in sorted(before.keys() & after.keys()) if before[name] != after[name]
    ]
    requires_python_change = (
        {"previous": previous.requires_python, "current": current.requires_python}
        if previous.requires_python != current.requires_python else None
    )
    added_requires_dist = sorted(set(current.requires_dist) - set(previous.requires_dist))
    removed_requires_dist = sorted(set(previous.requires_dist) - set(current.requires_dist))
    prev_direct = set(previous.direct_references)
    curr_direct = set(current.direct_references)
    added_direct_count = len(curr_direct - prev_direct)
    removed_direct_count = len(prev_direct - curr_direct)
    direct_references_changed = bool(added_direct_count or removed_direct_count)
    current.comparison = {
        "previous_version": previous.version, "current_version": current.version,
        "added_files": added, "removed_files": removed, "changed_files": changed,
        "added_entrypoints": added_entrypoints, "removed_entrypoints": removed_entrypoints,
        "changed_entrypoints": changed_entrypoints,
        "requires_python_change": requires_python_change,
        "added_requires_dist": added_requires_dist,
        "removed_requires_dist": removed_requires_dist,
        "direct_references_changed": direct_references_changed,
    }
    current.add("compare", "pass", f"{previous.version} -> {current.version}: "
                f"{len(added)} added, {len(removed)} removed, {len(changed)} changed payload files")
    if removed:
        current.add("removed files", "warn", file_summary(removed))
    for change in changed_entrypoints:
        current.add("changed entrypoint", "warn",
                    f"{change['name']}: {change['previous_target']} -> {change['current_target']}")
    if removed_entrypoints:
        current.add("removed entrypoints", "fail" if strict else "warn", ", ".join(removed_entrypoints))
    if requires_python_change:
        current.add(
            "requires-python changed",
            "warn",
            f"{requires_python_change['previous'] or '<none>'} -> {requires_python_change['current'] or '<none>'}",
        )
    if added_requires_dist:
        current.add(
            "added dependencies",
            "warn",
            ", ".join(added_requires_dist[:10]) +
            (f" (+{len(added_requires_dist)-10} more)" if len(added_requires_dist) > 10 else ""),
        )
    if removed_requires_dist:
        current.add(
            "removed dependencies",
            "warn",
            ", ".join(removed_requires_dist[:10]) +
            (f" (+{len(removed_requires_dist)-10} more)" if len(removed_requires_dist) > 10 else ""),
        )
    if direct_references_changed:
        current.add(
            "direct-reference dependencies changed",
            "warn",
            f"{added_direct_count} added, {removed_direct_count} removed (direct-reference details redacted)",
        )


def inspect_wheel(wheel: Path, report: Report) -> bool:
    """Do not extract archives or execute code."""
    try:
        report.size_bytes = wheel.stat().st_size
        if report.size_bytes > MAX_COMPRESSED:
            raise ValueError("wheel exceeds 512 MiB compressed inspection limit")
        with zipfile.ZipFile(wheel) as z:
            infos = z.infolist()
            if len(infos) > MAX_MEMBERS:
                raise ValueError("wheel has too many archive members")
            report.uncompressed_bytes = sum(i.file_size for i in infos)
            if report.uncompressed_bytes > MAX_UNCOMPRESSED:
                raise ValueError("wheel exceeds 512 MiB uncompressed inspection limit")
            names = [i.filename for i in infos]
            if len(names) != len(set(names)):
                raise ValueError("duplicate archive paths")
            if any(not safe_member(i.filename) or stat.S_ISLNK(i.external_attr >> 16) for i in infos):
                raise ValueError("unsafe archive path or symlink")
            files = {i.filename for i in infos if not i.is_dir()}
            report.archive_paths = sorted(files)
            dirs = {name.split("/")[0] for name in names if name.split("/")[0].endswith(".dist-info")}
            if len(dirs) != 1:
                raise ValueError("wheel must have exactly one .dist-info directory")
            base = dirs.pop()
            for required in ("METADATA", "WHEEL", "RECORD"):
                if f"{base}/{required}" not in files:
                    raise ValueError(f"missing {required}")
            md = email.parser.Parser().parsestr(read_small(z, f"{base}/METADATA"))
            report.package, report.version = md.get("Name"), md.get("Version")
            if not report.package or not report.version:
                raise ValueError("missing package name or version")
            req_py = md.get("Requires-Python")
            report.requires_python = req_py.strip() if req_py and req_py.strip() else None
            all_reqs = [r.strip() for r in md.get_all("Requires-Dist", []) if r.strip()]
            report.requires_dist = sorted({r for r in all_reqs if not is_direct_reference(r)})
            report.direct_references = sorted({r for r in all_reqs if is_direct_reference(r)})
            if report.direct_references:
                report.add("dependencies", "warn", "direct-reference dependency detected; runtime check refused")
            wheel_metadata = email.parser.Parser().parsestr(read_small(z, f"{base}/WHEEL"))
            wheel_version = wheel_metadata.get("Wheel-Version")
            tags = wheel_metadata.get_all("Tag")
            if not wheel_version or not tags:
                raise ValueError("missing Wheel-Version or Tag")
            wv_match = re.fullmatch(r"(\d+)\.(\d+)", wheel_version.strip(), re.ASCII)
            if not wv_match:
                raise ValueError(f"invalid Wheel-Version: {wheel_version.strip()}")
            wv_major, wv_minor = int(wv_match.group(1)), int(wv_match.group(2))
            if wv_major != 1:
                raise ValueError(f"unsupported Wheel-Version: {wheel_version.strip()} (supported major version is 1)")
            if wv_minor > 0:
                report.add(
                    "wheel version",
                    "warn",
                    f"newer minor Wheel-Version {wheel_version.strip()}; supported version is 1.0",
                )
            records = list(csv.reader(io.StringIO(read_small(z, f"{base}/RECORD"))))
            if any(len(row) != 3 for row in records):
                raise ValueError("invalid RECORD row")
            recorded = [row[0] for row in records]
            if len(recorded) != len(set(recorded)):
                raise ValueError("duplicated RECORD path")
            missing = set(recorded) - files
            if missing:
                raise ValueError(f"RECORD references {len(missing)} missing files")
            unrecorded = files - set(recorded)
            # Optional legacy signature sidecars are excluded by the wheel spec.
            unrecorded -= {f"{base}/RECORD.jws", f"{base}/RECORD.p7s"}
            if unrecorded:
                raise ValueError(f"{len(unrecorded)} files missing from RECORD")
            verify_record(z, records, base, report)
            filename_name = canonical_package(wheel.name.partition("-")[0])
            dist_name, _, dist_version = base.removesuffix(".dist-info").rpartition("-")
            if filename_name != canonical_package(report.package):
                raise ValueError("wheel filename distribution does not match METADATA Name")
            if filename_name != canonical_package(dist_name):
                raise ValueError("wheel filename distribution does not match .dist-info directory")
            verify_wheel_tags(wheel, tags)
            filename_version = canonical_wheel_version(wheel.stem.split("-")[1])
            if filename_version != canonical_wheel_version(report.version):
                raise ValueError("wheel filename version does not match METADATA Version")
            if filename_version != canonical_wheel_version(dist_version):
                raise ValueError("wheel filename version does not match .dist-info directory")
            # Metadata 2.4+ ships every License-File below the licenses/ directory (PEP 639).
            metadata_version = re.fullmatch(r"(\d+)\.(\d+)", (md.get("Metadata-Version") or "").strip())
            license_files = [path.strip() for path in dict.fromkeys(md.get_all("License-File", [])) if path.strip()]
            if metadata_version and (int(metadata_version[1]), int(metadata_version[2])) >= (2, 4) and license_files:
                missing = [path for path in license_files if f"{base}/licenses/{path}" not in files]
                if missing:
                    report.add("license files", "fail",
                               "License-File entries missing from the licenses/ directory: " +
                               ", ".join(missing[:10]) + (f" (+{len(missing)-10} more)" if len(missing) > 10 else ""),
                               hint="Check the license file configuration of the build backend and build the wheel again.")
                else:
                    report.add("license files", "pass",
                               f"{len(license_files)} License-File entries present in the licenses/ directory")
            entrypoint_path = f"{base}/entry_points.txt"
            if entrypoint_path in files:
                config = configparser.ConfigParser(interpolation=None)
                config.optionxform = str
                config.read_string(read_small(z, entrypoint_path))
                if config.has_section("console_scripts"):
                    report.entrypoints = list(config["console_scripts"])
                    for name, target in config["console_scripts"].items():
                        if not ENTRYPOINT_NAME.fullmatch(name):
                            raise ValueError(f"invalid console script name: {name}")
                        # Entry points may legally refer into dependencies or compiled extensions.
                        module = target.split(":", 1)[0].strip()
                        if not IMPORT_NAME.fullmatch(module) or ":" not in target:
                            raise ValueError(f"invalid console script target: {name}")
                        if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*(?:\s*\[[^]\n]+\])?", target.split(":", 1)[1].strip(), re.ASCII):
                            raise ValueError(f"invalid console script callable: {name}")
                        report.entrypoint_targets[name] = target
                        module_path = module.replace(".", "/")
                        if not any(path == module_path + ".py" or path.startswith(module_path + "/")
                                   or path.endswith("/" + module_path + ".py") or "/" + module_path + "/" in path
                                   or re.search(r"(?:^|/)" + re.escape(module_path) + r"(?:\.[^/]+)?\.(?:so|pyd)$", path)
                                   for path in files):
                            report.add("entrypoint target", "warn", f"{name}: {module} not found in wheel payload; may come from a dependency")
            report.add("archive", "pass", f"{len(files)} files; metadata and RECORD paths present")
            if any(name.endswith(".pth") for name in files):
                report.add("startup", "warn", ".pth file present; Python startup may execute package code")
    except (OSError, ValueError, UnicodeError, zipfile.BadZipFile, RuntimeError, KeyError, configparser.Error, zlib.error) as e:
        report.add("archive", "fail", str(e))
    return report.passed


def clean_env(home: Path, bin_dir: Path | None = None):
    env = {"PATH": str(bin_dir) + os.pathsep + os.defpath if bin_dir else os.defpath,
           "HOME": str(home), "USERPROFILE": str(home), "TMPDIR": str(home),
           "TEMP": str(home), "TMP": str(home), "PYTHONNOUSERSITE": "1",
           "PIP_CONFIG_FILE": os.devnull, "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
    if os.name == "nt":
        for key in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT"):
            if key in os.environ:
                env[key] = os.environ[key]
    return env


def failure_hint(phase: str, output: str) -> str:
    if phase == "venv":
        return "Check that this Python installation includes venv and ensurepip."
    if phase == "install":
        if "No matching distribution found" in output or "Could not find a version" in output:
            return "Check the wheel's Python/platform tags and supply required local dependency wheels with --wheelhouse."
        return "Check the wheel filename, metadata and dependency requirements."
    if phase == "dependencies":
        return "Check declared Requires-Dist constraints and provide compatible dependency wheels."
    if ("ModuleNotFoundError" in output or "ImportError" in output) and phase.startswith(("import ", "entrypoint ")):
        return "Check whether the missing module ships in the wheel or is declared as a runtime dependency."
    if phase.startswith("entrypoint "):
        return "Check console_scripts targets and whether the requested arguments work in a fresh installation."
    return "Review this checkpoint's failure output; the cause may be in package code."


def execute(report, phase, argv, cwd, env, timeout):
    start = time.monotonic()
    try:
        with tempfile.TemporaryFile() as output:
            proc = subprocess.Popen([str(x) for x in argv], cwd=cwd, env=env,
                                    stdin=subprocess.DEVNULL, stdout=output,
                                    stderr=subprocess.STDOUT, start_new_session=os.name == "posix")
            try:
                rc = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                if os.name == "posix":
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    proc.kill()
                proc.wait()
                report.add(phase, "fail", f"timed out after {timeout}s", round(time.monotonic() - start, 3))
                return False
            if rc:
                # Keep output bounded. Do not publish logs without review.
                end = output.seek(0, os.SEEK_END)
                output.seek(max(0, end - 2048))
                tail = output.read().decode("utf-8", errors="replace").strip()
                report.add(phase, "fail", f"exit {rc}" + (f":\n{tail}" if tail else ""),
                           round(time.monotonic() - start, 3), failure_hint(phase, tail))
                return False
            report.add(phase, "pass", "exit 0", round(time.monotonic() - start, 3))
            return True
    except OSError as e:
        report.add(phase, "fail", str(e), round(time.monotonic() - start, 3))
        return False


def runtime_check(wheel, report, args):
    for name in args.entrypoints:
        if name not in report.entrypoints:
            report.add(f"entrypoint {name}", "fail", "not declared in target wheel console_scripts")
    if not report.passed:
        return
    if any(check.phase == "dependencies" and check.status == "warn" for check in report.checks):
        report.add("install", "fail", "direct references are unsupported in offline mode")
        return
    dependencies = []
    if args.wheelhouse:
        for dependency in sorted(args.wheelhouse.glob("*.whl")):
            dependency_report = Report(dependency.name, "inspect")
            if (not inspect_wheel(dependency, dependency_report)
                    or any(c.phase == "dependencies" for c in dependency_report.checks)):
                report.add("wheelhouse", "fail", f"unsupported or invalid dependency wheel: {dependency.name}")
                return
            dependencies.append(dependency)

    with tempfile.TemporaryDirectory(prefix="freshstart-") as tmp:
        root = Path(tmp)
        home = root / "home"
        home.mkdir()
        consumer = root / "consumer"
        consumer.mkdir()
        venv = root / "venv"
        if not execute(report, "venv", [sys.executable, "-I", "-m", "venv", str(venv)],
                       consumer, clean_env(home), args.timeout):
            return
        scripts = venv / ("Scripts" if os.name == "nt" else "bin")
        python = scripts / ("python.exe" if os.name == "nt" else "python")
        environment = clean_env(home, scripts)
        install = [python, "-I", "-m", "pip", "install", "--no-index", "--no-cache-dir",
                   "--no-input", "--disable-pip-version-check", "--only-binary=:all:"]
        if dependencies:
            local_wheels = root / "wheelhouse"
            local_wheels.mkdir()
            for dependency in dependencies:
                shutil.copy2(dependency, local_wheels / dependency.name)
            install.extend(["--find-links", local_wheels])
        install.append(wheel)
        if not execute(report, "install", install, consumer, environment, args.timeout):
            return
        if not execute(report, "dependencies", [python, "-I", "-m", "pip", "check"],
                       consumer, environment, args.timeout):
            return
        for name in args.imports:
            execute(report, f"import {name}", [python, "-I", "-c",
                    "import importlib,sys; importlib.import_module(sys.argv[1])", name],
                    consumer, environment, args.timeout)
        for name in args.entrypoints:
            entrypoint = scripts / (name + ".exe" if os.name == "nt" else name)
            if not entrypoint.is_file():
                report.add(f"entrypoint {name}", "fail", "installed entrypoint missing")
            else:
                execute(report, f"entrypoint {name}", [entrypoint, *args.entrypoint_args.get(name, ["--help"])],
                        consumer, environment, args.timeout)


def inspect_artifact(wheel: Path, report: Report, contract, contract_name: str | None) -> bool:
    """Run the shared static inspection and optional contract validation."""
    report.contract = contract_name
    if not inspect_wheel(wheel, report):
        return False
    if contract:
        for result in evaluate(contract, package=report.package, version=report.version,
                               paths=report.archive_paths, entrypoints=report.entrypoints,
                               size_bytes=report.size_bytes, uncompressed_bytes=report.uncompressed_bytes):
            report.add(result.phase, "pass" if result.passed else "fail", result.detail, hint=result.hint)
    return True


def inspect_batch(wheels: list[Path], contract, contract_name: str | None, json_output: bool) -> int:
    """Inspect sorted local wheel files without entering the runtime path."""
    results = []
    for wheel in wheels:
        report = Report(wheel.name, "inspect")
        inspect_artifact(wheel, report, contract, contract_name)
        report.add("runtime", "skip", "batch inspection only; package execution not attempted")
        results.append(report.data())
        if not json_output:
            print(f"FreshStart · {report.artifact} [inspect]")
            for check in report.checks:
                print(f"{check.status.upper():4}  {check.phase}: {check.detail}")
                if check.hint:
                    print(f"      Next: {check.hint}")
            print("PASS" if report.passed else "FAIL")
    passed = sum(result["passed"] for result in results)
    summary = {"total": len(results), "passed": passed, "failed": len(results) - passed}
    if json_output:
        print(json.dumps({"schema_version": 3, "mode": "batch", "summary": summary,
                          "results": results, "passed": summary["failed"] == 0},
                         indent=2, ensure_ascii=False))
    else:
        print(f"Batch: {passed}/{len(results)} passed; {summary['failed']} failed")
    return 1 if summary["failed"] else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="freshstart", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("wheel", type=Path, nargs="?", help="local .whl file; not an URL or source directory")
    parser.add_argument("--batch", type=Path, metavar="DIR",
                        help="statically inspect every regular .whl file directly in a local directory")
    parser.add_argument("--contract", type=Path, metavar="JSON", help="verify a local release contract without executing package code")
    parser.add_argument("--compare", type=Path, metavar="PREVIOUS_WHEEL", help="compare payload with a previous local wheel")
    parser.add_argument("--show-files", action="store_true", help="list up to 10 paths per change type in --compare text output")
    parser.add_argument("--fail-on-removed-entrypoints", action="store_true", help="fail if comparison finds removed console scripts")
    parser.add_argument("--run", action="store_true", help="execute TRUSTED wheel in a temporary venv; not sandboxed")
    parser.add_argument("--import", dest="imports", action="append", default=[], metavar="MODULE",
                        help="explicit smoke import; repeatable")
    parser.add_argument("--entrypoint", dest="entrypoints", action="append", default=[], metavar="NAME",
                        help="run installed CLI with --help by default; repeatable")
    parser.add_argument("--entrypoint-args", action="append", nargs=2, default=[],
                        metavar=("NAME", "JSON"),
                        help="use a JSON argument array for a named --entrypoint instead of --help")
    parser.add_argument("--wheelhouse", type=Path, help="local wheel directory for dependencies (no package index)")
    parser.add_argument("--timeout", type=int, help="seconds per subprocess (default 90)")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of human-readable output")
    args = parser.parse_args(argv)
    if (args.wheel is None) == (args.batch is None):
        parser.error("provide exactly one existing .whl file or --batch DIR")
    batch_wheels = []
    if args.batch is not None:
        if (args.run or args.imports or args.entrypoints or args.entrypoint_args or args.wheelhouse or args.compare
                or args.fail_on_removed_entrypoints or args.timeout is not None):
            parser.error("--batch is static only; runtime and comparison options are not supported")
        if not args.batch.is_dir():
            parser.error("--batch requires an existing local directory")
        try:
            candidates = sorted((p for p in args.batch.iterdir() if p.suffix == ".whl"),
                                key=lambda p: p.name)
            if any(p.is_symlink() for p in candidates):
                parser.error("--batch does not accept symbolic links to wheel files")
            batch_wheels = [p for p in candidates if p.is_file()]
        except OSError as error:
            parser.error(f"cannot list batch directory: {error}")
        if not batch_wheels:
            parser.error("--batch directory contains no regular .whl files")
    elif args.wheel.suffix != ".whl" or not args.wheel.is_file():
        parser.error("provide an existing .whl file")
    if args.timeout is None:
        args.timeout = 90
    if args.compare and (args.compare.suffix != ".whl" or not args.compare.is_file()):
        parser.error("--compare requires an existing .whl file")
    if args.fail_on_removed_entrypoints and not args.compare:
        parser.error("--fail-on-removed-entrypoints requires --compare")
    if args.show_files and not args.compare:
        parser.error("--show-files requires --compare")
    if not 1 <= args.timeout <= 3600:
        parser.error("--timeout must be between 1 and 3600 seconds")
    if (args.imports or args.entrypoints or args.entrypoint_args or args.wheelhouse) and not args.run:
        parser.error("runtime options require explicit --run")
    if args.run and not (args.imports or args.entrypoints):
        parser.error("--run requires at least one --import or --entrypoint")
    if any(not IMPORT_NAME.fullmatch(name) for name in args.imports):
        parser.error("invalid import name")
    if any(not ENTRYPOINT_NAME.fullmatch(name) or name in {".", ".."} for name in args.entrypoints):
        parser.error("invalid entrypoint name")
    entrypoint_args = {}
    for name, encoded in args.entrypoint_args:
        if name not in args.entrypoints:
            parser.error("--entrypoint-args requires matching --entrypoint")
        if name in entrypoint_args:
            parser.error("duplicate --entrypoint-args for the same entrypoint")
        invalid = "--entrypoint-args expects a JSON array of argument strings (no NUL or invalid Unicode)"
        try:
            values = json.loads(encoded)
        except (ValueError, RecursionError):
            parser.error(invalid)
        if not isinstance(values, list) or any(not isinstance(value, str) or "\0" in value for value in values):
            parser.error(invalid)
        try:
            for value in values:
                value.encode("utf-8")
        except UnicodeError:
            parser.error(invalid)
        entrypoint_args[name] = values
    args.entrypoint_args = entrypoint_args
    if args.wheelhouse:
        if not args.wheelhouse.is_dir():
            parser.error("--wheelhouse must be an existing directory")
        args.wheelhouse = args.wheelhouse.resolve()
    contract = None
    if args.contract:
        try:
            contract = load_contract(args.contract)
        except (OSError, ValueError, UnicodeError, RecursionError) as error:
            parser.error(f"invalid release contract: {error}")
    contract_name = args.contract.name if args.contract else None
    if args.batch is not None:
        return inspect_batch(batch_wheels, contract, contract_name, args.json)
    wheel = args.wheel.resolve()
    report = Report(wheel.name, "consumer" if args.run else "inspect")
    if inspect_artifact(wheel, report, contract, contract_name):
        if args.compare:
            previous = Report(args.compare.name, "inspect")
            inspect_wheel(args.compare.resolve(), previous)
            compare_releases(previous, report, args.fail_on_removed_entrypoints)
            if not previous.passed:
                for check in previous.checks:
                    if check.status == "fail":
                        report.add("previous archive", "fail", check.detail)
    if args.run and report.passed:
        runtime_check(wheel, report, args)
    elif args.run:
        report.add("runtime", "skip", "static release checks failed; package execution not attempted")
    else:
        report.add("runtime", "skip", "inspection only; pass --run and a smoke check to execute trusted code")
    if args.json:
        print(json.dumps(report.data(), indent=2, ensure_ascii=False))
    else:
        print(f"FreshStart · {report.package or wheel.name} {report.version or ''} [{report.mode}]")
        for check in report.checks:
            label = check.status.upper()
            print(f"{label:4}  {check.phase}: {check.detail}")
            if args.show_files and check.phase == "compare" and report.comparison:
                # Removed files already have their own warning.
                for kind in ("added", "changed"):
                    paths = report.comparison[f"{kind}_files"]
                    if paths:
                        print(f"      {kind} files: {file_summary(paths)}")
            if check.hint:
                print(f"      Next: {check.hint}")
        print("PASS" if report.passed else "FAIL")
    return 0 if report.passed else 1
