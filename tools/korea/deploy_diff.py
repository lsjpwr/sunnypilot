#!/usr/bin/env python3
"""What moving a comma device from one commit to another downloads and flashes.

  python tools/korea/deploy_diff.py <from> <to>
      AGNOS version and changed partitions, submodule pins, the LFS objects <to> adds (less the files
      its .lfsconfig fetchexclude leaves as pointers),
      and whether the LFS servers in <to>'s and <from>'s .lfsconfig have each of them.
      Exit 1 when one is missing: the device's LFS download, and so the update, would fail.

  python tools/korea/deploy_diff.py --fetch <rev> [path-prefix ...]
      Download <rev>'s LFS objects that .git/lfs/objects lacks, anonymously, checked against their oid.
      This is what "git lfs pull" would do if the Hugging Face remote did not ask for credentials.

Stdlib only, so it runs with the Windows host's Python as well as in sp-build.
"""
import argparse
import fnmatch
import hashlib
import json
import posixpath
import re
import subprocess
import sys
import urllib.request
from pathlib import Path, PurePosixPath

AGNOS_MANIFESTS = ("openpilot/common/hardware/comma/agnos.json", "openpilot/system/hardware/tici/agnos.json",
                   "system/hardware/tici/agnos.json")
MB = 1e6


def git(*args: str, stdin: str | None = None) -> str:
  out = subprocess.run(["git", *args], input=stdin, capture_output=True, encoding="utf-8")
  if out.returncode:
    sys.exit(f"git {' '.join(args)} failed ({out.returncode}): {out.stderr.strip()}")
  return out.stdout


def show(rev: str, path: str) -> str | None:
  # follows symlinks, which git show prints as their target path
  for _ in range(4):
    out = subprocess.run(["git", "show", f"{rev}:{path}"], capture_output=True, encoding="utf-8")
    if out.returncode:
      return None
    if git("ls-tree", rev, "--", path).split(" ", 1)[0] != "120000":
      return out.stdout
    path = posixpath.normpath(posixpath.join(posixpath.dirname(path), out.stdout.strip()))
  return None


def agnos(rev: str) -> tuple[str | None, dict]:
  env = show(rev, "launch_env.sh") or ""
  version = m.group(1) if (m := re.search(r'AGNOS_VERSION="([^"]+)"', env)) else None
  for path in AGNOS_MANIFESTS:
    if (text := show(rev, path)) is not None:
      return version, {p["name"]: p for p in json.loads(text)}
  return version, {}


def gitlinks(rev: str) -> dict[str, str]:
  links = {}
  for line in git("ls-tree", "-r", rev).splitlines():
    meta, path = line.split("\t", 1)
    mode, _, sha = meta.split()
    if mode == "160000":
      links[path] = sha
  return links


def lfs_files(rev: str) -> list[dict]:
  # git lfs ls-files reads every blob's size, and this blob:none clone fetches each missing blob
  # one request at a time (11 minutes for one fork branch). Read only the pointers of the lfs paths.
  blobs = {}
  for item in git("ls-tree", "-r", "-z", rev).split("\0"):
    if item and (meta := item.split("\t", 1))[0].split()[1] == "blob":
      blobs[meta[1]] = meta[0].split()[2]
  attrs = git("check-attr", "-z", "--stdin", f"--source={rev}", "filter", stdin="\0".join(blobs)).split("\0")
  paths = [attrs[i] for i in range(0, len(attrs) - 2, 3) if attrs[i + 2] == "lfs"]
  out = subprocess.run(["git", "cat-file", "--batch"], input="".join(f"{blobs[p]}\n" for p in paths).encode(),
                       capture_output=True, check=True).stdout
  files, pos = [], 0
  for path in paths:
    header, pos = out[pos:out.index(b"\n", pos)].split(), out.index(b"\n", pos) + 1
    size = int(header[2])
    body, pos = out[pos:pos + size], pos + size + 1
    if m := re.search(rb"^oid sha256:([0-9a-f]{64})\nsize (\d+)$", body, re.M):
      files.append({"name": path, "oid": m.group(1).decode(), "size": int(m.group(2))})
  return files


def lfs_url(rev: str) -> str:
  return git("config", "--blob", f"{rev}:.lfsconfig", "lfs.url").strip().rstrip("/")


def lfs_exclude(rev: str) -> str:
  return git("config", "--blob", f"{rev}:.lfsconfig", "--default", "", "--get", "lfs.fetchexclude").strip()


def excluded(name: str, patterns: str) -> bool:
  # lfs.py's matcher: a pattern matches the path or a parent, and one without "/" any path component
  for pattern in filter(None, patterns.split(",")):
    pattern = pattern.strip().lstrip("/").rstrip("/")
    paths = [name, *(str(p) for p in PurePosixPath(name).parents)]
    if "/" not in pattern:
      paths.extend(PurePosixPath(name).parts)
    if pattern and any(fnmatch.fnmatchcase(path, pattern) for path in paths):
      return True
  return False


def object_path(oid: str) -> Path:
  common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir").strip())
  return common / "lfs" / "objects" / oid[:2] / oid[2:4] / oid


def batch(url: str, objects: dict[str, int]) -> dict[str, tuple[str, dict]]:
  """oid -> (href, headers) for the objects the server has."""
  found = {}
  items = list(objects.items())
  for start in range(0, len(items), 100):
    body = {"operation": "download", "transfers": ["basic"],
            "objects": [{"oid": oid, "size": size} for oid, size in items[start:start + 100]]}
    request = urllib.request.Request(url + "/objects/batch", data=json.dumps(body).encode(),
                                     headers={"Accept": "application/vnd.git-lfs+json", "Content-Type": "application/vnd.git-lfs+json"})
    with urllib.request.urlopen(request, timeout=60) as response:
      for item in json.load(response)["objects"]:
        if download := item.get("actions", {}).get("download"):
          found[item["oid"]] = (download["href"], download.get("header", {}))
  return found


def fetch(rev: str, prefixes: list[str]) -> int:
  files = [f for f in lfs_files(rev) if not prefixes or f["name"].startswith(tuple(prefixes))]
  missing = {f["oid"]: f["size"] for f in files
             if not ((p := object_path(f["oid"])).is_file() and p.stat().st_size == f["size"])}
  if not missing:
    print(f"all {len(files)} LFS objects already in .git/lfs/objects")
    return 0
  found = batch(lfs_url(rev), missing)
  for oid, size in missing.items():
    if oid not in found:
      print(f"not on the LFS server: {oid} ({size / MB:.1f} MB)")
      continue
    href, headers = found[oid]
    dst = object_path(oid)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".part")
    digest = hashlib.sha256()
    with urllib.request.urlopen(urllib.request.Request(href, headers=headers), timeout=60) as response, tmp.open("wb") as out:
      while chunk := response.read(1 << 20):
        digest.update(chunk)
        out.write(chunk)
    if digest.hexdigest() != oid:
      tmp.unlink()
      print(f"hash mismatch, dropped: {oid}")
      continue
    tmp.replace(dst)
  got = sum(1 for oid in missing if object_path(oid).is_file())
  print(f"downloaded {got}/{len(missing)} objects, {sum(missing.values()) / MB:.1f} MB")
  return 0 if got == len(missing) else 1


def report(old: str, new: str) -> int:
  print(f"{git('log', '-1', '--format=%h %s', old).strip()}\n  -> {git('log', '-1', '--format=%h %s', new).strip()}\n")

  (v_old, m_old), (v_new, m_new) = agnos(old), agnos(new)
  if v_old == v_new:
    print(f"AGNOS: {v_new}, unchanged")
  else:
    changed = [p for name, p in m_new.items() if m_old.get(name, {}).get("hash_raw") != p.get("hash_raw")]
    parts = ", ".join(f"{p['name']} {p['size'] / MB:.0f} MB" for p in changed)
    print(f"AGNOS: {v_old} -> {v_new}, flashed at the first boot after install. Changed partitions: {parts}")

  l_old, l_new = gitlinks(old), gitlinks(new)
  moved = [f"{path} {l_old.get(path, 'new')[:9]} -> {sha[:9]}" for path, sha in l_new.items() if l_old.get(path) != sha]
  print("Submodules: " + ("; ".join(moved) if moved else "unchanged"))

  have = {f["oid"] for f in lfs_files(old)}
  exclude = lfs_exclude(new)
  added, skipped = {}, {}
  for f in lfs_files(new):
    if f["oid"] not in have:
      (skipped if excluded(f["name"], exclude) else added).setdefault(f["oid"], f)
  total = sum(f["size"] for f in added.values())
  print(f"LFS: {len(added)} new objects, {total / MB:.1f} MB")
  for oid, f in skipped.items():
    if oid not in added:
      print(f"  left as a pointer by lfs.fetchexclude: {f['name']} ({f['size'] / MB:.1f} MB)")
  if not added:
    return 0
  for f in sorted(added.values(), key=lambda f: -f["size"])[:8]:
    print(f"  {f['size'] / MB:8.1f} MB  {f['name']}")
  # <to> names the server its device downloads from; <from>'s matters when <to> is an upstream tip
  # that korea-dev will merge under its own .lfsconfig
  missing = False
  for url in dict.fromkeys((lfs_url(new), lfs_url(old))):
    found = batch(url, {oid: f["size"] for oid, f in added.items()})
    absent = [f for oid, f in added.items() if oid not in found]
    missing |= bool(absent)
    print(f"On {url}: {len(added) - len(absent)}/{len(added)}")
    for f in absent:
      print(f"  MISSING {f['name']} {f['oid'][:12]}")
  return 1 if missing else 0


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  parser.add_argument("--fetch", metavar="REV")
  parser.add_argument("revs", nargs="*")
  args = parser.parse_args()
  if args.fetch:
    return fetch(args.fetch, args.revs)
  if len(args.revs) != 2:
    parser.error("give <from> <to>, or --fetch <rev>")
  return report(*args.revs)


if __name__ == "__main__":
  sys.exit(main())
