"""Child-process entry point: ``python -I -m ovcm.handlers.run <job_dir>``.

Reads ``input.json``, runs the allowlisted handler, writes ``result.json``
atomically. Exit code 0 on success, 2 on handler failure (``error.json``).
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path


def _write(path: Path, obj: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj), encoding="utf-8")
    os.replace(tmp, path)


def main(argv: list[str]) -> int:
    job_dir = Path(argv[0])
    spec = json.loads((job_dir / "input.json").read_text(encoding="utf-8"))
    # Imported lazily and without the registry, so the child never loads pydantic.
    from ovcm.handlers import cpu, io

    fn = {"benchmark.cpu": cpu.run, "benchmark.io": io.run}.get(spec["handler"])
    if fn is None:
        _write(job_dir / "error.json", {"error": f"handler {spec['handler']!r} not runnable here"})
        return 2
    work = job_dir / "work"
    out = job_dir / "out"
    work.mkdir(exist_ok=True)
    out.mkdir(exist_ok=True)
    try:
        result = fn(spec["parameters"], work, out)
    except Exception as e:  # noqa: BLE001 - reported back to the master
        _write(job_dir / "error.json", {"error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()})
        return 2
    _write(job_dir / "result.json", result)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
