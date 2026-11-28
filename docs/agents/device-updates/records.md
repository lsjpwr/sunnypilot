# Install records

Evidence from past installs. The procedure lives in the other device-updates pages.

## Verified example: 2026-11-13

- Target: `merge/commaai-20261109` at `ba6cd1ee2d409e6266f463c6b6ab09e44761884f`. The development checkout `korea-dev` was left at `b617fd35b`; start subsequent implementation from the installed integration branch or explicitly integrate it while preserving local work.
- Finalization checks passed for all seven submodule pins and all three new model hashes. The superproject and six changed submodules had one reachable commit; the unchanged neural-network-data checkout was reused.
- tinygrad stayed at sunnypilot commit `30ddfc2eac4970e0d7be50ffb241d9dcce4c4e04`. On PC, depth-one full checkout required about 856 MiB of Git data; excluding `test/mockgpu/` with partial cloning required about 11 MiB and 44 MiB of working files. The exclusion survived device finalization.
- New LFS payload: 768.15 MB. AGNOS 20.3 reused all seven previously recorded partitions. Device wlan0 received 803.97 MB during preparation, including unrelated traffic. Existing old Git packs were retained.
- Installation preparation took about seven minutes. The user subsequently reported successful installation. The first post-install SSH attempt timed out, so active OS/model/panda state still needs independent verification.

Operational details are in `E:/dev/merge-notes/2026-11-10-commaai-merge-exec.md`. That external log is evidence, like this page.

## Failed attempt: 2026-11-28

- Target: `korea-dev` at `fa9a8f9de`, from `72283eae8` on AGNOS 20.3. deploy_diff: AGNOS 20.3 -> 20.6 (boot 47 MB, system 2147 MB), opendbc and panda pins, 33 new LFS objects, 145.4 MB, all on the LFS server.
- The device was on `Public WiFi Free` at signal 19. Three SIGHUP attempts between 05:10 and 05:56 UTC failed in `lfs.sh pull` with `Temporary failure in name resolution`; wlan0 averaged about 0.03 MB/s. Small objects completed; `driving_supercombo.onnx` (70 MB) and `updater` (41 MB) restarted every time.
- The user stopped the install. The device stayed on `72283eae8`, with `UpdaterTargetBranch` left at `korea-dev`.
