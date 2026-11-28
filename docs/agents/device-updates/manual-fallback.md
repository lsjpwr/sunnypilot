# Manual staging fallback

For older builds only.

Use this only when the installed updater predates lightweight downloads. Prefer the normal workflow once the new updater is installed.

1. Fetch the target superproject commit shallowly without recursive submodule fetching. Verify its SHA against the chosen remote branch before downloading submodules.
2. Fetch each changed submodule's exact gitlink shallowly. Configure tinygrad's promisor remote (`remote.origin.promisor=true`, `remote.origin.partialclonefilter=blob:none`) and sparse patterns before its checkout. Verify the selected commit, a clean tinygrad working tree, and absence of `test/mockgpu/` after a hard reset.
3. Verify that the active checkout and its Git mtimes remain unchanged. Set `UpdaterTargetBranch` through the installed Params API, resume the updater, and request its normal fetch with SIGHUP. Keep the normal LFS, AGNOS, final-copy, and consistency-marker steps.
4. Finish only when `UpdaterState=idle`, `UpdateAvailable=1`, the finalized `.overlay_consistent` exists, the finalized branch/commit and all submodule pins match, and the excluded files remain absent. Verify downloaded model hashes against their LFS OIDs. Measure the network counter delta, noting that it includes other device traffic.
5. Respect the user's requested download/install scope. After installation, independently check the active commit, OS, model selection, panda state, and retained shallow/sparse settings when the device is reachable. User-reported installation success is distinct from SSH verification and road validation.

When inspecting AGNOS, use read-only partition reads. The AGNOS CLI's `--verify` path can swap slots; it is not a read-only status command.
