import unittest
from unittest.mock import patch

from opendbc.car.tesla.interface import CarInterface
from opendbc.car.tesla.values import CAR
from opendbc.car.interfaces import ACCEL_MIN, ACCEL_MAX
from openpilot.cereal import log, messaging
from openpilot.common.params import Params
from openpilot.common.realtime import DT_CTRL, DT_MDL
from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.car.cruise import V_CRUISE_UNSET
from openpilot.selfdrive.controls.lib.accel_boost import get_accel_boost
from openpilot.selfdrive.controls.lib.longcontrol import LongControl, LongCtrlState
from openpilot.selfdrive.controls.lib.longitudinal_planner import LongitudinalPlanner
from openpilot.selfdrive.modeld.constants import ModelConstants
from openpilot.sunnypilot.selfdrive.controls.lib.accel_boost import ACCEL_BOOST_BUILD


class TestLongitudinalSmoothing(OpenpilotTestCase):
  def _planner_and_sm(self, speed_kph, vision_enabled, desired_acceleration):
    params = Params()
    params.put_bool("SmartCruiseControlVision", vision_enabled, block=True)

    CP = CarInterface.get_non_essential_params(CAR.TESLA_MODEL_Y)
    CP_SP = CarInterface.get_non_essential_params_sp(CP, CAR.TESLA_MODEL_Y)
    CP.openpilotLongitudinalControl = True
    v_ego = speed_kph / 3.6
    planner = LongitudinalPlanner(CP, CP_SP, init_v=v_ego)

    services = ("carControl", "carState", "carStateSP", "controlsState", "selfdriveState", "vehicleParameters",
                "modelV2", "radarState", "liveMapDataSP", "gpsLocation", "gpsLocationExternal")
    sm = {service: getattr(messaging.new_message(service), service) for service in services}
    sm["carControl"].enabled = True
    sm["carState"].vEgo = v_ego
    sm["carState"].vCruise = sm["carState"].vCruiseCluster = 100.0
    sm["carStateSP"].speedLimit = 100.0 / 3.6
    sm["controlsState"].longControlState = "pid"
    sm["selfdriveState"].enabled = True
    sm["selfdriveState"].personality = "standard"
    sm["radarState"].leadOne.present = False
    sm["radarState"].leadTwo.present = False
    for lead in sm["modelV2"].init("leadsV3", len(ModelConstants.LEAD_T_OFFSETS)):
      lead.a = [0.0] * len(ModelConstants.LEAD_T_IDXS)
    sm["modelV2"].velocity.x = [v_ego] * 33
    sm["modelV2"].orientationRate.z = [1.0 / v_ego] * 33
    sm["modelV2"].action.desiredAcceleration = desired_acceleration
    sm["modelV2"].meta.disengagePredictions.gasPressProbs = [1.0, 1.0]
    return planner, sm

  def test_vision_turn_engagement_brakes_gradually_without_a_lead(self):
    planner, sm = self._planner_and_sm(60.0, True, 3.5)
    for _ in range(3):
      planner.update(sm)
    targets = [float(planner.output_a_target)]
    self.assertGreater(targets[0], 0.0)
    self.assertFalse(planner.output_should_stop)

    sm["modelV2"].orientationRate.z = [2.5 / sm["carState"].vEgo] * 33
    for _ in range(20):
      planner.update(sm)
      targets.append(float(planner.output_a_target))
      self.assertFalse(planner.output_should_stop)

    self.assertLess(targets[-1], -0.1, "Vision turn control must still brake within one second")
    # Cruise allows about 1.02 m/s^3 at 60 km/h; 1.05 leaves a small numerical margin.
    for cycle, (previous, current) in enumerate(zip(targets, targets[1:], strict=False), start=1):
      self.assertLessEqual(abs(current - previous), 1.05 * DT_MDL,
                           f"Vision-only acceleration jumped {previous:.6f} -> {current:.6f} m/s^2 on cycle {cycle}")

  def test_planner_reset_clears_accel_boost_sp(self):
    Params().put_bool("AccelBoostSP", True, block=True)
    planner, sm = self._planner_and_sm(60.0, False, 0.5)
    sm["modelV2"].meta.disengagePredictions.brakePressProbs = [0.0, 0.0]
    for _ in range(40):
      planner.update(sm)
    self.assertGreater(planner.accel_boost_sp.boost, 0.1)

    # a gas override turns longControlState off while selfdriveState stays enabled
    sm["controlsState"].longControlState = "off"
    planner.update(sm)
    self.assertLessEqual(planner.accel_boost_sp.boost, ACCEL_BOOST_BUILD * DT_MDL + 1e-9,
                         "the boost must ramp back in after an override, not return at full strength")

  def test_stronger_e2e_braking_applies_immediately_during_recovery(self):
    planner, sm = self._planner_and_sm(90.0, False, 3.5)
    for _ in range(3):
      planner.update(sm)
    sm["modelV2"].action.desiredAcceleration = -0.8
    planner.update(sm)
    self.assertAlmostEqual(planner.output_a_target, -0.8, places=6)

    sm["modelV2"].action.desiredAcceleration = 3.5
    for _ in range(3):
      planner.update(sm)
    self.assertGreater(planner.output_a_target, -0.8)
    self.assertFalse(planner.output_should_stop)

    sm["modelV2"].action.desiredAcceleration = -2.5
    planner.update(sm)
    self.assertAlmostEqual(planner.output_a_target, -2.5, places=6, msg="Stronger E2E braking must bypass comfort smoothing")
    self.assertFalse(planner.output_should_stop)

  def test_lead_slowdown_bypasses_vision_comfort_smoothing(self):
    for lead_name in ("leadOne", "leadTwo"):
      with self.subTest(lead=lead_name):
        planner, sm = self._planner_and_sm(60.0, True, 3.5)
        for _ in range(3):
          planner.update(sm)
        sm["modelV2"].orientationRate.z = [2.5 / sm["carState"].vEgo] * 33
        planner.update(sm)
        previous = float(planner.output_a_target)
        self.assertGreater(previous, 0.0)

        lead = getattr(sm["radarState"], lead_name)
        lead.present = True
        lead.dRel = 20.0
        lead.vLead = 0.0
        lead.aLeadK = -2.0
        lead.aLeadTau = 1.5
        lead.modelProb = 1.0
        planner.update(sm)
        self.assertLess(planner.output_a_target, previous - 0.1, "Lead braking must exceed the comfort step on the same tick")
        self.assertLess(planner.output_a_target, 0.0)

  def test_accel_boost_applies_only_one_implementation(self):
    planner, sm = self._planner_and_sm(60.0, False, -0.4)
    sm["selfdriveState"].personality = "aggressive"
    with patch.object(planner.accel_boost_sp, "update_params"), \
         patch.object(planner.accel_boost_sp, "update", return_value=-0.35) as boost_sp, \
         patch.object(planner.accel_boost, "update", return_value=-0.3) as boost:
      planner.accel_boost_sp.enabled = False
      planner.update(sm)
      self.assertAlmostEqual(planner.output_a_target, -0.3, places=6)
      boost_sp.assert_not_called()

      planner.accel_boost_sp.enabled = True
      planner.update(sm)
      self.assertAlmostEqual(boost_sp.call_args.args[1], -0.4, places=6)
      self.assertAlmostEqual(planner.output_a_target, -0.35, places=6)
      self.assertEqual(boost.call_count, 2)  # commaai's filters keep running while AccelBoostSP drives

  def test_commaai_boost_ramps_back_in_after_an_scc_slowdown(self):
    planner, sm = self._planner_and_sm(60.0, False, 0.5)
    v_ego = sm["carState"].vEgo
    sm["modelV2"].orientationRate.z = [0.01] * 33  # nearly straight: no curve offset to close the boost's gate
    sm["modelV2"].position.t = ModelConstants.T_IDXS
    sm["modelV2"].position.x = [(v_ego + 2.) * t for t in ModelConstants.T_IDXS]  # the plan runs ahead: gate open
    scc_update = planner.scc.update

    def scc_map_active(*args, **kwargs):
      scc_update(*args, **kwargs)
      planner.scc.map.is_active = True

    bias, _ = get_accel_boost(log.LongitudinalPersonality.standard)
    with patch.object(planner.accel_boost_sp, "update_params"):
      planner.accel_boost_sp.enabled = False
      with patch.object(planner.scc, "update", scc_map_active):
        for _ in range(100):
          planner.update(sm)
      planner.update(sm)  # SCC lets go
      self.assertLess(planner.accel_boost.bias_filter.x, 0.2 * bias)
      for _ in range(100):
        planner.update(sm)
      self.assertAlmostEqual(planner.accel_boost.bias_filter.x, bias, delta=0.01)

  def test_low_speed_e2e_exit_releases_stop_and_returns_to_pid(self):
    planner, sm = self._planner_and_sm(0.36, False, 3.5)
    CP_SP = CarInterface.get_non_essential_params_sp(planner.CP, CAR.TESLA_MODEL_Y)
    controller = LongControl(planner.CP, CP_SP)
    for _ in range(3):
      planner.update(sm)
    self.assertFalse(planner.output_should_stop)
    sm["modelV2"].action.desiredAcceleration = -0.8
    sm["modelV2"].action.shouldStop = True
    planner.update(sm)
    self.assertTrue(planner.output_should_stop, "The model stop request must propagate on the same tick")
    controller.update(True, sm["carState"], planner.output_a_target, planner.output_should_stop, (ACCEL_MIN, ACCEL_MAX))
    self.assertEqual(controller.long_control_state, LongCtrlState.stopping)

    sm["modelV2"].action.desiredAcceleration = 3.5
    sm["modelV2"].action.shouldStop = False
    for cycle in range(round(1.0 / DT_MDL)):
      planner.update(sm)
      for _ in range(round(DT_MDL / DT_CTRL)):
        controller.update(True, sm["carState"], planner.output_a_target, planner.output_should_stop, (ACCEL_MIN, ACCEL_MAX))
      sm["controlsState"].longControlState = controller.long_control_state
      if (cycle + 1) * DT_MDL >= 0.6:
        self.assertFalse(planner.output_should_stop, "Low-speed stop must release within 0.6 seconds of E2E exit")
    self.assertEqual(controller.long_control_state, LongCtrlState.pid, "LongControl must return to PID within one second")

  def test_reset_discards_negative_acceleration_history(self):
    for reset in ("off", "unset_cruise"):
      with self.subTest(reset=reset):
        planner, sm = self._planner_and_sm(0.36, False, -0.8)
        planner.update(sm)
        self.assertLess(planner.output_a_target, 0.0)
        self.assertTrue(planner.output_should_stop)

        sm["modelV2"].action.desiredAcceleration = 3.5
        sm["modelV2"].action.shouldStop = False
        sm["carState"].aEgo = 0.2
        if reset == "off":
          sm["controlsState"].longControlState = "off"
        else:
          sm["carState"].vCruise = V_CRUISE_UNSET
        planner.update(sm)
        self.assertGreater(planner.output_a_target, 0.0, "Reset must use measured acceleration instead of stale braking")
        self.assertFalse(planner.output_should_stop)


if __name__ == "__main__":
  unittest.main()
