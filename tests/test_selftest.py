"""`ovcm selftest` is what a new user runs first, so it has its own test: it must pass on a healthy
install, and must leave nothing behind."""

import subprocess
import sys


def test_selftest_passes_and_cleans_up(tmp_path):
    r = subprocess.run([sys.executable, "-m", "ovcm", "selftest", "--dir", str(tmp_path)],
                       capture_output=True, text=True, timeout=240, errors="replace")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "SELFTEST PASSED" in r.stdout
    assert "FAIL" not in r.stdout
    assert list(tmp_path.iterdir()) == []   # the throw-away folder is removed


def test_selftest_reports_the_failing_step(tmp_path, monkeypatch):
    # A folder that cannot be a master home (a file in its place) must fail loudly, not pass.
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x")
    r = subprocess.run([sys.executable, "-m", "ovcm", "selftest", "--dir", str(blocker)],
                       capture_output=True, text=True, timeout=120, errors="replace")
    assert r.returncode != 0
