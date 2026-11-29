# Device update policy

## Policy

Develop against commaai/sunnypilot updates while preserving the required korea, Tesla, and MADS changes. Validate that combined tree before advancing deployment pins; devices receive the validated combination rather than independently following upstream HEADs.

- Fetch the selected superproject branch and changed submodule commits with `--depth=1 --no-tags`. Disable recursive fetching while fetching the superproject so it cannot download submodules before their filters are configured.
- Keep submodules at the superproject's gitlinks. `git submodule update --remote` selects a different version and is not this workflow. Keep required Tesla/MADS changes and the existing upstream/fork URLs.
- For tinygrad, combine `--filter=blob:none` with sparse checkout patterns `/*` and `!/test/mockgpu/`. Set the patterns before checking out the target commit. A shallow clone alone still downloads the large test fixtures in that commit.
- Exclude only audited runtime-independent files. Other test folders remain until their runtime/build dependencies are checked. Keep model files, LFS integrity checks, calibration, panda firmware, and AGNOS verification.
- One model file is left out: `.lfsconfig` sets `lfs.fetchexclude` to `big_driving_tinygrad.pkl` (765 MB, the Chestnut eGPU model), so `lfs.py pull` keeps its pointer. The device has no Chestnut (deviceState `chestnutPresent` false), and `chestnut_compiled()` reads a file of 1 KB or less as not compiled, so modeld never selects the big model. sunnypilot's CI leaves out the same file. A device with a Chestnut needs the line removed. A `lfs.fetchexclude` in the device's git config overrides `.lfsconfig`.
- Reuse completed LFS objects and already-recorded AGNOS partitions. Retain existing cached Git packs; shallow fetching does not automatically reclaim their disk space. No history rewrite or new snapshot fork is required.

## Normal workflow

On a build containing the lightweight updater, use the normal Software check/download controls. Keep `UpdaterManualOnly` behavior: lightweight fetching does not authorize automatic checks or downloads. The updater owns its existing lock, prepares the staging overlay, fetches the selected branch at depth one without recursive fetching, and initializes tinygrad's filter and exclusions before checking it out. Other submodules use depth-one initialization at the recorded gitlinks, including nested modules. Existing cached history may remain when no fetch is needed.

LFS downloads, AGNOS verification, final copying, and consistency markers remain in the normal update path. A failed fetch, LFS download, or AGNOS update must not produce a ready installation. Do not freeze the updater or run a separate preparation script during this normal workflow.

The first download of a build containing this change still runs the previously installed updater. Use the already-retained lightweight settings or the older-build fallback below for that transition; the new policy starts when the new updater runs.

## Repository implementation

The implementation is in `openpilot/system/updated/updated.py` on `merge/commaai-20261109`. It bounds the superproject fetch, disables implicit submodule recursion, and calls `update_submodules` before the normal LFS/AGNOS/finalization steps. tinygrad is initialized without a checkout, reuses a deinitialized Git cache when available, and receives partial-clone and sparse settings before fetching its exact gitlink. Its Git directory stays relative so final copying preserves the exclusion.

`openpilot/system/updated/tests/test_updated_lightweight.py` uses local Git remotes to cover fresh/full/partial/deinitialized caches, exact pins including nested modules, reset/final-copy preservation, repeated updates, snapshots without submodules, and fetch/LFS/AGNOS failure handling. All 43 updater and branch-migration tests passed in the Linux build container. A fresh GitHub fetch of the real tinygrad pin used 11.09 MiB of Git packs, kept 69 blobs absent, and passed a runtime import. Device installation of this implementation is a separate deployment step.

The historical helper in `E:/dev/merge-notes/codex-light-update-20261113.py` contains a fixed PID and fixed pins. It is an execution record, not a reusable command. Derive those values from the current device and target when preparing another update.
