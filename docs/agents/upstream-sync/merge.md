# Merge

## Worktrees

Merge in worktrees, never in the main checkout `E:\dev\sunnypilot`, which holds untracked notes:

```sh
export GIT_LFS_SKIP_SMUDGE=1 GIT_TERMINAL_PROMPT=0 GCM_INTERACTIVE=never
git -C E:/dev/sunnypilot worktree add E:/dev/sunnypilot-sync<MMDD> -b merge/upstream-<YYYYMMDD> korea-dev
```

Without those variables, `worktree add` and checkouts hang on a Hugging Face credential prompt from git-lfs. Make `opendbc_repo` and `panda` worktrees the same way, from their own git dirs, when their forks need a merge.

## Order

1. opendbc: merge sunnypilot/opendbc into the lsjpwr branch korea-dev pins. Conflicts are mostly the `safety.` struct prefix of our safety-struct port.
2. panda, likewise.
3. Superproject: merge `upstream/master`, then `commaai/master`, then commit the new submodule pins.

Fill the LFS files of the merged tree with `python tools/korea/deploy_diff.py --fetch <branch>`. `git lfs pull` asks for Hugging Face credentials, and the repo's `lfs.py` does not run on Windows (it imports `fcntl`).

## What korea-dev keeps

- Its opendbc and panda: the lsjpwr forks with the safety-struct port, not commaai's pins. A commaai safety change needs porting to the struct first.
- LFS files deploy_diff reports missing upstream.
- tinygrad at sunnypilot's pin, until a bump is tested on the device.
- Behaviour choices the user made in an earlier sync. When upstream changes that code again (a revert, a re-land), ask again.
