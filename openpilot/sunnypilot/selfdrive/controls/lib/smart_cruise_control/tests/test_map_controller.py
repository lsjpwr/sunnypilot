"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import json
import math
import platform


from openpilot.cereal import custom
from openpilot.common.constants import CV
from openpilot.common.params import Params
from openpilot.common.realtime import DT_MDL
from openpilot.selfdrive.car.cruise import V_CRUISE_UNSET
from openpilot.sunnypilot.mapd import MapSource
from openpilot.sunnypilot.mapd.korea.db import BUMP_MAX_DISTANCE_M, CAMERA_KIND_PARAMS, CAMERA_MAX_DISTANCE_M
from openpilot.sunnypilot.mapd.korea.route import CURVE_HORIZON_M, MIN_V_MS
from openpilot.sunnypilot.mapd.live_map_data.korea_map_data import BUMP_SPEED_RANGE, CAMERA_MARGIN_M
from openpilot.sunnypilot.selfdrive.controls.lib.smart_cruise_control.map_controller import POSITION_CARRY_MAX_S, R, SLOWDOWN_DECEL, \
                                                                                     TARGET_OFFSET, SmartCruiseControlMap
from openpilot.common.test import OpenpilotTestCase

MapState = VisionState = custom.LongitudinalPlanSP.SmartCruiseControl.MapState


def kph(v):
  return v * CV.KPH_TO_MS


def ramp(distance_m, velocity, decel=SLOWDOWN_DECEL):
  """The speed allowed distance_m before a point so that decel still reaches velocity TARGET_OFFSET s early."""
  return math.sqrt(velocity ** 2 + 2. * decel * max(distance_m - velocity * TARGET_OFFSET, 0.))


class TestSmartCruiseControlMap(OpenpilotTestCase):

  def setup_method(self):
    self.params = Params()
    self.mem_params = Params("/dev/shm/params") if platform.system() != "Darwin" else self.params
    self.reset_params()
    self.scc_m = SmartCruiseControlMap()

  def reset_params(self):
    self.params.put_bool("SmartCruiseControlMap", True, block=True)
    # korea_map_data also populates LastGPSPosition/MapTargetVelocities now (for the speed
    # bump path), so this is no longer the only writer -- but it's still the one this file's
    # assertions are written against, so pin MapDataSource to osm to exercise that scenario.
    # MapDataSource defaults to korea (see params_keys.h), which would otherwise leave
    # .enabled False despite the toggle above.
    self.params.put("MapDataSource", int(MapSource.osm), block=True)

    # TODO-SP: mock data from gpsLocation
    self.params.put("LastGPSPosition", b"{}", block=True)
    self.params.put("MapTargetVelocities", "{}", block=True)

  # Every Korea toggle that feeds SCC-Map. On a device the camera kinds are on by default
  # (params_keys.h, written by manager_init at boot), so a test that wants the Korea branch
  # off turns them all off rather than trusting this test's empty params.
  KOREA_TOGGLES = ("KoreaSpeedBumpEnabled", "KoreaExternalNavEnabled", *CAMERA_KIND_PARAMS.values())

  def korea_toggles_off(self):
    for key in self.KOREA_TOGGLES:
      self.params.put_bool(key, False, block=True)

  def test_initial_state(self):
    assert self.scc_m.state == VisionState.disabled
    assert not self.scc_m.is_active
    assert self.scc_m.output_v_target == V_CRUISE_UNSET
    assert self.scc_m.output_a_target == 0.

  def test_system_disabled(self):
    self.params.put_bool("SmartCruiseControlMap", False, block=True)
    self.scc_m.enabled = self.params.get_bool("SmartCruiseControlMap")

    for _ in range(int(10. / DT_MDL)):
      self.scc_m.update(True, False, 0., 0., 0.)
    assert self.scc_m.state == VisionState.disabled
    assert not self.scc_m.is_active

  def test_korea_mode_disables_map_even_with_toggle_on(self):
    """SmartCruiseControlMap must stay disabled outside OSM mode, even with the toggle itself
    on: this test's reset_params() only writes LastGPSPosition/MapTargetVelocities for the
    OSM scenario it sets up, so in korea mode (as switched to below) they're a frozen
    snapshot from whenever OSM last ran (or never, on a device that has only ever used korea
    mode) -- not a live GPS position. Regression test for computing a slowdown target from a
    stale, non-advancing position after a source switch."""
    self.params.put("MapDataSource", int(MapSource.korea), block=True)
    self.korea_toggles_off()
    scc_m = SmartCruiseControlMap()
    assert not scc_m.enabled

    for _ in range(int(10. / DT_MDL)):
      scc_m.update(True, False, 0., 0., 0.)
    assert scc_m.state == VisionState.disabled
    assert not scc_m.is_active

    # Switching back to osm re-enables it without having to re-toggle -- the controller
    # preserves the user's SmartCruiseControlMap preference rather than clearing it on a
    # source switch. update_params() re-reads the source periodically (not just __init__),
    # so drive enough frames for that periodic refresh to land.
    self.params.put("MapDataSource", int(MapSource.osm), block=True)
    for _ in range(int(10. / DT_MDL)):
      scc_m.update(True, False, 0., 0., 0.)
    assert scc_m.enabled
    assert scc_m.state == VisionState.enabled

  def test_korea_source_is_gated_on_the_bump_toggle_not_the_osm_toggle(self):
    self.params.put("MapDataSource", int(MapSource.korea), block=True)
    self.korea_toggles_off()
    controller = SmartCruiseControlMap()
    self.assertFalse(controller._get_enabled())

    self.params.put_bool("KoreaSpeedBumpEnabled", True, block=True)
    controller = SmartCruiseControlMap()
    self.assertTrue(controller._get_enabled())

  def test_korea_source_is_also_gated_on_the_external_nav_toggle(self):
    """Curve targets (korea_map_data.py) need the phone app's route line, and KoreaExternalNavEnabled
    is what lets it in -- so the state machine must not stay off just because the unrelated
    speed-bump toggle is off."""
    self.params.put("MapDataSource", int(MapSource.korea), block=True)
    self.korea_toggles_off()
    controller = SmartCruiseControlMap()
    self.assertFalse(controller._get_enabled())

    self.params.put_bool("KoreaExternalNavEnabled", True, block=True)
    controller = SmartCruiseControlMap()
    self.assertTrue(controller._get_enabled())

  def test_korea_source_is_also_gated_on_each_camera_kind_toggle(self):
    """korea_map_data publishes a camera point while any kind is on; the controller must not
    stay off just because the bump and nav toggles are."""
    self.params.put("MapDataSource", int(MapSource.korea), block=True)
    for key in CAMERA_KIND_PARAMS.values():
      with self.subTest(key=key):
        self.korea_toggles_off()
        self.assertFalse(SmartCruiseControlMap()._get_enabled())
        self.params.put_bool(key, True, block=True)
        self.assertTrue(SmartCruiseControlMap()._get_enabled())

  def test_korea_bump_toggle_does_not_leak_into_the_osm_source(self):
    self.params.put("MapDataSource", int(MapSource.osm), block=True)
    self.params.put_bool("SmartCruiseControlMap", False, block=True)
    self.params.put_bool("KoreaSpeedBumpEnabled", True, block=True)
    controller = SmartCruiseControlMap()
    self.assertFalse(controller._get_enabled())

  def test_disabled(self):
    for _ in range(int(10. / DT_MDL)):
      self.scc_m.update(False, False, 0., 0., 0.)
    assert self.scc_m.state == VisionState.disabled

  def test_transition_disabled_to_enabled(self):
    for _ in range(int(10. / DT_MDL)):
      self.scc_m.update(True, False, 0., 0., 0.)
    assert self.scc_m.state == VisionState.enabled

  def put_point(self, distance_m, velocity, car_m=0., bearing=None):
    """One point (camera, bump or curve) distance_m ahead of a car car_m east of 0, 0. A bearing is the car's
    heading, written with its position as mapd does (90: east, at the point)."""
    def lon(m):
      return (m / R) * (180.0 / math.pi)
    point = {"latitude": 0.0, "longitude": lon(car_m + distance_m), "velocity": velocity}
    position = {"latitude": 0.0, "longitude": lon(car_m)}
    if bearing is not None:
      position["bearing"] = bearing
    self.mem_params.put("LastGPSPosition", json.dumps(position).encode(), block=True)
    self.mem_params.put("MapTargetVelocities", json.dumps([point]), block=True)

  def run_at(self, v_ego_kph, v_cruise_kph):
    for _ in range(2):  # disabled -> enabled -> turning
      self.scc_m.update(True, False, kph(v_ego_kph), 0., kph(v_cruise_kph))

  def test_a_point_ahead_brings_the_target_down_along_the_decel(self):
    self.put_point(300., kph(80))
    self.run_at(110, 125)
    assert self.scc_m.is_active
    self.assertAlmostEqual(self.scc_m.output_v_target, ramp(300., kph(80)), places=3)

  def test_the_target_reaches_the_point_speed_target_offset_before_it(self):
    self.put_point(15., kph(80))  # inside TARGET_OFFSET * 80 km/h (22 m)
    self.run_at(85, 125)
    self.assertAlmostEqual(self.scc_m.output_v_target, kph(80), places=3)

  def test_a_far_point_does_not_slow_the_car(self):
    self.put_point(2000., kph(80))
    self.run_at(110, 125)
    assert self.scc_m.state == MapState.enabled
    assert self.scc_m.output_v_target == V_CRUISE_UNSET

  def test_a_point_above_the_current_speed_caps_the_speed_up(self):
    # 70 km/h after traffic, a 100 km/h camera 100 m ahead: don't run up to 110 and brake for it
    self.put_point(100., kph(100))
    self.run_at(70, 110)
    assert self.scc_m.is_active
    self.assertAlmostEqual(self.scc_m.output_v_target, ramp(100., kph(100)), places=3)

  def test_the_lookaheads_cover_the_slowdown(self):
    # a point has to come into view before its ramp starts, or the target steps down and the planner brakes at its cap
    def needed(v_from, v_to):
      return (v_from ** 2 - v_to ** 2) / (2. * SLOWDOWN_DECEL) + v_to * TARGET_OFFSET
    assert CURVE_HORIZON_M >= needed(kph(125), MIN_V_MS)  # a hairpin off a 125 km/h road
    assert BUMP_MAX_DISTANCE_M >= needed(kph(80), kph(BUMP_SPEED_RANGE[0]))  # the slowest bump setting on an 80 road
    assert CAMERA_MAX_DISTANCE_M >= needed(kph(125), kph(30)) + CAMERA_MARGIN_M  # a 30 zone off a 125 km/h road

  def test_a_camera_limit_over_the_cars_speed_does_not_slow_it(self):
    self.put_point(300., kph(100))
    self.run_at(90, 90)
    assert self.scc_m.state == MapState.enabled

  def test_a_point_with_no_speed_is_ignored(self):
    self.put_point(100., 0.)
    self.run_at(70, 110)
    assert self.scc_m.state == MapState.enabled
    assert self.scc_m.output_v_target == V_CRUISE_UNSET

  def test_the_target_comes_down_every_tick_between_mapds_positions(self):
    # mapd writes the position once a second. Carried on along the bearing written with it, the target falls every
    # tick, not in the 1 s steps the planner braked and released for (2026-10-17/18), and the next position picks
    # up where the carry left off
    tick_m = kph(100) * DT_MDL
    self.put_point(300., kph(80), bearing=90.)
    self.run_at(100, 125)  # the first tick reads the position, the second carries the car on one tick
    for k in range(2, int(1. / DT_MDL) + 1):
      self.scc_m.update(True, False, kph(100), 0., kph(125))
      self.assertAlmostEqual(self.scc_m.output_v_target, ramp(300. - k * tick_m, kph(80)), places=3)
    self.put_point(300. - 21 * tick_m, kph(80), car_m=21 * tick_m, bearing=90.)
    self.scc_m.update(True, False, kph(100), 0., kph(125))
    self.assertAlmostEqual(self.scc_m.output_v_target, ramp(300. - 21 * tick_m, kph(80)), places=3)

  def test_a_point_off_the_heading_closes_in_by_the_cars_way_towards_it(self):
    # heading 60 deg off the point: a tick on, the car is half a tick's travel nearer
    self.put_point(300., kph(80), bearing=30.)
    self.run_at(100, 125)
    self.assertAlmostEqual(self.scc_m.output_v_target, ramp(300. - 0.5 * kph(100) * DT_MDL, kph(80)), places=3)

  def test_a_position_mapd_stopped_writing_is_carried_no_further(self):
    self.put_point(300., kph(80), bearing=90.)
    for _ in range(int(3. / DT_MDL)):
      self.scc_m.update(True, False, kph(100), 0., kph(125))
    self.assertAlmostEqual(self.scc_m.output_v_target, ramp(300. - POSITION_CARRY_MAX_S * kph(100), kph(80)), places=3)

  # TODO-SP: mock data from modelV2 to test other states
