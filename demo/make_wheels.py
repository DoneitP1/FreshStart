"""Generate two tiny, valid synthetic wheels without downloading build tools."""
from __future__ import annotations
import base64
import csv
import hashlib
import io
from pathlib import Path
import zipfile


def make_wheel(directory: Path, broken: bool = False, *,
               version: str | None = None, target: str = "freshstart_demo.core:main",
               command_source: bytes | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    name = "freshstart_demo"
    version = version or ("0.2.0" if broken else "0.1.0")
    dist = f"{name}-{version}.dist-info"
    source = "from .core import greet\n"
    if broken:
        source = "from .missing import greet\n"
    files = {
        f"{name}/__init__.py": source.encode(),
        f"{name}/core.py": b"def greet():\n    return 'hello from an installed wheel'\n",
        f"{dist}/METADATA": f"Metadata-Version: 2.1\nName: freshstart-demo\nVersion: {version}\n\n".encode(),
        f"{dist}/WHEEL": b"Wheel-Version: 1.0\nGenerator: freshstart-demo\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    if broken:
        del files[f"{name}/core.py"]
    else:
        files[f"{name}/core.py"] += (command_source if command_source is not None
                                     else b"\ndef main():\n    print(greet())\n")
        files[f"{dist}/entry_points.txt"] = f"[console_scripts]\nfreshstart-demo = {target}\n".encode()
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    for path, data in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
        writer.writerow([path, "sha256=" + digest, len(data)])
    writer.writerow([f"{dist}/RECORD", "", ""])
    files[f"{dist}/RECORD"] = out.getvalue().encode()
    wheel = directory / f"{name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for path, data in files.items():
            z.writestr(path, data)
    return wheel


if __name__ == "__main__":
    directory = Path(__file__).parent / "dist"
    for bad in (False, True):
        print(make_wheel(directory, bad))
