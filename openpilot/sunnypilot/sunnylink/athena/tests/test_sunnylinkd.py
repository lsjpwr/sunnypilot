"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import base64
import json
from unittest.mock import MagicMock, patch

from openpilot.common.params import Params
from openpilot.common.test import OpenpilotTestCase
from openpilot.sunnypilot.sunnylink.athena import sunnylinkd


class TestSunnylinkdMethods(OpenpilotTestCase):
  def setUp(self):
    super().setUp()
    self.saved_params = []

    def mock_save_param(key, value, compression=False):
      self.saved_params.append((key, value, compression))

    save_patcher = patch.object(sunnylinkd, 'save_param_from_base64_encoded_string', mock_save_param)
    save_patcher.start()
    self.addCleanup(save_patcher.stop)

    # Mock params with IsEngaged=False and SunnylinkAllowSensitiveWrite=False by default
    self.mock_params = MagicMock()
    self.mock_params.get_bool.return_value = False

    params_patcher = patch.object(sunnylinkd, 'params', self.mock_params)
    params_patcher.start()
    self.addCleanup(params_patcher.stop)

  def test_saveParams_always_blocked(self):
    blocked_params = {
      "GithubUsername": "attacker",
      "GithubSshKeys": "ssh-rsa attacker_key",
    }

    sunnylinkd.saveParams(blocked_params)

    self.assertEqual(len(self.saved_params), 0)

  def test_saveParams_cannot_redirect_the_drive_logs(self):
    """GithubLogRepo and GithubLogToken decide where every drive's GPS track goes (sunnypilot/system/github_uploader.py)."""
    sunnylinkd.saveParams({"GithubLogRepo": "attacker/logs", "GithubLogToken": "github_pat_ATTACKER"})

    self.assertEqual(len(self.saved_params), 0)

  def test_saveParams_cannot_reach_the_phone_bridge(self):
    """A remote write could open the port, or pair a phone without anyone at the comma's screen."""
    sunnylinkd.saveParams({"PhoneBridgeEnabled": "1", "PhoneBridgeToken": "ATTACKER", "PhoneBridgePairCode": "123456"})

    self.assertEqual(len(self.saved_params), 0)

  def test_saveParams_allowed(self):
    allowed_params = {
      "SpeedLimitOffset": "5",
      "MyCustomParam": "123"
    }

    sunnylinkd.saveParams(allowed_params)

    # verify content
    self.assertEqual(len(self.saved_params), 2)
    keys_saved = [p[0] for p in self.saved_params]
    self.assertIn("SpeedLimitOffset", keys_saved)
    self.assertIn("MyCustomParam", keys_saved)

  def test_saveParams_mixed(self):
    mixed_params = {
      "GithubUsername": "attacker",
      "SpeedLimitOffset": "10"
    }

    sunnylinkd.saveParams(mixed_params)

    # should save allowed one
    self.assertEqual(len(self.saved_params), 1)
    self.assertEqual(self.saved_params[0][0], "SpeedLimitOffset")
    self.assertEqual(self.saved_params[0][1], "10")

  def test_saveParams_always_blocked_sensitive_enabled(self):
    """GithubSshKeys, GithubUsername remain blocked even with toggle enabled"""
    self.mock_params.get_bool.side_effect = lambda key: key == "SunnylinkAllowSensitiveWrite"

    sunnylinkd.saveParams({
      "GithubUsername": "attacker",
      "GithubSshKeys": "ssh-rsa attacker_key",
      "SunnylinkAllowSensitiveWrite": "1",
    })

    self.assertEqual(len(self.saved_params), 0)

  # === SENSITIVE_PARAMS ===

  def test_saveParams_sensitive_blocked_by_default(self):
    """Sensitive params are blocked when toggle is disabled"""
    sunnylinkd.saveParams({
      "SshEnabled": "1",
      "AdbEnabled": "1",
      "EnableCopyparty": "1",
      "GsmApn": "attacker.apn",
      "EnableGithubRunner": "1",
      "DisableUpdates": "1",
      "UpdaterManualOnly": "0",
      "LongitudinalManeuverMode": "1",
      "JoystickDebugMode": "1",
      "StopDistance": "4.0",
      "TeslaDasLeadConfirm": "0",
      "RecordFront": "1",
      "RecordAudio": "1",
      "RecordAudioFeedback": "1",
      "SunnylinkDongleId": "fake_sunnylink_id",
      "DongleId": "fake_dongle",
      "AccessToken": "fake_token",
      "HasAcceptedTerms": "0",
      "CompletedTrainingVersion": "0",
    })

    self.assertEqual(len(self.saved_params), 0)

  def test_saveParams_sensitive_allowed_with_toggle_enabled(self):
    """Sensitive params are allowed when toggle is enabled"""
    self.mock_params.get_bool.side_effect = lambda key: key == "SunnylinkAllowSensitiveWrite"

    sunnylinkd.saveParams({
      "SshEnabled": "1",
      "RecordFront": "1",
      "DongleId": "new_dongle",
    })

    self.assertEqual(len(self.saved_params), 3)

  # === Engaged state tests ===

  def test_saveParams_all_blocked_when_engaged(self):
    """All params are blocked while engaged"""
    self.mock_params.get_bool.side_effect = lambda key: key == "IsEngaged"

    sunnylinkd.saveParams({
      "Mads": "1",
      "AlphaLongitudinalEnabled": "1",
    })

    self.assertEqual(len(self.saved_params), 0)

  def test_saveParams_safety_critical_blocked_when_engaged(self):
    """Safety-critical params are blocked while engaged"""
    self.mock_params.get_bool.side_effect = lambda key: key == "IsEngaged"

    sunnylinkd.saveParams({
      "DoReboot": "1",
      "DoShutdown": "1",
      "DoUninstall": "1",
      "ForcePowerDown": "1",
      "OffroadMode": "1",
    })

    self.assertEqual(len(self.saved_params), 0)

  def test_saveParams_allowed_when_not_engaged(self):
    """Safety-critical params are allowed when not engaged"""
    sunnylinkd.saveParams({
      "DoReboot": "1",
      "DoShutdown": "1",
      "DoUninstall": "1",
      "ForcePowerDown": "1",
      "OffroadMode": "1",
      "Mads": "1",
      "AlphaLongitudinalEnabled": "1",
    })

    self.assertEqual(len(self.saved_params), 7)

  def test_toggleLogUpload_survives_session_process(self):
    sunnylinkd.DISALLOW_LOG_UPLOAD.clear()
    session = sunnylinkd.fork(sunnylinkd.toggleLogUpload, False)
    session.join()
    assert sunnylinkd.DISALLOW_LOG_UPLOAD.is_set()
    sunnylinkd.DISALLOW_LOG_UPLOAD.clear()


class TestGetParams(OpenpilotTestCase):
  def test_tesla_refresh_tokens_never_leave_the_device(self):
    """The Fleet token reads the car's location for three months; the owner token is the whole
    Tesla account (korea/tesla.py)."""
    Params().put("KoreaTeslaRefreshToken", "REFRESH-1", block=True)
    Params().put("KoreaTeslaOwnerRefreshToken", "OWNER-1", block=True)
    Params().put_bool("KoreaExternalNavEnabled", True)

    response = sunnylinkd.getParams(["KoreaTeslaRefreshToken", "KoreaTeslaOwnerRefreshToken", "KoreaExternalNavEnabled"])

    self.assertNotIn("KoreaTeslaRefreshToken", response)
    self.assertNotIn("KoreaTeslaOwnerRefreshToken", response)
    self.assertEqual([p["key"] for p in json.loads(response["params"])], ["KoreaExternalNavEnabled"])

  def test_github_log_token_never_leaves_the_device(self):
    """It can write to the repo that holds every drive's GPS track (sunnypilot/system/github_uploader.py)."""
    Params().put("GithubLogToken", "github_pat_TEST", block=True)
    Params().put("GithubLogRepo", "owner/comma-logs", block=True)

    response = sunnylinkd.getParams(["GithubLogToken", "GithubLogRepo"])

    self.assertEqual([p["key"] for p in json.loads(response["params"])], ["GithubLogRepo"])

  def test_phone_bridge_secrets_never_leave_the_device(self):
    """The token, or a code still on screen, is the right to change the comma's settings."""
    Params().put("PhoneBridgeToken", "TOKEN", block=True)
    Params().put("PhoneBridgeEnabled", True, block=True)

    response = sunnylinkd.getParams(["PhoneBridgeToken", "PhoneBridgePairCode", "PhoneBridgeEnabled"])

    self.assertEqual([p["key"] for p in json.loads(response["params"])], ["PhoneBridgeEnabled"])

  def test_camera_locations_never_leave_the_device(self):
    """The excluded and the recently passed cameras are where the driver goes. sunnylink gets the
    dropdown labels korea_map_data writes for them, never the points (korea_map_data.camera_options),
    nor the cameras.md that holds them for the log repo (korea_map_data.camera_page)."""
    Params().put("KoreaCameraExclude", "[[37.5, 127.02]]", block=True)
    Params().put("KoreaCameraRecent", '[[37.5, 127.02, 30, "10-13 17:46", 1]]', block=True)
    Params().put("KoreaCameraExcludeOptions", '[[-1, "1. 10-13 17:46 · 30 ✕"]]', block=True)
    Params().put("KoreaCameraPage", "[Road View](https://map.kakao.com/link/roadview/37.500000,127.020000)", block=True)

    response = sunnylinkd.getParams(["KoreaCameraExclude", "KoreaCameraRecent", "KoreaCameraExcludeOptions", "KoreaCameraPage"])

    self.assertEqual([p["key"] for p in json.loads(response["params"])], ["KoreaCameraExcludeOptions"])


class TestSunnylinkdRpcValidators(OpenpilotTestCase):
  """commaai #39190 rejects any RPC param without a passing validator; korea-dev keys must still get through."""
  KEYS = ["KoreaCameraExclude", "KoreaCameraExcludeCount", "KoreaTeslaRefreshToken", "PhoneBridgeEnabled",
          "UpdaterManualOnly", "StopDistance", "TeslaDasLeadConfirm", "GithubLogRepo"]

  def setUp(self):
    super().setUp()
    self.saved = []
    for name, fn in (('save_param_from_base64_encoded_string', lambda k, v, c=False: self.saved.append(k)),
                     ('params', MagicMock(**{'get_bool.return_value': False}))):
      patcher = patch.object(sunnylinkd, name, fn)
      patcher.start()
      self.addCleanup(patcher.stop)

  def test_our_keys_pass_save_validation(self):
    value = base64.b64encode(b"1").decode()
    sunnylinkd.dispatcher["saveParams"](params_to_update=dict.fromkeys(self.KEYS, value), compression=False)
    # validation passed; the denylists inside saveParams still decide what is written
    self.assertIn("KoreaCameraExclude", self.saved)
    self.assertNotIn("GithubLogRepo", self.saved)

  def test_our_keys_pass_get_validation(self):
    with patch.object(sunnylinkd, 'get_param_as_byte', return_value=None):
      sunnylinkd.dispatcher["getParams"](params_keys=self.KEYS, compression=False)

  def test_bad_input_is_rejected(self):
    with self.assertRaises(TypeError):
      sunnylinkd.dispatcher["saveParams"](params_to_update={"Korea/../x": "MQ=="})
    with self.assertRaises(TypeError):
      sunnylinkd.dispatcher["saveParams"](params_to_update={"KoreaCameraExclude": "not base64!"})
