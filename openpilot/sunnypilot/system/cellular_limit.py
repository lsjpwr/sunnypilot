"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

Counts what the comma's SIM carries in a month, the hotspot's clients and the comma itself, up and down, and cuts the
hotspot at the driver's limit.

AGNOS's modem.py dials the SIM as ppp0 and publishes its byte counters in /dev/shm/modem. They start from 0 on
every dial, so the running count is kept in CellularDataUsage. At the limit what the hotspot's clients send out on ppp0
is dropped. The hotspot's Wi-Fi stays up, and so does the comma's own internet (Tailscale, uploads), which goes on being
counted past the limit. hardwared runs this every 10 s, so the hotspot can go over by that much.
"""
import calendar
import hashlib
import subprocess
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any

from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.common.time_helpers import system_time_valid
from openpilot.selfdrive.selfdrived.alertmanager import set_offroad_alert

GB = 1_000_000_000
WARN_AT = 0.8  # of the limit
SAVE_S = 60.  # a param write is two fsyncs. A power cut loses at most this much of the count

# mangle, not filter: NetworkManager puts its hotspot rules on top of filter FORWARD each time the hotspot starts,
# and they accept. FORWARD sees only the hotspot's packets: the comma's own go through OUTPUT.
DROP_RULE = ("FORWARD", "-o", "ppp0", "-j", "DROP")
KST = timezone(timedelta(hours=9))  # Korea keeps UTC+9 all year


def cut_hotspot(cut: bool) -> None:
  """Drop what the hotspot's clients send out on the SIM, or stop dropping it. A reboot clears the rule."""
  def iptables(action: str) -> subprocess.CompletedProcess:
    return subprocess.run(["sudo", "iptables", "-w", "5", "-t", "mangle", action, *DROP_RULE], capture_output=True, timeout=10)

  check = iptables("-C")
  if check.returncode > 1:  # 1 is "no such rule"; the rest (4: another iptables holds the lock) says nothing about it
    check.check_returncode()
  if cut != (check.returncode == 0):
    iptables("-I" if cut else "-D").check_returncode()
    cloudlog.warning(f"cellular_limit: hotspot {'cut' if cut else 'restored'}")


def korean_today() -> date | None:
  """None until the clock is set: the comma boots with an old date."""
  return datetime.now(KST).date() if system_time_valid() else None


def period_start(today: date, day: int) -> date:
  """The latest reset day up to today. A month without that day resets on its last one."""
  def in_month(d: date) -> date:
    return d.replace(day=min(day, calendar.monthrange(d.year, d.month)[1]))

  this_month = in_month(today)
  return this_month if this_month <= today else in_month(today.replace(day=1) - timedelta(days=1))


class CellularLimit:
  def __init__(self, cut: Callable[[bool], None] = cut_hotspot, today: Callable[[], date | None] = korean_today):
    self._params = Params()
    self._cut = cut
    self._today = today
    self._alert: str | None = None
    self._maybe_cut = True  # until told otherwise: an earlier hardwared may have left the rule in
    kept = self._params.get("CellularDataUsage")
    self._state: dict[str, Any] = {"used": 0, "counter": 0, "uptime": 0., "sim": "", "day": 0, "start": ""} | (kept if isinstance(kept, dict) else {})
    self._saved = dict(self._state)

  def _alert_text(self, limit: float, over: bool) -> str:
    if over:
      return "Cellular data limit reached. The hotspot has no internet until the next reset day. To use it sooner, raise the data limit in network settings."
    if 0 < limit * WARN_AT <= self._state["used"]:
      return f"Cellular data at {WARN_AT:.0%} of the limit. The hotspot loses internet at {limit / GB:g} GB."
    return ""

  def save(self) -> None:
    self._params.put("CellularDataUsage", self._state, block=True)
    self._saved = dict(self._state)

  def update(self, modem: dict) -> None:
    s = self._state
    if modem:
      if modem["iccid"]:  # empty while the modem looks for one
        # hashed: params go into every qlog, and the number identifies the owner
        sim = hashlib.sha256(modem["iccid"].encode()).hexdigest()[:16]
        if s["sim"] not in ("", sim):
          s["used"] = s["counter"] = 0
        s["sim"] = sim
      counter, uptime = modem["tx_bytes"] + modem["rx_bytes"], modem["seconds_since_boot"]
      if counter < s["counter"] or uptime < s["uptime"]:  # redialled or rebooted: ppp0 is new and counts from 0
        s["counter"] = 0
      s["used"] += counter - s["counter"]
      s["counter"], s["uptime"] = counter, uptime

    day = min(max(self._params.get("CellularDataResetDay", return_default=True), 1), 31)
    if (today := self._today()) is not None:
      start = period_start(today, day).isoformat()
      if s["day"] == day and start > s["start"]:
        s["used"] = 0
      if s["day"] != day or start > s["start"]:  # a new day setting moves the next reset, it is not one itself
        s["day"], s["start"] = day, start
    if (typed := self._params.get("CellularDataUsageEdit")) is not None:
      s["used"] = int(typed * GB)

    limit = self._params.get("CellularDataLimit", return_default=True) * GB
    over = 0 < limit <= s["used"]
    alert = self._alert_text(limit, over)

    settled = alert == self._alert and typed is None and all(s[k] == self._saved[k] for k in ("sim", "day", "start"))
    if not settled or not 0 <= s["uptime"] - self._saved["uptime"] < SAVE_S:
      self.save()
    if typed is not None:  # only now: a power cut before the write above must not lose it
      self._params.remove("CellularDataUsageEdit")

    if alert != self._alert:
      set_offroad_alert("Offroad_CellularData", bool(alert), alert)
      self._alert = alert
    if over or self._maybe_cut:
      self._maybe_cut = True
      self._cut(over)
      self._maybe_cut = over
