"""The cellular data limit on the mici network page: what the driver types is what cellular_limit.py reads."""
import os
import shutil
import time
import unittest

import raylib_nb as rl

from openpilot.common.test import OpenpilotTestCase

KEYS = ("CellularDataLimit", "CellularDataResetDay", "CellularDataUsage", "CellularDataUsageEdit")


@unittest.skipIf(not os.environ.get("DISPLAY"), "needs a display; run under xvfb-run")
class TestDataLimitButtons(OpenpilotTestCase):
  def setUp(self):
    super().setUp()
    rl.set_config_flags(rl.ConfigFlags.FLAG_WINDOW_HIDDEN)
    from openpilot.system.ui.lib.application import gui_app
    gui_app.init_window("test_data_limit")
    self.addCleanup(gui_app.close)
    self.gui_app = gui_app

    from openpilot.selfdrive.ui.mici.layouts.settings.network.network_layout import NetworkLayoutMici
    from openpilot.selfdrive.ui.ui_state import ui_state
    self.params = ui_state.params
    # ui_state keeps the params directory of the first test that imported it, which that test's teardown removed
    params_dir = self.params.get_param_path()
    os.makedirs(params_dir, exist_ok=True)
    self.addCleanup(shutil.rmtree, params_dir, ignore_errors=True)
    for key in KEYS:
      self.params.remove(key)

    self.layout = NetworkLayoutMici()

  def button(self, text: str):
    return next(b for b in self.layout._scroller.items if getattr(b, "text", "") == text)

  def type(self, button: str, text: str) -> bool:
    """Tap the button, type, tap confirm. False when the dialog refuses the text."""
    self.button(button)._click_callback()
    dialog = self.gui_app._nav_stack[-1]
    dialog._keyboard.set_text(text)
    dialog._confirm_callback()
    if dialog._dismiss_callback is None:
      return False
    dialog._dismiss_callback()
    return True

  def shown(self, button: str, expected: str) -> str:
    """The button's value, once the param written in the background and the button's own refresh have caught up."""
    b, deadline = self.button(button), time.monotonic() + 3.
    while b.get_value() != expected and time.monotonic() < deadline:
      b._update_state()
      time.sleep(0.05)
    return b.get_value()

  def test_the_limit(self):
    self.assertEqual(self.button("data limit").get_value(), "off")
    self.assertTrue(self.type("data limit", "2.5"))
    self.assertEqual(self.shown("data limit", "2.5 GB"), "2.5 GB")
    self.assertEqual(self.params.get("CellularDataLimit"), 2.5)

    for wrong in ("ten", "-1", "1.2.3", "nan", "1 0"):
      self.assertFalse(self.type("data limit", wrong), wrong)

    self.assertTrue(self.type("data limit", ""))
    self.assertEqual(self.shown("data limit", "off"), "off")
    self.assertEqual(self.params.get("CellularDataLimit"), 0.)

  def test_the_count(self):
    self.assertEqual(self.button("data used").get_value(), "0.0 GB")
    self.params.put("CellularDataUsage", {"used": 3_240_000_000}, block=True)
    self.assertEqual(self.shown("data used", "3.2 GB"), "3.2 GB")
    self.params.put("CellularDataLimit", 10., block=True)
    self.assertEqual(self.shown("data used", "3.2 / 10 GB"), "3.2 / 10 GB")

    self.assertFalse(self.type("data used", ""))  # a stray confirm must not empty the count
    self.assertTrue(self.type("data used", "4.5"))
    self.assertEqual(self.shown("data used", "4.5 / 10 GB"), "4.5 / 10 GB")  # before cellular_limit.py has taken it
    self.assertEqual(self.params.get("CellularDataUsageEdit"), 4.5)

  def test_the_reset_day(self):
    self.assertEqual(self.button("data reset day").get_value(), "1")
    self.assertTrue(self.type("data reset day", "31"))
    self.assertEqual(self.shown("data reset day", "31"), "31")
    self.assertEqual(self.params.get("CellularDataResetDay"), 31)
    for wrong in ("", "0", "32", "1.5", "first"):
      self.assertFalse(self.type("data reset day", wrong), wrong)
