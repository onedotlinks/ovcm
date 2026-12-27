"""Run OVCM's own test suite inside an OVCM project job (e.g. on a worker).

Creates a throwaway virtual environment in the job's temp folder, installs this snapshot
with its test extras (pip downloads are cached next to the worker's npm cache), then runs
pytest with any extra arguments: ``python scripts/ci_test.py -q -x``.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

src = Path.cwd()
venv = Path(tempfile.gettempdir()) / "ovcm-ci-venv"
py = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
env = dict(os.environ)
if env.get("npm_config_cache"):
    env["PIP_CACHE_DIR"] = str(Path(env["npm_config_cache"]).parent / "pip-cache")
env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"


def run(*argv):
    print("+", " ".join(map(str, argv)), flush=True)
    code = subprocess.call(list(map(str, argv)), cwd=src, env=env)
    if code:
        sys.exit(code)


print(f"python {sys.version.split()[0]} at {sys.executable}", flush=True)
if not py.exists():
    run(sys.executable, "-m", "venv", venv)
run(py, "-m", "pip", "install", "--quiet", "-e", ".[dev]")
run(py, "-m", "pytest", *(sys.argv[1:] or ["-q"]))
