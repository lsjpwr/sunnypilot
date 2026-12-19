"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

korea_map_data: fills liveMapDataSP from the Korean public datasets, replacing the prior map source.
Everything downstream -- SpeedLimitAssist, the onroad speed limit widget, DEC --
reads liveMapDataSP and needs no change.

Current speed limits come from ITS 표준노드링크 MAX_SPD. The "next" speed limit is the next
speed camera ahead, and on liveMapDataSP it only feeds the speed-limit-ahead sign:
SpeedLimitResolver ignores speedLimitAhead in Korea mode. The slowdown goes to
SmartCruiseControlMap instead, as one more MapTargetVelocities point beside the bumps and
the curves (publish_targets) -- and only for a camera on the car's road: within
ROUTE_CORRIDOR_M of the route while the car is on one, else within CAMERA_CORRIDOR_M of the
heading line; the sign keeps the wider cone. SpeedLimitAssist would hold it behind a
confirmation prompt under 80 km/h and add the speed limit offset on top.

While the phone app (TesPilot: the Kakao Navi SDK) is connected, its cameras and bumps stand in
for the database's (update_from_phone). Each says where it stands, so all of the above -- the slowdown point, the
pass hold, the exclusions, the recent list -- treats them alike. 구간단속 sections stay with the database. A phone
camera also takes the place, zone and facing of the database camera it is the same as (phone_camera): the vendors'
coordinates differ from the database's, and the phone knows no zone, and which way a camera faces only
when its SDK calls it rear.
"""
import datetime
import json
import os
import platform
import time
import urllib.parse
from dataclasses import dataclass

import openpilot.cereal.messaging as messaging
from openpilot.common.constants import CV
from openpilot.common.hardware.hw import Paths
from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.sunnypilot import get_sanitize_int_param
from openpilot.sunnypilot.mapd.korea.db import (BUMP_ARCH, BUMP_MAX_DISTANCE_M, BUMP_TRAPEZOID, CAMERA_CORRIDOR_M,
                                                 CAMERA_EXCLUDE_M, CAMERA_KIND_PARAMS, CAMERA_MAX_DISTANCE_M,
                                                 CAMERA_MOBILE, CAMERA_SECTION, CAMERA_SECTION_END, CAMERA_SIGNAL,
                                                 CAMERA_SPEED, CAMERA_ZONE, FACING_BOTH, FACING_FRONT, FACING_REAR,
                                                 FACING_UNKNOWN, PHONE_MATCH_M, ROUTE_CORRIDOR_M, SECTION_PASS_M, Bump,
                                                 Camera, KoreaMapDB, Link,
                                                 across_the_road, at_section_end, excluded, mtime_or_none)
from openpilot.sunnypilot.mapd.korea.external_source import ExternalNav, ExternalNavSource, PhoneItem
from openpilot.sunnypilot.mapd.korea.geo import haversine
from openpilot.sunnypilot.mapd.korea.route import RouteSource, curve_targets, distance_to_route, point_along, route_progress
from openpilot.sunnypilot.mapd.korea.tesla import TeslaDestinationSource, Trip
from openpilot.sunnypilot.mapd.live_map_data.base_map_data import BaseMapData, MAX_SPEED_LIMIT
from openpilot.sunnypilot.navd.helpers import Coordinate
from openpilot.sunnypilot.selfdrive.locationd.gps_fuser import MAX_BEARING_ACCURACY, MIN_BEARING_SPEED

KOREA_MAP_DIR = Paths.korea_map_root()
KOREA_CAMERAS_PATH = os.path.join(KOREA_MAP_DIR, "korea_cameras.sqlite")
KOREA_LINKS_PATH = os.path.join(KOREA_MAP_DIR, "korea_links.sqlite")
KOREA_BUMPS_PATH = os.path.join(KOREA_MAP_DIR, "korea_bumps.sqlite")

# km/h. Bounds, not defaults -- the defaults live in params_keys.h. The floor is
# SmartCruiseControl's MIN_V (20 km/h): the controller clamps anything lower up to 20, so
# the setting would silently do nothing.
BUMP_ARCH_SPEED_RANGE = (20, 40)
BUMP_TRAPEZOID_SPEED_RANGE = (20, 50)

# m, how far before a camera to be at its limit. Bounds, not the default -- that lives in
# params_keys.h, like the bump speeds.
CAMERA_MARGIN_RANGE = (0, 300)
# m, how far past a camera not known to face the front (KoreaCameraPassHoldRearOnly: one known to photograph the
# rear) to keep its limit: a 후면 camera photographs the rear plate after the car has passed. Bounds, like
# CAMERA_MARGIN_RANGE.
CAMERA_PASS_HOLD_RANGE = (0, 300)
# m, how far before a camera to start slowing for it at CAMERA_SLOWDOWN_SPEED. SCC-Map scales the start with
# the car's speed and caps it at CAMERA_MAX_DISTANCE_M, where cameras come into view; 0 leaves the start to the
# slowdown strength alone, as before 2026-10-07.
CAMERA_SLOWDOWN_RANGE = (0, 2000)
# m/s, the speed KoreaCameraSlowdownDistance is the start at
CAMERA_SLOWDOWN_SPEED = 100 * CV.KPH_TO_MS

# A 구간단속 section is dropped after this many times its straight-line length, plus the slack:
# the road winds, but a car that has driven well past that has left the section.
SECTION_TRAVEL_FACTOR = 1.5
SECTION_TRAVEL_SLACK_M = 2000.

FACING_NAMES = {FACING_FRONT: "front", FACING_REAR: "rear", FACING_BOTH: "both"}  # anything else is unknown
REAR_FACINGS = (FACING_REAR, FACING_BOTH)  # known to photograph the rear plate

# m: how far carry_along_route moves the car along the phone's route line once the GPS fuser has given up. 인제양양터널,
# the longest tunnel in Korea, is about 11 km.
ROUTE_CARRY_MAX_M = 15000.

# s, how fresh the phone app has to be for its cameras and bumps to stand in for the database's: one of its
# two navigation SDKs has spoken within PHONE_SDK_STALE_S (TMAP went 8 s quiet at a time on a highway replay), and a
# phone without a GPS fix for PHONE_GPS_STALE_S must still list something (phone_items).
PHONE_GPS_STALE_S = 5.
PHONE_SDK_STALE_S = 10.

# KoreaCameraRecent holds the last slowdown cameras the car passed, newest first: a drive's worth, usually.
# sunnylink lists them in a dropdown, which takes any number of choices, and picks one by its id, not its
# place (KoreaCameraExcludePick): the app may show a schema a minute or two old, and it queues a pick for a
# device that is offline, while every pass moves the places along.
CAMERA_RECENT_MAX = 100
KST = datetime.timezone(datetime.timedelta(hours=9))  # Korea keeps UTC+9 all year


def parse_camera_exclude(raw: str) -> tuple[tuple[float, float], ...] | None:
  """KoreaCameraExclude, a JSON list of [lat, lon] pairs: cameras the driver has found not to
  enforce. Empty means none. None when it is not such a list, so a typo excludes nothing."""
  try:
    return tuple((float(lat), float(lon)) for lat, lon in json.loads(raw or "[]"))
  except (TypeError, ValueError):
    return None


def parse_camera_recent(raw: str) -> list[tuple[float, float, int, str, int]]:
  """KoreaCameraRecent, a JSON list of [lat, lon, limit, "MM-DD HH:MM", id], newest first. Empty when it is
  not one, the id-less list of before 2026-10-13 too."""
  try:
    return [(float(lat), float(lon), int(limit), str(at), int(cid))
            for lat, lon, limit, at, cid in json.loads(raw or "[]")][:CAMERA_RECENT_MAX]
  except (TypeError, ValueError):
    return []


def camera_options(recent: list[tuple[float, float, int, str, int]], exclude: tuple[tuple[float, float], ...]) -> list[tuple[int, str]]:
  """KoreaCameraRecent as sunnylink's dropdown lists it, numbered newest first: (id, "1. 10-13 17:46 · 30") to
  exclude a camera, (-id, "2. 10-13 17:40 · 50 ✕") to bring an excluded one back. The sign, not a toggle: the
  same pick twice from a stale screen does what the label showed. No points: sunnylink reads this, never
  KoreaCameraRecent (sunnylinkd.REMOTE_READ_DENYLIST)."""
  options = []
  for n, (lat, lon, limit, at, cid) in enumerate(recent, 1):
    gone = excluded(lat, lon, exclude)
    options.append((-cid if gone else cid, f"{n}. {at} · {limit}" + (" ✕" if gone else "")))
  return options


def camera_page(recent: list[tuple[float, float, int, str, int]], exclude: tuple[tuple[float, float], ...]) -> str:
  """cameras.md, which github_uploader puts in the owner's GitHub log repo: where the recent and the
  excluded cameras are, as Kakao Map and Road View links (apis.map.kakao.com/web/guide, 지도 URL) and a
  map GitHub draws from the geojson block. It holds the points, so sunnylink never reads it
  (sunnylinkd.REMOTE_READ_DENYLIST); the log repo holds every drive's GPS track already."""
  def links(name: str, lat: float, lon: float) -> str:
    return (f"[Kakao Map](https://map.kakao.com/link/map/{urllib.parse.quote(name, safe='')},{lat:.6f},{lon:.6f}) · " +
            f"[Road View](https://map.kakao.com/link/roadview/{lat:.6f},{lon:.6f})")

  lines = ["# Speed Cameras", "", "## Recent Slowdown Cameras"]
  if recent:
    lines += ["Newest first, numbered as in sunnylink. ✕ = excluded; pick it there again to bring it back.", "",
              "| | Limit | Passed | Location |", "|---|---|---|---|"]
    lines += [f"| {n}{' ✕' if excluded(lat, lon, exclude) else ''} | {limit} | {at} | {links(f'{n}. {limit}', lat, lon)} |"
              for n, (lat, lon, limit, at, _) in enumerate(recent, 1)]
  else:
    lines.append("None yet.")
  lines += ["", f"## Excluded Cameras ({len(exclude)})"]
  if exclude:
    lines += ['"Last" in sunnylink brings back the bottom one.', "", "| | Location |", "|---|---|"]
    lines += [f"| {i}{' (Last)' if i == len(exclude) else ''} | {links(f'✕{i}', lat, lon)} |" for i, (lat, lon) in enumerate(exclude, 1)]
  else:
    lines.append("None yet.")

  points = [(label, "#1e66f5", lat, lon) for (_, label), (lat, lon, *_) in zip(camera_options(recent, exclude), recent, strict=True)]  # blue
  points += [(f"✕{i}", "#d20f39", lat, lon) for i, (lat, lon) in enumerate(exclude, 1)]  # red
  if points:
    features = [{"type": "Feature", "properties": {"title": title, "marker-color": color},
                 "geometry": {"type": "Point", "coordinates": [round(lon, 6), round(lat, 6)]}}  # GeoJSON is lon, lat
                for title, color, lat, lon in points]
    lines += ["", "## Map", "```geojson", json.dumps({"type": "FeatureCollection", "features": features}, ensure_ascii=False), "```"]
  return "\n".join(lines) + "\n"


def kst_clock() -> str:
  """MM-DD HH:MM as the driver reads it, for when a camera was passed: the device clock runs on UTC, and 100
  cameras span days."""
  return datetime.datetime.now(KST).strftime("%m-%d %H:%M")


def phone_camera(item: PhoneItem, lat: float, lon: float, db: KoreaMapDB | None = None) -> Camera | None:
  """A phone app camera as the database would give it, so the slowdown, the pass hold and the exclusions treat
  both alike; None for an item that is not a camera with a limit. distance_m is from the car, as the crow flies,
  like the database's.

  A fixed camera takes the place of the nearest database camera of the same limit within PHONE_MATCH_M: the
  vendors' coordinates differ from the database's, and everything keyed on a place (the distance, the ramp, the
  exclusions, the recent list) then agrees with the database's. Only then may it be a protected zone's (the phone
  has no zones), and it faces the front, or the rear (양방향 too), only when every candidate does; the SDK's rear
  always wins. Nothing near, no database or a failed lookup leave the phone's own place and values. A mobile spot is
  no fixed camera: no match."""
  if item.kind == "cam":
    kind = CAMERA_MOBILE if item.mobile else CAMERA_SIGNAL if item.signal else CAMERA_SPEED
  elif item.kind in ("sec_start", "sec_end"):
    kind = CAMERA_SECTION if item.kind == "sec_start" else CAMERA_SECTION_END
  else:
    return None
  if item.limit_kph <= 0:
    return None
  near: list[Camera] = []
  if db is not None and kind != CAMERA_MOBILE:
    try:
      near = db.cameras_near(item.lat, item.lon, item.limit_kph, PHONE_MATCH_M)
    except Exception:
      # Not the database's to be dropped for here: the same tick's database path owns that
      cloudlog.exception("korea_map: matching a phone camera to the database failed")
  clat, clon = (near[0].lat, near[0].lon) if near else (item.lat, item.lon)
  if item.kind == "cam" and any(c.kind == CAMERA_ZONE for c in near):
    kind = CAMERA_ZONE
  if item.rear or (near and all(c.facing in REAR_FACINGS for c in near)):
    facing = FACING_REAR
  elif near and all(c.facing == FACING_FRONT for c in near):
    facing = FACING_FRONT
  else:
    facing = FACING_UNKNOWN
  return Camera(lat=clat, lon=clon, limit_kph=item.limit_kph, distance_m=haversine(lat, lon, clat, clon),
                section_m=0, kind=kind, facing=facing)


@dataclass
class Section:
  """The 구간단속 section we are in: its limit, its end camera, and how far we may drive before giving up on it."""
  limit_kph: int
  end_lat: float
  end_lon: float
  max_travel_m: float
  travelled_m: float = 0.
  started: float = 0.  # time.monotonic() at the start camera; tells back-to-back sections apart


class KoreaMapData(BaseMapData):
  def __init__(self, cameras_path: str = KOREA_CAMERAS_PATH, links_path: str = KOREA_LINKS_PATH,
               bumps_path: str = KOREA_BUMPS_PATH, external: ExternalNavSource | None = None,
               route_source: RouteSource | None = None, tesla: TeslaDestinationSource | None = None):
    super().__init__()
    # carState too: carry_along_route moves the car along the route line by vEgo once the GPS fuser has given up
    self.sm = messaging.SubMaster(['gpsLocationSP', 'carState'])
    self.cameras_path = cameras_path
    self.links_path = links_path
    self.bumps_path = bumps_path
    self.db: KoreaMapDB | None = None
    self.open_failed = False
    self._failed_mtimes: tuple[float | None, ...] = ()
    self.external = external
    self.route_source = route_source
    self.tesla = tesla  # gets the phone app's trip, to give the car
    # Keep the full payload for ownership and avoid rewriting unchanged phone packets.
    # Another writer can replace it at the same coordinates with new place metadata.
    self._last_written_destination: dict | None = None
    self.route: list[tuple[float, float]] = []
    self.grade_separated: list[list[tuple[float, float]]] = []  # the route's tunnels, overpasses, underpasses
    self.curve_points: list[tuple[float, float, float]] = []
    self.link: Link | None = None
    self.camera: Camera | None = None
    # The camera SCC-Map slows for: self.camera while the car is on the route, else the
    # nearest one inside CAMERA_CORRIDOR_M (update_location). Off a route, self.camera is the
    # nearest in the wider cone and only feeds the speed limit ahead sign.
    self.slowdown_camera: Camera | None = None
    # ((camera lat, camera lon, margin), (point lat, point lon)) -- see camera_point
    self._camera_anchor: tuple[tuple[float, float, int], tuple[float, float]] | None = None
    self.bump: Bump | None = None
    self.section: Section | None = None
    self._section_prev: tuple[float, float] | None = None
    # the end camera of the section we last left by passing it, while a start beside it is in reach
    self._section_passed: tuple[float, float] | None = None
    # SmartCruiseControlMap reads its input from /dev/shm, not from the message bus.
    self.mem_params = Params("/dev/shm/params") if platform.system() != "Darwin" else self.params
    self.bump_enabled = False
    self.bump_targets: dict[int, float] = {}
    # read_camera_params overwrites these on the first tick, before anything reads them
    self.camera_kinds: frozenset[int] = frozenset(CAMERA_KIND_PARAMS)
    self.camera_margin = 0
    self.camera_slowdown_m = 0
    self.camera_pass_hold = 0
    self.camera_pass_hold_rear_only = False
    self.camera_exclude: tuple[tuple[float, float], ...] = ()
    self._camera_exclude_raw: str | None = None  # parsed and logged only when it changes
    # kept across restarts: the driver may exclude one only after the next boot
    self.camera_recent = parse_camera_recent(self.params.get("KoreaCameraRecent") or "")
    self._slowdown_last: Camera | None = None  # last tick's slowdown_camera, for note_passed_camera
    self._pass_hold: Camera | None = None  # the camera just passed, while pass_hold_point keeps its limit
    self._from_phone: bool | None = None  # where the cameras came from last tick; logged when it changes
    # (route line, metres along it, metres carried since the last GPS fix on it, time.monotonic()): carry_along_route
    self._along: tuple[list[tuple[float, float]], float, float, float] | None = None
    self._carrying = False  # the car's place is the carried one, not the fuser's

  def _db_mtimes(self) -> tuple[float | None, ...]:
    """When each database file was last written; None for one that is not there."""
    return tuple(mtime_or_none(p)
                 for p in (self.cameras_path, self.links_path, self.bumps_path))

  def _give_up(self) -> None:
    """Stop retrying, but remember which files we gave up on."""
    self.open_failed = True
    self._failed_mtimes = self._db_mtimes()

  def open_db(self) -> None:
    """Opened lazily: the process still runs, publishing nothing, until both files land.

    A file that is not there yet is not a failure -- the user is still copying it, so we
    keep looking every tick. A file that IS there and will not open (schema mismatch,
    corruption) never fixes itself, so we log once and stop: retrying at 1 Hz would do
    nothing but fill the log until the next restart.

    "Never fixes itself" stopped being true when map_download shipped: it installs a good
    database over the broken one with os.replace while this process runs. So the giving-up
    is held only against the files we actually failed on -- once one of them has been
    written again, the next tick tries the new bytes rather than waiting for a reboot.
    """
    if self.db is not None:
      return
    if self.open_failed:
      if self._db_mtimes() == self._failed_mtimes:
        return
      self.open_failed = False
    if not (os.path.exists(self.cameras_path) and os.path.exists(self.links_path)):
      return
    try:
      self.db = KoreaMapDB(self.cameras_path, self.links_path, self.bumps_path)
      cloudlog.info("korea_map: opened %s + %s (bumps: %s)", self.cameras_path, self.links_path,
                    "yes" if self.db.bmp is not None else "no")
    except Exception:
      self._give_up()
      cloudlog.exception("korea_map: giving up on %s + %s", self.cameras_path, self.links_path)

  def close(self) -> None:
    """Release the sqlite handles and forget the last match.

    open_db() is lazy, so self.db is None for every tick before both files land: a source
    switch in that window must not take the process down with an AttributeError. Does not
    touch self.external -- korea_main owns that one and stops it itself.
    """
    if self.db is not None:
      self.db.close()
    self.db = None
    self.link = None
    self.camera = None
    self.slowdown_camera = self._slowdown_last = self._pass_hold = None
    self._camera_anchor = None
    self.bump = None
    self._drop_section("map source closed")
    self._section_prev = self._section_passed = None
    # The source is going away. SCC-Map polls this param every frame and has no idea who
    # last wrote it, so a point left here would be acted on by whatever runs next.
    self.mem_params.put("MapTargetVelocities", "[]")
    # Same for SpeedLimitAssist and the 구간단속 section it holds.
    self.mem_params.put("KoreaSectionSpeedLimit", 0.)
    self.mem_params.put("KoreaSectionStart", 0.)

  def nav(self) -> ExternalNav | None:
    return self.external.latest() if self.external is not None else None

  def phone_items(self) -> tuple[PhoneItem, ...] | None:
    """The phone app's items while they can stand in for the database: a fresh datagram with an item list from an
    SDK that is still talking. None otherwise, and the database takes over.

    Without a GPS fix on the phone its list still names real cameras -- TMAP dead-reckons on, and each item says
    where it stands, so the comma measures the distance itself -- but an empty one proves nothing: Kakao empties its
    list then. So a blind phone with nothing listed hands over to the database too."""
    nav = self.nav()
    if nav is None or nav.items is None:
      return None
    if nav.sdk_age_s is None or nav.sdk_age_s > PHONE_SDK_STALE_S:
      return None
    if (nav.gps_age_s is None or nav.gps_age_s > PHONE_GPS_STALE_S) and not nav.items:
      return None
    return nav.items

  def update_destination(self) -> None:
    """Copy an onroad destination from the socket into the shared navigation param.

    The socket's TTL is 5 s (external_source.py:35, checked at :124) and a destination is
    sent once, so it cannot live there. The param is the one place every writer -- this
    socket, athenad's setNavDestination RPC and korea/tesla.py -- agrees on, which is why the
    JSON shape is athenad's.

    Written when it changes (or when the param has been cleared out from under this object --
    see _last_written_destination above), and removed on an end-of-guidance signal or arrival
    in the route store -- this loop runs forever at 1 Hz and NavDestination lives on flash. nav.destination
    alone cannot drive that: ExternalNav.destination is None both for "this datagram carried no
    destination keys" and for "the phone sent 0,0 (or a point outside Korea)", and those need
    opposite responses. So key presence in nav.raw -- not the parsed value -- is what tells a
    repeated no-op apart from the phone saying guidance ended.

    The phone app's whole trip also goes to self.tesla, which gives it to the car.
    """
    nav = self.nav()
    if nav is None or self.params.get_bool("IsOffroad"):
      if self.tesla is not None:
        self.tesla.want(None)
      return
    if "destination_lat" not in nav.raw and "destination_lon" not in nav.raw:
      # Nothing about the destination in this datagram: leave the param exactly as it is,
      # whether that means untouched or already cleared.
      return
    destination = nav.destination
    if self.route_source is not None and self.route_source.closed() and nav.raw.get("trip", 0):
      destination = None
    if self.tesla is not None:
      self.tesla.want(Trip((*destination, nav.destination_name), nav.vias) if destination else None)
    if destination is None:
      # Guidance ended in the phone packet or the route store. Only what this
      # object wrote goes: the car's destination, or athenad's, is not the phone's to end --
      # and the phone app repeats 0/0 for a while after its guidance ends. Clearing the
      # remembered value too means a later re-send of the same destination writes again.
      if self._last_written_destination is not None and self.params.get("NavDestination") == self._last_written_destination:
        self.params.remove("NavDestination")
      self._last_written_destination = None
    elif self.tesla is not None and self.tesla.guides_to(destination):
      # The phone took the car's destination, which tesla.py wrote already -- and clears when
      # the car ends it. The phone ending it later leaves the car's.
      pass
    else:
      # A new drive can repeat a destination whose param was cleared since the last write.
      payload = {
        "latitude": destination[0], "longitude": destination[1],
        "place_name": nav.destination_name or None, "place_details": None,
      }
      if payload != self._last_written_destination or not self.params.get("NavDestination"):
        self.params.put("NavDestination", payload)
        self._last_written_destination = payload

  def update_location(self) -> None:
    location = self.sm['gpsLocationSP']
    # gps_fuser sets hasFix exactly when the message is valid: a fused fix, or a raw one under 2 s old
    self.localizer_valid = location.hasFix

    if self.localizer_valid:
      self.last_position = Coordinate(location.latitude, location.longitude)
      # a raw fix's bearing only counts on the fuser's own terms; until one does, keep the last heading (None at start)
      if location.fused or (location.speed > MIN_BEARING_SPEED and 0. < location.bearingAccuracyDeg < MAX_BEARING_ACCURACY):
        self.last_bearing = location.bearingDeg

    self.link = None
    self.camera = None
    self.slowdown_camera = None
    self.bump = None

    self.carry_along_route(location, self.route_source.latest()[0] if self.route_source is not None else [], time.monotonic())

    # Kept apart from open_db() below on purpose: the route thread must keep tracking our
    # position, and self.route must stay current, even while the camera/link database is
    # still being copied down or has just been dropped after a corrupt read -- neither is a
    # reason to feed the lookups (and next_camera/next_bump, gated on self.db below) a route
    # that stopped following the driver.
    if self.route_source is not None and self.localizer_valid:
      self.route_source.set_position(self.last_position.latitude, self.last_position.longitude)
    self.route, self.grade_separated = self.route_source.latest() if self.route_source is not None else ([], [])
    # Keep the stored line, but never let an old road filter the road we are now driving.
    if self.last_position is not None and distance_to_route(self.route, self.last_position.latitude,
                                                          self.last_position.longitude) > ROUTE_CORRIDOR_M:
      self.route, self.grade_separated = [], []

    self.open_db()
    if self.last_position is None:
      return

    lat, lon = self.last_position.latitude, self.last_position.longitude
    phone = self.phone_items()
    if (phone is not None) != bool(self._from_phone):
      cloudlog.info("korea_map: cameras and bumps from %s", "the phone app" if phone is not None else "the database")
    self._from_phone = phone is not None
    # No database (still being copied down, or just dropped) must not cost the phone's items: they need only the position.
    if self.db is not None:
      # Task 13 swaps the camera file underneath us with os.replace. This is the only place
      # that notices; drop it and a refresh never reaches the running process.
      self.db.reload_if_changed()
      try:
        self.link = self.db.current_link(lat, lon, self.last_bearing, route=self.route)
        if phone is None:
          self.camera = self.db.next_camera(lat, lon, self.last_bearing, route=self.route, kinds=self.camera_kinds,
                                            exclude=self.camera_exclude, grade_separated=self.grade_separated)
          # The sign keeps the wide cone, but only a camera on our road may brake the car. While
          # the car is on the route, next_camera has already held the sign's camera to
          # ROUTE_CORRIDOR_M of the polyline, which bends with the road -- the heading line would
          # only drop the cameras round a bend. Off it, or with no route (distance_to_route is
          # inf), the heading line decides: RouteSource keeps a polyline the car has left until a
          # reroute succeeds, and that road's cameras are not on ours.
          if distance_to_route(self.route, lat, lon) <= ROUTE_CORRIDOR_M:
            self.slowdown_camera = self.camera
          else:
            self.slowdown_camera = self.db.next_camera(lat, lon, self.last_bearing, route=self.route,
                                                       kinds=self.camera_kinds, corridor_m=CAMERA_CORRIDOR_M,
                                                       exclude=self.camera_exclude, grade_separated=self.grade_separated)
          self.note_passed_camera()
          self.bump = self.db.next_bump(lat, lon, self.last_bearing, route=self.route)
        # 구간단속 sections come from the database on both paths: it knows where a section's end camera stands, and
        # neither SDK does (TMAP put one 313 m off the road on a highway replay; Kakao gives no place at all)
        self.update_section(lat, lon)
      except Exception:
        # Deliberately broad. A corrupt page raises sqlite3.DatabaseError, but a truncated
        # geometry blob raises struct.error from _unpack_geom -- not a sqlite exception at
        # all -- and anything that escapes here reaches mapd_manager's bare `while True`,
        # kills the process, and raises processNotRunning, which blocks engagement. Whatever
        # the corruption is, it raises on every query from here on, so retrying at 1 Hz would
        # only crash-loop. Drop the database; the phone app's items below keep braking the car,
        # and without them no speed limit is a safe answer, a dead mapd is a worse one.
        self._give_up()
        self.close()
        cloudlog.exception("korea_map: dropping the database after a query error")
    if phone is not None:
      self.update_from_phone(phone, lat, lon)

  def carry_along_route(self, location, route: list[tuple[float, float]], now: float) -> None:
    """Put the car on the phone's route line, moved along it by vEgo, once the GPS fuser has given up: a long tunnel.

    The fuser dead-reckons on vEgo and the yaw rate until its position std reaches 50 m, about 1 km without GPS
    (0.57-1.04 km in replays of the 2026-11-08 drive), and then the fix goes, and every slowdown target with it
    (publish_targets): 10 km of an 11 km tunnel would go by with none. Its error is almost all sideways, from the
    heading drifting (1.1 km after those 11 km, 10 degrees off); on the line that error does not arise, and the
    distance along it is what vEgo measures, within 0.1 % of the GPS on 2026-09/11 drives. So a GPS fix on the line
    marks how far along it the car is, each tick without GPS adds vEgo, and once the fuser has given up the car is
    put there, heading along the line, until the GPS is back, the line ends or ROUTE_CARRY_MAX_M is used up. A GPS
    fix off the line means the car has left the route, and nothing is carried; nor on a new line, which how far
    along the old one says nothing about."""
    along, self._along = self._along, None
    if along is not None and along[0] is not route:
      along = None
    if location.gpsOK:
      lat, lon = self.last_position.latitude, self.last_position.longitude
      progress = route_progress(route, lat, lon) if distance_to_route(route, lat, lon) <= ROUTE_CORRIDOR_M else None
      if self._carrying:
        self._carrying = False
        if along is not None and progress is not None:
          # how far vEgo was off along the line: what the next tunnel's carry will be off by too
          expected = along[1] + self.sm['carState'].vEgo * (now - along[3])
          cloudlog.info("korea_map: GPS back after carrying the car %.0f m along the route line, %+.0f m from where vEgo put it",
                        along[2], progress - expected)
        else:
          cloudlog.info("korea_map: GPS back off the route line the car was carried along")
      if progress is not None:
        self._along = (route, progress, 0., now)
      return
    if along is None:
      return
    line, progress, carried, then = along
    # ponytail: vEgo at the tick times the 1 s since the last, not integrated between; a tunnel is driven at a steady speed
    step = self.sm['carState'].vEgo * (now - then)
    point = point_along(line, progress + step)
    if point is None or carried + step > ROUTE_CARRY_MAX_M:
      if self._carrying:
        cloudlog.info("korea_map: stopped carrying the car after %.0f m along the route line", carried)
      self._carrying = False
      return
    self._along = (line, progress + step, carried + step, now)
    if location.hasFix:
      return  # the fuser still dead-reckons, on a heading that follows the road where the line may cut a corner
    self.last_position = Coordinate(point[0], point[1])
    self.last_bearing = point[2]
    self.localizer_valid = True
    if not self._carrying:
      cloudlog.info("korea_map: GPS fuser gave up %.0f m after the last GPS fix on the route line; carrying the car along it",
                    carried + step)
      self._carrying = True

  def update_from_phone(self, items: tuple[PhoneItem, ...], lat: float, lon: float) -> None:
    """The phone app's items in place of the database's: the nearest camera the kind toggles and the exclusions let
    through, and the nearest bump. The phone's navigation SDKs have matched them to our road already, so the camera
    on the sign is the one that brakes too, and the app sends them nearest first, passed ones left out.

    Only as far out as the database looks: Kakao starts with the list it had where the app last ran, which may be
    another town.

    The datagram is untrusted input: whatever goes wrong with one leaves no camera or bump, never a dead mapd."""
    try:
      # lazy, so the database is asked about the items up to the first camera that passes, no further
      cameras = ((item, phone_camera(item, lat, lon, self.db)) for item in items)
      # the phone's own place counts too: a camera excluded while the phone was the source has no database place
      self.camera = self.slowdown_camera = next((c for item, c in cameras if c is not None and c.kind in self.camera_kinds
                                                 and c.distance_m <= CAMERA_MAX_DISTANCE_M
                                                 and not excluded(item.lat, item.lon, self.camera_exclude)
                                                 and not excluded(c.lat, c.lon, self.camera_exclude)), None)
      self.note_passed_camera()
      # the SDKs do not say which shape a bump is: the harsher one's speed
      bumps = (Bump(lat=i.lat, lon=i.lon, kind=BUMP_ARCH, distance_m=haversine(lat, lon, i.lat, i.lon))
               for i in items if i.kind == "bump")
      self.bump = next((b for b in bumps if b.distance_m <= BUMP_MAX_DISTANCE_M), None)
    except Exception:
      self.camera = self.slowdown_camera = self.bump = None
      cloudlog.exception("korea_map: skipped the phone app's items")

  def note_passed_camera(self) -> None:
    """Put the slowdown camera the car has just passed at the front of KoreaCameraRecent, and hold its limit
    a while (pass_hold_point) unless it faces the front, or with camera_pass_hold_rear_only, only if it is known
    to photograph the rear.

    Passed: it left the slot from within SECTION_PASS_M, and not to a nearer camera, which only stands
    in front of it, nor while it still holds the slot -- stopped beside a camera, GPS noise moves its
    distance both ways."""
    prev, cur = self._slowdown_last, self.slowdown_camera
    self._slowdown_last = cur
    if prev is None or prev.distance_m > SECTION_PASS_M:
      return
    if cur is not None and ((cur.lat, cur.lon) == (prev.lat, prev.lon) or cur.distance_m <= prev.distance_m):
      return
    wanted = prev.facing in REAR_FACINGS if self.camera_pass_hold_rear_only else prev.facing != FACING_FRONT
    hold = wanted and self.camera_pass_hold > 0
    if hold:
      self._pass_hold = prev
    # before its old entry goes, so an id is never given twice and a stale pick finds nothing
    cid = max((r[4] for r in self.camera_recent), default=0) + 1
    others = [r for r in self.camera_recent if haversine(r[0], r[1], prev.lat, prev.lon) > CAMERA_EXCLUDE_M]
    self.camera_recent = [(prev.lat, prev.lon, prev.limit_kph, kst_clock(), cid), *others][:CAMERA_RECENT_MAX]
    self.params.put("KoreaCameraRecent", json.dumps(self.camera_recent))
    self.write_camera_labels()
    cloudlog.info("korea_map: passed a %d km/h camera facing %s%s", prev.limit_kph, FACING_NAMES.get(prev.facing, "unknown"),
                  f", holding {self.camera_pass_hold} m" if hold else "")

  def update_section(self, lat: float, lon: float) -> None:
    """Track the 구간단속 section we are in, for SpeedLimitAssist to hold its limit.

    A start camera alone cannot say we are entering: both directions of a section share their
    end points, so the other direction's start stands beside our end. On a divided road it stands
    on the other carriageway, left of us, and is skipped (across_the_road). A section opens only when
    a same-limit end camera lies ahead on our road, and when in doubt it does not open at all:
    the start and end cameras still brake the car through SCC-Map, as before.

    So a start standing with the end camera we have just passed (beside it, or across the road
    just before it) opens nothing: it is most likely the other direction's, and the end it finds
    ahead belongs to another section, whose own start would then go unnoticed. Only a route tells
    it from the start of a section that begins where ours ends: on one, it opens when its end lies
    along the route with no start in between.
    """
    if CAMERA_SECTION not in self.camera_kinds or self.last_bearing is None:
      self._drop_section("section cameras off")
      self._section_prev = self._section_passed = None
      return

    if self.section is not None:
      if self._section_prev is not None:
        self.section.travelled_m += haversine(self._section_prev[0], self._section_prev[1], lat, lon)
      if haversine(lat, lon, self.section.end_lat, self.section.end_lon) <= SECTION_PASS_M:
        self._section_passed = (self.section.end_lat, self.section.end_lon)
        self._drop_section("passed its end camera")
      elif self.section.travelled_m > self.section.max_travel_m:
        self._drop_section("drove past its length")

    # the starts standing with the passed end are out of reach once we are twice SECTION_PASS_M from it
    passed = self._section_passed
    if passed is not None and haversine(lat, lon, passed[0], passed[1]) > 2 * SECTION_PASS_M:
      passed = self._section_passed = None

    if self.section is None:
      for start in self.db.section_starts_near(lat, lon):
        if across_the_road(start, lat, lon, self.last_bearing):
          continue
        by_passed = passed is not None and at_section_end(start, passed, self.last_bearing)
        if by_passed and distance_to_route(self.route, lat, lon) > ROUTE_CORRIDOR_M:
          continue
        end = self.db.section_end_ahead(lat, lon, self.last_bearing, start.limit_kph, route=self.route)
        if end is None or (by_passed and self.db.section_start_between(lat, lon, self.last_bearing, end, self.route, passed)):
          continue
        self.section = Section(start.limit_kph, end.lat, end.lon,
                               end.distance_m * SECTION_TRAVEL_FACTOR + SECTION_TRAVEL_SLACK_M, started=time.monotonic())
        cloudlog.info("korea_map: section opened: limit %d km/h, end camera %.0f m away, given up after %.0f m",
                      start.limit_kph, end.distance_m, self.section.max_travel_m)
        break
    self._section_prev = (lat, lon)

  def _drop_section(self, reason: str) -> None:
    """Forget the section we are in, and log why: its limit and distances, never where it is."""
    if self.section is not None:
      cloudlog.info("korea_map: section closed (%s): limit %d km/h, drove %.0f of %.0f m", reason,
                    self.section.limit_kph, self.section.travelled_m, self.section.max_travel_m)
    self.section = None

  def get_current_speed_limit(self) -> float:
    nav = self.nav()
    if nav is not None and nav.speed_limit_kph > 0.:
      return nav.speed_limit_kph * CV.KPH_TO_MS
    if self.link is not None and self.link.max_spd > 0:
      return self.link.max_spd * CV.KPH_TO_MS
    return 0.

  def get_next_speed_limit_and_distance(self) -> tuple[float, float]:
    if self.camera is not None:
      return self.camera.limit_kph * CV.KPH_TO_MS, self.camera.distance_m
    return 0., 0.

  def get_current_road_name(self) -> str:
    return self.link.name if self.link is not None else ""

  def read_bump_params(self) -> None:
    """Read at the 1 Hz tick rate rather than on a frame counter: this process ticks once
    a second, so a counter would only add state to save nothing."""
    self.bump_enabled = self.params.get_bool("KoreaSpeedBumpEnabled")
    arch = get_sanitize_int_param("KoreaSpeedBumpArchSpeed", *BUMP_ARCH_SPEED_RANGE, self.params)
    trapezoid = get_sanitize_int_param("KoreaSpeedBumpTrapezoidSpeed", *BUMP_TRAPEZOID_SPEED_RANGE, self.params)
    # BUMP_VIRTUAL is deliberately absent: next_bump never returns one, and a missing key
    # here means publish_targets would fall through to "no target" if one ever arrived.
    self.bump_targets = {BUMP_ARCH: arch * CV.KPH_TO_MS, BUMP_TRAPEZOID: trapezoid * CV.KPH_TO_MS}

  def read_camera_params(self) -> None:
    """Same 1 Hz as read_bump_params, for the same reason."""
    kinds = {kind for kind, key in CAMERA_KIND_PARAMS.items() if self.params.get_bool(key)}
    # a phone-only kind, and a speed camera: off with KoreaCameraSpeedEnabled, whatever this says
    if CAMERA_SPEED in kinds and not self.params.get_bool("KoreaCameraMobileExclude"):
      kinds.add(CAMERA_MOBILE)
    self.camera_kinds = frozenset(kinds)
    self.camera_margin = get_sanitize_int_param("KoreaCameraMargin", *CAMERA_MARGIN_RANGE, self.params)
    self.camera_slowdown_m = get_sanitize_int_param("KoreaCameraSlowdownDistance", *CAMERA_SLOWDOWN_RANGE, self.params)
    self.camera_pass_hold = get_sanitize_int_param("KoreaCameraPassHold", *CAMERA_PASS_HOLD_RANGE, self.params)
    self.camera_pass_hold_rear_only = self.params.get_bool("KoreaCameraPassHoldRearOnly")
    pressed = self.apply_exclude_buttons()
    raw = self.params.get("KoreaCameraExclude") or ""
    if raw != self._camera_exclude_raw:
      self._camera_exclude_raw = raw
      points = parse_camera_exclude(raw)
      self.camera_exclude = points or ()
      # the count only, never the points: they are where the driver goes
      if points is None:
        cloudlog.warning("korea_map: KoreaCameraExclude is not a JSON list of [lat, lon]; no camera excluded")
      else:
        cloudlog.info("korea_map: %d camera exclusion point(s)", len(points))
      self.write_camera_labels()
    if pressed:
      # sunnylink re-reads every value when this moves, so its rows show what the button did
      self.params.put("ParamsVersion", (self.params.get("ParamsVersion") or 0) + 1, block=True)

  def apply_exclude_buttons(self) -> bool:
    """Carry out sunnylink's dropdown and buttons once each, then set them back to 0. KoreaCameraExcludePick
    id excludes that camera of KoreaCameraRecent, -id brings it back (camera_options); one no longer listed
    does nothing. KoreaCameraExcludeUndo 1 brings back the newest exclusion, 2 all of them. False when
    nothing was picked."""
    pick = self.params.get("KoreaCameraExcludePick") or 0
    undo = self.params.get("KoreaCameraExcludeUndo") or 0
    if not (pick or undo):
      return False
    points = parse_camera_exclude(self.params.get("KoreaCameraExclude") or "")
    if points is None:
      # a typo made over ssh excludes nothing, but it is the driver's to fix, not this to overwrite
      cloudlog.warning("korea_map: KoreaCameraExclude is unreadable; sunnylink button ignored")
    else:
      new = list(points)
      camera = next((r for r in self.camera_recent if r[4] == abs(pick)), None) if pick else None
      if camera is not None:
        lat, lon, limit, _, _ = camera
        if pick > 0 and not excluded(lat, lon, new):
          new.append((lat, lon))
          cloudlog.info("korea_map: sunnylink excluded a %d km/h camera", limit)
        elif pick < 0 and excluded(lat, lon, new):
          new = [p for p in new if not excluded(lat, lon, (p,))]  # every point there: one left would still exclude it
          cloudlog.info("korea_map: sunnylink restored a %d km/h camera", limit)
      elif pick:
        cloudlog.info("korea_map: sunnylink picked a camera no longer in the list")
      if undo in (1, 2) and new:
        cloudlog.info("korea_map: sunnylink restored %d camera(s)", 1 if undo == 1 else len(new))
        new = new[:-1] if undo == 1 else []
      if new != list(points):
        # blocking: read_camera_params reads it back in this same tick
        self.params.put("KoreaCameraExclude", json.dumps(new), block=True)
    self.params.put("KoreaCameraExcludePick", 0, block=True)
    self.params.put("KoreaCameraExcludeUndo", 0, block=True)
    return True

  def write_camera_labels(self) -> None:
    """What sunnylink shows: the dropdown's cameras (sunnylinkd puts them in the schema) and how many are
    excluded, never a point. And cameras.md with the points, for github_uploader alone to put in the log
    repo (camera_page).

    Blocking, like the ParamsVersion bump after them, so sunnylink's re-read finds them on flash. They
    change only on a pass, a button or an ssh edit."""
    self.params.put("KoreaCameraExcludeOptions", json.dumps(camera_options(self.camera_recent, self.camera_exclude),
                                                            ensure_ascii=False), block=True)
    self.params.put("KoreaCameraExcludeCount", len(self.camera_exclude), block=True)
    self.params.put("KoreaCameraPage", camera_page(self.camera_recent, self.camera_exclude), block=True)

  def camera_point(self) -> tuple[float, float, float] | None:
    """The slowdown camera as an SCC-Map target: its limit, camera_margin metres short of it.

    The point is placed once per camera, on the straight line from where the car was when it
    first took that camera, and then stays put, so the distance SCC-Map ramps its target down
    along (map_controller.update_calculations) shrinks steadily as the car closes in. SCC-Map
    measures straight-line distance too, so the car reaches the limit about camera_margin
    metres before the camera as the crow flies -- on a winding road that is a little early,
    never late.

    Inside the margin the point is the car's own position instead: SCC-Map keeps treating a
    point at distance zero as due, so the car stays near the limit until next_camera lets the
    camera go. The anchor is dropped when the camera goes, so the same camera met again from
    the other direction is placed anew.

    No speed limit offset. SpeedLimitAssist adds one to road limits; a camera enforces its
    own number.
    """
    camera = self.slowdown_camera
    if camera is None or self.last_position is None:
      self._camera_anchor = None
      return None
    car = self.last_position
    velocity = camera.limit_kph * CV.KPH_TO_MS
    if camera.distance_m <= self.camera_margin:
      return car.latitude, car.longitude, velocity
    key = (camera.lat, camera.lon, self.camera_margin)
    if self._camera_anchor is None or self._camera_anchor[0] != key:
      share = (camera.distance_m - self.camera_margin) / camera.distance_m
      self._camera_anchor = (key, (car.latitude + (camera.lat - car.latitude) * share,
                                   car.longitude + (camera.lon - car.longitude) * share))
    lat, lon = self._camera_anchor[1]
    return lat, lon, velocity

  def pass_hold_point(self) -> tuple[float, float, float] | None:
    """The camera just passed as an SCC-Map target at the car, as camera_point is inside its margin: its limit
    until the car is camera_pass_hold metres from the pole as the crow flies. A 후면 camera measures past the
    pole, where next_camera has already let it go; a camera off the police list may be one, and is held too unless
    camera_pass_hold_rear_only."""
    hold, car = self._pass_hold, self.last_position
    if hold is None or car is None:
      return None
    if haversine(car.latitude, car.longitude, hold.lat, hold.lon) > self.camera_pass_hold:
      self._pass_hold = None
      return None
    return car.latitude, car.longitude, hold.limit_kph * CV.KPH_TO_MS

  def publish_targets(self) -> None:
    """Hand the next bump, the next camera, the camera just passed AND the curves ahead to SmartCruiseControlMap.

    One writer, not two: SCC-Map reads the whole list from this one param, so a second
    writer would delete the first one's points every tick. The bump feature shipped first
    and owned the param alone -- it now shares it.

    Written on every tick, cleared when there is nothing ahead. SCC-Map has no staleness
    check of its own -- it trusts whatever is in the param -- so 'stop writing' is not a
    way to turn this off; only an empty list is.

    Also requires localizer_valid: last_position/last_bearing only update while the
    localizer is valid (see update_location), so a localizer that stops updating would
    otherwise freeze self.bump and self.slowdown_camera (and republish self.curve_points against a
    stale car position) forever -- the car keeps moving, SCC-Map keeps seeing a constant
    distance, and the slowdown never releases.
    """
    # (lat, lon, velocity, extra keys): a camera's point also says when its slowdown starts -- start_s seconds
    # before the camera at the car's speed, so camera_slowdown_m out at 100 km/h -- and how far short of the
    # camera it sits; SCC-Map works out the start and how firmly. Bumps and curves keep the slowdown strength
    points: list[tuple[float, float, float, dict]] = []
    if self.localizer_valid and self.last_position is not None:
      if self.bump_enabled and self.bump is not None:
        target = self.bump_targets.get(self.bump.kind, 0.)
        if target > 0.:
          points.append((self.bump.lat, self.bump.lon, target, {}))
      camera = self.camera_point()
      if camera is not None:
        points.append((*camera, {"start_s": self.camera_slowdown_m / CAMERA_SLOWDOWN_SPEED,
                                 "margin_m": self.camera_margin}))
      hold = self.pass_hold_point()
      if hold is not None:
        points.append((*hold, {}))  # no start_s: SCC-Map keeps one camera's ramp, the one ahead's
      points.extend((*curve, {}) for curve in self.curve_points)
      points.sort(key=lambda p: self.last_position.distance_to(Coordinate(p[0], p[1])))

    self.mem_params.put("MapTargetVelocities", json.dumps(
      [{"latitude": lat, "longitude": lon, "velocity": velocity, **extra} for lat, lon, velocity, extra in points]))
    if self.last_position is not None:
      position = self.last_position.as_dict()
      if self.last_bearing is not None:
        position["bearing"] = self.last_bearing  # as osm_map_data writes it: SCC-Map carries the car on along it
      self.mem_params.put("LastGPSPosition", json.dumps(position).encode())

    # SpeedLimitAssist keeps the section's average at its limit; 0 is no section. The start tells a
    # section from the next one when both have the same limit.
    section = self.section
    self.mem_params.put("KoreaSectionSpeedLimit", section.limit_kph * CV.KPH_TO_MS if section is not None else 0.)
    self.mem_params.put("KoreaSectionStart", section.started if section is not None else 0.)

  def tick(self) -> None:
    """Override rather than calling from update_location: update_location returns early on
    every tick before the database opens, and the clearing write has to happen anyway."""
    self.read_bump_params()
    self.read_camera_params()
    self.update_destination()
    super().tick()
    self.update_curves()
    self.publish_targets()

  def update_curves(self) -> None:
    """The route's curves ahead for SCC-Map, unless KoreaRouteCurveEnabled is off: the route still
    keeps cameras and bumps on our road then."""
    self.curve_points = []
    if not self.route or self.last_position is None or not self.localizer_valid:
      return
    if not self.params.get_bool("KoreaRouteCurveEnabled"):
      return
    # Only while the car is on the route, the slowdown camera's test in update_location: a
    # polyline the car has left is kept until a reroute succeeds, and its curves are not on
    # our road.
    if distance_to_route(self.route, self.last_position.latitude, self.last_position.longitude) > ROUTE_CORRIDOR_M:
      return
    # The road's own limit, not the set speed: mapd never sees the set speed, and a curve target
    # above the posted limit is noise either way.
    v_max = self.get_current_speed_limit() or MAX_SPEED_LIMIT
    self.curve_points = curve_targets(self.route, self.last_position.latitude, self.last_position.longitude, v_max)
