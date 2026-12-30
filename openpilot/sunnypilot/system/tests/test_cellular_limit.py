"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from datetime import date

from openpilot.common.params import Params
from openpilot.common.test import OpenpilotTestCase
from openpilot.sunnypilot.system.cellular_limit import CellularLimit

MB = 1_000_000


class TestCellularLimit(OpenpilotTestCase):
  """Feeds CellularLimit what modem.py publishes and reads back what the driver sees: the count, the alert, the cut."""

  def setUp(self):
    super().setUp()
    self.params = Params()
    self.uptime = 0.
    self.today = date(2026, 12, 23)
    self.cut = False
    self.boot()

  def boot(self):
    """hardwared starts again: a reboot, or only a restart when the modem's clock and counters go on."""
    self.limiter = CellularLimit(cut=self.set_cut, today=lambda: self.today)

  def set_cut(self, cut: bool):
    self.cut = cut

  def modem(self, tx_mb: float, rx_mb: float = 0., sim: str = "8982050000000000001", after: float = 60.):
    self.uptime += after
    self.limiter.update({"seconds_since_boot": self.uptime, "iccid": sim, "tx_bytes": int(tx_mb * MB), "rx_bytes": int(rx_mb * MB)})

  def used_mb(self) -> float:
    return self.params.get("CellularDataUsage")["used"] / MB

  def test_counts_upload_and_download(self):
    self.modem(30, 12)
    self.modem(50, 13)
    self.assertEqual(self.used_mb(), 63)

  def test_the_count_survives_a_restart_a_reboot_and_a_reconnect(self):
    self.modem(100)
    self.modem(140)

    self.boot()  # only hardwared restarted: the counters went on
    self.modem(150)
    self.assertEqual(self.used_mb(), 150)

    self.modem(20)  # pppd redialled, so ppp0 counts from 0 again
    self.assertEqual(self.used_mb(), 170)

    self.uptime = 0.  # rebooted, and already past the last count when first read
    self.boot()
    self.modem(25, after=17)
    self.assertEqual(self.used_mb(), 195)

    self.limiter.update({})  # /dev/shm/modem is gone while modem.py restarts
    self.modem(26)
    self.assertEqual(self.used_mb(), 196)

  def test_the_limit_cuts_the_hotspot_until_it_is_raised_or_switched_off(self):
    self.modem(2000)
    self.assertFalse(self.cut)  # no limit unless one is set

    self.params.put("CellularDataLimit", 2.5, block=True)
    self.modem(2499)
    self.assertFalse(self.cut)
    self.modem(2500)
    self.assertTrue(self.cut)

    self.uptime, self.cut = 0., False  # a reboot clears the firewall, not the count
    self.boot()
    self.modem(0)
    self.assertTrue(self.cut)

    self.params.put("CellularDataLimit", 3., block=True)
    self.modem(0)
    self.assertFalse(self.cut)

    self.params.put("CellularDataLimit", 1., block=True)
    self.modem(0)
    self.assertTrue(self.cut)
    self.params.put("CellularDataLimit", 0., block=True)
    self.modem(0)
    self.assertFalse(self.cut)

  def test_what_the_comma_uses_after_the_cut_is_counted(self):
    self.params.put("CellularDataLimit", 1., block=True)
    self.modem(1000)
    self.assertTrue(self.cut)

    self.modem(1100, 50)  # the comma itself stays online
    self.assertEqual(self.used_mb(), 1150)
    self.assertTrue(self.cut)

  def test_a_cut_that_failed_or_was_left_over_is_put_right(self):
    self.params.put("CellularDataLimit", 1., block=True)
    calls = []

    def cut(on: bool):
      calls.append(on)
      if len(calls) == 1:
        raise OSError("iptables")
    self.limiter = CellularLimit(cut=cut, today=lambda: self.today)

    with self.assertRaises(OSError):  # hardwared logs it and comes back in 10 s
      self.modem(0)
    self.modem(1)
    self.assertEqual(calls, [False, False])  # the first call clears what an earlier hardwared left
    self.modem(2)
    self.assertEqual(calls, [False, False])  # settled, so no iptables every 10 s

    self.modem(1000)
    self.modem(1000)
    self.assertEqual(calls[2:], [True, True])  # while cut, checked every time

  def alert(self) -> str:
    return (self.params.get("Offroad_CellularData") or {}).get("extra", "")

  def test_the_driver_is_warned_at_80_percent_and_told_of_the_cut(self):
    self.params.put("CellularDataLimit", 10., block=True)
    self.modem(7999)
    self.assertEqual(self.alert(), "")

    self.modem(8000)
    self.assertTrue(self.alert().startswith("Cellular data at 80% of the limit."), self.alert())
    self.assertFalse(self.cut)

    self.modem(10000)
    self.assertTrue(self.alert().startswith("Cellular data limit reached."), self.alert())
    self.assertTrue(self.cut)

    self.params.put("CellularDataLimit", 20., block=True)
    self.modem(10000)
    self.assertEqual(self.alert(), "")

  def test_another_sim_starts_from_zero(self):
    self.params.put("CellularDataLimit", 1., block=True)
    self.modem(1200, sim="A")
    self.assertTrue(self.cut)

    self.modem(0, sim="")  # tray out, modem starting over
    self.modem(3, sim="A")  # the same one put back
    self.assertEqual(self.used_mb(), 1203)
    self.assertTrue(self.cut)

    self.modem(0, sim="")
    self.modem(5, sim="B")
    self.assertEqual(self.used_mb(), 5)
    self.assertFalse(self.cut)

    self.uptime = 0.
    self.boot()
    self.modem(1, sim="B")
    self.assertEqual(self.used_mb(), 6)

    self.uptime = 0.  # swapped while the comma was off
    self.boot()
    self.modem(2, sim="C")
    self.assertEqual(self.used_mb(), 2)
    self.assertNotIn("C", str(self.params.get("CellularDataUsage")["sim"]))  # the param is logged and readable from sunnylink

  def on(self, year: int, month: int, day: int, tx_mb: float = 1000):
    self.today = date(year, month, day)
    self.modem(tx_mb)

  def test_the_count_restarts_on_the_reset_day(self):
    self.params.put("CellularDataLimit", 1., block=True)
    self.on(2026, 12, 23)
    self.on(2026, 12, 31)
    self.assertTrue(self.cut)

    self.today = None  # the clock is not set yet after a boot
    self.modem(1000)
    self.assertTrue(self.cut)

    self.on(2027, 1, 3)  # off on the day itself
    self.assertEqual(self.used_mb(), 0)
    self.assertFalse(self.cut)

    self.on(2027, 1, 4, tx_mb=1200)
    self.on(2027, 1, 31, tx_mb=1300)
    self.assertEqual(self.used_mb(), 300)

  def test_a_day_the_month_lacks_is_its_last_day(self):
    self.params.put("CellularDataResetDay", 31, block=True)
    self.on(2027, 1, 31)
    self.on(2027, 2, 27, tx_mb=1100)
    self.assertEqual(self.used_mb(), 1100)
    self.on(2027, 2, 28, tx_mb=1200)
    self.assertEqual(self.used_mb(), 0)
    self.on(2027, 3, 30, tx_mb=1300)
    self.assertEqual(self.used_mb(), 100)
    self.on(2027, 3, 31, tx_mb=1300)
    self.assertEqual(self.used_mb(), 0)

  def test_changing_the_reset_day_keeps_the_count(self):
    self.on(2026, 12, 23)
    self.params.put("CellularDataResetDay", 20, block=True)
    self.on(2026, 12, 23)
    self.on(2027, 1, 19)
    self.assertEqual(self.used_mb(), 1000)
    self.on(2027, 1, 20)
    self.assertEqual(self.used_mb(), 0)

  def test_a_clock_that_was_behind_does_not_reset_twice(self):
    self.on(2027, 1, 5)
    self.on(2026, 12, 20)
    self.on(2027, 1, 5)
    self.assertEqual(self.used_mb(), 1000)

  def test_the_driver_can_correct_the_count(self):
    self.params.put("CellularDataLimit", 3., block=True)
    self.modem(3000)
    self.assertTrue(self.cut)

    self.params.put("CellularDataUsageEdit", 1.25, block=True)
    self.modem(3010)
    self.assertEqual(self.used_mb(), 1250)
    self.assertFalse(self.cut)
    self.assertIsNone(self.params.get("CellularDataUsageEdit"))  # taken once

    self.modem(3030)
    self.assertEqual(self.used_mb(), 1270)

    self.params.put("CellularDataUsageEdit", 0., block=True)
    self.modem(3030)
    self.assertEqual(self.used_mb(), 0)

  def test_plain_traffic_is_written_once_a_minute(self):
    self.params.put("CellularDataLimit", 1., block=True)
    self.modem(100)
    self.modem(200, after=10)
    self.assertEqual(self.used_mb(), 100)
    self.modem(300, after=49)
    self.assertEqual(self.used_mb(), 100)
    self.modem(400, after=1)
    self.assertEqual(self.used_mb(), 400)

    self.modem(1100, after=10)  # a cut must hold through a reboot, so it does not wait
    self.assertEqual(self.used_mb(), 1100)

  def test_a_clean_stop_keeps_the_last_minute(self):
    self.modem(100)
    self.modem(190, after=30)
    self.limiter.save()  # hardwared is told to stop
    self.uptime = 0.
    self.boot()
    self.modem(5, after=17)
    self.assertEqual(self.used_mb(), 195)
