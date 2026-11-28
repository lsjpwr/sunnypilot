# Review

## Remotes

The superproject `E:\dev\sunnypilot` is a blob:none partial clone with these remotes:

- `upstream` (sunnypilot/sunnypilot), `commaai` (commaai/openpilot), `lsjpwr` (ours).
- `dzid26`: author of the Tesla vtb/coop steering and SCC-V. Active work is on `dev`, in the superproject and in opendbc.
- `bfayers`: mirrors dzid26 and adds sunnylink/SCC work on `vtb-sla-sunnylink*`.
- `amyjeanes`: AmyJeanes/sunnypilot. Their own branches target the comma 3X (`reproject-c4`) or the Chestnut eGPU.
- `zephleggett`.

`opendbc_repo` has `origin` (sunnypilot/opendbc), `commaai`, `lsjpwr`, `dzid26`, `bfayers`, and `sarumpj` (Juniper passthrough).

Fetch one remote at a time with `git fetch --no-recurse-submodules <remote>`. This clone sets `fetch.recurseSubmodules=false`, so `--prune` stays out of the submodules' remote-tracking branches.

## New commits

- Upstream: `git log --oneline --no-merges korea-dev..commaai/master`, and the same for `upstream/master`. sunnypilot's sync merges (`Sync: commaai/openpilot:master → sunnypilot/sunnypilot:master`) carry commaai commits korea-dev may already have; ranges against korea-dev show only what is new.
- Forks: `git log --no-merges <remote>/<branch> --not korea-dev upstream/master commaai/master`, then drop commits whose subject korea-dev already has: rebases change SHAs, subjects survive. In opendbc, use `--not <korea-dev's opendbc pin> origin/master commaai/master`.

## What the device gets

Run `python tools/korea/deploy_diff.py korea-dev <candidate>` for every candidate, and name each of these in the review, because the user approves them with the merge:

- an AGNOS version change, flashed at the next boot;
- LFS objects missing from the LFS server (exit 1): the device's update cannot finish, so keep those files at korea-dev's version (on 2026-11-28, commaai's `big_driving_*.pkl`);
- submodule pin moves, a tinygrad bump among them.

## Partial clone

`git merge-tree --write-tree` fails here with `Could not read <blob>`, because it does not fetch missing blobs. Trial-merge in a worktree instead (merge.md).
