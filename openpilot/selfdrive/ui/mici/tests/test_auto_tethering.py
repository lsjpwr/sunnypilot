"""The auto tethering toggle on the mici network page, down to the hotspot profile NetworkManager keeps over a reboot."""
import copy
import os
import shutil
import time
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import raylib_nb as rl
from jeepney.low_level import HeaderFields, MessageType

from openpilot.common.test import OpenpilotTestCase
from openpilot.system.ui.lib import wifi_manager

HOTSPOT = "/org/freedesktop/NetworkManager/Settings/1"
ACTIVE = "/org/freedesktop/NetworkManager/ActiveConnection/1"
WLAN0 = "/org/freedesktop/NetworkManager/Devices/1"


class FakeNetworkManager:
  """Answers the D-Bus calls WifiManager makes at start and for the hotspot profile, as NetworkManager 1.46 does."""

  def __init__(self, password: str, running: bool = False):
    self.updates_to_refuse = 0
    self.profile: dict[str, dict[str, Any]] = {
      "connection": {"id": ("s", "Hotspot"), "type": ("s", "802-11-wireless"), "autoconnect": ("b", False)},
      "802-11-wireless": {"mode": ("s", "ap"), "ssid": ("ay", b"weedle")},
      "802-11-wireless-security": {"key-mgmt": ("s", "wpa-psk"), "psk": ("s", password)},
    }
    self.activated = copy.deepcopy(self.profile) if running else None  # the profile as it was when the hotspot started

  @property
  def password(self) -> str:
    return self.profile["802-11-wireless-security"]["psk"][1]

  @property
  def autoconnect(self) -> bool:
    return self.profile["connection"].get("autoconnect", ("b", True))[1]

  @property
  def priority(self) -> int:
    return self.profile["connection"].get("autoconnect-priority", ("i", 0))[1]

  def _settings(self) -> dict:
    """What GetSettings tells: no secrets, and no autoconnect when it is on, the default."""
    settings = {name: dict(values) for name, values in self.profile.items()}
    del settings["802-11-wireless-security"]["psk"]
    if self.autoconnect:
      settings["connection"].pop("autoconnect", None)
    return settings

  def _update(self, settings: dict) -> None:
    """Replaces the profile, but an update without secrets keeps the ones it has."""
    psk = self.profile["802-11-wireless-security"]["psk"]
    self.profile = {name: dict(values) for name, values in settings.items()}
    self.profile["802-11-wireless-security"].setdefault("psk", psk)

  def answer(self, msg, **_) -> SimpleNamespace:
    call = msg.header.fields[HeaderFields.member]
    if call == "Update" and self.updates_to_refuse:
      self.updates_to_refuse -= 1
      return SimpleNamespace(header=SimpleNamespace(message_type=MessageType.error), body=("refused",))
    if call == "Get":
      body = {
        "DeviceType": (("u", 2),),
        "State": (("u", 100 if self.activated else 30),),
        "ActiveConnections": (("ao", [ACTIVE] if self.activated else []),),
      }[msg.body[1]]
    elif call == "Update":
      self._update(msg.body[0])
      body = ()
    elif call == "ActivateConnection":
      self.activated = copy.deepcopy(self.profile)
      body = (ACTIVE,)
    else:
      body = {
        "GetDevices": ([WLAN0],),
        "ListConnections": ([HOTSPOT],),
        "RequestScan": (),
        "GetAll": ({"Type": ("s", "802-11-wireless"), "Connection": ("o", HOTSPOT)},),
        "GetSettings": (self._settings(),),
        "GetSecrets": ({"802-11-wireless-security": {"psk": ("s", self.password)}},),
      }[call]
    return SimpleNamespace(header=SimpleNamespace(message_type=MessageType.method_return), body=body)


def no_signals(timeout: float):
  time.sleep(0.01)
  raise TimeoutError


@unittest.skipIf(not os.environ.get("DISPLAY"), "needs a display; run under xvfb-run")
class TestAutoTethering(OpenpilotTestCase):
  def setUp(self):
    super().setUp()
    rl.set_config_flags(rl.ConfigFlags.FLAG_WINDOW_HIDDEN)
    from openpilot.system.ui.lib.application import gui_app
    gui_app.init_window("test_auto_tethering")
    self.addCleanup(gui_app.close)
    self.gui_app = gui_app

    from openpilot.selfdrive.ui.ui_state import ui_state
    self.ui_state = ui_state
    # ui_state keeps the params directory of the first test that imported it, which that test's teardown removed
    params_dir = ui_state.params.get_param_path()
    os.makedirs(params_dir, exist_ok=True)
    self.addCleanup(shutil.rmtree, params_dir, ignore_errors=True)

  def open_page(self, nm: FakeNetworkManager):
    """The network page of a UI that has just started, once it has read the hotspot profile."""
    from openpilot.selfdrive.ui.mici.layouts.settings.network.network_layout import NetworkLayoutMici
    router, monitor = MagicMock(), MagicMock()
    router.send_and_get_reply = nm.answer
    monitor.recv_messages.side_effect = no_signals
    with (patch.object(wifi_manager, "open_dbus_connection_threading"), patch.object(wifi_manager, "DBusRouter", return_value=router),
          patch.object(wifi_manager, "open_dbus_connection_blocking", return_value=monitor)):
      self.layout = NetworkLayoutMici()
    self.addCleanup(self.layout._wifi_manager.stop)
    self.until(lambda: self.toggle.enabled)

  @property
  def toggle(self):
    return next(b for b in self.layout._scroller.items if getattr(b, "text", "") == "auto tethering")

  def until(self, reached) -> None:
    deadline = time.monotonic() + 3.
    while not reached():
      self.assertLess(time.monotonic(), deadline, "timed out")
      self.layout._update_state()
      time.sleep(0.01)

  def tap(self) -> None:
    self.assertTrue(self.toggle.enabled)
    self.toggle._handle_mouse_release(rl.Vector2(0, 0))

  def type(self, text: str) -> bool:
    """Type into the open dialog and tap confirm. False when it refuses the text."""
    dialog = self.gui_app._nav_stack[-1]
    dialog._keyboard.set_text(text)
    dialog._confirm_callback()
    if dialog._dismiss_callback is None:
      return False
    dialog._dismiss_callback()
    return True

  def test_on_outranks_the_saved_wifis(self):
    nm = FakeNetworkManager("my own password")
    self.open_page(nm)
    self.assertFalse(self.toggle._checked)

    self.tap()
    self.until(lambda: nm.autoconnect)
    self.assertGreater(nm.priority, 0)  # a saved Wi-Fi has 0
    self.assertEqual(nm.password, "my own password")

  def test_it_is_still_on_after_a_restart_and_can_be_turned_off(self):
    nm = FakeNetworkManager("my own password")
    self.open_page(nm)
    self.tap()
    self.until(lambda: nm.autoconnect)

    self.open_page(nm)
    self.until(lambda: self.toggle._checked)

    self.tap()
    self.until(lambda: not nm.autoconnect)
    self.assertFalse(self.toggle._checked)

  def test_the_public_default_password_has_to_go_first(self):
    nm = FakeNetworkManager("swagswagcomma")
    self.open_page(nm)

    self.tap()
    self.layout._update_state()
    self.assertFalse(self.toggle._checked)
    for wrong in ("swagswagcomma", "short", "x" * 64):
      self.assertFalse(self.type(wrong), wrong)
    self.assertFalse(nm.autoconnect)

    self.assertTrue(self.type("my own password"))
    self.until(lambda: nm.autoconnect)
    self.assertEqual(nm.password, "my own password")
    self.until(lambda: self.toggle._checked)

  def test_the_toggle_goes_back_when_networkmanager_refuses(self):
    nm = FakeNetworkManager("my own password")
    self.open_page(nm)
    nm.updates_to_refuse = 1
    self.tap()
    self.until(lambda: not self.toggle._checked)
    self.assertFalse(nm.autoconnect)

  def test_it_stays_off_when_the_new_password_is_not_saved(self):
    nm = FakeNetworkManager("swagswagcomma")
    self.open_page(nm)
    nm.updates_to_refuse = 1
    self.tap()
    self.assertTrue(self.type("my own password"))
    self.until(lambda: not self.toggle._checked)
    self.assertEqual((nm.password, nm.autoconnect), ("swagswagcomma", False))

  def test_the_default_password_cannot_come_back_while_it_is_on(self):
    nm = FakeNetworkManager("my own password")
    self.open_page(nm)
    password_button = next(b for b in self.layout._scroller.items if getattr(b, "text", "") == "tethering password")

    self.tap()
    self.until(lambda: nm.autoconnect)
    password_button._click_callback()
    self.assertFalse(self.type("swagswagcomma"))
    self.assertTrue(self.type("another password"))
    self.until(lambda: nm.password == "another password")
    self.assertTrue(nm.autoconnect)

  def test_hidden_on_full_prime_unless_it_was_left_on(self):
    self.open_page(FakeNetworkManager("my own password"))
    self.assertTrue(self.toggle.is_visible)
    with patch.object(self.ui_state.prime_state, "is_full_prime", return_value=True):
      self.layout._update_state()
      self.assertFalse(self.toggle.is_visible)
    self.tap()
    with patch.object(self.ui_state.prime_state, "is_full_prime", return_value=True):
      self.layout._update_state()
      self.assertTrue(self.toggle.is_visible)

  def test_a_running_hotspot_restarts_with_the_new_password(self):
    """NetworkManager gives up on starting a profile that changes before it has read the password."""
    nm = FakeNetworkManager("swagswagcomma", running=True)
    self.open_page(nm)
    self.tap()
    self.assertTrue(self.type("my own password"))
    self.until(lambda: nm.autoconnect and nm.activated == nm.profile)
    self.assertEqual(nm.password, "my own password")

  def test_it_waits_while_the_hotspot_starts(self):
    self.open_page(FakeNetworkManager("my own password"))
    self.layout._update_state()
    self.layout._tethering_toggle_btn._handle_mouse_release(rl.Vector2(0, 0))
    self.until(lambda: not self.toggle.enabled)
