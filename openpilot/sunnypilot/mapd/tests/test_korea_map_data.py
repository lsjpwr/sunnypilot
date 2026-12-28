"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import datetime
import json
import math
import os
import pathlib
import sqlite3
import struct
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import openpilot.cereal.messaging as messaging
from openpilot.common.constants import CV
from openpilot.common.parameterized import parameterized
from openpilot.common.params import Params
from openpilot.common.test import OpenpilotTestCase
from openpilot.sunnypilot.mapd.korea.build_db import (SCHEMA_BUMPS, SCHEMA_CAMERAS, SCHEMA_LINKS, insert_bumps,
                                                      insert_cameras, insert_links, write_db)
from openpilot.sunnypilot.mapd.korea.db import (BUMP_ARCH, BUMP_TRAPEZOID, BUMP_VIRTUAL, CAMERA_KIND_PARAMS, CAMERA_MOBILE,
                                                 CAMERA_SECTION, CAMERA_SECTION_END, CAMERA_SIGNAL, CAMERA_SPEED,
                                                 CAMERA_ZONE, FACING_BOTH, FACING_FRONT, FACING_REAR, FACING_UNKNOWN,
                                                 PHONE_MATCH_M, Bump, Camera, KoreaMapDB, Link)
from openpilot.sunnypilot.mapd.korea.external_source import ExternalNav, PhoneItem, parse_payload
from openpilot.sunnypilot.mapd.korea.tesla import Trip
from openpilot.sunnypilot.mapd.live_map_data.korea_map_data import (CAMERA_RECENT_MAX, KoreaMapData, camera_options,
                                                                    camera_page, kst_clock, parse_camera_recent, phone_camera)
from openpilot.sunnypilot.navd.helpers import Coordinate


class StubExternal:
  def __init__(self, nav):
    self.nav = nav

  def latest(self):
    return self.nav


def make_data(link=None, camera=None, external=None):
  """Build the object without BaseMapData.__init__ so no messaging sockets are needed."""
  data = KoreaMapData.__new__(KoreaMapData)
  data.cameras_path = ""
  data.links_path = ""
  data.bumps_path = ""
  data.db = None
  data.open_failed = False
  data._failed_mtimes = ()
  data.external = external
  data.route_source = None
  data.tesla = None
  data.params = StubMemParams()
  data.params.values["KoreaRouteCurveEnabled"] = True  # on by default, like params_keys.h
  data._last_written_destination = None
  data.route = []
  data.curve_points = []
  data.link = link
  data.camera = camera
  data.slowdown_cameras = []
  data._camera_anchors = {}
  data.bump = None
  data.mem_params = StubMemParams()
  data.bump_enabled = False
  data.bump_target = 25 * CV.KPH_TO_MS
  data.camera_kinds = frozenset(CAMERA_KIND_PARAMS)
  data.camera_exclude = ()
  data._camera_exclude_raw = None
  data.camera_recent = []
  data._slowdown_last = None
  data._pass_hold = None
  data.camera_pass_hold = 60
  data.localizer_valid = True
  data.section = None
  data._section_prev = None
  data._section_passed = None
  data._from_phone = None
  data._along = None
  data._carrying = False
  return data


class StubMemParams:
  """Doubles as both self.params and self.mem_params: both are plain key/value stores in
  the real Params, and put_calls lets a test count writes without monkeypatching put()."""

  def __init__(self):
    self.values: dict = {}
    self.put_calls = 0

  def put(self, key, value, block=False):
    self.values[key] = value
    self.put_calls += 1

  def get(self, key, block=False, return_default=False):
    return self.values.get(key)

  def get_bool(self, key, block=False):
    return bool(self.values.get(key))

  def remove(self, key):
    self.values.pop(key, None)


def make_bump_data(bump=None, enabled=True, position=None, localizer_valid=True, camera=None):
  """A KoreaMapData wired only far enough to exercise publish_targets."""
  data = KoreaMapData.__new__(KoreaMapData)
  data.mem_params = StubMemParams()
  data.bump = bump
  data.bump_enabled = enabled
  data.bump_target = 25 * CV.KPH_TO_MS
  data.slowdown_cameras = [camera] if camera is not None else []
  data._camera_anchors = {}
  data.camera_pass_hold = 60
  data._pass_hold = None
  data.last_position = position if position is not None else Coordinate(37.5, 127.0)
  data.last_bearing = 45.
  data.localizer_valid = localizer_valid
  data.curve_points = []
  data.section = None
  return data


def location_message():
  """A default gpsLocationSP: no fix.

  That leaves last_position as whatever the test preset, which is what we want -- this
  test is about the reload call, not about the localizer.
  """
  return {'gpsLocationSP': messaging.new_message('gpsLocationSP').gpsLocationSP}


class TestPublishedValues(unittest.TestCase):
  def test_no_data_publishes_zero(self):
    data = make_data()
    self.assertEqual(data.get_current_speed_limit(), 0.)
    self.assertEqual(data.get_next_speed_limit_and_distance(), (0., 0.))
    self.assertEqual(data.get_current_road_name(), "")

  def test_link_speed_limit_is_converted_to_ms(self):
    data = make_data(link=Link(max_spd=60, name="테헤란로"))
    self.assertAlmostEqual(data.get_current_speed_limit(), 60 * CV.KPH_TO_MS, places=9)
    self.assertEqual(data.get_current_road_name(), "테헤란로")

  def test_camera_becomes_the_next_speed_limit(self):
    data = make_data(camera=Camera(lat=37.5029, lon=127.0276, limit_kph=50, distance_m=320., section_m=0,
                                   kind=CAMERA_SPEED))
    limit, distance = data.get_next_speed_limit_and_distance()
    self.assertAlmostEqual(limit, 50 * CV.KPH_TO_MS, places=9)
    self.assertEqual(distance, 320.)

  def test_external_speed_limit_wins_over_the_database(self):
    nav = ExternalNav(speed_limit_kph=40., received_at=time.monotonic())
    data = make_data(link=Link(max_spd=60, name="테헤란로"),
                     camera=Camera(lat=37.5029, lon=127.0276, limit_kph=50, distance_m=320., section_m=0,
                                   kind=CAMERA_SPEED),
                     external=StubExternal(nav))
    self.assertAlmostEqual(data.get_current_speed_limit(), 40 * CV.KPH_TO_MS, places=9)
    self.assertAlmostEqual(data.get_next_speed_limit_and_distance()[0], 50 * CV.KPH_TO_MS, places=9)
    self.assertEqual(data.get_current_road_name(), "테헤란로")

  def test_stale_external_source_falls_back_to_the_database(self):
    data = make_data(link=Link(max_spd=60, name="테헤란로"), external=StubExternal(None))
    self.assertAlmostEqual(data.get_current_speed_limit(), 60 * CV.KPH_TO_MS, places=9)
    self.assertEqual(data.get_current_road_name(), "테헤란로")

  def test_empty_external_fields_fall_back_per_field(self):
    nav = ExternalNav(received_at=time.monotonic())
    data = make_data(link=Link(max_spd=60, name="테헤란로"), external=StubExternal(nav))
    self.assertAlmostEqual(data.get_current_speed_limit(), 60 * CV.KPH_TO_MS, places=9)
    self.assertEqual(data.get_current_road_name(), "테헤란로")


class StubTesla:
  """TeslaDestinationSource stand-in: records want() and guides to `guiding`."""

  def __init__(self, guiding=None):
    self.wanted = []
    self.guiding = guiding

  def want(self, trip):
    self.wanted.append(trip)

  def guides_to(self, point):
    return self.guiding is not None and tuple(point) == self.guiding


class TestUpdateDestination(unittest.TestCase):
  """update_destination() is the only link between the socket/athenad and the route source:
  nothing downstream of NavDestination ever runs if this method gets a branch wrong. Its
  three branches are driven by key presence in nav.raw, not by nav.destination itself --
  see the method's own docstring for why those must be told apart.
  """

  def test_keys_absent_from_raw_leaves_the_param_untouched(self):
    """No destination_lat/lon in this datagram at all: neither written nor removed, whether
    that means untouched or already cleared."""
    data = make_data(external=StubExternal(ExternalNav(raw={"speed_limit_kph": 60})))
    sentinel = {"latitude": 37.5665, "longitude": 126.9780}
    data.params.put("NavDestination", sentinel)
    puts_before = data.params.put_calls

    data.update_destination()

    self.assertEqual(data.params.put_calls, puts_before, "a datagram with no destination keys must not write")
    self.assertEqual(data.params.get("NavDestination"), sentinel)

  def test_keys_present_but_parsed_to_none_removes_the_param(self):
    """0/0 (or an out-of-Korea point) parses to None but the keys are still in raw -- the
    phone's explicit end-of-guidance signal, not a no-op tick."""
    nav = ExternalNav(destination=None, raw={"destination_lat": 0, "destination_lon": 0})
    data = make_data(external=StubExternal(nav))
    data.params.put("NavDestination", {"latitude": 37.5665, "longitude": 126.9780,
                                       "place_name": None, "place_details": None})
    data._last_written_destination = data.params.get("NavDestination")

    data.update_destination()

    self.assertIsNone(data.params.get("NavDestination"))
    self.assertIsNone(data._last_written_destination)

  def test_a_new_destination_is_written_in_athenads_json_shape(self):
    nav = ExternalNav(destination=(37.5665, 126.9780), destination_name="서울시청",
                      raw={"destination_lat": 37.5665, "destination_lon": 126.9780})
    data = make_data(external=StubExternal(nav))

    data.update_destination()

    self.assertEqual(data.params.get("NavDestination"), {
      "latitude": 37.5665, "longitude": 126.9780, "place_name": "서울시청", "place_details": None,
    })

  def test_the_same_destination_repeated_is_not_rewritten(self):
    """A phone that resends the same destination every datagram must not touch /data/params
    (flash) once a second forever."""
    nav = ExternalNav(destination=(37.5665, 126.9780),
                      raw={"destination_lat": 37.5665, "destination_lon": 126.9780})
    data = make_data(external=StubExternal(nav))
    data.update_destination()
    self.assertEqual(data.params.put_calls, 1)

    data.update_destination()  # same nav object, next tick

    self.assertEqual(data.params.put_calls, 1, "a repeated destination must not rewrite the param")

  def test_guidance_ended_on_the_phone_keeps_a_destination_it_did_not_write(self):
    """The car's, or athenad's: not the phone's to end. The app repeats 0/0 for a while after its guidance ends."""
    nav = ExternalNav(destination=None, raw={"destination_lat": 0, "destination_lon": 0})
    data = make_data(external=StubExternal(nav))
    cars = {"latitude": 37.4979, "longitude": 127.0276, "place_name": "강남역", "place_details": None}
    data.params.put("NavDestination", cars)
    data._last_written_destination = {"latitude": 37.5665, "longitude": 126.9780, "place_name": None, "place_details": None}

    data.update_destination()

    self.assertEqual(data.params.get("NavDestination"), cars)

  def test_the_phones_trip_goes_to_the_car(self):
    nav = ExternalNav(destination=(37.5665, 126.9780), destination_name="서울시청", vias=((37.5547, 126.9707, "서울역"),),
                      raw={"destination_lat": 37.5665, "destination_lon": 126.9780})
    data = make_data(external=StubExternal(nav))
    data.tesla = StubTesla()

    data.update_destination()

    self.assertEqual(data.tesla.wanted, [Trip((37.5665, 126.9780, "서울시청"), ((37.5547, 126.9707, "서울역"),))])

  def test_guidance_ended_or_a_quiet_phone_guides_the_car_nowhere(self):
    for nav in (ExternalNav(raw={"destination_lat": 0, "destination_lon": 0}), None):
      with self.subTest(nav=nav):
        data = make_data(external=StubExternal(nav))
        data.tesla = StubTesla()
        data.update_destination()
        self.assertEqual(data.tesla.wanted, [None])

  def test_the_cars_own_destination_is_not_written_again_as_the_phones(self):
    """The phone took it from the car: tesla.py wrote it, and clears it when the car ends it."""
    nav = ExternalNav(destination=(37.4979, 127.0276), raw={"destination_lat": 37.4979, "destination_lon": 127.0276})
    data = make_data(external=StubExternal(nav))
    data.tesla = StubTesla(guiding=(37.4979, 127.0276))

    data.update_destination()

    self.assertEqual(data.params.put_calls, 0)
    self.assertIsNone(data._last_written_destination)

  def test_a_destination_cleared_by_someone_else_is_written_again(self):
    """Regression test for Fix 3: NavDestination is cleared by CLEAR_ON_OFFROAD_TRANSITION
    when the drive ends and by RouteSource._loop on arrival -- korea_main rebuilds this
    object for neither event, so _last_written_destination alone must not decide whether to
    write. Without this, the second drive to the same place (the commute home) would see
    "unchanged" and never rewrite an already-empty param."""
    nav = ExternalNav(destination=(37.5665, 126.9780),
                      raw={"destination_lat": 37.5665, "destination_lon": 126.9780})
    data = make_data(external=StubExternal(nav))
    data.update_destination()
    self.assertEqual(data.params.put_calls, 1)

    data.params.remove("NavDestination")  # manager on offroad transition, or arrival

    data.update_destination()  # the same destination, next drive

    self.assertEqual(data.params.put_calls, 2, "a destination must be rewritten once the param is cleared")
    self.assertIsNotNone(data.params.get("NavDestination"))


class TestOpenDB(unittest.TestCase):
  def setUp(self):
    super().setUp()
    self.tmp_path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))

  def test_open_db_is_a_noop_when_a_file_is_missing(self):
    """Both files must be present. Half a database is not a usable database."""
    cameras = str(self.tmp_path / "korea_cameras.sqlite")
    write_db(cameras, SCHEMA_CAMERAS, lambda con: insert_cameras(con, [(37.5000, 127.0257, 50, 0, CAMERA_SPEED)]))

    data = make_data()
    data.cameras_path = cameras
    data.links_path = str(self.tmp_path / "does_not_exist.sqlite")
    data.open_db()
    self.assertIsNone(data.db)
    self.assertFalse(data.open_failed)  # a missing file is "not yet copied", not a failure

  def test_open_db_opens_both_files(self):
    cameras = str(self.tmp_path / "korea_cameras.sqlite")
    links = str(self.tmp_path / "korea_links.sqlite")
    write_db(cameras, SCHEMA_CAMERAS, lambda con: insert_cameras(con, [(37.5000, 127.0257, 50, 0, CAMERA_SPEED)]))
    write_db(links, SCHEMA_LINKS,
             lambda con: insert_links(con, [(60, "테헤란로", [(37.5000, 127.0200), (37.5000, 127.0320)])]))

    data = make_data()
    data.cameras_path = cameras
    data.links_path = links
    data.open_db()
    self.assertIsNotNone(data.db)
    self.addCleanup(data.db.close)
    self.assertEqual(data.db.current_link(37.5000, 127.0260).max_spd, 60)

  def bad_pair(self):
    """A good camera database and a links file that is not a database at all."""
    cameras = str(self.tmp_path / "korea_cameras.sqlite")
    links = str(self.tmp_path / "korea_links.sqlite")
    write_db(cameras, SCHEMA_CAMERAS, lambda con: insert_cameras(con, [(37.5000, 127.0257, 50, 0, CAMERA_SPEED)]))
    with open(links, "wb") as f:
      f.write(b"not a database")

    data = make_data()
    data.cameras_path = cameras
    data.links_path = links
    data.bumps_path = str(self.tmp_path / "korea_bumps.sqlite")
    return data, links

  def test_open_db_gives_up_after_a_bad_database(self):
    """A schema mismatch never fixes itself while the file sits there; retrying at 1 Hz
    would only flood the log."""
    data, _ = self.bad_pair()
    data.open_db()
    self.assertIsNone(data.db)
    self.assertTrue(data.open_failed)

    # A second call must not even try again. Counting the constructor is the tripwire,
    # because both paths still name the same bytes -- "db is still None" would be just as
    # true with the short-circuit deleted.
    with mock.patch("openpilot.sunnypilot.mapd.live_map_data.korea_map_data.KoreaMapDB") as ctor:
      data.open_db()
    self.assertEqual(ctor.call_count, 0, "open_db retried after giving up")
    self.assertIsNone(data.db)

  def test_a_replaced_database_clears_the_giving_up(self):
    """map_download installs a good database over a broken one with os.replace while this
    process runs. Sticky open_failed meant the device downloaded the fix and then ignored it
    until a restart -- which is the opposite of what docs/korea_map_update.md promises."""
    data, links = self.bad_pair()
    data.open_db()
    self.assertTrue(data.open_failed)

    write_db(links, SCHEMA_LINKS,
             lambda con: insert_links(con, [(60, "테헤란로", [(37.5000, 127.0200), (37.5000, 127.0320)])]))
    # explicit rather than trusting the clock: a coarse filesystem timestamp would leave the
    # replacement looking untouched and make this pass for the wrong reason
    moved = os.path.getmtime(links) + 10
    os.utime(links, (moved, moved))

    data.open_db()

    self.assertIsNotNone(data.db, "a replaced database still needs a reboot to take effect")
    self.addCleanup(data.db.close)
    self.assertFalse(data.open_failed)
    self.assertEqual(data.db.current_link(37.5000, 127.0260).max_spd, 60)


class StubDB:
  """Counts reload_if_changed() so a test can prove update_location calls it."""

  def __init__(self):
    self.reloads = 0

  def reload_if_changed(self):
    self.reloads += 1
    return False

  def current_link(self, lat, lon, heading_deg=None, route=None):
    return None

  def next_camera(self, lat, lon, heading_deg, route=None, kinds=None, corridor_m=None, exclude=()):
    return None

  def cameras_ahead(self, lat, lon, heading_deg, route=None, kinds=None, corridor_m=None, exclude=()):
    return []

  def next_bump(self, lat, lon, heading_deg, route=None):
    return None

  def section_starts_near(self, lat, lon):
    return []

  def section_end_ahead(self, lat, lon, heading_deg, limit_kph, route=None):
    return None


class ExplodingDB:
  """Raises the way a corrupt database does, and records that it was closed."""

  def __init__(self, exc):
    self.exc = exc
    self.closed = False

  def reload_if_changed(self):
    return False

  def current_link(self, lat, lon, heading_deg=None, route=None):
    raise self.exc

  def next_camera(self, lat, lon, heading_deg):
    raise self.exc

  def close(self):
    self.closed = True


class TestUpdateLocation(unittest.TestCase):
  def test_update_location_reloads_a_swapped_camera_database(self):
    """Task 13 swaps korea_cameras.sqlite with os.replace while this process runs.

    update_location is the only caller of reload_if_changed in the repo; without it a
    refreshed camera database never reaches a running process and the failure is silent.
    """
    data = make_data()
    data.sm = location_message()
    data.db = StubDB()
    data.last_position = Coordinate(37.5000, 127.0260)
    data.last_bearing = None

    data.update_location()
    data.update_location()

    self.assertEqual(data.db.reloads, 2)

  def test_update_location_does_not_reload_before_the_database_is_open(self):
    """The guard order matters: reload_if_changed on a None db is an AttributeError."""
    data = make_data()
    data.sm = location_message()
    data.last_position = Coordinate(37.5000, 127.0260)
    data.last_bearing = None

    data.update_location()  # db stays None -- cameras_path/links_path are ""

    self.assertIsNone(data.db)

  # Both are reachable from one truncated file. A corrupt page raises out of sqlite, but a
  # short geometry blob raises struct.error out of _unpack_geom -- not a sqlite exception at
  # all. Either one escaping reaches mapd_manager's bare `while True` and takes the process
  # down, which raises processNotRunning and blocks engagement.
  @parameterized.expand([sqlite3.DatabaseError("database disk image is malformed"),
                         struct.error("unpack requires a buffer of 16 bytes")])
  def test_a_corrupt_database_is_dropped_instead_of_killing_the_process(self, exc):
    db = ExplodingDB(exc)
    data = make_data()
    data.sm = location_message()
    data.db = db
    data.last_position = Coordinate(37.5000, 127.0260)
    data.last_bearing = None

    data.update_location()          # must not raise

    self.assertIsNone(data.db)
    self.assertTrue(data.open_failed)
    self.assertTrue(db.closed)
    self.assertEqual(data.get_current_speed_limit(), 0.)
    # update_location's except path calls close(), which must clear MapTargetVelocities --
    # otherwise a bump resolved just before the corruption hit stays published forever.
    self.assertEqual(data.mem_params.values["MapTargetVelocities"], "[]")

    data.update_location()          # and must not reopen it
    self.assertIsNone(data.db)


class BumpTargetTestCase(unittest.TestCase):
  def test_publishes_the_bump_as_a_map_target_velocity(self):
    data = make_bump_data(bump=Bump(lat=37.5010, lon=127.0010, distance_m=150.))
    data.publish_targets()

    points = json.loads(data.mem_params.values["MapTargetVelocities"])
    self.assertEqual(len(points), 1)
    self.assertAlmostEqual(points[0]["latitude"], 37.5010)
    self.assertAlmostEqual(points[0]["longitude"], 127.0010)
    self.assertAlmostEqual(points[0]["velocity"], 25 * CV.KPH_TO_MS)

    position = json.loads(data.mem_params.values["LastGPSPosition"])
    self.assertAlmostEqual(position["latitude"], 37.5)
    self.assertAlmostEqual(position["longitude"], 127.0)
    self.assertAlmostEqual(position["bearing"], 45.)  # SCC-Map carries the car on along it between writes

  def test_no_bump_ahead_clears_the_param(self):
    """Not merely 'writes nothing' -- SCC-Map reads this every frame, so a stale point
    left behind would keep braking for a bump we already passed."""
    data = make_bump_data(bump=None)
    data.publish_targets()
    self.assertEqual(json.loads(data.mem_params.values["MapTargetVelocities"]), [])

  def test_the_toggle_being_off_clears_the_param(self):
    data = make_bump_data(bump=Bump(lat=37.5010, lon=127.0010, distance_m=150.),
                          enabled=False)
    data.publish_targets()
    self.assertEqual(json.loads(data.mem_params.values["MapTargetVelocities"]), [])

  def test_no_position_publishes_nothing_rather_than_a_zero_coordinate(self):
    data = make_bump_data(bump=Bump(lat=37.5010, lon=127.0010, distance_m=150.),
                          position=None)
    data.last_position = None
    data.publish_targets()
    self.assertEqual(json.loads(data.mem_params.values["MapTargetVelocities"]), [])
    self.assertNotIn("LastGPSPosition", data.mem_params.values)

  def test_an_invalid_localizer_clears_the_param_instead_of_republishing_a_stale_bump(self):
    """last_position/last_bearing only update while the localizer is valid (see
    update_location), so a frozen localizer would otherwise leave self.bump resolving to
    the same point every tick forever -- SCC-Map would see a constant distance and never
    release the slowdown, even though the car keeps moving."""
    data = make_bump_data(bump=Bump(lat=37.5010, lon=127.0010, distance_m=150.),
                          localizer_valid=False)
    data.publish_targets()
    self.assertEqual(json.loads(data.mem_params.values["MapTargetVelocities"]), [])


class TestReadBumpParams(OpenpilotTestCase):
  """Through the real Params keys: a wrong key name or a dropped unit conversion only shows up here."""

  def read(self, speed_kph):
    data = KoreaMapData.__new__(KoreaMapData)
    data.params = Params()
    data.params.put_bool("KoreaSpeedBumpEnabled", True, block=True)
    data.params.put("KoreaSpeedBumpArchSpeed", speed_kph, block=True)
    data.read_bump_params()
    return data

  def test_reads_the_toggle_and_the_speed(self):
    data = self.read(30)
    self.assertTrue(data.bump_enabled)
    self.assertAlmostEqual(data.bump_target, 30 * CV.KPH_TO_MS)

  def test_the_speed_is_kept_between_20_and_40(self):
    self.assertAlmostEqual(self.read(10).bump_target, 20 * CV.KPH_TO_MS)
    self.assertAlmostEqual(self.read(50).bump_target, 40 * CV.KPH_TO_MS)


class StubSM(dict):
  """A dict that also tolerates SubMaster.update(rate): tick() needs both the subscript
  access update_location uses and the update() call tick() makes before it."""

  def update(self, rate):
    pass


class TestTickOrdering(unittest.TestCase):
  def test_tick_runs_publish_targets_after_the_base_tick(self):
    """Pins the ordering the whole safety story depends on: publish_targets must run
    after super().tick() (sm.update, update_location, publish), on every tick -- not from
    inside update_location, whose early return is covered separately below."""
    calls = []
    data = KoreaMapData.__new__(KoreaMapData)
    data.read_bump_params = lambda: calls.append("read_bump_params")
    data.read_camera_params = lambda: calls.append("read_camera_params")
    data.update_destination = lambda: calls.append("update_destination")
    data.sm = SimpleNamespace(update=lambda rate: calls.append("sm.update"))
    data.update_location = lambda: calls.append("update_location")
    data.publish = lambda: calls.append("publish")
    data.route = []  # falsy, so tick()'s curve_targets step is a no-op between publish and publish_targets
    data.publish_targets = lambda: calls.append("publish_targets")

    data.tick()

    self.assertEqual(calls, ["read_bump_params", "read_camera_params", "update_destination", "sm.update",
                             "update_location", "publish", "publish_targets"])

  def test_an_early_return_in_update_location_still_clears_the_target(self):
    """update_location returns early every tick before the database opens, or before the
    localizer has a fix. publish_targets has to run anyway -- moving its call inside
    update_location, after the early return, would leave MapTargetVelocities unwritten (and
    so stale) for that entire window instead of the empty list SCC-Map is safe to read."""
    data = make_data()
    data.sm = StubSM({'gpsLocationSP': messaging.new_message('gpsLocationSP').gpsLocationSP})
    data.pm = SimpleNamespace(send=lambda *a, **k: None)
    data.read_bump_params = lambda: None  # covered by TestReadBumpParams; irrelevant here
    data.read_camera_params = lambda: None  # covered by TestReadCameraParams; irrelevant here
    data.last_bearing = None
    data.last_position = None  # db is also None -- either alone forces the early return

    data.tick()

    self.assertEqual(json.loads(data.mem_params.values["MapTargetVelocities"]), [])


class TestMapTargetVelocitiesMerge(unittest.TestCase):
  """The bump feature owns this param today. Curves have to join it, not replace it."""

  def make(self, bump=None, curve_points=(), enabled=True, localizer_valid=True):
    data = make_bump_data(bump=bump, enabled=enabled, localizer_valid=localizer_valid,
                          position=Coordinate(37.5000, 127.0200))
    data.route = []
    data.curve_points = list(curve_points)
    return data

  def read(self, data):
    data.publish_targets()
    return json.loads(data.mem_params.values["MapTargetVelocities"])

  def test_a_bump_alone_is_unchanged(self):
    data = self.make(bump=Bump(lat=37.5000, lon=127.0217, distance_m=150.))
    self.assertEqual(self.read(data), [
      {"latitude": 37.5000, "longitude": 127.0217, "velocity": 25 * CV.KPH_TO_MS},
    ])

  def test_a_curve_alone_is_published(self):
    data = self.make(curve_points=[(37.5000, 127.0234, 12.)])
    self.assertEqual(self.read(data), [
      {"latitude": 37.5000, "longitude": 127.0234, "velocity": 12.},
    ])

  def test_both_are_published_nearest_first(self):
    data = self.make(bump=Bump(lat=37.5000, lon=127.0234, distance_m=300.),
                     curve_points=[(37.5000, 127.0217, 12.)])
    self.assertEqual([p["longitude"] for p in self.read(data)], [127.0217, 127.0234])

  def test_nothing_ahead_clears_the_param(self):
    self.assertEqual(self.read(self.make()), [])

  def test_a_disabled_bump_does_not_remove_the_curve(self):
    data = self.make(bump=Bump(lat=37.5000, lon=127.0234, distance_m=300.),
                     curve_points=[(37.5000, 127.0217, 12.)], enabled=False)
    self.assertEqual(self.read(data), [
      {"latitude": 37.5000, "longitude": 127.0217, "velocity": 12.},
    ])

  def test_an_invalid_localizer_publishes_nothing(self):
    data = self.make(bump=Bump(lat=37.5000, lon=127.0217, distance_m=150.),
                     curve_points=[(37.5000, 127.0234, 12.)], localizer_valid=False)
    self.assertEqual(self.read(data), [])


def quarter_turn():
  """A 100 m radius quarter turn starting at its first point: curvy enough for curve targets."""
  center_lat, center_lon, radius_m = 37.5000, 127.0200, 100.
  m_per_deg_lat = 111195.
  m_per_deg_lon = m_per_deg_lat * math.cos(math.radians(center_lat))
  return [(center_lat + radius_m * math.sin(math.radians(a)) / m_per_deg_lat,
           center_lon + radius_m * math.cos(math.radians(a)) / m_per_deg_lon) for a in range(0, 95, 5)]


class TestRouteCurveToggle(unittest.TestCase):
  """KoreaRouteCurveEnabled drops the route's curve slowdowns and keeps the route."""

  def curves(self, enabled):
    data = make_data()
    data.route = quarter_turn()
    data.last_position = Coordinate(*data.route[0])
    data.params.values["KoreaRouteCurveEnabled"] = enabled
    data.update_curves()
    return data.curve_points

  def test_on_the_route_its_curves_are_handed_over(self):
    self.assertTrue(self.curves(True))

  def test_switched_off_no_curve_is_handed_over(self):
    self.assertEqual(self.curves(False), [])


class SingleLocationSM:
  """SubMaster stand-in: update() is a no-op and every key is the same location.

  Named apart from the dict-based StubSM above (TestTickOrdering) -- the two are not
  interchangeable (this one ignores the subscript key entirely) and redefining StubSM here
  would silently shadow that one for every test below it in the file.
  """

  def __init__(self, location):
    self._location = location

  def __getitem__(self, key):
    return self._location

  def update(self, timeout):
    pass


def valid_fix(lat=37.5000, lon=127.0200, heading_deg=90., fused=True, speed=10., bearing_accuracy_deg=1.):
  return SimpleNamespace(hasFix=True, gpsOK=True, fused=fused, latitude=lat, longitude=lon, bearingDeg=heading_deg,
                         speed=speed, bearingAccuracyDeg=bearing_accuracy_deg)


class TestBearingFromTheFuser(unittest.TestCase):
  def bearing_after(self, fix):
    data = make_data()
    data.last_bearing = 90.
    data.sm = SingleLocationSM(fix)
    data.update_location()
    self.assertEqual((data.last_position.latitude, data.last_position.longitude), (fix.latitude, fix.longitude))
    return data.last_bearing

  def test_a_fused_heading_is_taken(self):
    self.assertEqual(self.bearing_after(valid_fix(37.6, 127.1, heading_deg=200.)), 200.)

  def test_a_raw_bearing_is_taken_on_the_fusers_terms(self):
    self.assertEqual(self.bearing_after(valid_fix(37.6, 127.1, heading_deg=200., fused=False)), 200.)

  def test_a_raw_bearing_too_slow_or_too_rough_keeps_the_last_heading(self):
    for fix in (valid_fix(37.6, 127.1, heading_deg=200., fused=False, speed=1.),
                valid_fix(37.6, 127.1, heading_deg=200., fused=False, bearing_accuracy_deg=45.),
                valid_fix(37.6, 127.1, heading_deg=200., fused=False, bearing_accuracy_deg=0.)):
      with self.subTest(speed=fix.speed, accuracy=fix.bearingAccuracyDeg):
        self.assertEqual(self.bearing_after(fix), 90.)


class TestRouteReachesTheLookups(unittest.TestCase):
  def test_the_route_is_handed_to_every_lookup(self):
    data = make_data()
    data.sm = SingleLocationSM(valid_fix())
    data.last_position = Coordinate(37.5000, 127.0200)
    data.last_bearing = 90.
    data.curve_points = []
    route = [(37.5000, 127.0200), (37.5000, 127.0320)]
    data.route_source = SimpleNamespace(latest=lambda: route, set_position=lambda lat, lon: None)

    seen = {}
    data.db = SimpleNamespace(
      reload_if_changed=lambda: False,
      current_link=lambda *a, **k: seen.update(link=k.get("route")),
      cameras_ahead=lambda *a, **k: seen.update(cameras=k.get("route")) or [],
      next_bump=lambda *a, **k: seen.update(bump=k.get("route")),
      section_starts_near=lambda *a, **k: [],
      section_end_ahead=lambda *a, **k: None,
    )

    data.update_location()
    self.assertEqual(seen["link"], route)
    self.assertEqual(seen["cameras"], route)
    self.assertEqual(seen["bump"], route)

  @parameterized.expand([
    ("near on a fast road", 390., 100, True),
    ("far on a fast road", 410., 100, False),
    ("far on an 80 road", 690., 80, True),
    ("far on a road with no known limit", 410., 0, False),
    ("far on no road we know", 410., None, False),
  ])
  def test_far_bumps_need_a_slow_road(self, _, distance_m, road_kph, taken):
    """Far bumps on fast roads belong to the streets beside and under them."""
    data = make_data()
    data.sm = SingleLocationSM(valid_fix())
    data.last_position = Coordinate(37.5000, 127.0200)
    bump = Bump(lat=37.5000, lon=127.0250, distance_m=distance_m)
    data.db = SimpleNamespace(
      reload_if_changed=lambda: False,
      current_link=lambda *a, **k: Link(max_spd=road_kph, name="") if road_kph is not None else None,
      next_camera=lambda *a, **k: None,
      cameras_ahead=lambda *a, **k: [],
      next_bump=lambda *a, **k: bump,
      section_starts_near=lambda *a, **k: [],
      section_end_ahead=lambda *a, **k: None,
    )
    data.update_location()
    self.assertIs(data.bump, bump if taken else None)

  def test_no_route_source_means_an_empty_route(self):
    data = make_data()
    data.sm = SingleLocationSM(valid_fix())
    data.last_position = Coordinate(37.5000, 127.0200)
    data.route_source = None
    data.db = None
    data.route = [(37.5000, 127.0200)]  # a previously-held route must be dropped, not kept
    data.update_location()
    self.assertEqual(data.route, [])

  def test_the_enabled_kinds_reach_both_camera_lookups(self):
    data = make_data()
    data.sm = SingleLocationSM(valid_fix())
    data.last_position = Coordinate(37.5000, 127.0200)
    data.camera_kinds = frozenset({CAMERA_ZONE})

    seen = []
    data.db = SimpleNamespace(
      reload_if_changed=lambda: False,
      current_link=lambda *a, **k: None,
      next_camera=lambda *a, **k: seen.append(k.get("kinds")),
      cameras_ahead=lambda *a, **k: seen.append(k.get("kinds")) or [],
      next_bump=lambda *a, **k: None,
      section_starts_near=lambda *a, **k: [],
      section_end_ahead=lambda *a, **k: None,
    )

    data.update_location()
    self.assertEqual(seen, [frozenset({CAMERA_ZONE})] * 2)

  def test_the_exclusions_reach_both_camera_lookups(self):
    """Off a route there are two lookups, the sign's and the slowdown's: an excluded camera
    must leave both."""
    data = make_data()
    data.sm = SingleLocationSM(valid_fix())
    data.last_position = Coordinate(37.5000, 127.0200)
    data.camera_exclude = ((37.5000, 127.0223),)

    seen = []
    data.db = SimpleNamespace(
      reload_if_changed=lambda: False,
      current_link=lambda *a, **k: None,
      next_camera=lambda *a, **k: seen.append(k.get("exclude")),
      cameras_ahead=lambda *a, **k: seen.append(k.get("exclude")) or [],
      next_bump=lambda *a, **k: None,
      section_starts_near=lambda *a, **k: [],
      section_end_ahead=lambda *a, **k: None,
    )

    data.update_location()
    self.assertEqual(seen, [((37.5000, 127.0223),)] * 2)

  def test_off_route_lookups_ignore_the_stored_route(self):
    """A stored old line cannot filter cameras on the road we are now driving."""
    data = make_data()
    data.sm = SingleLocationSM(valid_fix())
    data.last_position = Coordinate(37.5000, 127.0200)
    route = [(37.5100, 127.0200), (37.5100, 127.0320)]
    data.route_source = SimpleNamespace(latest=lambda: route, set_position=lambda lat, lon: None)

    seen = []
    data.db = SimpleNamespace(
      reload_if_changed=lambda: False,
      current_link=lambda *a, **k: None,
      next_camera=lambda *a, **k: seen.append(k.get("route")),
      cameras_ahead=lambda *a, **k: seen.append(k.get("route")) or [],
      next_bump=lambda *a, **k: None,
      section_starts_near=lambda *a, **k: [],
      section_end_ahead=lambda *a, **k: None,
    )

    data.update_location()
    self.assertEqual(seen, [[], []])
    self.assertEqual(data.route_source.latest(), route)


class TestReadCameraParams(OpenpilotTestCase):
  """Round-trips the real Params keys, like TestReadBumpParams: a wrong key name or a lost
  default only shows up here."""

  def read(self):
    data = KoreaMapData.__new__(KoreaMapData)
    data.params = Params()
    data.camera_exclude = ()
    data._camera_exclude_raw = None
    data.camera_recent = []
    data.read_camera_params()
    return data

  def test_the_defaults_are_every_kind_on(self):
    """get_bool does not fall back to a default -- manager_init writes the defaults into the
    unset params at boot. So the defaults are checked here, and the read separately below."""
    params = Params()
    for key in (*CAMERA_KIND_PARAMS.values(), "KoreaCameraMobileExclude"):
      self.assertTrue(params.get_default_value(key), key)

  def test_a_kind_that_is_off_is_left_out(self):
    params = Params()
    for key in (*CAMERA_KIND_PARAMS.values(), "KoreaCameraMobileExclude"):
      params.put_bool(key, True, block=True)
    params.put_bool("KoreaCameraSectionEnabled", False, block=True)
    self.assertEqual(self.read().camera_kinds, {CAMERA_SPEED, CAMERA_SIGNAL, CAMERA_ZONE})

  def test_the_pass_hold_falls_back_to_60_m_and_is_clamped(self):
    self.assertEqual(Params().get_default_value("KoreaCameraPassHold"), 60)
    self.assertEqual(self.read().camera_pass_hold, 60)
    Params().put("KoreaCameraPassHold", 500, block=True)
    self.assertEqual(self.read().camera_pass_hold, 300)

  def test_the_exclusions_are_read_as_points(self):
    self.assertEqual(self.read().camera_exclude, ())  # unset: no camera excluded
    Params().put("KoreaCameraExclude", "[[37.5, 127.02], [37.6, 127.1]]", block=True)
    self.assertEqual(self.read().camera_exclude, ((37.5, 127.02), (37.6, 127.1)))

  def test_an_unreadable_list_excludes_nothing(self):
    for raw in ("37.5, 127.02", "[37.5, 127.02]", '[["a", "b"]]', "null"):
      Params().put("KoreaCameraExclude", raw, block=True)
      self.assertEqual(self.read().camera_exclude, (), raw)


def zone_camera(limit, distance, lat, lon):
  return Camera(lat=lat, lon=lon, limit_kph=limit, distance_m=distance, section_m=0, kind=CAMERA_ZONE)


class TestRecentCameras(unittest.TestCase):
  """KoreaCameraRecent: the slowdown cameras the car has passed, newest first, for sunnylink to
  exclude or bring back one by its id."""

  A = (37.5009, 127.0228)
  B = (37.5100, 127.0300)

  def drive(self, *slots, exclude=()):
    """One update_location per slot, with next_camera answering that slot's camera (or None)."""
    data = make_data()
    data.sm = SingleLocationSM(valid_fix())
    data.last_position = Coordinate(37.5000, 127.0200)
    data.camera_exclude = exclude
    ahead = [None]
    data.db = SimpleNamespace(
      reload_if_changed=lambda: False,
      current_link=lambda *a, **k: None,
      next_camera=lambda *a, **k: ahead[0],
      cameras_ahead=lambda *a, **k: [c for c in ahead if c is not None],
      next_bump=lambda *a, **k: None,
      section_starts_near=lambda *a, **k: [],
      section_end_ahead=lambda *a, **k: None,
    )
    with mock.patch("openpilot.sunnypilot.mapd.live_map_data.korea_map_data.kst_clock", return_value="10-13 17:46"):
      for camera in slots:
        ahead[0] = camera
        data.update_location()
    return data

  def test_a_camera_left_from_close_by_is_remembered(self):
    data = self.drive(zone_camera(30, 400., *self.A), zone_camera(30, 50., *self.A), None)
    self.assertEqual(data.camera_recent, [(*self.A, 30, "10-13 17:46", 1)])
    self.assertEqual(json.loads(data.params.values["KoreaCameraRecent"]), [[*self.A, 30, "10-13 17:46", 1]])
    self.assertEqual(json.loads(data.params.values["KoreaCameraExcludeOptions"]), [[1, "1. 10-13 17:46 · 30"]])

  def test_a_camera_dropped_from_far_away_was_not_passed(self):
    """The car turned off before it."""
    self.assertEqual(self.drive(zone_camera(30, 500., *self.A), None).camera_recent, [])

  def test_a_nearer_camera_in_front_of_it_does_not_pass_it(self):
    self.assertEqual(self.drive(zone_camera(30, 50., *self.A), zone_camera(50, 20., *self.B)).camera_recent, [])

  def test_gps_noise_beside_a_camera_is_not_a_pass(self):
    """Stopped at a light next to it, its distance wobbles both ways."""
    self.assertEqual(self.drive(zone_camera(30, 30., *self.A), zone_camera(30, 31., *self.A)).camera_recent, [])

  def test_the_next_camera_further_on_passes_it(self):
    data = self.drive(zone_camera(30, 40., *self.A), zone_camera(50, 900., *self.B))
    self.assertEqual([r[2] for r in data.camera_recent], [30])

  def test_a_camera_passed_again_moves_to_the_front_once_with_a_new_id(self):
    """An id never comes back: a pick from a stale screen finds nothing rather than another camera."""
    data = self.drive(zone_camera(30, 40., *self.A), None, zone_camera(50, 40., *self.B), None,
                      zone_camera(30, 40., *self.A), None)
    self.assertEqual([(r[2], r[4]) for r in data.camera_recent], [(30, 3), (50, 2)])

  def test_only_the_last_hundred_are_kept_newest_first(self):
    slots = []
    for i in range(CAMERA_RECENT_MAX + 1):
      slots += [zone_camera(30, 40., 37.50 + i / 1000, 127.02), None]  # ~111 m apart
    self.assertEqual([r[4] for r in self.drive(*slots).camera_recent], list(range(CAMERA_RECENT_MAX + 1, 1, -1)))

  def test_an_excluded_camera_is_marked_and_picked_to_come_back(self):
    data = self.drive(zone_camera(30, 40., *self.A), None, exclude=(self.A,))
    self.assertEqual(json.loads(data.params.values["KoreaCameraExcludeOptions"]), [[-1, "1. 10-13 17:46 · 30 ✕"]])

  def test_a_pass_updates_the_log_repo_page(self):
    data = self.drive(zone_camera(30, 40., *self.A), None)
    self.assertIn("[Road View](https://map.kakao.com/link/roadview/37.500900,127.022800)", data.params.values["KoreaCameraPage"])

  def test_the_options_number_the_cameras_newest_first(self):
    recent = [(*self.A, 30, "10-13 17:46", 7), (*self.B, 50, "10-13 17:40", 6)]
    self.assertEqual(camera_options(recent, (self.B,)), [(7, "1. 10-13 17:46 · 30"), (-6, "2. 10-13 17:40 · 50 ✕")])
    self.assertEqual(camera_options([], ()), [])

  def test_a_saved_list_is_read_back_and_junk_is_dropped(self):
    self.assertEqual(parse_camera_recent('[[37.5, 127.02, 30, "10-13 17:46", 4]]'), [(37.5, 127.02, 30, "10-13 17:46", 4)])
    # the 3-camera list of before 2026-10-13 had no id: it starts over
    for raw in ("", "null", "[[37.5, 127.02]]", '[[37.5, 127.02, 30, "17:46"]]', "[1]", '{"abcd": 1}'):
      self.assertEqual(parse_camera_recent(raw), [], raw)

  def test_the_clock_is_korean_time_with_the_date(self):
    """The device clock runs on UTC; the driver reads Korean time, and 100 cameras span days."""
    def kst():
      return (datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=9)).strftime("%m-%d %H:%M")
    before = kst()
    self.assertIn(kst_clock(), (before, kst()))  # either side of a minute turning over


class TestCameraPage(unittest.TestCase):
  """cameras.md, which github_uploader puts in the log repo: the recent and excluded cameras as Kakao Map
  and Road View links, and a map GitHub draws from the geojson block."""

  RECENT = [(37.5001, 127.0201, 30, "10-13 17:46", 9), (37.5101, 127.0301, 50, "10-13 17:40", 8),
            (37.5201, 127.0401, 60, "10-12 08:31", 7)]
  EXCLUDE = ((37.4001, 127.1001), (37.5101, 127.0301))

  def test_each_recent_camera_is_a_row_numbered_as_in_sunnylink(self):
    recent = camera_page(self.RECENT, self.EXCLUDE).split("## Excluded")[0]
    rows = [line.split(" | ")[:3] for line in recent.splitlines() if line[:3] in ("| 1", "| 2", "| 3")]
    self.assertEqual(rows, [["| 1", "30", "10-13 17:46"], ["| 2 ✕", "50", "10-13 17:40"], ["| 3", "60", "10-12 08:31"]])

  def test_the_links_open_kakao_map_and_road_view_at_the_camera(self):
    page = camera_page(self.RECENT, self.EXCLUDE)
    self.assertIn("[Kakao Map](https://map.kakao.com/link/map/1.%2030,37.500100,127.020100)", page)  # 1. 30
    self.assertIn("[Road View](https://map.kakao.com/link/roadview/37.500100,127.020100)", page)

  def test_excluded_cameras_are_numbered_and_the_one_last_brings_back_is_marked(self):
    page = camera_page(self.RECENT, self.EXCLUDE)
    self.assertIn("## Excluded Cameras (2)", page)
    self.assertIn("| 1 | [Kakao Map](https://map.kakao.com/link/map/%E2%9C%951,37.400100,127.100100)", page)  # ✕1
    self.assertIn("| 2 (Last) | [Kakao Map](https://map.kakao.com/link/map/%E2%9C%952,37.510100,127.030100)", page)

  def test_the_map_holds_every_camera_longitude_first(self):
    block = camera_page(self.RECENT, self.EXCLUDE).split("```geojson\n")[1].split("\n```")[0]
    features = [(f["properties"]["title"], f["properties"]["marker-color"], f["geometry"]["coordinates"])
                for f in json.loads(block)["features"]]
    self.assertEqual(features, [("1. 10-13 17:46 · 30", "#1e66f5", [127.0201, 37.5001]),
                                ("2. 10-13 17:40 · 50 ✕", "#1e66f5", [127.0301, 37.5101]),
                                ("3. 10-12 08:31 · 60", "#1e66f5", [127.0401, 37.5201]), ("✕1", "#d20f39", [127.1001, 37.4001]),
                                ("✕2", "#d20f39", [127.0301, 37.5101])])

  def test_with_no_cameras_it_says_so_and_draws_no_map(self):
    page = camera_page([], ())
    self.assertEqual(page.count("None yet."), 2)
    self.assertNotIn("## Map", page)
    self.assertNotIn("|", page)


class TestExcludeCommands(OpenpilotTestCase):
  """KoreaCameraExcludePick and KoreaCameraExcludeUndo, the sunnylink dropdown and buttons, through the real Params."""

  RECENT = [(37.5001, 127.0201, 30, "10-13 17:46", 12), (37.5101, 127.0301, 50, "10-13 17:40", 11)]
  FAR = [37.4, 127.4]

  def tick(self, **values):
    params = Params()
    for key, value in values.items():
      params.put(key, value, block=True)
    data = KoreaMapData.__new__(KoreaMapData)
    data.params = params
    data.camera_exclude = ()
    data._camera_exclude_raw = None
    data.camera_recent = list(self.RECENT)
    data.read_camera_params()
    return data

  def stored(self):
    return json.loads(Params().get("KoreaCameraExclude") or "[]")

  def options(self):
    return json.loads(Params().get("KoreaCameraExcludeOptions") or "[]")

  def test_an_id_excludes_that_camera(self):
    data = self.tick(KoreaCameraExcludePick=11)
    params = Params()
    self.assertEqual(self.stored(), [[37.5101, 127.0301]])
    self.assertEqual(data.camera_exclude, ((37.5101, 127.0301),))
    self.assertEqual(params.get("KoreaCameraExcludePick"), 0)
    self.assertEqual(params.get("KoreaCameraExcludeCount"), 1)
    self.assertEqual(self.options(), [[12, "1. 10-13 17:46 · 30"], [-11, "2. 10-13 17:40 · 50 ✕"]])

  def test_a_negative_id_brings_back_every_point_at_that_camera(self):
    """Two points within CAMERA_EXCLUDE_M exclude the same cameras, so both go."""
    data = self.tick(KoreaCameraExclude=json.dumps([self.FAR, [37.5101, 127.0301], [37.51012, 127.03011]]),
                     KoreaCameraExcludePick=-11)
    self.assertEqual(self.stored(), [self.FAR])
    self.assertEqual(data.camera_exclude, (tuple(self.FAR),))
    self.assertEqual(Params().get("KoreaCameraExcludePick"), 0)
    self.assertEqual(Params().get("KoreaCameraExcludeCount"), 1)
    self.assertEqual(self.options(), [[12, "1. 10-13 17:46 · 30"], [11, "2. 10-13 17:40 · 50"]])

  def test_the_same_pick_twice_from_a_stale_screen_changes_nothing(self):
    """The dropdown can lag the device by a minute or two: each value does only what its label showed."""
    self.tick(KoreaCameraExclude="[[37.5101, 127.0301]]", KoreaCameraExcludePick=11)
    self.assertEqual(self.stored(), [[37.5101, 127.0301]])
    self.tick(KoreaCameraExclude=json.dumps([self.FAR]), KoreaCameraExcludePick=-11)
    self.assertEqual(self.stored(), [self.FAR])

  def test_an_id_no_longer_listed_changes_nothing(self):
    for pick in (13, -13, 3):
      self.tick(KoreaCameraExclude=json.dumps([self.FAR]), KoreaCameraExcludePick=pick)
      self.assertEqual(self.stored(), [self.FAR], pick)
      self.assertEqual(Params().get("KoreaCameraExcludePick"), 0, pick)

  def test_last_brings_back_the_newest_and_all_brings_back_every_one(self):
    self.tick(KoreaCameraExclude="[[37.1, 127.1], [37.2, 127.2], [37.3, 127.3]]", KoreaCameraExcludeUndo=1)
    self.assertEqual(self.stored(), [[37.1, 127.1], [37.2, 127.2]])
    self.assertEqual(Params().get("KoreaCameraExcludeUndo"), 0)
    self.tick(KoreaCameraExcludeUndo=2)
    self.assertEqual(self.stored(), [])
    self.assertEqual(Params().get("KoreaCameraExcludeCount"), 0)

  def test_a_hand_written_list_that_does_not_parse_is_left_alone(self):
    """A typo over ssh excludes nothing (parse_camera_exclude), but it is still the driver's to fix."""
    self.tick(KoreaCameraExclude="37.5, 127.02", KoreaCameraExcludePick=12)
    self.assertEqual(Params().get("KoreaCameraExclude"), "37.5, 127.02")
    self.assertEqual(Params().get("KoreaCameraExcludePick"), 0)

  def test_a_list_changed_over_ssh_updates_the_rows(self):
    self.tick(KoreaCameraExclude="[[37.5001, 127.0201]]")
    self.assertEqual(Params().get("KoreaCameraExcludeCount"), 1)
    self.assertEqual(self.options(), [[-12, "1. 10-13 17:46 · 30 ✕"], [11, "2. 10-13 17:40 · 50"]])
    self.assertIn("## Excluded Cameras (1)", Params().get("KoreaCameraPage"))

  def test_a_button_tells_sunnylink_to_read_again(self):
    """The app re-reads every value when ParamsVersion moves, so the rows show what was just done."""
    self.tick(ParamsVersion=7)
    self.assertEqual(Params().get("ParamsVersion"), 7)
    self.tick(KoreaCameraExcludePick=12)
    self.assertEqual(Params().get("ParamsVersion"), 8)


class TestCameraTarget(unittest.TestCase):
  """The SCC-Map points of the cameras ahead: each one's limit, CAMERA_MARGIN_M short of it."""

  CAR = Coordinate(37.5000, 127.0200)
  AT = Coordinate(37.5000, 127.0257)   # ~503 m east

  def camera(self, at=None, limit_kph=50, car=None):
    at = at if at is not None else self.AT
    car = car if car is not None else self.CAR
    return Camera(lat=at.latitude, lon=at.longitude, limit_kph=limit_kph,
                  distance_m=car.distance_to(at), section_m=0, kind=CAMERA_SPEED)

  def publish(self, data):
    data.publish_targets()
    return json.loads(data.mem_params.values["MapTargetVelocities"])

  def test_the_point_sits_the_margin_short_of_the_camera(self):
    camera = self.camera()
    points = self.publish(make_bump_data(camera=camera, position=self.CAR))
    self.assertEqual(len(points), 1)
    point = Coordinate(points[0]["latitude"], points[0]["longitude"])
    self.assertAlmostEqual(self.CAR.distance_to(point), camera.distance_m - 50., delta=0.5)
    self.assertAlmostEqual(point.distance_to(self.AT), 50., delta=0.5)
    # the camera's own limit: no speed limit offset on this path
    self.assertAlmostEqual(points[0]["velocity"], 50 * CV.KPH_TO_MS)

  def test_inside_the_margin_the_point_is_the_car(self):
    """SCC-Map keeps a point at distance zero due, so the limit holds until the camera is passed."""
    near = Coordinate(37.5000, 127.0203)   # ~26 m east, inside a 50 m margin
    points = self.publish(make_bump_data(camera=self.camera(at=near), position=self.CAR))
    self.assertAlmostEqual(points[0]["latitude"], self.CAR.latitude)
    self.assertAlmostEqual(points[0]["longitude"], self.CAR.longitude)

  def test_every_camera_gets_its_own_point_and_the_farther_one_keeps_it_when_the_nearer_one_goes(self):
    data = make_bump_data(position=self.CAR)
    far = self.camera(at=Coordinate(37.5000, 127.0291), limit_kph=30)   # ~300 m behind AT
    data.slowdown_cameras = [self.camera(limit_kph=80), far]
    near_point, far_point = self.publish(data)
    self.assertEqual([p["velocity"] for p in (near_point, far_point)], [80 * CV.KPH_TO_MS, 30 * CV.KPH_TO_MS])
    self.assertAlmostEqual(Coordinate(far_point["latitude"], far_point["longitude"]).distance_to(Coordinate(far.lat, far.lon)), 50., delta=0.5)
    data.slowdown_cameras = [far]
    self.assertEqual(self.publish(data), [far_point])

  def test_the_camera_joins_the_bump_and_the_curves_nearest_first(self):
    data = make_bump_data(bump=Bump(lat=37.5000, lon=127.0217, distance_m=150.),
                          camera=self.camera(), position=self.CAR)
    data.curve_points = [(37.5000, 127.0234, 12.)]
    self.assertEqual([p["velocity"] for p in self.publish(data)], [25 * CV.KPH_TO_MS, 12., 50 * CV.KPH_TO_MS])

  def test_an_invalid_localizer_drops_the_camera_too(self):
    data = make_bump_data(camera=self.camera(), position=self.CAR, localizer_valid=False)
    self.assertEqual(self.publish(data), [])

  def test_the_point_stays_put_while_the_car_approaches(self):
    """The point stays where it was placed, so the distance SCC-Map ramps its target down along
    shrinks steadily as the car closes in."""
    data = make_bump_data(camera=self.camera(), position=self.CAR)
    first = self.publish(data)[0]
    closer = Coordinate(37.5000, 127.0220)  # ~177 m further east, still outside the margin
    data.last_position = closer
    data.slowdown_cameras = [self.camera(car=closer)]
    second = self.publish(data)[0]
    self.assertEqual((second["latitude"], second["longitude"]), (first["latitude"], first["longitude"]))

  def test_a_camera_met_again_from_the_other_side_is_placed_anew(self):
    """Without dropping the anchor when the camera goes, a return trip would reuse a point on
    the far side of the camera and reach the limit only after passing it."""
    data = make_bump_data(camera=self.camera(), position=self.CAR)
    self.publish(data)                      # placed ~50 m west of the camera
    data.slowdown_cameras = []
    self.publish(data)                      # the camera went
    east = Coordinate(37.5000, 127.0314)    # ~503 m east of the camera, driving west
    data.last_position = east
    data.slowdown_cameras = [self.camera(car=east)]
    point = self.publish(data)[0]
    self.assertLess(point["longitude"], east.longitude)
    self.assertGreater(point["longitude"], self.AT.longitude)  # between the car and the camera


class TestSideRoadCamera(unittest.TestCase):
  """The sign keeps the wide cone; the slowdown only takes cameras inside the corridor. A
  30 km/h school-zone camera on a side street must not brake a car on the expressway. On a
  route, the route's own corridor takes the heading line's place -- only while the car is on it."""

  # Straight east for ~265 m, then bending north-east. The last-but-one vertex is ~100 m
  # north of the car's heading line: far outside CAMERA_CORRIDOR_M, but on the road.
  BEND = [(37.5000, 127.0200), (37.5000, 127.0230), (37.5003, 127.0245), (37.5009, 127.0260),
          (37.5018, 127.0270)]

  def publish_with(self, cameras, route=None):
    tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
    cams, links = str(tmp / "korea_cameras.sqlite"), str(tmp / "korea_links.sqlite")
    write_db(cams, SCHEMA_CAMERAS, lambda con: insert_cameras(con, cameras))
    write_db(links, SCHEMA_LINKS,
             lambda con: insert_links(con, [(80, "올림픽대로", [(37.5000, 127.0200), (37.5000, 127.0320)])]))
    data = make_data()
    if route is not None:
      data.route_source = SimpleNamespace(latest=lambda: route, set_position=lambda lat, lon: None)
    data.db = KoreaMapDB(cams, links)
    self.addCleanup(data.db.close)
    data.sm = SingleLocationSM(valid_fix(37.5000, 127.0200, heading_deg=90.))
    data.last_position = Coordinate(37.5000, 127.0200)
    data.update_location()
    data.publish_targets()
    return data

  def test_a_side_street_camera_shows_on_the_sign_but_does_not_brake(self):
    data = self.publish_with([(37.5009, 127.0228, 30, 0, CAMERA_ZONE)])  # ~250 m ahead, ~100 m north
    self.assertAlmostEqual(data.get_next_speed_limit_and_distance()[0], 30 * CV.KPH_TO_MS)
    self.assertEqual(json.loads(data.mem_params.values["MapTargetVelocities"]), [])

  def test_a_camera_on_the_road_still_brakes(self):
    data = self.publish_with([(37.5000, 127.0228, 30, 0, CAMERA_ZONE)])  # ~250 m straight ahead
    points = json.loads(data.mem_params.values["MapTargetVelocities"])
    self.assertEqual([p["velocity"] for p in points], [30 * CV.KPH_TO_MS])

  def test_on_the_route_a_camera_round_the_bend_brakes(self):
    data = self.publish_with([(37.5009, 127.0260, 30, 0, CAMERA_ZONE)], route=self.BEND)
    points = json.loads(data.mem_params.values["MapTargetVelocities"])
    self.assertEqual([p["velocity"] for p in points], [30 * CV.KPH_TO_MS])

  def test_on_the_route_a_side_street_camera_still_does_not_brake(self):
    straight = [(37.5000, 127.0200), (37.5000, 127.0320)]
    data = self.publish_with([(37.5009, 127.0228, 30, 0, CAMERA_ZONE)], route=straight)
    self.assertEqual(json.loads(data.mem_params.values["MapTargetVelocities"]), [])

  def test_off_the_route_a_camera_on_the_road_we_left_does_not_brake(self):
    """RouteSource keeps the old polyline until a reroute succeeds, which with no signal is
    minutes. Here the car has left it for a road ~100 m south: the old road's camera is on
    that route but not on ours."""
    left_behind = [(37.5009, 127.0200), (37.5009, 127.0320)]
    data = self.publish_with([(37.5009, 127.0228, 30, 0, CAMERA_ZONE)], route=left_behind)
    self.assertEqual(json.loads(data.mem_params.values["MapTargetVelocities"]), [])

  def test_off_the_route_a_camera_on_the_current_road_still_brakes(self):
    left_behind = [(37.5009, 127.0200), (37.5009, 127.0320)]
    data = self.publish_with([(37.5000, 127.0228, 30, 0, CAMERA_ZONE)], route=left_behind)
    self.assertEqual([p["velocity"] for p in json.loads(data.mem_params.values["MapTargetVelocities"])],
                     [30 * CV.KPH_TO_MS])
    self.assertEqual(data.route_source.latest(), left_behind)


class TestCurvesOnlyOnTheRoute(unittest.TestCase):
  """The curves follow the slowdown camera's rule: the route's curves count only while the car
  is on the route. RouteSource keeps a polyline the car has left until a reroute succeeds --
  3 s at best, minutes with no signal, and again every time Tesla's nav and the phone's route line
  disagree about the way. A curve on that road is not on ours, and slowing for it is a phantom brake."""

  # ~97 m east, then ~100 m north: a corner worth ~12 m/s.
  CORNER = [(37.5000, 127.0200), (37.5000, 127.0211), (37.5009, 127.0211)]

  def curves_at(self, lat, lon):
    data = make_data()
    data.read_bump_params = lambda: None
    data.read_camera_params = lambda: None
    data.update_destination = lambda: None
    data.sm = SimpleNamespace(update=lambda rate: None)
    data.update_location = lambda: None  # keeps the route and position set below
    data.publish = lambda: None
    data.publish_targets = lambda: None
    data.route = self.CORNER
    data.last_position = Coordinate(lat, lon)
    data.tick()
    return data.curve_points

  def test_on_the_route_the_corner_ahead_is_a_target(self):
    self.assertEqual([(lat, lon) for lat, lon, _ in self.curves_at(37.5000, 127.0200)], [(37.5000, 127.0211)])

  def test_off_the_route_its_corner_is_not_a_target(self):
    self.assertEqual(self.curves_at(37.4991, 127.0200), [])  # ~100 m south, on a road the route left


class TestSection(unittest.TestCase):
  START = Camera(lat=37.6000, lon=127.0000, limit_kph=100, distance_m=4., section_m=0, kind=CAMERA_SECTION)
  END = Camera(lat=37.6000, lon=127.0600, limit_kph=100, distance_m=5286., section_m=0, kind=CAMERA_SECTION_END)
  START2 = Camera(lat=37.6000, lon=127.0600, limit_kph=100, distance_m=4., section_m=0, kind=CAMERA_SECTION)
  END2 = Camera(lat=37.6000, lon=127.1200, limit_kph=100, distance_m=5286., section_m=0, kind=CAMERA_SECTION_END)
  ALONG = [(37.6000, 126.9990), (37.6000, 127.1300)]  # a route line along the road
  NOTHING = SimpleNamespace(section_starts_near=lambda lat, lon: [], section_end_ahead=lambda *a, **k: None)

  def make(self, starts=(), end=None):
    data = make_data()
    data.last_bearing = 90.
    data.db = SimpleNamespace(section_starts_near=lambda lat, lon: list(starts),
                              section_end_ahead=lambda lat, lon, heading, limit, route=None: end)
    return data

  def test_a_start_with_an_end_ahead_opens_the_section(self):
    data = self.make(starts=[self.START], end=self.END)
    data.update_section(37.6000, 127.0000)
    self.assertEqual(data.section.limit_kph, 100)
    self.assertAlmostEqual(data.section.max_travel_m, 5286. * 1.5 + 2000.)

  def test_a_start_without_an_end_ahead_opens_nothing(self):
    data = self.make(starts=[self.START], end=None)
    data.update_section(37.6000, 127.0000)
    self.assertIsNone(data.section)

  def test_passing_the_end_camera_closes_the_section(self):
    data = self.make(starts=[self.START], end=self.END)
    data.update_section(37.6000, 127.0000)
    data.db = self.NOTHING
    data.update_section(37.6000, 127.0300)
    self.assertIsNotNone(data.section)
    data.update_section(37.6000, 127.0600)
    self.assertIsNone(data.section)

  def test_driving_far_past_the_expected_length_gives_up(self):
    short = Camera(lat=37.6000, lon=127.0600, limit_kph=100, distance_m=100., section_m=0, kind=CAMERA_SECTION_END)
    data = self.make(starts=[self.START], end=short)
    data.update_section(37.6000, 127.0000)  # may drive 100 * 1.5 + 2000 = 2150 m
    data.db = self.NOTHING
    data.update_section(37.6200, 127.0000)  # ~2.2 km north, nowhere near the end camera
    self.assertIsNone(data.section)

  def test_a_start_across_a_divided_road_opens_nothing(self):
    # the other carriageway's start, 20 m left of our heading line: 3 of the 5 sections opened on 2026-10-07
    across = Camera(lat=37.60018, lon=127.0000, limit_kph=100, distance_m=20., section_m=0, kind=CAMERA_SECTION)
    data = self.make(starts=[across], end=self.END)
    data.update_section(37.6000, 127.0000)
    self.assertIsNone(data.section)

  def test_a_start_on_our_side_or_in_the_median_still_opens(self):
    # our gantries stood 4 m left to 13 m right of the car on 2026-10-07; one in the median, 6 m left
    for name, lat in (("13 m right", 37.59988), ("6 m left", 37.60005)):
      with self.subTest(name):
        start = Camera(lat=lat, lon=127.0000, limit_kph=100, distance_m=13., section_m=0, kind=CAMERA_SECTION)
        data = self.make(starts=[start], end=self.END)
        data.update_section(37.6000, 127.0000)
        self.assertIsNotNone(data.section)

  def test_section_cameras_off_means_no_section(self):
    data = self.make(starts=[self.START], end=self.END)
    data.camera_kinds = frozenset()
    data.update_section(37.6000, 127.0000)
    self.assertIsNone(data.section)

  def pass_the_end(self, route=(), start_between=False, start2=None):
    """Open the section, then reach its end camera, where a same-limit start camera stands (beside it
    unless start2 says otherwise) and another end camera of that limit lies ahead. Returns the data and
    the first section."""
    start2 = start2 or self.START2
    data = self.make(starts=[self.START], end=self.END)
    data.route = list(route)
    data.update_section(37.6000, 127.0000)
    first = data.section
    data.db = SimpleNamespace(section_starts_near=lambda lat, lon: [start2],
                              section_end_ahead=lambda lat, lon, heading, limit, route=None: self.END2,
                              section_start_between=lambda lat, lon, heading, end, route, passed: start_between)
    data.update_section(37.6000, 127.0600)
    return data, first

  def test_on_a_route_a_section_starting_where_the_last_one_ends_gets_its_own_start(self):
    data, first = self.pass_the_end(route=self.ALONG)
    self.assertIsNot(data.section, first)
    self.assertEqual(data.section.end_lon, 127.1200)
    self.assertGreater(data.section.started, first.started)

  def test_off_a_route_a_start_beside_the_end_just_passed_opens_nothing(self):
    # most likely the other direction's start: the end it finds ahead belongs to another section
    data, _ = self.pass_the_end()
    self.assertIsNone(data.section)

  def test_off_a_route_the_start_across_the_road_just_before_the_end_opens_nothing(self):
    # the other direction's start, 66 m before our end camera and 29 m across the road: 72 m from it
    across = Camera(lat=37.60026, lon=127.05925, limit_kph=100, distance_m=30., section_m=0, kind=CAMERA_SECTION)
    data, _ = self.pass_the_end(start2=across)
    self.assertIsNone(data.section)

  def test_off_a_route_a_start_past_the_end_still_opens(self):
    # a section that begins 100 m after ours ends
    past = Camera(lat=37.6000, lon=127.06113, limit_kph=100, distance_m=100., section_m=0, kind=CAMERA_SECTION)
    data, _ = self.pass_the_end(start2=past)
    self.assertIsNotNone(data.section)

  def test_on_a_route_a_start_in_between_keeps_the_start_beside_the_end_from_opening(self):
    data, _ = self.pass_the_end(route=self.ALONG, start_between=True)
    self.assertIsNone(data.section)

  def test_a_start_beside_an_end_left_well_behind_opens_again(self):
    # back the other way later in the drive: the other direction's section opens there as usual
    data, _ = self.pass_the_end()
    stub = data.db
    data.db = self.NOTHING
    data.update_section(37.6000, 127.0630)  # ~260 m on: no start beside the end is in reach from here
    data.db = stub
    data.update_section(37.6000, 127.0600)
    self.assertIsNotNone(data.section)

  def test_opening_and_closing_are_logged_without_where(self):
    with mock.patch("openpilot.sunnypilot.mapd.live_map_data.korea_map_data.cloudlog") as log:
      data = self.make(starts=[self.START], end=self.END)
      data.update_section(37.6000, 127.0000)
      data.db = self.NOTHING
      data.update_section(37.6000, 127.0600)
    lines = [call.args[0] % call.args[1:] for call in log.info.call_args_list]
    self.assertEqual(len(lines), 2, lines)
    self.assertIn("opened", lines[0])
    self.assertIn("passed its end camera", lines[1])
    for line in lines:
      self.assertIn("100 km/h", line)
      self.assertNotIn("37.6", line)
      self.assertNotIn("127.", line)

  def test_every_other_way_a_section_ends_is_logged_with_its_reason(self):
    short = Camera(lat=37.6000, lon=127.0600, limit_kph=100, distance_m=100., section_m=0, kind=CAMERA_SECTION_END)

    def drive_past_its_length(data):
      data.update_section(37.6200, 127.0000)  # ~2.2 km north, past 100 * 1.5 + 2000 m

    def turn_the_cameras_off(data):
      data.camera_kinds = frozenset()
      data.update_section(37.6000, 127.0010)

    def close_the_source(data):
      data.db = None
      data.close()

    for reason, end_it in (("drove past its length", drive_past_its_length), ("section cameras off", turn_the_cameras_off),
                           ("map source closed", close_the_source)):
      with self.subTest(reason), mock.patch("openpilot.sunnypilot.mapd.live_map_data.korea_map_data.cloudlog") as log:
        data = self.make(starts=[self.START], end=short)
        data.update_section(37.6000, 127.0000)
        data.db = self.NOTHING
        end_it(data)
        self.assertIsNone(data.section)
        last = log.info.call_args_list[-1].args
        self.assertIn(f"({reason})", last[0] % last[1:])

  def test_the_section_goes_to_shared_memory(self):
    data = self.make(starts=[self.START], end=self.END)
    data.last_position = Coordinate(37.6000, 127.0000)
    data.update_section(37.6000, 127.0000)
    data.publish_targets()
    self.assertAlmostEqual(data.mem_params.values["KoreaSectionSpeedLimit"], 100 * CV.KPH_TO_MS)
    self.assertGreater(data.mem_params.values["KoreaSectionStart"], 0.)
    self.assertEqual(data.mem_params.values["KoreaSectionStart"], data.section.started)
    data.section = None
    data.publish_targets()
    self.assertEqual(data.mem_params.values["KoreaSectionSpeedLimit"], 0.)
    self.assertEqual(data.mem_params.values["KoreaSectionStart"], 0.)

  def test_closing_the_source_drops_the_section(self):
    """A database error or a source switch closes the source. SpeedLimitAssist polls the section
    params and has no idea who last wrote them, so the last section must not stay there."""
    data = self.make(starts=[self.START], end=self.END)
    data.update_section(37.6000, 127.0000)
    data.db = None  # close() also runs before the database has opened
    data.close()
    self.assertIsNone(data.section)
    self.assertEqual(data.mem_params.values["KoreaSectionSpeedLimit"], 0.)
    self.assertEqual(data.mem_params.values["KoreaSectionStart"], 0.)


class TestSectionAtItsEnd(unittest.TestCase):
  """update_section over a real database, driving east at about 35 m a tick (1 Hz at 125 km/h) through a
  100 km/h section whose end has the westbound start beside it, with another 100 km/h section's end
  further east. Off a route nothing opens at our end; on a route a section to that end opens there
  unless a start lies in between."""
  CAMERAS = [
    (37.6000, 127.0000, 100, 0, CAMERA_SECTION),
    (37.6000, 127.0600, 100, 0, CAMERA_SECTION_END),
    (37.60001, 127.06001, 100, 0, CAMERA_SECTION),      # westbound start, beside our end
    (37.60001, 127.00001, 100, 0, CAMERA_SECTION_END),  # westbound end, beside our start
    (37.6000, 127.2100, 100, 0, CAMERA_SECTION_END),    # another 100 km/h section's end, ~13 km east of ours
  ]
  NEXT_START = (37.6000, 127.1500, 100, 0, CAMERA_SECTION)  # that section's start
  ALONG = [(37.6000, 126.9900), (37.6000, 127.3000)]

  def drive(self, cameras, route=()):
    """The end camera of the open section at each tick, by longitude; None for no section."""
    tmp = self.enterContext(tempfile.TemporaryDirectory())
    cams, links = os.path.join(tmp, "cameras.sqlite"), os.path.join(tmp, "links.sqlite")
    write_db(cams, SCHEMA_CAMERAS, lambda con: insert_cameras(con, cameras))
    write_db(links, SCHEMA_LINKS, lambda con: insert_links(con, [(100, "road", self.ALONG)]))
    data = make_data()
    data.db = KoreaMapDB(cams, links)
    self.addCleanup(data.db.close)
    data.last_bearing = 90.
    data.route = list(route)
    seen = {}
    for i in range(560):
      lon = round(126.9990 + i * 0.0004, 4)
      data.update_section(37.6000, lon)
      seen[lon] = data.section.end_lon if data.section is not None else None
    return seen

  @staticmethod
  def ends_open(seen, west, east):
    return {end for lon, end in seen.items() if west < lon < east and end is not None}

  def test_off_a_route_nothing_opens_at_the_end(self):
    seen = self.drive(self.CAMERAS)
    self.assertEqual(self.ends_open(seen, 127.0000, 127.0588), {127.0600})
    self.assertEqual(self.ends_open(seen, 127.0596, 127.2200), set())

  def test_off_a_route_nothing_opens_at_an_end_with_the_westbound_start_across_the_road_before_it(self):
    # the westbound start 66 m before our end camera and 29 m across the road, 72 m from it
    cameras = [*self.CAMERAS[:2], (37.60026, 127.05925, 100, 0, CAMERA_SECTION), *self.CAMERAS[3:]]
    seen = self.drive(cameras)
    self.assertEqual(self.ends_open(seen, 127.0000, 127.0588), {127.0600})
    self.assertEqual(self.ends_open(seen, 127.0596, 127.2200), set())

  def test_on_a_route_a_section_starting_at_the_end_opens_there(self):
    seen = self.drive(self.CAMERAS, route=self.ALONG)
    self.assertEqual(self.ends_open(seen, 127.0596, 127.2048), {127.2100})

  def test_the_next_section_opens_at_its_own_start(self):
    for name, route in (("off a route", ()), ("on a route", self.ALONG)):
      with self.subTest(name):
        seen = self.drive(self.CAMERAS + [self.NEXT_START], route=route)
        self.assertEqual(self.ends_open(seen, 127.0596, 127.1492), set())
        self.assertEqual(self.ends_open(seen, 127.1496, 127.2048), {127.2100})


def signal_camera(limit, distance, lat, lon, facing=FACING_UNKNOWN):
  return Camera(lat=lat, lon=lon, limit_kph=limit, distance_m=distance, section_m=0, kind=CAMERA_SIGNAL, facing=facing)


class TestCameraPassHold(unittest.TestCase):
  """Past a camera known to photograph the rear, its limit holds at the car until camera_pass_hold metres past it: a
  후면 camera photographs the rear plate after the car has passed."""

  POLE = (37.5000, 127.0204)  # ~35 m east of where valid_fix puts the car
  M_PER_DEG_LON = 88200.      # at 37.5 N

  def pass_pole(self, camera):
    """Two update_locations: next_camera answers the camera, then lets it go."""
    data = make_data()
    data.sm = SingleLocationSM(valid_fix())
    ahead = [camera]
    data.db = SimpleNamespace(
      reload_if_changed=lambda: False,
      current_link=lambda *a, **k: None,
      next_camera=lambda *a, **k: ahead[0],
      cameras_ahead=lambda *a, **k: [c for c in ahead if c is not None],
      next_bump=lambda *a, **k: None,
      section_starts_near=lambda *a, **k: [],
      section_end_ahead=lambda *a, **k: None,
      close=lambda: None,
    )
    data.update_location()
    ahead[0] = None
    data.update_location()
    return data

  def targets(self, data, past_m):
    """MapTargetVelocities with the car past_m metres east of the pole."""
    data.last_position = Coordinate(self.POLE[0], self.POLE[1] + past_m / self.M_PER_DEG_LON)
    data.publish_targets()
    return json.loads(data.mem_params.values["MapTargetVelocities"])

  def test_the_limit_holds_at_the_car_past_a_camera_known_to_photograph_the_rear(self):
    for facing in (FACING_REAR, FACING_BOTH):
      with self.subTest(facing=facing):
        data = self.pass_pole(signal_camera(50, 35., *self.POLE, facing=facing))
        points = self.targets(data, 40.)
        self.assertEqual(len(points), 1)
        self.assertEqual((points[0]["latitude"], points[0]["longitude"]), (data.last_position.latitude, data.last_position.longitude))
        self.assertAlmostEqual(points[0]["velocity"], 50 * CV.KPH_TO_MS)

  def test_it_lets_go_past_the_hold_for_good(self):
    data = self.pass_pole(signal_camera(50, 35., *self.POLE, facing=FACING_REAR))
    self.assertEqual(self.targets(data, 70.), [])
    self.assertEqual(self.targets(data, 40.), [])  # a fix jumping back does not bring it back

  def test_the_camera_ahead_keeps_its_own_ramp(self):
    data = self.pass_pole(signal_camera(50, 35., *self.POLE, facing=FACING_REAR))
    data.slowdown_cameras = [signal_camera(30, 290., self.POLE[0], self.POLE[1] + 300. / self.M_PER_DEG_LON)]
    points = self.targets(data, 10.)
    self.assertEqual([p["velocity"] for p in points], [50 * CV.KPH_TO_MS, 30 * CV.KPH_TO_MS])

  def test_closing_the_source_drops_it(self):
    data = self.pass_pole(signal_camera(50, 35., *self.POLE, facing=FACING_REAR))
    data.close()
    self.assertEqual(self.targets(data, 10.), [])

  def test_the_pass_is_logged_with_the_facing_and_the_hold_but_not_where(self):
    with mock.patch("openpilot.sunnypilot.mapd.live_map_data.korea_map_data.cloudlog") as log:
      self.pass_pole(signal_camera(50, 35., *self.POLE, facing=FACING_REAR))
      self.pass_pole(signal_camera(50, 35., *self.POLE, facing=FACING_FRONT))
    lines = [call.args[0] % call.args[1:] for call in log.info.call_args_list]
    self.assertEqual([line for line in lines if "passed" in line],
                     ["korea_map: passed a 50 km/h camera facing rear, holding 60 m", "korea_map: passed a 50 km/h camera facing front"])


M_PER_DEG_LON = 88200.  # at 37.5 N


def gps_lost(m):
  """The fuser dead-reckoning with no GPS, m metres east of east(0): a fix, but no gpsOK."""
  return SimpleNamespace(**{**vars(valid_fix(37.5000, 127.0200 + m / M_PER_DEG_LON)), "gpsOK": False})


NO_FIX = SimpleNamespace(hasFix=False, gpsOK=False)  # the fuser has given up


class TestCarryAlongTheRoute(unittest.TestCase):
  """Once the GPS fuser gives up in a long tunnel, the car goes on along the phone's route line by vEgo."""

  LINE = [(37.5000, 127.0200), (37.5000, 127.0200 + 20000. / M_PER_DEG_LON)]  # 20 km east

  def drive(self, *fixes, v_ego=25., latest=None):
    """One update_location a second per fix, at v_ego."""
    data = make_data()
    data.last_position = data.last_bearing = None
    line = self.LINE
    data.route_source = SimpleNamespace(latest=latest or (lambda: line), set_position=lambda lat, lon: None)
    car = SimpleNamespace(vEgo=v_ego)
    for t, fix in enumerate(fixes):
      data.sm = StubSM({'gpsLocationSP': fix, 'carState': car})
      with mock.patch("openpilot.sunnypilot.mapd.live_map_data.korea_map_data.time.monotonic", return_value=float(t)):
        data.update_location()
    return data

  def east_of_start(self, data):
    return (data.last_position.longitude - self.LINE[0][1]) * M_PER_DEG_LON

  def test_the_car_goes_on_along_the_line_once_the_fuser_gives_up(self):
    data = self.drive(valid_fix(), gps_lost(25.), NO_FIX, NO_FIX)
    self.assertTrue(data.localizer_valid)
    self.assertAlmostEqual(self.east_of_start(data), 75., delta=1.)
    self.assertAlmostEqual(data.last_position.latitude, 37.5, places=5)
    self.assertAlmostEqual(data.last_bearing, 90., delta=1.)
    self.assertEqual(data.route, self.LINE)  # on the line, so it is still the route the lookups get

  def test_while_the_fuser_still_has_a_fix_its_place_stands(self):
    data = self.drive(valid_fix(), gps_lost(30.))
    self.assertAlmostEqual(self.east_of_start(data), 30., delta=.1)

  def test_without_a_route_line_the_fix_goes_as_before(self):
    data = self.drive(valid_fix(), NO_FIX, latest=list)
    self.assertFalse(data.localizer_valid)
    self.assertAlmostEqual(self.east_of_start(data), 0., delta=.1)

  def test_a_gps_fix_off_the_line_carries_nothing(self):
    data = self.drive(valid_fix(37.5000 + 100. / 111000., 127.0200), NO_FIX)  # 100 m north: another road
    self.assertFalse(data.localizer_valid)

  def test_a_new_line_carries_nothing(self):
    # the phone rerouted: how far along the old line says nothing about the new one
    data = self.drive(valid_fix(), NO_FIX, latest=lambda: list(self.LINE))
    self.assertFalse(data.localizer_valid)

  def test_it_stops_at_the_end_of_the_line(self):
    data = self.drive(valid_fix(), NO_FIX, NO_FIX, v_ego=12000.)  # 24 km in two ticks: past the 20 km line
    self.assertFalse(data.localizer_valid)

  def test_it_stops_at_the_carry_limit(self):
    with mock.patch("openpilot.sunnypilot.mapd.live_map_data.korea_map_data.ROUTE_CARRY_MAX_M", 60.):
      self.assertTrue(self.drive(valid_fix(), NO_FIX, NO_FIX).localizer_valid)  # 50 m
      self.assertFalse(self.drive(valid_fix(), NO_FIX, NO_FIX, NO_FIX).localizer_valid)  # 75 m

  def test_it_logs_how_far_vego_was_off_but_never_where(self):
    with mock.patch("openpilot.sunnypilot.mapd.live_map_data.korea_map_data.cloudlog") as log:
      self.drive(valid_fix(), NO_FIX, NO_FIX, valid_fix(37.5000, 127.0200 + 80. / M_PER_DEG_LON))
    lines = [call.args[0] % call.args[1:] for call in log.info.call_args_list]
    self.assertEqual([line for line in lines if "carry" in line], [
      "korea_map: GPS fuser gave up 25 m after the last GPS fix on the route line; carrying the car along it",
      "korea_map: GPS back after carrying the car 50 m along the route line, +5 m from where vEgo put it",
    ])


DB_CAMERA = Camera(lat=37.5000, lon=127.0300, limit_kph=80, distance_m=882., section_m=0, kind=CAMERA_SPEED)
DB_BUMP = Bump(lat=37.5000, lon=127.0240, distance_m=353.)


def east(m):
  """m metres east of where the car starts in phone_tick."""
  return 37.5000, 127.0200 + m / M_PER_DEG_LON


def phone_item(kind="cam", m=100., limit=50, rear=False, signal=False, d=None):
  lat, lon = east(m)
  return PhoneItem(kind=kind, lat=lat, lon=lon, limit_kph=limit, distance_m=m if d is None else d, age_s=.3, rear=rear,
                   signal=signal)


def phone_nav(*items, gps_age_s=.5, sdk_age_s=.5):
  return ExternalNav(received_at=time.monotonic(), items=tuple(items), gps_age_s=gps_age_s, sdk_age_s=sdk_age_s)


def phone_tick(*navs, starts=(), end=None, near=lambda *a: [], **attrs):
  """One update_location per datagram (None: no fresh one), heading east from east(0) by 30 m a tick. The database
  always answers DB_CAMERA and DB_BUMP, so a test sees which source won, and starts and end for sections. near is
  cameras_near: (lat, lon, limit_kph, radius_m) -> the database cameras the phone's camera matches."""
  data = make_data(external=StubExternal(None))
  for key, value in attrs.items():
    setattr(data, key, value)
  data.db = SimpleNamespace(reload_if_changed=lambda: False, current_link=lambda *a, **k: None,
                            next_camera=lambda *a, **k: DB_CAMERA, cameras_ahead=lambda *a, **k: [DB_CAMERA],
                            next_bump=lambda *a, **k: DB_BUMP,
                            section_starts_near=lambda *a, **k: list(starts), section_end_ahead=lambda *a, **k: end,
                            cameras_near=near, close=lambda: None)
  for i, nav in enumerate(navs):
    data.external.nav = nav
    data.sm = SingleLocationSM(valid_fix(*east(30. * i)))
    data.update_location()
  return data


class TestPhoneItems(unittest.TestCase):
  """TesPilot's cameras and bumps stand in for the database's while the phone can see."""

  def test_a_phone_camera_brakes_in_place_of_the_database_one(self):
    data = phone_tick(phone_nav(phone_item(limit=50)))
    self.assertEqual(data.camera.limit_kph, 50)
    self.assertEqual(data.slowdown_cameras, [data.camera])
    self.assertAlmostEqual(data.camera.distance_m, 100., delta=1.)
    self.assertEqual((data.camera.kind, data.camera.facing), (CAMERA_SPEED, FACING_UNKNOWN))

  def test_without_the_phone_the_database_is_used(self):
    data = phone_tick(None)
    self.assertIs(data.camera, DB_CAMERA)
    self.assertIs(data.bump, DB_BUMP)

  @parameterized.expand([
    ("both SDKs went quiet", phone_nav(phone_item(), sdk_age_s=11.)),
    ("no SDK has spoken", phone_nav(phone_item(), sdk_age_s=None)),
    ("the sender keeps no item list", ExternalNav(received_at=time.monotonic(), speed_limit_kph=60.)),
    ("a phone with a stale GPS lists nothing", phone_nav(gps_age_s=6.)),
    ("a phone with no GPS fix yet lists nothing", phone_nav(gps_age_s=None)),
  ])
  def test_the_database_takes_over_when(self, _, nav):
    self.assertIs(phone_tick(nav).camera, DB_CAMERA)

  def test_a_phone_without_a_fix_still_names_the_cameras_it_lists(self):
    data = phone_tick(phone_nav(phone_item(limit=50), gps_age_s=60.))
    self.assertEqual(data.camera.limit_kph, 50)

  def test_nothing_ahead_on_the_phone_is_no_camera_and_no_bump(self):
    data = phone_tick(phone_nav())
    self.assertIsNone(data.camera)
    self.assertIsNone(data.bump)

  def test_the_phone_kinds_land_on_the_database_kinds(self):
    def camera(**kw):
      return phone_camera(phone_item(**kw), *east(0))
    self.assertEqual(camera(signal=True).kind, CAMERA_SIGNAL)
    self.assertEqual(camera(rear=True).facing, FACING_REAR)
    self.assertEqual(camera(kind="sec_start").kind, CAMERA_SECTION)
    self.assertEqual(camera(kind="sec_end").kind, CAMERA_SECTION_END)
    for kw in ({"kind": "bump", "limit": 0}, {"kind": "sec"}, {"limit": 0}):
      self.assertIsNone(camera(**kw))

  def test_a_kind_switched_off_or_an_excluded_camera_gives_way_to_the_next(self):
    items = (phone_item(m=100., limit=30, signal=True), phone_item(m=300., limit=60))
    self.assertEqual(phone_tick(phone_nav(*items), camera_kinds=frozenset({CAMERA_SPEED})).camera.limit_kph, 60)
    self.assertEqual(phone_tick(phone_nav(*items), camera_exclude=(east(100.),)).camera.limit_kph, 60)

  def test_a_lower_limit_behind_the_nearest_phone_camera_brakes_too(self):
    data = phone_tick(phone_nav(*(phone_item(m=m, limit=limit) for m, limit in ((100., 80), (300., 100), (400., 80), (600., 50)))))
    self.assertEqual(data.camera.limit_kph, 80)  # the sign stays with the nearest
    self.assertEqual([c.limit_kph for c in data.slowdown_cameras], [80, 50])

  def test_items_beyond_where_the_database_looks_are_not_taken(self):
    """Kakao starts with the list it had where the app last ran, which may be another town."""
    self.assertEqual(phone_tick(phone_nav(phone_item(m=3000.), phone_item(m=500., limit=60))).camera.limit_kph, 60)
    self.assertIsNone(phone_tick(phone_nav(phone_item("bump", m=800., limit=0))).bump)
    self.assertIsNotNone(phone_tick(phone_nav(phone_item("bump", m=600., limit=0))).bump)  # on our road, whatever its limit

  def test_a_phone_bump_is_measured_from_the_car(self):
    data = phone_tick(phone_nav(phone_item("bump", m=80., limit=0)))
    self.assertAlmostEqual(data.bump.distance_m, 80., delta=1.)

  def test_a_camera_the_phone_lets_go_close_by_was_passed(self):
    data = phone_tick(phone_nav(phone_item(m=40., rear=True)), phone_nav(phone_item(m=400., limit=60)))
    self.assertEqual(data.camera_recent[0][:3], (*east(40.), 50))
    self.assertIsNotNone(data._pass_hold)

  def test_the_switch_is_logged_once_each_way_without_where(self):
    with mock.patch("openpilot.sunnypilot.mapd.live_map_data.korea_map_data.cloudlog") as log:
      phone_tick(phone_nav(phone_item()), phone_nav(phone_item()), None, None)
    calls = [c.args for c in log.info.call_args_list if c.args[0].startswith("korea_map: cameras and bumps")]
    self.assertEqual([c[1] for c in calls], ["the phone app", "the database"])

  def test_no_phone_at_all_logs_nothing(self):
    with mock.patch("openpilot.sunnypilot.mapd.live_map_data.korea_map_data.cloudlog") as log:
      phone_tick(None, None)
    self.assertFalse([c for c in log.info.call_args_list if c.args[0].startswith("korea_map: cameras and bumps")])

  def test_the_database_still_opens_a_section_while_the_phone_brakes(self):
    start = Camera(lat=37.5000, lon=127.0200, limit_kph=100, distance_m=4., section_m=0, kind=CAMERA_SECTION)
    lat, lon = east(5000.)
    end = Camera(lat=lat, lon=lon, limit_kph=100, distance_m=5000., section_m=0, kind=CAMERA_SECTION_END)
    data = phone_tick(phone_nav(phone_item(limit=60)), starts=[start], end=end)
    self.assertEqual(data.camera.limit_kph, 60)
    self.assertEqual(data.section.limit_kph, 100)

  def test_the_sign_ahead_follows_the_filtered_camera_not_the_phones_own_first_item(self):
    """The app sends its first item as next_speed_limit_*; the sign must not bypass the kind toggles and the exclusions."""
    def sign(**attrs):
      nav = phone_nav(phone_item(m=100., limit=30, signal=True))
      nav.raw = {"next_speed_limit_kph": 30, "next_speed_limit_distance_m": 100}  # the app still sends them; ignored
      return phone_tick(nav, **attrs).get_next_speed_limit_and_distance()
    self.assertEqual(sign(camera_kinds=frozenset({CAMERA_SPEED})), (0., 0.))
    self.assertEqual(sign(camera_exclude=(east(100.),)), (0., 0.))
    limit, distance = sign()
    self.assertAlmostEqual(limit, 30 * CV.KPH_TO_MS, places=9)
    self.assertAlmostEqual(distance, 100., delta=1.)

  def test_the_phone_still_brakes_when_there_is_no_database(self):
    data = make_data(external=StubExternal(phone_nav(phone_item(limit=50), phone_item("bump", m=80., limit=0))))
    data.sm = SingleLocationSM(valid_fix(*east(0)))
    data.update_location()
    self.assertIsNone(data.db)
    self.assertEqual(data.camera.limit_kph, 50)
    self.assertAlmostEqual(data.bump.distance_m, 80., delta=1.)

  @parameterized.expand([sqlite3.DatabaseError("database disk image is malformed"),
                         struct.error("unpack requires a buffer of 16 bytes")])
  def test_the_phone_still_brakes_when_the_database_query_fails(self, exc):
    db = ExplodingDB(exc)
    data = make_data(external=StubExternal(phone_nav(phone_item(limit=50), phone_item("bump", m=80., limit=0))))
    data.sm = SingleLocationSM(valid_fix(*east(0)))
    data.db = db
    data.update_location()
    self.assertIsNone(data.db)
    self.assertTrue(db.closed)
    self.assertEqual(data.camera.limit_kph, 50)
    self.assertAlmostEqual(data.bump.distance_m, 80., delta=1.)

  def test_no_position_yet_fills_nothing_and_does_not_raise(self):
    data = make_data(external=StubExternal(phone_nav(phone_item(limit=50))))
    data.sm = location_message()  # no fix, so last_position stays unset
    data.last_position = None
    data.update_location()
    self.assertIsNone(data.camera)
    self.assertIsNone(data.bump)

  def test_a_phone_item_that_breaks_leaves_no_camera_and_keeps_the_database(self):
    with mock.patch("openpilot.sunnypilot.mapd.live_map_data.korea_map_data.phone_camera", side_effect=ValueError):
      data = phone_tick(phone_nav(phone_item()))
    self.assertIsNone(data.camera)
    self.assertIsNotNone(data.db)
    self.assertFalse(data.open_failed)


class MapTickTestCase(unittest.TestCase):
  """Whole ticks: settings, positions, phone data and a real database in, what leaves for the controller and the sign out."""

  LINE = TestCarryAlongTheRoute.LINE  # the phone's route line, due east through every place east() gives

  def drive(self, *fixes, nav=None, cameras=(), bumps=(), line=None, **settings):
    """One tick a second per fix at 25 m/s; cameras are (m east, limit, kind[, facing]) and bumps (m east, kind)."""
    tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
    cams, links, bmps = (str(tmp / f"korea_{name}.sqlite") for name in ("cameras", "links", "bumps"))
    write_db(cams, SCHEMA_CAMERAS, lambda con: insert_cameras(con, [(*east(m), limit, 0, *rest) for m, limit, *rest in cameras]))
    write_db(links, SCHEMA_LINKS, lambda con: insert_links(con, [(80, "road", [east(0), east(1000)])]))
    write_db(bmps, SCHEMA_BUMPS, lambda con: insert_bumps(con, [(*east(m), kind) for m, kind in bumps]))

    data = make_data(external=StubExternal(nav))
    data.params.values.update({"KoreaCameraPassHold": 60,
                               "KoreaCameraMobileExclude": True, "KoreaSpeedBumpEnabled": True, "KoreaSpeedBumpArchSpeed": 25,
                               **dict.fromkeys(CAMERA_KIND_PARAMS.values(), True), **settings})
    data.db = KoreaMapDB(cams, links, bmps)
    self.addCleanup(data.db.close)
    data.last_position = data.last_bearing = None
    if line is not None:
      data.route_source = SimpleNamespace(latest=lambda: line, closed=lambda: False, set_position=lambda lat, lon: None)
    self.published = []
    data.pm = SimpleNamespace(send=lambda service, message: self.published.append(message.liveMapDataSP))
    self.data = data
    for t, fix in enumerate(fixes):
      data.sm = StubSM({'gpsLocationSP': fix, 'carState': SimpleNamespace(vEgo=25.)})
      with mock.patch("openpilot.sunnypilot.mapd.live_map_data.korea_map_data.time.monotonic", return_value=float(t)):
        data.tick()

  def targets(self):
    """The slowdown targets SCC-Map gets, km/h, nearest first."""
    return [round(p["velocity"] * CV.MS_TO_KPH) for p in json.loads(self.data.mem_params.values["MapTargetVelocities"])]

  def sign(self):
    """The limit on the speed limit ahead sign, km/h; 0 for none."""
    return round(self.published[-1].speedLimitAhead * CV.MS_TO_KPH)


class TestCameraSlowdownToggle(MapTickTestCase):
  """KoreaCameraSpeedEnabled is the one toggle for speed, signal, zone and mobile cameras, whichever source they come from.
  구간단속 has its own."""

  @parameterized.expand([CAMERA_SPEED, CAMERA_SIGNAL, CAMERA_ZONE])
  def test_off_drops_a_database_camera(self, kind):
    self.drive(valid_fix(), cameras=[(300., 50, kind)], KoreaCameraSpeedEnabled=False)
    self.assertEqual((self.targets(), self.sign()), ([], 0))

  def test_off_drops_every_phone_camera_whatever_the_mobile_exclusion_says(self):
    for name, extra in (("speed", {}), ("signal", {"sig": True}), ("mobile", {"c": "t7"})):
      with self.subTest(name):
        self.drive(valid_fix(), nav=parsed_nav(entry(300., **extra)), KoreaCameraSpeedEnabled=False, KoreaCameraMobileExclude=False)
        self.assertEqual((self.targets(), self.sign()), ([], 0))

  def test_off_keeps_the_section_cameras(self):
    self.drive(valid_fix(), cameras=[(300., 100, CAMERA_SECTION)], KoreaCameraSpeedEnabled=False)
    self.assertEqual((self.targets(), self.sign()), ([100], 100))
    self.drive(valid_fix(), nav=parsed_nav(entry(300., limit=100, k="sec_start")), KoreaCameraSpeedEnabled=False)
    self.assertEqual((self.targets(), self.sign()), ([100], 100))

  @parameterized.expand([CAMERA_SPEED, CAMERA_SIGNAL, CAMERA_ZONE])
  def test_the_section_toggle_leaves_the_others_on(self, kind):
    self.drive(valid_fix(), cameras=[(300., 50, kind)], KoreaCameraSectionEnabled=False)
    self.assertEqual((self.targets(), self.sign()), ([50], 50))


class TestPassHoldByFacing(MapTickTestCase):
  """A pole 35 m ahead, then the car 40 m past it, with the database saying which way the camera faces."""

  def past_the_pole(self, facing, **settings):
    self.drive(valid_fix(), valid_fix(*east(75.)), cameras=[(35., 50, CAMERA_SPEED, facing)], **settings)
    return self.targets()

  @parameterized.expand([(FACING_REAR, [50]), (FACING_BOTH, [50]), (FACING_FRONT, []), (FACING_UNKNOWN, [])])
  def test_the_limit_holds_past_a_camera_known_to_photograph_the_rear_and_no_other(self, facing, targets):
    self.assertEqual(self.past_the_pole(facing), targets)

  def test_zero_metres_turns_it_off(self):
    self.assertEqual(self.past_the_pole(FACING_REAR, KoreaCameraPassHold=0), [])


class TestBumpSpeed(MapTickTestCase):
  """KoreaSpeedBumpArchSpeed is every bump's speed: the phone does not say which shape one is."""

  @parameterized.expand([BUMP_ARCH, BUMP_TRAPEZOID])
  def test_a_database_bump_of_either_shape(self, kind):
    self.drive(valid_fix(), bumps=[(200., kind)], KoreaSpeedBumpArchSpeed=22)
    self.assertEqual(self.targets(), [22])

  def test_a_phone_bump(self):
    self.drive(valid_fix(), nav=phone_nav(phone_item("bump", m=200., limit=0)), KoreaSpeedBumpArchSpeed=22)
    self.assertEqual(self.targets(), [22])

  def test_a_virtual_bump_is_paint_and_does_not_hide_the_next_one(self):
    self.drive(valid_fix(), bumps=[(100., BUMP_VIRTUAL)])
    self.assertEqual(self.targets(), [])
    self.drive(valid_fix(), bumps=[(100., BUMP_VIRTUAL), (200., BUMP_TRAPEZOID)])
    self.assertEqual(self.targets(), [25])


class TestDatabaseFallbackWithoutGps(MapTickTestCase):
  """The comma's own GPS goes where a tunnel or an underpass does, and the cameras and bumps that stand only at street
  level are then on the road above. Cameras that can stand in the tunnel stay."""

  # how the car still has a place without GPS: the fuser dead-reckoning, and carry_along_route once it gives up
  WITHOUT_GPS = {"dead reckoning": {"fixes": (valid_fix(), gps_lost(25.))},
                 "carried along the route line": {"fixes": (valid_fix(), NO_FIX), "line": TestCarryAlongTheRoute.LINE}}

  def drive_without_gps(self, way, **kw):
    way = dict(self.WITHOUT_GPS[way])
    self.drive(*way.pop("fixes"), **way, **kw)

  @parameterized.expand([(way, kind) for way in WITHOUT_GPS for kind in (CAMERA_SIGNAL, CAMERA_ZONE)])
  def test_a_signal_or_zone_camera_is_not_taken(self, way, kind):
    self.drive_without_gps(way, cameras=[(300., 30, kind)])
    self.assertEqual((self.targets(), self.sign()), ([], 0))

  @parameterized.expand([(way, kind) for way in WITHOUT_GPS for kind in (CAMERA_SPEED, CAMERA_SECTION, CAMERA_SECTION_END)])
  def test_a_speed_or_section_camera_still_counts(self, way, kind):
    self.drive_without_gps(way, cameras=[(300., 80, kind)])
    self.assertEqual((self.targets(), self.sign()), ([80], 80))

  @parameterized.expand(list(WITHOUT_GPS))
  def test_a_signal_camera_does_not_hide_the_speed_camera_behind_it(self, way):
    self.drive_without_gps(way, cameras=[(300., 30, CAMERA_SIGNAL), (600., 80, CAMERA_SPEED)])
    self.assertEqual((self.targets(), self.sign()), ([80], 80))

  @parameterized.expand(list(WITHOUT_GPS))
  def test_a_bump_is_not_taken(self, way):
    self.drive_without_gps(way, bumps=[(200., BUMP_ARCH)])
    self.assertEqual(self.targets(), [])

  def test_a_kind_the_driver_turned_off_stays_off(self):
    self.drive_without_gps("dead reckoning", cameras=[(300., 80, CAMERA_SPEED)], KoreaCameraSpeedEnabled=False)
    self.assertEqual((self.targets(), self.sign()), ([], 0))

  @parameterized.expand([CAMERA_SPEED, CAMERA_SIGNAL, CAMERA_ZONE, CAMERA_SECTION, CAMERA_SECTION_END])
  def test_with_gps_every_kind_and_the_bump_count(self, kind):
    self.drive(valid_fix(), cameras=[(300., 50, kind)], bumps=[(200., BUMP_ARCH)])
    self.assertEqual((self.targets(), self.sign()), ([25, 50], 50))

  def test_they_are_back_as_soon_as_gps_is(self):
    self.drive(valid_fix(), gps_lost(25.), valid_fix(*east(50.)), cameras=[(300., 30, CAMERA_SIGNAL)], bumps=[(200., BUMP_ARCH)])
    self.assertEqual((self.targets(), self.sign()), ([25, 30], 30))

  def test_the_phones_items_are_not_narrowed(self):
    """The phone's SDKs have matched them to the road the car is on."""
    self.drive_without_gps("dead reckoning", nav=phone_nav(phone_item(m=300., limit=30, signal=True), phone_item("bump", m=200., limit=0)))
    self.assertEqual((self.targets(), self.sign()), ([25, 30], 30))

  def test_an_open_section_goes_on(self):
    self.drive(valid_fix(), gps_lost(25.), gps_lost(50.), cameras=[(0., 100, CAMERA_SECTION), (5000., 100, CAMERA_SECTION_END)])
    self.assertAlmostEqual(self.data.mem_params.values["KoreaSectionSpeedLimit"], 100 * CV.KPH_TO_MS)


def db_camera(m, limit=50, kind=CAMERA_SPEED, facing=FACING_UNKNOWN):
  """The database's camera m metres east of where the car starts, as cameras_near gives it."""
  lat, lon = east(m)
  return Camera(lat=lat, lon=lon, limit_kph=limit, distance_m=0., section_m=0, kind=kind, facing=facing)


def entry(m, limit=50, k="cam", **extra):
  """One item of the app's datagram, m metres east of the car's start."""
  lat, lon = east(m)
  return {"k": k, "lat": lat, "lon": lon, "d": m, "lim": limit, "age": 300, **extra}


def parsed_nav(*entries):
  """The datagram as external_source reads it, so the wire fields (c) take part."""
  return parse_payload({"gps_age_ms": 300, "tmap_age_ms": 300, "items": list(entries)})


def only_limit(limit, cameras):
  """cameras_near for a database that has these cameras for one limit only."""
  return lambda lat, lon, asked, radius: cameras if asked == limit else []


class TestPhoneCameraMatchesTheDatabase(unittest.TestCase):
  """A phone camera takes the place and facing of the database camera it is the same as: the same limit within
  PHONE_MATCH_M. The coordinates differ by vendor, and the database has what the phone does not."""

  def test_the_nearest_candidate_gives_the_place_and_the_phone_keeps_its_limit(self):
    data = phone_tick(parsed_nav(entry(100.)), near=lambda *a: [db_camera(110.), db_camera(125.)])
    self.assertEqual((data.camera.lat, data.camera.lon), east(110.))
    self.assertAlmostEqual(data.camera.distance_m, 110., delta=1.)  # from the car, to the database's place
    self.assertEqual(data.camera.limit_kph, 50)
    self.assertEqual(data.slowdown_cameras, [data.camera])

  def test_the_candidates_are_the_same_limit_within_the_match_radius_of_the_phones_place(self):
    calls = []
    phone_tick(parsed_nav(entry(100., limit=60)), near=lambda *a: calls.append(a) or [])
    (lat, lon, limit, radius), = calls
    self.assertEqual(((lat, lon), limit, radius), (east(100.), 60, PHONE_MATCH_M))

  def test_no_candidate_leaves_the_phones_own_place_and_values(self):
    data = phone_tick(parsed_nav(entry(100., sig=True)), near=lambda *a: [])
    self.assertEqual((data.camera.lat, data.camera.lon), east(100.))
    self.assertEqual((data.camera.kind, data.camera.facing), (CAMERA_SIGNAL, FACING_UNKNOWN))

  @parameterized.expand([
    ("the SDK says rear, the database says front", True, [db_camera(110., facing=FACING_FRONT)], FACING_REAR),
    ("the SDK says rear, nothing near", True, [], FACING_REAR),
    ("every candidate faces front", False, [db_camera(110., facing=FACING_FRONT), db_camera(120., facing=FACING_FRONT)], FACING_FRONT),
    ("one candidate is not known to face front", False, [db_camera(110., facing=FACING_FRONT), db_camera(120.)], FACING_UNKNOWN),
    ("a candidate faces rear", False, [db_camera(110., facing=FACING_FRONT), db_camera(120., facing=FACING_REAR)], FACING_UNKNOWN),
    ("every candidate photographs the rear", False, [db_camera(110., facing=FACING_BOTH), db_camera(120., facing=FACING_REAR)], FACING_REAR),
    ("nothing near", False, [], FACING_UNKNOWN),
  ])
  def test_the_facing(self, _, rear, candidates, expected):
    data = phone_tick(parsed_nav(entry(100., rear=rear)), near=lambda *a: candidates)
    self.assertEqual(data.camera.facing, expected)

  def test_the_sdk_says_signal_or_speed_whatever_the_candidates_are(self):
    def near(*a):
      return [db_camera(110., kind=CAMERA_ZONE), db_camera(120., kind=None)]
    self.assertEqual(phone_tick(parsed_nav(entry(100., sig=True)), near=near).camera.kind, CAMERA_SIGNAL)
    self.assertEqual(phone_tick(parsed_nav(entry(100.)), near=near).camera.kind, CAMERA_SPEED)

  def test_a_section_camera_keeps_its_kind_but_takes_the_place_and_facing(self):
    for k, kind in (("sec_start", CAMERA_SECTION), ("sec_end", CAMERA_SECTION_END)):
      data = phone_tick(parsed_nav(entry(100., limit=100, k=k)),
                        near=lambda *a: [db_camera(110., limit=100, kind=CAMERA_ZONE, facing=FACING_FRONT)])
      self.assertEqual((data.camera.kind, data.camera.facing, data.camera.section_m), (kind, FACING_FRONT, 0))
      self.assertEqual((data.camera.lat, data.camera.lon), east(110.))

  def test_the_phones_original_place_on_the_exclusion_list_excludes_it(self):
    """A camera excluded while the phone was the source stays excluded, though its candidate stands 25 m off."""
    nav = parsed_nav(entry(100.), entry(300., limit=60))
    data = phone_tick(nav, near=only_limit(50, [db_camera(125.)]), camera_exclude=(east(100.),))
    self.assertEqual(data.camera.limit_kph, 60)

  def test_the_matched_place_on_the_exclusion_list_excludes_it(self):
    nav = parsed_nav(entry(100.), entry(300., limit=60))
    data = phone_tick(nav, near=only_limit(50, [db_camera(125.)]), camera_exclude=(east(125.),))
    self.assertEqual(data.camera.limit_kph, 60)

  def test_the_passed_camera_is_remembered_at_the_matched_place(self):
    data = phone_tick(parsed_nav(entry(40.)), parsed_nav(entry(400., limit=60)), near=only_limit(50, [db_camera(45., facing=FACING_REAR)]))
    self.assertEqual(data.camera_recent[0][:2], east(45.))
    self.assertEqual((data._pass_hold.lat, data._pass_hold.lon), east(45.))

  def test_the_pass_hold_is_for_a_phone_camera_either_source_calls_rear(self):
    for rear, facing, held in ((True, FACING_UNKNOWN, True), (False, FACING_BOTH, True), (False, FACING_UNKNOWN, False)):
      with self.subTest(rear=rear, facing=facing):
        data = phone_tick(parsed_nav(entry(40., rear=rear)), parsed_nav(entry(400., limit=60)),
                          near=only_limit(50, [db_camera(45., facing=facing)]))
        self.assertEqual(data._pass_hold is not None, held)

  def test_the_database_is_asked_only_as_far_as_the_first_camera_that_passes(self):
    calls = []
    phone_tick(parsed_nav(entry(100.), entry(300., limit=60), entry(500., limit=70)), near=lambda *a: calls.append(a) or [])
    self.assertEqual(len(calls), 1)

  def test_without_a_database_the_phones_place_and_values_stand(self):
    data = make_data(external=StubExternal(parsed_nav(entry(100., rear=True, sig=True))))
    data.sm = SingleLocationSM(valid_fix(*east(0)))
    data.update_location()
    self.assertIsNone(data.db)
    self.assertEqual((data.camera.lat, data.camera.lon, data.camera.kind, data.camera.facing),
                     (*east(100.), CAMERA_SIGNAL, FACING_REAR))

  @parameterized.expand([sqlite3.DatabaseError("database disk image is malformed"), struct.error("unpack requires a buffer of 16 bytes"),
                         RuntimeError("anything")])
  def test_a_failed_lookup_keeps_the_phone_camera_and_does_not_close_the_database(self, exc):
    def explode(*a):
      raise exc
    data = phone_tick(parsed_nav(entry(100., rear=True)), near=explode)
    self.assertEqual((data.camera.lat, data.camera.lon, data.camera.limit_kph, data.camera.facing), (*east(100.), 50, FACING_REAR))
    self.assertIsNotNone(data.db)  # the same tick's database path owns closing it
    self.assertFalse(data.open_failed)


class TestMobileCameras(unittest.TestCase):
  """The app's c code marks an 이동식 spot; KoreaCameraMobileExclude (on by default) leaves it out."""

  MOBILE = frozenset(CAMERA_KIND_PARAMS) | {CAMERA_MOBILE}

  def test_an_excluded_mobile_camera_is_neither_braked_for_nor_on_the_sign(self):
    data = phone_tick(parsed_nav(entry(100., c="t7"), entry(300., limit=60)))
    self.assertEqual(data.camera.limit_kph, 60)
    self.assertEqual(data.get_next_speed_limit_and_distance()[0], 60 * CV.KPH_TO_MS)

  def test_every_form_of_the_code_is_a_mobile_camera(self):
    for code in ("t7", "kMovableSpeedViolationCamera", "t7+kMovableSpeedViolationCamera"):
      self.assertEqual(phone_tick(parsed_nav(entry(100., c=code), entry(300., limit=60))).camera.limit_kph, 60, code)

  def test_another_code_is_a_fixed_camera(self):
    for nav in (parsed_nav(entry(100., c="t8")), parsed_nav(entry(100.))):
      self.assertEqual(phone_tick(nav).camera.limit_kph, 50)

  def test_with_the_exclusion_off_it_slows_the_car_at_the_phones_place_without_a_match(self):
    calls = []
    data = phone_tick(parsed_nav(entry(100., c="t7", rear=True, sig=True)), camera_kinds=self.MOBILE,
                      near=lambda *a: calls.append(a) or [db_camera(110., kind=CAMERA_ZONE, facing=FACING_FRONT)])
    self.assertEqual(calls, [])
    self.assertEqual((data.camera.kind, data.camera.facing, data.camera.limit_kph), (CAMERA_MOBILE, FACING_REAR, 50))
    self.assertEqual((data.camera.lat, data.camera.lon), east(100.))
    self.assertEqual(data.slowdown_cameras, [data.camera])

  def test_a_mobile_camera_without_a_rear_mark_has_no_known_facing(self):
    data = phone_tick(parsed_nav(entry(100., c="t7")), camera_kinds=self.MOBILE)
    self.assertEqual(data.camera.facing, FACING_UNKNOWN)

  def test_a_mobile_marked_section_camera_is_still_a_section_camera(self):
    data = phone_tick(parsed_nav(entry(100., limit=100, k="sec_start", c="t7")))
    self.assertEqual(data.camera.kind, CAMERA_SECTION)

  def read_kinds(self, **toggles):
    data = make_data()
    data.params.values.update({"KoreaCameraPassHold": 60,
                               **dict.fromkeys(CAMERA_KIND_PARAMS.values(), True), **toggles})
    data.read_camera_params()
    return data.camera_kinds

  def test_the_toggle_adds_the_kind_only_with_speed_cameras_on(self):
    self.assertNotIn(CAMERA_MOBILE, self.read_kinds(KoreaCameraMobileExclude=True))
    self.assertIn(CAMERA_MOBILE, self.read_kinds(KoreaCameraMobileExclude=False))
    self.assertNotIn(CAMERA_MOBILE, self.read_kinds(KoreaCameraMobileExclude=False, KoreaCameraSpeedEnabled=False))
