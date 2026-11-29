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

korea-dev and sunnypilot can share two merge bases, commaai's and sunnypilot's. Git then keeps korea-dev's side of a change both bases already had, with no conflict: on 2026-11-29 it kept korea-dev's big_driving pkls and the modeld.py lines written for the previous tinygrad pin, next to sunnypilot's new pin. After the merges:

- `git diff --stat upstream/master HEAD -- '*.pkl' '*model_hash*'` is empty unless korea-dev keeps a model file on purpose. A pkl only runs on the tinygrad it was compiled with.
- For every file where `git diff upstream/master HEAD` is not empty, redo its merge against sunnypilot's base alone, `git merge-file -p <korea-dev's blob> <base blob> <upstream's blob>` with the base being the sunnypilot commit korea-dev merged last, and compare. Each difference is either a korea-dev change or a dropped upstream one.
- compare_tests' import check fails on a process module that no longer imports (testing.md).

Fill the LFS files of the merged tree with `python tools/korea/deploy_diff.py --fetch <branch>`. `git lfs pull` asks for Hugging Face credentials, and the repo's `lfs.py` does not run on Windows (it imports `fcntl`).

## What korea-dev keeps

- Its opendbc and panda: the lsjpwr forks with the safety-struct port, not commaai's pins. A commaai safety change needs porting to the struct first.
- LFS files deploy_diff reports missing upstream.
- The `fetchexclude` line in `.lfsconfig` that leaves out the Chestnut model (device-updates/policy.md).
- tinygrad at sunnypilot's pin, until a bump is tested on the device.
- Behaviour choices the user made in an earlier sync. When upstream changes that code again (a revert, a re-land), ask again.
