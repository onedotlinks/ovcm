"""Gate 5: registered projects, snapshots, project.run on a (simulated) worker with Node."""

import json
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from conftest import wait_for
from ovcm.projects import Project, check_paths, list_snapshot_files, runtime_satisfied, snapshot

pytestmark = pytest.mark.skipif(shutil.which("node") is None or shutil.which("git") is None,
                                reason="needs node and git on PATH")


def make_repo(root: Path, fail_test=False, with_dep=False) -> Path:
    repo = root / "app"
    repo.mkdir()
    pkg = {"name": "app", "version": "1.0.0", "private": True}
    if with_dep:
        # A real dependency from a local tarball (offline), so `npm ci` creates node_modules.
        dep = root / "dep"
        dep.mkdir()
        (dep / "package.json").write_text(json.dumps({"name": "dep", "version": "1.0.0", "main": "index.js"}))
        (dep / "index.js").write_text("module.exports = 42;")
        npm = shutil.which("npm")
        subprocess.run([npm, "pack", "--pack-destination", str(repo)], cwd=dep, check=True, capture_output=True)
        pkg["dependencies"] = {"dep": "file:dep-1.0.0.tgz"}
        (repo / "package.json").write_text(json.dumps(pkg))
        subprocess.run([npm, "install", "--package-lock-only", "--no-audit", "--no-fund"], cwd=repo, check=True,
                       capture_output=True)
    else:
        (repo / "package.json").write_text(json.dumps(pkg))
        (repo / "package-lock.json").write_text(json.dumps({"name": "app", "version": "1.0.0", "lockfileVersion": 3,
                                                            "requires": True, "packages": {"": {"name": "app", "version": "1.0.0"}}}))
    (repo / "test.js").write_text("const fs=require('fs');" + ("process.exit(3);" if fail_test else "")
                                  + "if(process.env.SECRET_TOKEN)process.exit(9);"
                                  + "if(fs.existsSync('.env'))process.exit(8);console.log('tests ok');")
    (repo / "build.js").write_text("const fs=require('fs');fs.mkdirSync('dist',{recursive:true});"
                                   + ("if(require('dep')!==42)process.exit(5);" if with_dep else "") +
                                   "fs.writeFileSync('dist/app.txt','built '+require('./version.json').v);")
    (repo / "version.json").write_text('{"v": 1}')
    (repo / ".env.example").write_text("SECRET_TOKEN=")
    (repo / ".env").write_text("SECRET_TOKEN=do-not-ship")
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"],
                 ["add", "-A"], ["add", "-f", ".env"], ["commit", "-q", "-m", "init"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    (repo / "version.json").write_text('{"v": 2}')   # uncommitted edit: must be in the snapshot
    (repo / "scratch-notes.txt").write_text("untracked")  # untracked: must not
    return repo


def project_def(repo: Path) -> dict:
    return {"name": "app", "path": str(repo), "runtimes": {"node": ">=18"},
            "steps": [{"name": "install", "argv": ["npm", "ci"], "kind": "install"},
                      {"name": "test", "argv": ["node", "test.js"]},
                      {"name": "build", "argv": ["node", "build.js"]},
                      {"name": "py", "argv": ["@python", "-c", "import sys; print('py ok', sys.version_info[0])"]},
                      {"name": "args", "argv": ["@python", "-c", "import sys; print('args:' + ','.join(sys.argv[1:]))"],
                       "path_args": ["src/"]}],
            "pipelines": {"ci": ["install", "test", "build"], "test": ["install", "test"], "py": ["py"],
                          "args": ["args"]},
            "artifacts": ["dist"], "timeout_seconds": 300, "memory_mib": 128, "memory_limit_mib": 2048, "scratch_mib": 512}


def test_snapshot_contents(tmp_path):
    repo = make_repo(tmp_path)
    pr = Project.model_validate(project_def(repo))
    files = list_snapshot_files(pr)
    assert ".env" not in files                      # even though it was force-added to git
    assert ".env.example" in files and "scratch-notes.txt" not in files
    snap = snapshot(pr, tmp_path / "bundles")
    with tarfile.open(snap["path"], "r:gz") as t:
        assert json.loads(t.extractfile("version.json").read()) == {"v": 2}
        assert ".env" not in t.getnames()
    assert snap["git"]["uncommitted_changes"] is True
    again = snapshot(pr, tmp_path / "bundles")
    assert again["sha256"] == snap["sha256"]         # deterministic: same tree, same hash


def test_untracked_files_only_from_allowed_folders(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "src" / "NewPanel.tsx").write_text("export {}")          # new, uncommitted component
    (repo / "Proposals").mkdir()
    (repo / "Proposals" / "Client_Proposal.docx").write_bytes(b"confidential")
    pr = Project.model_validate({**project_def(repo), "snapshot": "tracked+untracked",
                                 "untracked_paths": ["src/"], "exclude_paths": ["Proposals/"]})
    files = list_snapshot_files(pr)
    assert "src/NewPanel.tsx" in files
    assert not any(f.startswith("Proposals/") for f in files)
    assert "scratch-notes.txt" not in files and ".env" not in files
    with pytest.raises(ValueError, match="untracked_paths"):
        list_snapshot_files(Project.model_validate({**project_def(repo), "snapshot": "tracked+untracked"}))


def test_project_validation_and_runtime_spec(tmp_path):
    with pytest.raises(ValueError):
        Project.model_validate({**project_def(tmp_path), "pipelines": {"ci": ["nope"]}})
    pr = Project.model_validate(project_def(tmp_path))
    assert [s.name for s in pr.resolve(["test"])] == ["install", "test"]
    assert [s.name for s in pr.resolve(["build", "install"])] == ["install", "build"]
    with pytest.raises(ValueError):
        pr.resolve(["rm-rf"])
    assert runtime_satisfied(">=24", "24.14.1") and not runtime_satisfied(">=24", "22.1.0")
    assert not runtime_satisfied(">=24", None)


def test_a_run_reserves_the_memory_of_its_heaviest_step(tmp_path):
    d = project_def(tmp_path)
    d["memory_mib"] = 3072                               # the default: the heavy test suite
    for st in d["steps"]:
        if st["name"] in ("install", "py"):
            st["memory_mib"] = 256
    pr = Project.model_validate(d)
    assert pr.reservation_mib(pr.resolve(["py"])) == 256          # light: fits a small worker
    assert pr.reservation_mib(pr.resolve(["test"])) == 3072       # install 256 + test (default)
    assert pr.reservation_mib(pr.resolve(["ci"])) == 3072


def test_a_few_named_files_reserve_a_smaller_tier(tmp_path):
    d = project_def(tmp_path)
    d["memory_mib"] = 3072
    d["steps"][4]["paths_memory_mib"] = [[40, 2816], [5, 1536]]   # "args" takes paths; unsorted on purpose
    pr = Project.model_validate(d)
    steps = pr.resolve(["args"])
    assert pr.reservation_mib(steps) == 3072                                  # no paths: the full need
    assert pr.reservation_mib(steps, ["src/a.test.ts", "src/b.test.ts"]) == 1536
    assert pr.reservation_mib(steps, [f"src/t{i}.test.ts" for i in range(6)]) == 2816
    assert pr.reservation_mib(steps, [f"src/t{i}.test.ts" for i in range(41)]) == 3072
    assert pr.reservation_mib(steps, ["src/a.test.ts", "src/lib"]) == 3072    # a folder: any number of tests
    assert pr.reservation_mib(pr.resolve(["ci"]), ["src/a.test.ts"]) == 3072  # steps without path_args
    d["steps"][4]["memory_mib"] = 1024                                        # a tier never raises the need
    pr = Project.model_validate(d)
    assert pr.reservation_mib(pr.resolve(["args"]), ["src/a.ts"]) == 1024


def test_the_job_carries_the_steps_reservation(master, tmp_path):
    repo = make_repo(tmp_path)
    d = project_def(repo)
    d["steps"][3]["memory_mib"] = 64                     # "py"
    cfg = master.home.load()
    cfg.master.projects = {"app": Project.model_validate(d).model_dump()}
    master.home.save(cfg)
    light, heavy = run(master, repo, ["py"]), run(master, repo, ["ci"])
    jobs = {j: master.admin.get(f"/admin/v1/jobs/{j}").json() for j in (light, heavy)}
    assert jobs[light]["manifest"]["resources"]["memory_mib"] == 64
    assert jobs[heavy]["manifest"]["resources"]["memory_mib"] == 128   # the project default


def register(master, repo):
    cfg = master.home.load()
    cfg.master.projects = {"app": Project.model_validate(project_def(repo)).model_dump()}
    master.home.save(cfg)


def run(master, repo, select, nodes=None):
    pr = Project.model_validate(project_def(repo))
    snap = snapshot(pr, Path(master.cfg.master.data_dir) / "bundles")
    r = master.admin.post("/admin/v1/projects/app/run", json={"select": select, "bundle": snap, "nodes": nodes})
    assert r.status_code == 200, r.text
    return r.json()["job_id"]


def projects_worker(make_worker, name="w1", allow=True):
    w = make_worker(name, start=False)
    cfg = w.home.load()
    cfg.worker.allow_projects = allow
    w.home.save(cfg)
    w.start()
    return w


def test_project_ci_runs_on_worker_with_cache_and_artifacts(master, make_worker, tmp_path):
    repo = make_repo(tmp_path, with_dep=True)
    register(master, repo)
    w = projects_worker(make_worker)
    job = master.wait_job(run(master, repo, ["ci"]), timeout=300)
    assert job["status"] == "succeeded", json.dumps(job, default=str)[:3000]
    res = job["result"]["value"]
    assert [s["status"] for s in res["steps"]] == ["ok", "ok", "ok"]
    assert res["artifacts"][0]["folder"] == "dist"
    arts = {a["path"] for a in job["attempts_detail"][0]["artifacts"]}
    assert "out/dist.zip" in arts and any(p.startswith("out/logs/") and "test" in p for p in arts)
    # dist.zip holds the build made from the *uncommitted* version.json
    a = job["attempts_detail"][0]
    data = master.admin.get(f"/admin/v1/jobs/{job['id']}/artifacts/{a['id']}/out/dist.zip").content
    import io, zipfile
    assert zipfile.ZipFile(io.BytesIO(data)).read("app.txt") == b"built 2"
    # Second run: the install step comes from the worker's dependency cache, if npm created node_modules.
    job2 = master.wait_job(run(master, repo, ["ci"]), timeout=300)
    assert job2["status"] == "succeeded"
    assert res["cache"] == "miss (stored)", res
    assert job2["result"]["value"]["steps"][0]["status"] == "cached"
    assert job2["result"]["value"]["cache"] == "hit"
    cache = Path(w.home.load().worker.data_dir) / "cache" / "node_modules"
    stored = [d / "node_modules" / "dep" / "index.js" for d in cache.iterdir()]
    assert stored and all(f.exists() for f in stored)   # cache intact: the junction was removed, not followed
    # and the job folders really are deleted by cleanup without touching the cache
    from ovcm.agent.runner import cleanup_scratch
    cleanup_scratch(Path(w.home.load().worker.data_dir) / "jobs", 0, set())
    assert all(f.exists() for f in stored)


def test_failing_step_is_not_retried_and_logs_come_back(master, make_worker, tmp_path):
    repo = make_repo(tmp_path, fail_test=True)
    register(master, repo)
    projects_worker(make_worker)
    job = master.wait_job(run(master, repo, ["test"]), timeout=300)
    assert job["status"] == "failed" and "step test failed: exit code 3" in job["error"]
    assert job["attempts"] == 1                  # a real test failure is final, not retried elsewhere
    arts = {x["path"] for x in job["attempts_detail"][0]["artifacts"]}
    assert any("test" in p for p in arts)


def test_python_token_runs_the_workers_own_runtime_python(master, make_worker, tmp_path):
    # A worker's runtime Python lives under its own user profile, so projects name it "@python".
    from ovcm.agent.project_runner import worker_python
    assert worker_python() and Path(worker_python()).is_file() and "pythonw" not in Path(worker_python()).name.lower()
    repo = make_repo(tmp_path)
    register(master, repo)
    projects_worker(make_worker)
    job = master.wait_job(run(master, repo, ["py"]), timeout=300)
    assert job["status"] == "succeeded", job.get("error")
    a = job["attempts_detail"][0]
    log = next(x["path"] for x in a["artifacts"] if x["path"].endswith("-py.log"))
    assert "py ok 3" in master.admin.get(f"/admin/v1/jobs/{job['id']}/artifacts/{a['id']}/{log}").text


def test_paths_are_plain_relative_paths_under_the_allowed_prefixes():
    assert check_paths(["src/lib/a.test.ts", r".\src\pages", "src/"], ["src/"]) == [
        "src/lib/a.test.ts", "src/pages", "src/"]
    for bad in ["-t", "--reporter=x", "src/../.env", "/etc/passwd", "C:/x", "lib/a.ts", "src//a", "src/a b",
                "src/$(x)", "srcx/a", "", "src/./a"]:
        with pytest.raises(ValueError):
            check_paths([bad], ["src/"])
    with pytest.raises(ValueError):
        check_paths([], ["src/"])
    with pytest.raises(ValueError):
        check_paths(["src/a"] * 201, ["src/"])


def test_a_run_appends_only_allowed_paths_to_steps_that_take_them(master, make_worker, tmp_path):
    repo = make_repo(tmp_path)
    register(master, repo)
    projects_worker(make_worker)
    pr = Project.model_validate(project_def(repo))
    snap = snapshot(pr, Path(master.cfg.master.data_dir) / "bundles")

    def post(select, paths):
        return master.admin.post("/admin/v1/projects/app/run", json={"select": select, "bundle": snap, "paths": paths})

    r = post(["args"], ["src/a.test.ts", r"src\b"])
    assert r.status_code == 200 and r.json()["paths"] == ["src/a.test.ts", "src/b"], r.text
    job = master.wait_job(r.json()["job_id"], timeout=300)
    a = job["attempts_detail"][0]
    log = next(x["path"] for x in a["artifacts"] if x["path"].endswith("-args.log"))
    assert "args:src/a.test.ts,src/b" in master.admin.get(f"/admin/v1/jobs/{job['id']}/artifacts/{a['id']}/{log}").text
    for select, paths in ((["args"], ["-t"]), (["args"], ["../x"]), (["args"], ["tests/x"]), (["py"], ["src/a"])):
        r = post(select, paths)
        assert r.status_code == 400, (select, paths, r.text)
    assert master.admin.post("/admin/v1/projects/app/run", json={"select": ["args"], "bundle": snap, "paths": ["src/a"],
                                                                 "shards": 2}).status_code == 400


def test_secrets_are_not_visible_to_builds(master, make_worker, tmp_path, monkeypatch):
    monkeypatch.setenv("SECRET_TOKEN", "from-the-owner-environment")  # the agent's own environment
    repo = make_repo(tmp_path)
    register(master, repo)
    projects_worker(make_worker)
    job = master.wait_job(run(master, repo, ["test"]), timeout=300)
    assert job["status"] == "succeeded", job.get("error")  # test.js exits 9/8 if it sees the token or .env


def test_worker_must_opt_in_and_raw_manifests_are_refused(master, make_worker, tmp_path):
    repo = make_repo(tmp_path)
    register(master, repo)
    projects_worker(make_worker, allow=False)
    job_id = run(master, repo, ["test"])
    wait_for(lambda: "not opted in" in (master.job(job_id)["scheduler_note"] or ""), timeout=20, msg="refusal")
    master.admin.post(f"/admin/v1/jobs/{job_id}/cancel")
    r = master.admin.post("/admin/v1/jobs", json={"handler": "project.run", "parameters": {
        "project": "x", "steps": [{"name": "x", "argv": ["cmd", "/c", "whoami"]}], "bundle": {}}})
    assert r.status_code == 400 and "registered project" in r.text
    r = master.admin.post("/admin/v1/projects/app/run", json={"select": ["shell"], "bundle": {"sha256": "0" * 64}})
    assert r.status_code == 400


def test_bundle_only_served_to_assigned_node(master, make_worker, tmp_path):
    repo = make_repo(tmp_path)
    register(master, repo)
    other = make_worker("other", start=False)
    pr = Project.model_validate(project_def(repo))
    snap = snapshot(pr, Path(master.cfg.master.data_dir) / "bundles")
    with other.raw_client() as c:
        assert c.get(f"/v1/bundles/{snap['sha256']}").status_code == 404


def test_sharded_run_spreads_the_suite_over_workers(master, make_worker, tmp_path):
    repo = make_repo(tmp_path)
    (repo / "shard.js").write_text(
        "const [i,t]=process.argv.slice(2);"
        "if(i!==process.env.OVCM_SHARD_INDEX||t!==process.env.OVCM_SHARD_TOTAL)process.exit(4);"
        "console.log('shard '+i+' of '+t);")
    subprocess.run(["git", "-C", str(repo), "add", "shard.js"], check=True, capture_output=True)
    d = project_def(repo)
    d["steps"].insert(2, {"name": "suite", "argv": ["node", "shard.js"], "shard_args": ["{index}", "{total}"]})
    d["pipelines"]["ci"] = ["install", "test", "suite", "build"]
    cfg = master.home.load()
    cfg.master.projects = {"app": Project.model_validate(d).model_dump()}
    master.home.save(cfg)
    projects_worker(make_worker, "w1")
    projects_worker(make_worker, "w2")
    snap = snapshot(Project.model_validate(d), Path(master.cfg.master.data_dir) / "bundles")
    r = master.admin.post("/admin/v1/projects/app/run", json={"select": ["ci"], "bundle": snap, "shards": 2})
    assert r.status_code == 200, r.text
    job = master.wait_job(r.json()["job_id"], timeout=300)
    assert job["handler"] == "batch.map" and job["status"] == "succeeded", json.dumps(job, default=str)[:3000]
    kids = [master.job(c["job_id"]) for c in job["result"]["value"]["items"]]
    steps = [[s["name"] for s in k["result"]["value"]["steps"]] for k in kids]
    # The steps that cannot be split run once as their own part; each suite part is sized and placed alone.
    assert steps == [["install", "test", "build"], ["install", "suite"], ["install", "suite"]]
    assert [k["result"]["value"].get("shard") for k in kids] == [None, {"index": 1, "total": 2}, {"index": 2, "total": 2}]
    assert {k["attempts_detail"][-1]["node"] for k in kids} == {"w1", "w2"}        # spread over both workers
    # Nothing to split -> refused.
    r = master.admin.post("/admin/v1/projects/app/run", json={"select": ["test"], "bundle": snap, "shards": 2})
    assert r.status_code == 400 and "shard_args" in r.text


def add_worktree(repo: Path, name="wt") -> Path:
    wt = repo.parent / name
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(wt), "-b", f"b-{name}"], check=True,
                   capture_output=True)
    (wt / "version.json").write_text('{"v": 3}')          # the worktree's own uncommitted change
    return wt


def test_a_worktree_is_snapshotted_under_the_projects_rules(tmp_path):
    import tarfile

    from ovcm.projects import at_path, project_for

    repo = make_repo(tmp_path)
    wt = add_worktree(repo)
    pr = Project.model_validate(project_def(repo))
    w = at_path(pr, wt / ".")
    assert Path(w.path) == wt.resolve() and w.steps == pr.steps
    snap = snapshot(w, tmp_path / "bundles")
    with tarfile.open(snap["path"]) as tar:
        assert tar.extractfile("version.json").read() == b'{"v": 3}'
        assert ".env" not in tar.getnames()
    assert project_for({"app": project_def(repo)}, wt) == "app"
    other = tmp_path / "other"
    other.mkdir()
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    with pytest.raises(ValueError, match="not a checkout"):
        at_path(pr, other)
    assert project_for({"app": project_def(repo)}, other) is None


def offload(master, cwd, monkeypatch, *extra):
    from ovcm import cli

    monkeypatch.chdir(cwd)
    try:
        cli.main(["--home", str(master.home.root), "offload", *extra])
        return 0
    except SystemExit as e:
        return e.code


def test_offload_runs_on_a_free_worker_or_falls_back_here(master, make_worker, tmp_path, monkeypatch, capfd):
    repo = make_repo(tmp_path)
    register(master, repo)
    wt = add_worktree(repo)
    here = [sys.executable, "-c", "print('ran-here')"]

    # No worker: the local command runs instead, with its exit code.
    assert offload(master, wt, monkeypatch, "--", *here) == 0
    out = capfd.readouterr().out
    assert "running here (no worker is online, idle and has budget left)" in out and "ran-here" in out

    # A free worker: the worktree's snapshot runs there and its output comes back.
    projects_worker(make_worker)
    wait_for(lambda: any(n["state"] == "online" for n in master.admin.get("/admin/v1/nodes").json()), msg="worker")
    assert offload(master, wt, monkeypatch, "--", *here) == 0
    out = capfd.readouterr().out
    assert "passed on w1" in out and f"from {wt.resolve()}" in out and "ran-here" not in out
    # By default a short summary (agents read this into their context); the whole output is kept on disk.
    assert "PASSED on w1" in out and "tests ok" not in out
    logs = Path(out.split("full logs: ")[1].splitlines()[0].strip())
    assert any("tests ok" in f.read_text(encoding="utf-8") for f in logs.glob("*.log"))
    assert offload(master, wt, monkeypatch, "--full", "--", *here) == 0
    assert "tests ok" in capfd.readouterr().out                      # --full: the worker's output, as before

    # The worker's scratch budget is too small for the project (e.g. another job reserved it): local,
    # without submitting a job that would only wait and be cancelled.
    node = master.admin.get("/admin/v1/nodes").json()[0]
    assert node["reserved_scratch_mib"] == 0
    cfg = master.home.load()
    cfg.master.projects["app"]["scratch_mib"] = node["scratch_mib"] + 1
    master.home.save(cfg)
    jobs_before = len(master.admin.get("/admin/v1/jobs").json())
    assert offload(master, wt, monkeypatch, "--", *here) == 0
    out = capfd.readouterr().out
    assert "has budget left" in out and "ran-here" in out
    assert len(master.admin.get("/admin/v1/jobs").json()) == jobs_before
    cfg.master.projects["app"]["scratch_mib"] = 512
    master.home.save(cfg)

    # Only some files: offloaded with the paths appended; options are not offloadable (local).
    assert offload(master, wt, monkeypatch, "-p", "args", "--full", "--paths", "src/x.test.ts", "--", *here) == 0
    out = capfd.readouterr().out
    assert "args:src/x.test.ts" in out and "passed on w1" in out and "ran-here" not in out
    assert offload(master, wt, monkeypatch, "-p", "args", "--paths", "../secret", "--", *here) == 0
    out = capfd.readouterr().out
    assert "paths not offloadable" in out and "ran-here" in out

    # Outside any registered project's checkout: local.
    assert offload(master, tmp_path, monkeypatch, "--", *here) == 0
    assert "not a checkout of a registered project" in capfd.readouterr().out


def test_offload_reports_a_real_failure_from_the_worker(master, make_worker, tmp_path, monkeypatch, capfd):
    repo = make_repo(tmp_path, fail_test=True)
    register(master, repo)
    projects_worker(make_worker)
    wait_for(lambda: any(n["state"] == "online" for n in master.admin.get("/admin/v1/nodes").json()), msg="worker")
    assert offload(master, repo, monkeypatch, "--", sys.executable, "-c", "print('ran-here')") == 3
    out = capfd.readouterr().out
    assert "step test FAILED on w1 (exit code 3)" in out and "ran-here" not in out
    assert "FAILED on w1 (job" in out and "step test failed (exit code 3)" in out and "full logs:" in out


def side_service(master):
    """A second service object on the running master's ledger (for calls with a chosen clock)."""
    from ovcm.master.server import build_service

    return build_service(master.home, master.home.load().master)


def test_sizing_buckets_and_learned_reservation():
    from ovcm.master import sizing

    assert sizing.bucket([]) == "full"
    assert sizing.bucket(["--shard=2/3"]) == "shard"
    assert sizing.bucket(["src/a.test.ts"]) == "files<=5"
    assert sizing.bucket([f"src/{i}.test.ts" for i in range(6)]) == "files<=40"
    assert sizing.bucket(["src/a.test.ts", "src/lib"]) == "folder"
    assert sizing._p90([float(i) for i in range(1, 11)]) == 9.0


def test_a_run_reserves_what_its_steps_really_peaked_at(tmp_path):
    from ovcm.master import sizing

    d = project_def(tmp_path)
    d["name"] = "sized"
    pr = Project.model_validate(d)
    argv = pr.steps[1].argv

    class FakeDB:
        def all(self, sql, args):
            mk = lambda extra, peak: {"result": json.dumps({"project": "sized", "steps": [
                {"name": "test", "argv": argv + extra, "peak_rss_mib": peak}]})}
            return ([mk([], 900 + 10 * i) for i in range(10)]          # full runs: p90 980
                    + [mk(["src/a.test.ts"], 300) for _ in range(3)]   # too few to learn from
                    + [mk(["--shard=1/2"], 9999)] * 0)

    sizing._cache.clear()
    full = [{"name": "test", "argv": argv}]
    assert sizing.run_mib(FakeDB(), pr, full, 128)[0] == 1152        # 980 * 1.15 = 1127 -> next 128
    few = [{"name": "test", "argv": argv + ["src/a.test.ts"]}]
    assert sizing.run_mib(FakeDB(), pr, few, 128)[0] == 128          # 3 runs: the configured value
    d["memory_limit_mib"] = 1000
    sizing._cache.clear()
    capped = Project.model_validate(d)
    assert sizing.run_mib(FakeDB(), capped, full, 128)[0] == 1000    # never above the kill limit


def test_a_job_no_worker_starts_in_time_is_cancelled(master, tmp_path):
    repo = make_repo(tmp_path)
    register(master, repo)
    job = run(master, repo, ["test"])               # no workers: stays queued
    m = master.admin.get(f"/admin/v1/jobs/{job}").json()
    assert m["manifest"]["policy"]["start_within_s"] == 2700
    svc = side_service(master)
    assert svc.expire_queued(now=m["created_at"] + 60) == 0
    assert svc.expire_queued(now=m["created_at"] + 2701) == 1
    after = master.admin.get(f"/admin/v1/jobs/{job}").json()
    assert after["status"] == "cancelled" and "not started within 2700s" in after["error"]


def test_a_split_never_has_more_parts_than_workers_that_fit(master, tmp_path):
    repo = make_repo(tmp_path)
    d = project_def(repo)
    d["steps"][1]["shard_args"] = ["--shard={index}/{total}"]
    cfg = master.home.load()
    cfg.master.projects = {"app": Project.model_validate(d).model_dump()}
    master.home.save(cfg)
    pr = Project.model_validate(d)
    snap = snapshot(pr, Path(master.cfg.master.data_dir) / "bundles")
    r = master.admin.post("/admin/v1/projects/app/run", json={"select": ["test"], "bundle": snap, "shards": 3})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["shards_requested"] == 3 and body["shards"] == 1   # no worker online: one plain run
    assert master.admin.get(f"/admin/v1/jobs/{body['job_id']}").json()["handler"] == "project.run"


def test_each_part_of_a_split_reserves_its_own_peak(tmp_path):
    from ovcm.master import sizing

    d = project_def(tmp_path)
    d["name"], d["memory_limit_mib"] = "parts", 8192
    pr = Project.model_validate(d)
    argv = pr.steps[1].argv

    class FakeDB:
        def all(self, sql, args):
            mk = lambda part, peak: {"result": json.dumps({"project": "parts", "steps": [
                {"name": "test", "argv": argv + [f"--shard={part}"], "peak_rss_mib": peak}]})}
            return [mk("2/3", 2980), mk("1/3", 1450), mk("3/3", 1500)] * 3   # one heavy part, as in a real suite

    sizing._cache.clear()
    need = lambda part: sizing.run_mib(FakeDB(), pr, [{"name": "test", "argv": argv + [f"--shard={part}"]}], 128)[0]
    assert need("1/3") == 1792 and need("3/3") == 1792     # light parts fit small workers
    assert need("2/3") == 3456                              # the heavy part keeps its real size
    assert need("1/4") == 3456                              # an unseen split: the cautious p90 of all parts
