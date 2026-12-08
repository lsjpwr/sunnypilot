# Testing

## Compare against korea-dev

```sh
python tools/korea/compare_tests.py korea-dev <candidate>
python tools/korea/compare_tests.py korea-dev WORKTREE    # HEAD plus tracked edits
```

Run it from the Windows host. It unpacks each commit once into `sp-build:/work-t-<tree hash>` with its submodules, asset LFS files and a scons build, then runs the main set and the opendbc safety tests with the tree's own tinygrad on `PYTHONPATH`, and imports every Python process module the manager starts. The test set never imports modeld, so the import check is what catches modeld code that does not match the tinygrad pin. `ui` and the webcam `camerad` fail to import in the container on every commit. Failures only the candidate has are rerun alone twice; passing marks them flaky. MISRA runs on both commits when the opendbc_repo or panda pin moves, and only new findings count. Exit 0 means no new test failure, MISRA finding or import failure. Two fresh commits take about 11 minutes; reruns reuse the builds.

Known on `8422adbfb` and `fa9a8f9de` alike, so they show as "failing in both":

- scons exits 2: `driving_tinygrad.pkl` and `dmonitoring_model_tinygrad.pkl` do not compile in the container. No test in the set needs them.
- 12 opendbc safety failures: the gas-interceptor and no-disengage-on-gas tests (Honda Nidec, Hyundai non-SCC, Toyota), VW MEB `test_accel_override_with_gas`, and `test_misra_mutation`, whose clean baseline fails while opendbc has a MISRA finding (until opendbc `62253f0ec`). From the 2026-11-29 sync on, the other 11 remain, until opendbc `3446ecaa` (2026-12-03): dzid26's `c84bc0d2` had dropped the gas check from `get_longitudinal_allowed()`, and restoring it for every brand but Tesla fixed all 11. A safety failure after that is new.

Each tree takes about 3 GB inside `docker_data.vhdx`, which only grows. The script removes every other `/work-t-*` tree before it starts, and stops when the drive under `SP_DOCKER_DISK` (default `E:\dev\docker_images`, where the vhdx lives since 2026-11-28) has less than 20 GB free. On C:, the vhdx filled the drive twice and broke Docker (`Input/output error`).

After changing the script, rerun the known answer: `compare_tests.py 8422adbfb 0700a230b` must report at least 30 fixed by the candidate (a flaky base test can add one), 12 failing in both, no new failures, and MISRA opendbc 1 -> 1 and panda 5 -> 5 findings with 0 new.

## Quick run

```sh
python tools/korea/quick_tests.py [paths]               # the working tree; default mapd and controls
python tools/korea/quick_tests.py --rev <sha> [paths]   # what <sha> holds
```

It copies the files that differ into a tree compare_tests.py already built, runs `tools/test_runner.py` there (mapd and controls take about 12 s), and puts the tree's own files back. Nothing is rebuilt and LFS files are not copied, so a changed submodule, `.capnp`, `.pyx`, C/C++ or LFS file still needs compare_tests.py. Restore a tree only through the script: it is not a git repo (`git checkout` fails there), and compare_tests.py reuses it as its base, so a copied file left behind makes the base run test the candidate.

The local `.git/hooks/pre-push` (not in the repo, after git-lfs's own step) runs it with `--rev` on the tip of each push to korea-dev, since the car installs korea-dev. A failure, or a run over 15 minutes, blocks the push. Exit 75 only warns: sp-build down or busy with compare_tests.py, no built tree, or a submodule apart from it, so a pin bump goes out without the quick run. `git push --no-verify` skips it.

## Lint

Run ruff on the host at the version `uv.lock` pins: `uvx ruff@<version> check <files>`. The host's own `ruff` is older and cannot parse the repo's rule list. The main checkout and opendbc each have a local `.git/hooks/pre-commit` (not in the repo) that runs it on the staged Python files.

## sp-build

- Docker container `sp-build`, Ubuntu 24.04. The Windows host has no openpilot Python env. The venv is `/work-cm1109/.venv`.
- `tools/test_runner.py` turns warnings into errors (`-W error` by default). A set that passes only with `-W default` hides a bug; fix the warning.
- From Git Bash, `export MSYS_NO_PATHCONV=1` before docker commands with container paths, or `/work` becomes `C:/Program Files/Git/work`. compare_tests.py calls docker directly and needs no such setting.
- Left out of the main set: `openpilot/sunnypilot/modeld_v2` and `openpilot/sunnypilot/models` (they hang or need the big models). Other hangs seen: `test_locationd test_params_gps`, when a forked locationd inherits the params lock (kill the run, rerun the rest by ID), and `sensord`.
- Known flaky: opendbc `test_nissan` `test_acc_buttons` under `-j16`; it passes alone.
- Never `pkill -f` a pattern that also appears in your own `bash -c` string: it kills your shell (exit 137).
- Generate files in the container and `docker exec ... cat` them back; Windows Python writes CRLF.

## MISRA

The checks are opendbc `opendbc/safety/tests/misra/test_misra.sh` and panda `tests/misra/test_misra.sh`, with cppcheck 2.21 in the venv. Reinstall it with:

```sh
uv pip install --python /work-cm1109/.venv/bin/python "cppcheck @ git+https://github.com/commaai/dependencies.git@release-cppcheck#subdirectory=cppcheck"
```

compare_tests.py runs both scripts in the unpacked copy, with a stub opendbc `setup.sh` (the real one runs `uv sync`). The scripts diff their tables with git, so each tree gets throwaway git repos for opendbc and panda before its tests: without one, `test_misra_mutation` fails with `MISRA coverage table doesn't match` on whichever tree has not been through MISRA yet (seen on 2026-11-29). At `fa9a8f9de` opendbc had three findings in dzid26's Tesla code (`modes/tesla.h:116` rule 10.4, `ignition.h:63` rule 10.4, `ignition.h:17` variableScope), fixed in opendbc `62253f0ec`. Since then only panda reports anything: two `uninitvar` in commaai's `board/drivers/self_test.h:158`, a likely false positive (only the first `aliases` entries are written and read).
