# Before downloading

1. Read the device's installed commit (`/data/params/d/GitCommit`), OS version (`/VERSION`), `IsOffroad`, `UpdaterState`, free space, `git -C /data/openpilot config --get lfs.fetchexclude` (empty, or it replaces `.lfsconfig`'s exclusion), and the requested target's remote commit. Then run `python tools/korea/deploy_diff.py <device commit> <target>` on the PC. It prints the AGNOS change with its partitions, the submodule pins, and the new LFS payload less the files `.lfsconfig` excludes, and exits 1 when an LFS object is missing from the LFS server, so the update could never finish. Tell the user about an AGNOS change before starting: it flashes at the next boot. Finish with an estimate that distinguishes cached files from new downloads.
2. Check the link (Network check, below).
3. Inspect the active checkout using `GIT_OPTIONAL_LOCKS=0` and `git --no-optional-locks`. For object inspection, prevent lazy fetching with `GIT_NO_LAZY_FETCH=1`. Active `.git` mtimes changing after `.overlay_init` invalidates the staging overlay; an ordinary `git status` can refresh the index and cause this.
4. Work in `/data/safe_staging/merged`, never by checking out another commit in `/data/openpilot`. Verify that each submodule's Git directory and working tree resolve inside staging. If staging must be recreated, let the existing updater initialize it before preparing the lightweight downloads.
5. For manual staging preparation only, require offroad and an idle updater. The fallback freezes only the identified idle updater process, checks offroad throughout preparation, and resumes that same process in `finally`, including on failure. Resolve the current PID and target pins every time.

## Network check

Read the link before signalling the updater:

```sh
nmcli -t -f ACTIVE,SSID,SIGNAL dev wifi | grep '^yes'
curl -so /dev/null -w '%{speed_download}\n' --max-time 15 'https://speed.cloudflare.com/__down?bytes=20000000'
```

Below signal 40 or 500000 bytes/s, ask the user to move the device to home Wi-Fi or a phone hotspot first. `lfs.py` restarts an object from zero after any failure, and a DNS drop of a few seconds fails the whole pull. On 2026-11-28, three attempts on signal 19 (about 0.03 MB/s) never finished a 70 MB model (see records.md). With `UpdaterManualOnly`, a failed fetch waits for the next SIGHUP.

## Starting and watching the download

1. Set `UpdaterTargetBranch` through the Params API with `block=True`, then `kill -HUP <updated pid>`.
2. Start a watcher on the device, so the status survives a dropped ssh:

   ```sh
   nohup sh -c 'while sleep 20; do echo "$(date +%T) $(cat /data/params/d/UpdaterState) failed=$(cat /data/params/d/UpdateFailedCount)"; done' > /tmp/upd_watch.log 2>&1 &
   echo $! > /tmp/upd_watch.pid
   ```

3. From the PC, read `tail -3 /tmp/upd_watch.log` with one short ssh call every few minutes (`-o ConnectTimeout=40`). Over a weak link the device's Tailscale ssh drops connections, and long or frequent ssh calls time out and pile up.
4. Done when `UpdaterState=idle`, `UpdateAvailable=1`, and `/data/safe_staging/finalized/.overlay_consistent` exists. A failure leaves `LastUpdateException` and raises `UpdateFailedCount`. Either way, stop the watcher with `kill $(cat /tmp/upd_watch.pid)`.
