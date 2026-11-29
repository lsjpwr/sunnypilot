#!/usr/bin/env python3
"""Run the korea-dev test set on two commits in sp-build and report what the second one breaks.

  python tools/korea/compare_tests.py <base> <candidate>
  python tools/korea/compare_tests.py <base> WORKTREE    # HEAD plus tracked edits, via git stash create

Each commit is unpacked once into sp-build:/work-t-<tree hash> with its submodules and its asset LFS files,
then built with scons; the .ready marker makes later runs reuse it. A failure only the candidate has is
rerun alone twice, and passing then marks it flaky instead of new. MISRA for opendbc_repo and panda runs
on both commits when either pin differs, and only findings the base lacks count. Exit 1 on a new test
failure or a new MISRA finding.

Other /work-t-* trees are removed first, and the run stops when the drive holding docker_data.vhdx has less
than MIN_FREE_GB free. Run from the Windows host (Python 3.10+, docker CLI). SP_CONTAINER, SP_VENV and
SP_DOCKER_DISK override the defaults below.
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tarfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from deploy_diff import fetch, git, gitlinks, lfs_files, object_path

CONTAINER = os.environ.get("SP_CONTAINER", "sp-build")
# the folder holding docker_data.vhdx: the vhdx only grows, so the drive under it is what fills up
DOCKER_DISK = os.environ.get("SP_DOCKER_DISK", r"E:\dev\docker_images")
MIN_FREE_GB = 20
VENV = os.environ.get("SP_VENV", "/work-cm1109/.venv")
ASSETS = "openpilot/selfdrive/assets/"
# modeld_v2 and models hang or need the big models; see docs/agents/upstream-sync/testing.md
MAIN = " ".join(("$(ls -d openpilot/sunnypilot/*/ | grep -v -E 'modeld_v2|/models/')", "openpilot/selfdrive/controls",
                 "openpilot/selfdrive/test/longitudinal_maneuvers", "openpilot/common/tests/test_params.py",
                 "openpilot/system/hardware", "openpilot/selfdrive/ui/mici/tests"))
SAFETY = "opendbc_repo/opendbc/safety/tests"
MISRA = {"opendbc_repo": "opendbc/safety/tests/misra/test_misra.sh", "panda": "tests/misra/test_misra.sh"}
FAILED = re.compile(r"^ (?:ERROR|FAILED) (\S+)", re.M)
FINDING = re.compile(r"^(/\S+?):\d+:\d+: (?:style|error|warning): .*?\[([\w.-]+)\]$", re.M)


def sh(d: str, cmd: str, sub: str = "") -> subprocess.CompletedProcess:
  """Run cmd in the tree d (in its subdirectory sub), with d's packages first on PYTHONPATH."""
  # the tree's own tinygrad, not the venv's: modeld fails to import when its code and the tinygrad pin disagree
  env = f"cd {d}/{sub} && export PATH={VENV}/bin:$PATH PYTHONPATH={d}:{d}/opendbc_repo:{d}/panda:{d}/tinygrad_repo && "
  return subprocess.run(["docker", "exec", CONTAINER, "bash", "-lc", env + cmd], capture_output=True, encoding="utf-8", errors="replace")


def unpack(src_cmd: list[str], dst: str) -> None:
  src = subprocess.Popen(src_cmd, stdout=subprocess.PIPE, env={**os.environ, "GIT_LFS_SKIP_SMUDGE": "1"})
  subprocess.run(["docker", "exec", "-i", CONTAINER, "bash", "-c", f"mkdir -p {dst} && tar -xf - -C {dst}"], stdin=src.stdout, check=True)
  src.stdout.close()
  if src.wait():
    sys.exit(f"{' '.join(src_cmd)} failed; a missing submodule commit needs: git -C <path> fetch origin <sha>")


def tree_dir(sha: str) -> str:
  # keyed by tree: WORKTREE makes a new stash commit every run
  return f"/work-t-{git('rev-parse', f'{sha}^{{tree}}').strip()[:9]}"


def make_room(keep: set[str]) -> None:
  """Drop the trees this run does not compare (about 3 GB each), then require MIN_FREE_GB on the Docker disk."""
  for d in sh("", "ls -d /work-t-* 2>/dev/null").stdout.split():
    if d not in keep:
      subprocess.run(["docker", "exec", CONTAINER, "rm", "-rf", d], check=True)
      print(f"removed {d}")
  free = shutil.disk_usage(DOCKER_DISK).free / 1e9
  if free < MIN_FREE_GB:
    sys.exit(f"{free:.0f} GB free under {DOCKER_DISK}, below {MIN_FREE_GB} GB: each new tree grows docker_data.vhdx by about 3 GB")


def prepare(sha: str) -> str:
  d = tree_dir(sha)
  if sh("", f"test -e {d}/.ready").returncode == 0:
    return d
  subprocess.run(["docker", "exec", CONTAINER, "rm", "-rf", d], check=True)
  unpack(["git", "archive", sha], d)
  for path, link in gitlinks(sha).items():
    unpack(["git", "-C", path, "archive", link], f"{d}/{path}")

  fetch(sha, [ASSETS])  # UI tests read the real PNGs; pointer files fail with ZeroDivisionError
  tar = subprocess.Popen(["docker", "exec", "-i", CONTAINER, "tar", "-xf", "-", "-C", d], stdin=subprocess.PIPE)
  with tarfile.open(fileobj=tar.stdin, mode="w|") as out:
    for f in lfs_files(sha):
      if f["name"].startswith(ASSETS) and object_path(f["oid"]).is_file():
        out.add(object_path(f["oid"]), arcname=f["name"])
  tar.stdin.close()
  tar.wait()

  built = sh(d, "scons -j$(nproc) -k > .scons.log 2>&1; echo $?").stdout.strip()
  print(f"{sha[:9]}: unpacked into {d}, scons exit {built} (log {d}/.scons.log)", flush=True)
  sh(d, "touch .ready")
  return d


def run_tests(d: str) -> tuple[set[str], str]:
  for repo in MISRA:
    snapshot(d, repo)
  summary = []
  for name, cmd in (("main", f"xvfb-run -a python tools/test_runner.py -j 16 {MAIN}"),
                    ("safety", f"python tools/test_runner.py -j 16 {SAFETY}")):
    out = sh(d, f"timeout 1800 {cmd} > .t_{name}.log 2>&1; echo exit $? - $(tail -1 .t_{name}.log)").stdout.strip()
    summary.append(f"{name} {out}")
  logs = sh(d, "cat .t_main.log .t_safety.log").stdout
  return set(FAILED.findall(logs)), "; ".join(summary)


IMPORT_CHECK = """
import subprocess, sys
from openpilot.system.manager.process_config import managed_processes
for module in sorted({getattr(p, 'module', '') for p in managed_processes.values()} - {''}):
  try:
    failed = subprocess.run([sys.executable, '-c', f'import {module}'], capture_output=True, timeout=120).returncode
  except subprocess.TimeoutExpired:
    failed = True
  if failed:
    print(module)
"""


def import_failures(d: str) -> set[str]:
  """The manager's Python process modules that fail to import in d. The test set never imports modeld, so on
  2026-11-29 a modeld.py written for the previous tinygrad pin passed every test."""
  out = sh(d, f"python - <<'EOF'\n{IMPORT_CHECK}\nEOF")
  if out.returncode:
    sys.exit(f"import check failed in {d}: {out.stderr.strip()[-500:]}")
  return set(out.stdout.split())


def passes_alone(d: str, test_id: str) -> bool:
  for _ in range(2):
    last = sh(d, f"timeout 600 python tools/test_runner.py -j 1 {test_id} 2>&1 | tail -1").stdout
    if " passed" in last and not re.search(r"\d+ (failed|error)", last):
      return True
  return False


def snapshot(d: str, repo: str) -> None:
  # test_misra.sh, and opendbc's test_misra_mutation that runs it, diff their tables with git: an unpacked copy needs a
  # throwaway repo before the tests run, or test_misra_mutation fails on whichever tree has not been through misra() yet
  sh(d, "[ -d .git ] || { git init -q && git add -A && git -c user.name=t -c user.email=t@t commit -qm snapshot; }", repo)


def misra(d: str, repo: str) -> Counter:
  """(file, rule) -> count of the MISRA findings test_misra.sh prints."""
  # opendbc's test_misra.sh sources setup.sh, which runs uv sync: give the unpacked copy one that only sets PYTHONPATH
  snapshot(d, repo)
  if repo == "opendbc_repo":
    sh(d, """printf '%s\n' '#!/bin/bash' 'BASEDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"' 'export PYTHONPATH=$BASEDIR' > opendbc_repo/setup.sh""")
  sh(d, f"SKIP_BUILD=1 timeout 1800 bash {MISRA[repo]} > .misra.log 2>&1", repo)
  log = sh(d, "cat .misra.log", repo).stdout
  if foreign := {p for p, _ in FINDING.findall(log) if not p.startswith(d + "/")}:
    sys.exit(f"MISRA in {d}/{repo} checked files outside the tree: {sorted(foreign)[:3]}")
  return Counter((path.removeprefix(d + "/"), rule) for path, rule in FINDING.findall(log))


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  parser.add_argument("base")
  parser.add_argument("candidate")
  args = parser.parse_args()
  os.chdir(git("rev-parse", "--show-toplevel").strip())

  base = git("rev-parse", args.base).strip()
  cand = (git("stash", "create").strip() or git("rev-parse", "HEAD").strip()) if args.candidate == "WORKTREE" \
    else git("rev-parse", args.candidate).strip()
  make_room({tree_dir(base), tree_dir(cand)})
  d_base, d_cand = prepare(base), prepare(cand)

  f_base, s_base = run_tests(d_base)
  print(f"base {base[:9]}: {s_base}", flush=True)
  f_cand, s_cand = run_tests(d_cand)
  print(f"candidate {cand[:9]}: {s_cand}", flush=True)

  only_cand = sorted(f_cand - f_base)
  flaky = [t for t in only_cand if passes_alone(d_cand, t)]
  new = [t for t in only_cand if t not in flaky]
  print(f"fixed by the candidate: {len(f_base - f_cand)}; failing in both: {len(f_base & f_cand)}")
  print(f"flaky (passed alone): {', '.join(flaky) or 'none'}")
  print("NEW FAILURES:\n  " + "\n  ".join(new) if new else "new failures: none")

  i_base, i_cand = import_failures(d_base), import_failures(d_cand)
  new_imports = sorted(i_cand - i_base)
  print(f"process modules that fail to import: base {len(i_base)}, candidate {len(i_cand)}")
  for module in new_imports:
    print(f"  NEW IMPORT FAILURE {module}")

  l_base, l_cand = gitlinks(base), gitlinks(cand)
  new_misra = Counter()
  # panda's MISRA run includes opendbc's safety headers, so either pin moving checks both
  if any(l_base.get(repo) != l_cand.get(repo) for repo in MISRA):
    for repo in MISRA:
      before, after = misra(d_base, repo), misra(d_cand, repo)
      new_misra += after - before
      counts = f"{sum(before.values())} -> {sum(after.values())} findings, {sum((after - before).values())} new"
      print(f"MISRA {repo}: {counts} (log {d_cand}/{repo}/.misra.log)")
  for (path, rule), n in new_misra.items():
    print(f"  NEW MISRA {rule} x{n} in {path}")
  return 1 if new or new_misra or new_imports else 0


if __name__ == "__main__":
  sys.exit(main())
