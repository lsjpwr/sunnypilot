# Push

Push only after the user says so, in this order:

1. Submodule branches to the lsjpwr forks: `git -C <opendbc worktree> push lsjpwr <branch>`, and panda likewise. GitHub must have every gitlink before korea-dev points at it; check with `gh api repos/lsjpwr/opendbc/commits/<sha> --jq .sha`.
2. `python tools/korea/deploy_diff.py lsjpwr/korea-dev <branch>` exits 0: every new LFS object is on sunnypilot's LFS server.
3. `GIT_LFS_SKIP_PUSH=1 git push lsjpwr <branch>:korea-dev`. The git-lfs pre-push hook asks for Hugging Face write access to sunnypilot-lfs, which lsjpwr lacks; step 2 is what makes skipping it safe.
4. `git ls-remote lsjpwr korea-dev` shows the new commit.
5. Move the main checkout: `python tools/korea/deploy_diff.py --fetch <branch>`, then `git merge --ff-only <branch>` and `git submodule update -- opendbc_repo panda`.

A git command in the main checkout can fail once with `index.lock: File exists` while `codegraph.exe` watchers run (seen twice on 2026-11-29); retrying after a second worked.

## Asking for review

The user runs `/code-review` from the main checkout, whose HEAD is still the old korea-dev until step 5. Hand them the command with its target, `/code-review xhigh merge/upstream-<YYYYMMDD>`. Without the target, the review covers the wrong commits, as it did on 2026-11-28.
