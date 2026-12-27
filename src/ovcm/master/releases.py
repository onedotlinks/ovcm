"""Releases the master can push to its workers.

``ovcm release publish <bundle.zip>`` copies the wheel and the per-OS dependency
locks out of a release bundle into ``<data-dir>/releases/<version>/``, after
checking each against the bundle's own SHA256SUMS.txt. Workers later fetch these
files over their authenticated, pinned-CA connection and re-check the hashes.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
import zipfile
from pathlib import Path

LOCKS = {"windows": "requirements-windows.lock", "darwin": "requirements-macos.lock"}


class ReleaseError(ValueError):
    pass


def version_tuple(v: str) -> tuple[int, ...]:
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", v.strip())
    if not m:
        raise ReleaseError(f"unsupported version string {v!r}")
    return tuple(int(x) for x in m.groups())


def publish(bundle: Path, root: Path) -> dict:
    if not zipfile.is_zipfile(bundle):
        raise ReleaseError(f"{bundle} is not a zip file")
    with zipfile.ZipFile(bundle) as z:
        names = z.namelist()
        sums_name = next((n for n in names if n.endswith("/SHA256SUMS.txt")), None)
        if sums_name is None:
            raise ReleaseError("bundle has no SHA256SUMS.txt")
        prefix = sums_name[: -len("SHA256SUMS.txt")]
        sums = {}
        for line in z.read(sums_name).decode("utf-8").splitlines():
            if line.strip():
                digest, rel = line.split(None, 1)
                sums[rel.strip()] = digest.lower()
        wheels = [r for r in sums if re.fullmatch(r"ovcm-\d+\.\d+\.\d+-py3-none-any\.whl", r)]
        if len(wheels) != 1:
            raise ReleaseError("bundle must contain exactly one ovcm wheel")
        wheel = wheels[0]
        version = wheel.split("-")[1]
        version_tuple(version)
        wanted = {"wheel": wheel, **{f"lock_{os_}": lock for os_, lock in LOCKS.items()}}
        dest = root / version
        tmp = root / f".{version}.partial"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        files = {}
        for key, rel in wanted.items():
            if rel not in sums:
                raise ReleaseError(f"{rel} missing from SHA256SUMS.txt")
            data = z.read(prefix + rel)  # only names listed in the sums file, read by exact name
            digest = hashlib.sha256(data).hexdigest()
            if digest != sums[rel]:
                raise ReleaseError(f"{rel} does not match SHA256SUMS.txt; bundle corrupted")
            (tmp / rel).write_bytes(data)
            files[key] = {"name": rel, "sha256": digest, "size": len(data)}
    manifest = {"version": version, "files": files, "published_at": time.time(), "source": bundle.name}
    (tmp / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    shutil.rmtree(dest, ignore_errors=True)
    tmp.rename(dest)
    return manifest


def list_releases(root: Path) -> list[dict]:
    out = []
    if root.is_dir():
        for d in root.iterdir():
            mf = d / "manifest.json"
            if d.is_dir() and not d.name.startswith(".") and mf.exists():
                out.append(json.loads(mf.read_text(encoding="utf-8")))
    return sorted(out, key=lambda m: version_tuple(m["version"]), reverse=True)


def get(root: Path, version: str) -> dict | None:
    version_tuple(version)
    mf = root / version / "manifest.json"
    return json.loads(mf.read_text(encoding="utf-8")) if mf.exists() else None


def file_path(root: Path, version: str, name: str) -> Path:
    """Path of a published file, only if the manifest lists it."""
    m = get(root, version)
    if m is None or name not in {f["name"] for f in m["files"].values()}:
        raise FileNotFoundError(name)
    return root / version / name
