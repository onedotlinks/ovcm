# Contributing to OVCM

Thanks for helping. OVCM is maintained by OneDot Links Inc.

## Set up

```
python -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"      # Windows: .venv\Scripts\python
```

Python 3.14 is the supported runtime.

## Before a pull request

```
.venv/bin/python -m ovcm selftest                # a quick end-to-end check of your change
.venv/bin/python -m pytest                       # the full suite, about 4 minutes
```

* Add or update a test with the change. A test that cannot fail when the code is broken does not
  count: delete the line you changed and confirm the test goes red.
* Keep results honest in docs: separate "tested", "tested on a simulated cluster" and "used by hand
  on real machines" as `docs/STATUS.md` does.
* Security issues: do not open a public issue. Email the maintainers at onedotlinks@gmail.com,
  with the version and steps to reproduce. See `docs/SECURITY.md` for the
  trust model, which defines what counts as a vulnerability.

## Test notes

* The suite starts a real master and workers on loopback. On a drive that cannot hold file
  permissions (exFAT/FAT) the home-folder preflight refuses by design, so run it on an NTFS, APFS or
  ext4 volume, for example with `pytest --basetemp <folder on such a drive>`.
* A machine with very little free system-drive space will also make some tests fall back by
  design; free some space before blaming the code.

## Licence

By contributing you agree that your contribution is licensed under Apache-2.0, as in `LICENSE`.
