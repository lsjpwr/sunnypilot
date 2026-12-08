#!/usr/bin/env python3
"""Run a few test paths in seconds, in a tree compare_tests.py has already built: the working tree or one commit.

  python tools/korea/quick_tests.py [paths]              # the working tree: tracked edits and new .py files
  python tools/korea/quick_tests.py --rev <sha> [paths]  # what <sha> holds; the local pre-push hook runs this

Of the built sp-build:/work-t-* trees, the one with the fewest files apart is used. Those files are copied in,
tools/test_runner.py runs, and the tree's own files go back. Nothing is rebuilt: a submodule that differs (pin or
uncommitted edits) stops the run, a changed .capnp, .pyx or C/C++ file is warned about, and LFS files are left out
(git show gives their pointers, not the files compare_tests.py put there). Exit 75 when nothing could run (sp-build
down or busy with compare_tests.py, no built tree, a submodule apart), else test_runner's exit (124: over 15 min).

Restore a tree only through this script. It is not a git repo, and compare_tests.py reuses it as a base, so a copied
file left in it makes the base run test the candidate. A killed run leaves its copies in: run it again on the same
working tree or commit and it puts them back.
"""
import argparse
import io
import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from compare_tests import CONTAINER, sh
from deploy_diff import git

DEFAULT_PATHS = ["openpilot/sunnypilot/mapd", "openpilot/sunnypilot/selfdrive/controls"]
CANNOT_RUN = 75  # EX_TEMPFAIL: nothing ran, so the caller decides; the pre-push hook only warns
NEEDS_BUILD = (".capnp", ".pyx", ".pxd", ".c", ".cc", ".cpp", ".h", "SConscript", "SConstruct")
GITLINK, SYMLINK = "160000", "120000"
# compare_tests.py's build and test phases: a copy into its base tree mid-run would make that base test the candidate
BUSY = "test_runner.py|scons|test_misra"


class Change(NamedTuple):
  old_mode: str  # in the built tree; 000000 for a new file
  new_mode: str
  status: str  # git's A, M, D or T
  path: str


def differences(tree: str, rev: str | None) -> list[Change]:
  """The files that differ between the built tree and rev, or the working tree."""
  raw = git("diff", "--raw", "--no-renames", "--ignore-submodules=untracked", "-z", tree, *([rev] if rev else [])).split("\0")
  out = [Change(meta.split()[0][1:], meta.split()[1], meta.split()[4], path) for meta, path in zip(raw[::2], raw[1::2], strict=False)]
  if rev is None:
    out += [Change("000000", "100644", "A", p) for p in git("ls-files", "--others", "--exclude-standard", "-z", "--", "openpilot").split("\0")
            if p.endswith(".py")]
  return out


def lfs(paths: list[str]) -> set[str]:
  fields = git("check-attr", "-z", "filter", "--", *paths).split("\0") if paths else []
  return {fields[i] for i in range(0, len(fields) - 2, 3) if fields[i + 2] == "lfs"}  # path, attribute, value


def content(rev: str | None, path: str) -> bytes:
  if rev is None:
    return Path(path).read_bytes()
  return subprocess.run(["git", "show", f"{rev}:{path}"], capture_output=True, check=True).stdout


def put(d: str, files: list[tuple[str, str, bytes]]) -> None:
  buf = io.BytesIO()
  with tarfile.open(fileobj=buf, mode="w") as tar:
    for path, mode, data in files:
      info = tarfile.TarInfo(path)
      # wall clock on purpose: newer than the .pyc compiled from the file it replaces, so Python recompiles
      info.mtime = time.time()  # noqa: TID251
      if mode == SYMLINK:
        info.type, info.linkname = tarfile.SYMTYPE, data.decode()
      else:
        info.mode, info.size = int(mode[-3:], 8), len(data)
      tar.addfile(info, None if mode == SYMLINK else io.BytesIO(data))
  subprocess.run(["docker", "exec", "-i", CONTAINER, "tar", "-xf", "-", "-C", d], input=buf.getvalue(), check=True)


def drop(d: str, paths: list[str]) -> None:
  if paths:
    subprocess.run(["docker", "exec", CONTAINER, "rm", "-f", "--", *[f"{d}/{p}" for p in paths]], check=True)


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  parser.add_argument("--rev", help="test what this commit holds instead of the working tree")
  parser.add_argument("paths", nargs="*", default=DEFAULT_PATHS)
  args = parser.parse_args()
  os.chdir(git("rev-parse", "--show-toplevel").strip())
  rev = git("rev-parse", args.rev).strip() if args.rev else None

  if subprocess.run(["docker", "exec", CONTAINER, "true"], capture_output=True).returncode:
    print(f"quick_tests: {CONTAINER} is not running", file=sys.stderr)
    return CANNOT_RUN
  if subprocess.run(["docker", "exec", CONTAINER, "pgrep", "-f", BUSY], capture_output=True).returncode == 0:
    print(f"quick_tests: {CONTAINER} is busy building or testing (compare_tests.py?); its trees are left alone", file=sys.stderr)
    return CANNOT_RUN
  built = [p.removeprefix("/work-t-").removesuffix("/.ready") for p in sh("", "ls -d /work-t-*/.ready 2>/dev/null").stdout.split()]
  known = [t for t in built if subprocess.run(["git", "cat-file", "-e", f"{t}^{{tree}}"], capture_output=True).returncode == 0]
  if not known:
    print(f"quick_tests: no built tree in {CONTAINER}; run compare_tests.py once", file=sys.stderr)
    return CANNOT_RUN
  tree, diff = min(((t, differences(t, rev)) for t in known), key=lambda td: len(td[1]))
  d = f"/work-t-{tree}"
  if subs := [c.path for c in diff if GITLINK in (c.old_mode, c.new_mode)]:
    print(f"quick_tests: {', '.join(subs)} differ from {d} (pin or uncommitted edits); run compare_tests.py", file=sys.stderr)
    return CANNOT_RUN
  if left_out := lfs([c.path for c in diff]):
    print(f"quick_tests: LFS files not copied: {', '.join(sorted(left_out)[:5])}", file=sys.stderr)
    diff = [c for c in diff if c.path not in left_out]
  if stale := [c.path for c in diff if c.path.endswith(NEEDS_BUILD)]:
    print(f"quick_tests: not rebuilt, so tests that use them may run stale: {', '.join(stale[:5])}", file=sys.stderr)

  print(f"quick_tests: {len(diff)} files apart from {d}", flush=True)
  try:
    drop(d, [c.path for c in diff if c.status == "D"])
    put(d, [(c.path, c.new_mode, content(rev, c.path)) for c in diff if c.status != "D"])
    out = sh(d, f"timeout 900 python tools/test_runner.py {' '.join(args.paths)} 2>&1 | tail -25; exit ${{PIPESTATUS[0]}}")
    print(out.stdout, end="")
    return out.returncode
  finally:
    drop(d, [c.path for c in diff if c.status == "A"])
    put(d, [(c.path, c.old_mode, content(tree, c.path)) for c in diff if c.status != "A"])


if __name__ == "__main__":
  sys.exit(main())
