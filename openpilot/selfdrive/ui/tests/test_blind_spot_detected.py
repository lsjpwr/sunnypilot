"""
The mici HUD hides the steering wheel while a blind spot icon is up (korea-dev). The 2026-11-29 merge took
upstream's removal of BlindSpotIndicators.detected and kept the HUD's call to it, so the UI crashed every frame.
"""
from types import SimpleNamespace
from unittest.mock import patch

from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.ui.sunnypilot.mici.onroad.hud_renderer import HudRendererSP
from openpilot.selfdrive.ui.sunnypilot.onroad.blind_spot_indicators import BlindSpotIndicators

UI_STATE = "openpilot.selfdrive.ui.sunnypilot.onroad.blind_spot_indicators.ui_state"


def indicators(left: float, right: float) -> BlindSpotIndicators:
  bsi = BlindSpotIndicators.__new__(BlindSpotIndicators)  # skips the textures, so no display is needed
  bsi._blind_spot_left_alpha_filter = FirstOrderFilter(left, 0.15, 0.05)
  bsi._blind_spot_right_alpha_filter = FirstOrderFilter(right, 0.15, 0.05)
  return bsi


class TestBlindSpotDetected(OpenpilotTestCase):
  def test_hud_reads_the_indicators(self):
    cases = ((True, 1.0, 0.0, True), (True, 0.0, 1.0, True), (True, 0.0, 0.0, False), (False, 1.0, 1.0, False))
    for blindspot, left, right, expected in cases:
      with patch(UI_STATE, SimpleNamespace(blindspot=blindspot)):
        hud = SimpleNamespace(blind_spot_indicators=indicators(left, right))
        self.assertEqual(HudRendererSP._has_blind_spot_detected(hud), expected)
