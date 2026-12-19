"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

db: read-only lookups against the sqlite file build_db.py produces. Deliberately
free of openpilot imports so it runs under a bare Python interpreter.
"""
import itertools
import logging
import math
import os
import sqlite3
import struct
from collections.abc import Collection
from dataclasses import dataclass

from openpilot.sunnypilot.mapd.korea.geo import (M_PER_DEG_LAT, bearing, bearing_delta, closest_point_on_segment, haversine,
                                                 point_segment_distance)
from openpilot.sunnypilot.mapd.korea.route import distance_to_route, route_progress

# Shared by all three databases (cameras, links, bumps) -- there is no independent version
# per kind. Bumping this to add a camera/link schema change also invalidates every existing
# bumps file; that mismatch is now tolerated (see KoreaMapDB.__init__), not fatal.
SCHEMA_VERSION = "1"

# ~78 m box; wide enough for GPS error, narrow enough to keep the candidate list short
LINK_SEARCH_DEG = 0.0007
LINK_MAX_DISTANCE_M = 40.
# a link running more than this far off our heading is a crossing road, not ours
LINK_BEARING_TOLERANCE = 60.

# Geometry is stored as float32, which quantises to about 0.3 m, so anything inside this
# is the same place as far as this database can tell. Measured: 0.1 m captures the
# genuinely coincident cases (overpasses, shared nodes) without merging roads that are
# actually a few metres apart.
TIE_DISTANCE_M = 0.1

# A link with a lower limit than the one we are on must be this much nearer before it takes
# over. Side roads and service lanes run a few metres off main roads, and a fix drifting toward
# one dropped a 60 road to 10 km/h for 6 s on 2026-09-30. A higher limit still takes over as soon
# as it is nearer: guessing high only means speed limit assist assists less.
LINK_SWITCH_MARGIN_M = 10.

# 과속방지턱형태구분, as build_db.classify_kind maps it. Defined here rather than in
# build_db because the dependency has to run builder -> runtime: db.py and
# korea_map_data.py read these at runtime, and importing build_db to get them would drag
# PC-only build tooling onto the device.
BUMP_ARCH = 0       # 원호형 -- a rounded hump, the harshest of the three
BUMP_TRAPEZOID = 1  # 사다리꼴형 -- flat-topped, gentler at the same speed
BUMP_VIRTUAL = 2    # 가상방지턱 -- road markings only, no physical rise

# 단속 종류, as build_db.classify_camera maps it. Here rather than in build_db for the same
# builder -> runtime reason as BUMP_* above. A camera has exactly one kind; classify_camera
# says which one wins when it is several things at once.
CAMERA_SPEED = 0    # 과속 only -- and any code this build does not recognise
CAMERA_SIGNAL = 1   # 신호·과속, the multi-function intersection cameras
CAMERA_SECTION = 2  # the start camera of a 구간단속 section
CAMERA_ZONE = 3     # inside a 노인/어린이 보호구역, whatever else it enforces
CAMERA_SECTION_END = 4  # the end camera of a 구간단속 section
# An 이동식 spot, which only the phone app reports (korea_map_data.phone_camera): no database row has it. Not in
# CAMERA_KIND_PARAMS, whose toggles each turn a kind ON -- KoreaCameraMobileExclude turns this one off.
CAMERA_MOBILE = 5

# The toggle behind each kind, all on by default (params_keys.h). korea_map_data drops the
# kinds that are off; map_controller keeps SCC-Map on while any of them is on.
CAMERA_KIND_PARAMS = {
  CAMERA_SPEED: "KoreaCameraSpeedEnabled",
  CAMERA_SIGNAL: "KoreaCameraSignalEnabled",
  CAMERA_SECTION: "KoreaCameraSectionEnabled",
  CAMERA_ZONE: "KoreaCameraZoneEnabled",
  CAMERA_SECTION_END: "KoreaCameraSectionEnabled",
}

# Which way a camera faces, from the 경기남부 police list (police_cameras): the public standard data says
# nothing about it. A 후면 camera photographs the rear plate after the car has passed, so korea_map_data
# holds the limit past every camera not known to face the front, or with KoreaCameraPassHoldRearOnly only past one
# known to photograph the rear. Here for the same reason as CAMERA_*.
FACING_UNKNOWN = 0
FACING_FRONT = 1
FACING_REAR = 2   # 후면
FACING_BOTH = 3   # 양방향, front and rear

# ~3.3 km box, then filtered down to CAMERA_MAX_DISTANCE_M
CAMERA_SEARCH_DEG = 0.03
CAMERA_MAX_DISTANCE_M = 2000.
# How far from a phone app camera a database camera of the same limit may stand and still be the same camera.
# Measured on 71 Kakao cameras: the median distance to the database's was 22 m, 70% matched within 40 m.
PHONE_MATCH_M = 40.
CAMERA_AHEAD_TOLERANCE = 60.

# KoreaCameraExclude skips a camera this close to a listed point. Small on purpose: an enforcing
# camera at the same junction must not vanish with it, and the points are copied from the same
# dataset the database is built from.
CAMERA_EXCLUDE_M = 10.

# 신호·과속 and 보호구역 cameras stand only at street level: a tunnel, an overpass or an underpass has
# no signal and no school. One that a route passes on such a span watches the road on the other level
# -- on 2026-10-11 two 30 cameras on the road under an overpass held the car on it to 30 for 50 s.
# 과속 and 구간단속 cameras stay: they can stand on the structure itself.
STREET_LEVEL_KINDS = frozenset({CAMERA_SIGNAL, CAMERA_ZONE})

# How far off the heading line a camera may sit and still be a slowdown target. The speed
# limit ahead sign keeps the plain cone above -- showing a camera on a side street costs
# nothing -- but braking for a camera on a parallel road or the opposite carriageway is a
# phantom brake on the road the car is actually on. 30 m like ROUTE_CORRIDOR_M: wider than
# the localizer's lateral error in an urban canyon, narrower than the gap to a typical
# parallel road. The cost is cameras on curves, where the road bends away from the line --
# which is why korea_map_data drops it while the car is on a route: ROUTE_CORRIDOR_M bends
# with the road.
CAMERA_CORRIDOR_M = 30.

# ~660 m box, then filtered down to BUMP_MAX_DISTANCE_M. Much tighter than the camera
# horizon on purpose: a bump 2 km out is noise, and SCC-Map only needs the point once it
# is inside braking range.
BUMP_SEARCH_DEG = 0.006
BUMP_MAX_DISTANCE_M = 400.
# Tighter than CAMERA_AHEAD_TOLERANCE because the same lateral offset subtends a much
# larger angle at 400 m than at 2000 m -- 60 degrees here would pull in bumps on a side
# street. The cost is that a bump just past a sharp bend is picked up later, which is
# where the driver already is without this feature.
BUMP_AHEAD_TOLERANCE = 45.
# A +-45 deg cone spans +-71 m at 100 m -- wider than a city block, so the cone alone
# returns bumps on parallel side streets. The corridor is what keeps the lookup on the
# road the car is actually on. Measured on 강남대로: 13 of 31 sample points would brake
# without it, 6 with it. 20 m rather than 10 m because a 10 m corridor rejects every bump
# once the localizer's lateral error passes 10 m, which is ordinary in an urban canyon.
BUMP_CORRIDOR_M = 20.

# Tighter than OFF_ROUTE_M (50 m, route.py): that one asks 'is the route still right', this
# asks 'is this camera on our road'. A parallel road is typically 20-40 m away, so the
# corridor has to be narrower than the gap it is meant to reject. 30 m still clears the
# localizer's lateral error in an urban canyon, which is what forced BUMP_CORRIDOR_M to 20
# rather than 10.
ROUTE_CORRIDOR_M = 30.
# On the route, a link counts only when this near the route line. It rules out side roads like the
# 10 km/h one of 2026-09-30, 15-25 m off the 60 road, but it cannot pick among the rest: a ramp runs
# within metres of the main road and the phone's route line is no closer to the true road than that.
ROUTE_FILTER_M = 10.

# 구간단속. Both directions of a section share their end points -- one direction's start stands
# beside the other's end -- so passing a start camera says nothing on its own. A section opens
# only when a same-limit end camera lies ahead on our road (section_end_ahead).
SECTION_PASS_M = 60.            # this close to a camera is passing it; 1 Hz at 125 km/h is 35 m a tick
SECTION_NEAR_DEG = 0.001        # ~90 m box around the car for the start camera
# An end camera nearer than this is the other direction's, beside our start or staggered up to ~600 m from it
# (322 m on 2026-10-07). Real sections this short are rare: 6 of the 374 pairs by management number in 2026-04.
SECTION_MIN_M = 1000.
# A start camera further left of our heading line than this stands on the other carriageway. On 2026-10-07
# our gantries stood 4 m left to 13 m right of the car, the other carriageway's 13 to 48 m left; one in the
# median read 6 m left from both sides.
SECTION_SIDE_M = 10.
SECTION_MAX_M = 45000.          # the longest section in the 2026-08 data is about 43 km
SECTION_SEARCH_DEG = 0.51       # ~45 km box in longitude at 37 N
SECTION_AHEAD_TOLERANCE = 30.   # off a route, how far off our heading the end camera may lie
M_PER_DEG_LON_MIN = 87000.      # a degree of longitude at 38.6 N, the north end of the map; more further south

_RTREE_OVERLAP = "WHERE i.maxlat >= ? AND i.minlat <= ? AND i.maxlon >= ? AND i.minlon <= ?"


@dataclass(frozen=True)
class Link:
  max_spd: int  # km/h
  name: str


@dataclass(frozen=True)
class Camera:
  """A speed camera ahead of us.

  Carries the coordinate for the same reason Bump does: korea_map_data places the
  SmartCruiseControlMap target on the line to it.

  section_m is raw provenance carried through from 과속단속구간길이, not a usable
  distance: see the cameras table's schema comment in build_db.py (only ~2.6% of rows
  populate it, units are inconsistent between submitting agencies, and 99999 is a
  sentinel, not a real value). Never feed it to a distance calculation.

  kind is db.CAMERA_*, or None for a camera database built before the kind column --
  those cameras pass every kind filter, which is how every camera behaved before.

  facing is db.FACING_*: FACING_UNKNOWN for any camera off the 경기남부 police list, and for
  every camera of a database built before the facing column.
  """
  lat: float
  lon: float
  limit_kph: int
  distance_m: float
  section_m: int  # raw 과속단속구간길이 -- see docstring. kind, not this, says 구간단속
  kind: int | None
  facing: int = FACING_UNKNOWN


@dataclass(frozen=True)
class Bump:
  """A speed bump ahead of us.

  Carries the coordinate, not just the distance: SmartCruiseControlMap consumes a
  (latitude, longitude, velocity) point and measures the distance itself.

  kind is 과속방지턱형태구분 as build_db.classify_kind mapped it -- 0 arch, 1 trapezoid,
  2 virtual. Virtual bumps are stored but never returned by next_bump; they are paint on
  the road, so there is nothing to slow down for.
  """
  lat: float
  lon: float
  kind: int
  distance_m: float


def mtime_or_none(path: str | None) -> float | None:
  """When `path` was last written, or None for a file that is not there.

  None is distinct from any real mtime, so a file that appears later reads as changed.
  Never raises: every caller is on a 1 Hz path that must not take the process down over a
  file that vanished between two stat calls.
  """
  try:
    return os.path.getmtime(path) if path else None
  except OSError:
    return None


def _unpack_geom(blob: bytes) -> list[tuple[float, float]]:
  count = len(blob) // 8
  flat = struct.unpack(f"<{2 * count}f", blob)
  return [(flat[i], flat[i + 1]) for i in range(0, 2 * count, 2)]


def _check_schema_version(con: sqlite3.Connection, path: str) -> None:
  row = con.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
  if row is None or row[0] != SCHEMA_VERSION:
    raise ValueError(f"{path}: schema {row and row[0]!r} != {SCHEMA_VERSION!r}")


def has_camera_kind(con: sqlite3.Connection) -> bool:
  """Was this camera database built with the kind column?

  SCHEMA_VERSION stays "1" for it on purpose: the version is shared with the link and bump
  files, and bumping it would reject a 220 MB link database that did not change. So an
  older camera file still opens, and its readers ask this instead. camera_refresh asks it
  too, to rebuild such a file without waiting out the week.
  """
  return any(row[1] == "kind" for row in con.execute("PRAGMA table_info(cameras)"))


def has_camera_facing(con: sqlite3.Connection) -> bool:
  """Was this camera database built with the facing column? Asked the way has_camera_kind is, for the same reason."""
  return any(row[1] == "facing" for row in con.execute("PRAGMA table_info(cameras)"))


def has_split_sections(con: sqlite3.Connection) -> bool:
  """False for a camera database whose 구간단속 cameras are all CAMERA_SECTION: built before end
  cameras got CAMERA_SECTION_END, so no start can be told from an end. camera_refresh rebuilds
  such a file at once, the way it does one without the kind column."""
  kinds = {row[0] for row in con.execute("SELECT DISTINCT kind FROM cameras WHERE kind IN (?, ?)",
                                         (CAMERA_SECTION, CAMERA_SECTION_END))}
  return CAMERA_SECTION_END in kinds or CAMERA_SECTION not in kinds


def verify(path: str, table: str, min_rows: int) -> int:
  """Open the database the way the device will and confirm it is worth using.

  Raises sqlite3.DatabaseError if the file is not a database, ValueError if the schema
  version is wrong or the table is too short.

  Lives here rather than in deploy.py because both the PC-side deploy check and the
  on-device downloader need it, and the dependency has to run builder -> runtime: a
  runtime module importing deploy.py would drag PC-only tooling onto the device.
  """
  con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
  try:
    _check_schema_version(con, path)
    count = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    if count < min_rows:
      raise ValueError(f"{path}: {count} rows in {table}, expected at least {min_rows}")
    return count
  finally:
    con.close()


def at_section_end(start: Camera, end: tuple[float, float], heading_deg: float) -> bool:
  """Does this start camera stand with the end camera at end, for a car passing it on heading_deg?

  Both directions of a section share their end points: the other direction's start stands beside the
  end camera, or across the road up to twice SECTION_PASS_M before it. A section that begins where ours
  ends starts beside the end camera or past it.
  """
  distance = haversine(end[0], end[1], start.lat, start.lon)
  if distance <= SECTION_PASS_M:
    return True
  return distance <= 2 * SECTION_PASS_M and bearing_delta(heading_deg, bearing(end[0], end[1], start.lat, start.lon)) >= 90.


def across_the_road(camera: Camera, lat: float, lon: float, heading_deg: float) -> bool:
  """Does this camera stand on the other carriageway, more than SECTION_SIDE_M left of our heading line?

  Korea drives on the right, so a divided road puts the other direction's cameras on our left. On an
  undivided road both directions' cameras stand within a few metres of us, and this cannot tell them apart.
  """
  left = haversine(lat, lon, camera.lat, camera.lon) * math.sin(math.radians(heading_deg - bearing(lat, lon, camera.lat, camera.lon)))
  return left > SECTION_SIDE_M


def excluded(lat: float, lon: float, exclude: Collection[tuple[float, float]]) -> bool:
  """Is a camera here on KoreaCameraExclude, within CAMERA_EXCLUDE_M of one of its points?"""
  return any(haversine(lat, lon, elat, elon) <= CAMERA_EXCLUDE_M for elat, elon in exclude)


def on_grade_separated(route: list[tuple[float, float]] | None, grade_separated: Collection[list[tuple[float, float]]],
                       lat: float, lon: float) -> bool:
  """Is the route's nearest point to (lat, lon) on one of its tunnel, overpass or underpass spans?
  The spans are cut from the route's own points (RouteSource.latest: the phone's own spans), so a tie is the same segment."""
  if not route or not grade_separated:
    return False
  return min(distance_to_route(span, lat, lon) for span in grade_separated) <= distance_to_route(route, lat, lon)


class KoreaMapDB:
  """Read-only lookups against the camera, link and (optional) bump databases.

  Not thread-safe: reload_if_changed() swaps self.cam, self.lnk or self.bmp, so the caller
  must call it from the same thread as the queries. check_same_thread=False below is there
  so the connection can be opened in one place and used from whichever thread ends up
  owning this object, not to license calling into it concurrently from multiple threads.
  """

  def __init__(self, cameras_path: str, links_path: str, bumps_path: str | None = None):
    self.cameras_path = cameras_path
    self.links_path = links_path
    self.bumps_path = bumps_path
    self._last_link_id: int | None = None
    # Two connections, not one attached database: Task 13 replaces the camera file
    # underneath us with os.replace while this process keeps running, and reopening one
    # connection must not disturb the 220 MB link database that never changes.
    # Sample every mtime BEFORE opening anything, not after: opening the 220 MB link
    # database takes long enough that a swap can land in between, and recording a mtime
    # against the old inode afterwards would leave reload_if_changed permanently satisfied
    # -- stale reads for the life of the process. Sampling early can only cause one
    # redundant reload.
    self._cameras_mtime = mtime_or_none(cameras_path)
    self._links_mtime = mtime_or_none(links_path)
    self._bumps_mtime = mtime_or_none(bumps_path)
    self.cam = self._open(cameras_path)
    self._cam_has_kind = has_camera_kind(self.cam)
    self._cam_has_facing = has_camera_facing(self.cam)
    if not self._cam_has_kind:
      # camera_refresh rebuilds such a file on the next unmetered connection; a device with
      # no API key keeps it until the file is replaced by hand.
      logging.getLogger(__name__).warning(
        "korea db: %s has no camera kinds -- only turning every kind off takes effect until it is rebuilt", cameras_path)
    self.lnk = self._open(links_path)
    # Optional third file. A device deployed before speed bumps shipped has cameras and
    # links but no korea_bumps.sqlite, and losing speed limits over a missing comfort
    # feature would be the wrong trade -- so an absent file means "no bumps", not an error.
    # A file that IS present but unusable (schema mismatch, an scp interrupted mid-copy)
    # must not be an error either: _open raising here would propagate out of __init__ and
    # take cameras and links down with it over a database this feature calls optional.
    self.bmp = None
    if bumps_path and os.path.exists(bumps_path):
      try:
        self.bmp = self._open(bumps_path)
      except (sqlite3.Error, ValueError):
        logging.getLogger(__name__).exception("korea db: ignoring an unusable bump database")

  @staticmethod
  def _open(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    try:
      _check_schema_version(con, path)
    except Exception:
      con.close()
      raise
    return con

  def reload_if_changed(self) -> bool:
    """Reopen any of the three databases that was replaced on disk. True if any was.

    camera_refresh rewrites the camera file weekly and map_download rewrites the link and
    bump files, both with os.replace -- which leaves this process reading the old inode
    forever unless we notice. Three stats per call is cheap at 1 Hz; a failed reopen keeps
    the old connection rather than leaving the caller with nothing.
    """
    reloaded = False
    for path, mtime_attr, con_attr in (
      (self.cameras_path, "_cameras_mtime", "cam"),
      (self.links_path, "_links_mtime", "lnk"),
      (self.bumps_path, "_bumps_mtime", "bmp"),
    ):
      if self._reload_one(path, mtime_attr, con_attr):
        reloaded = True
    return reloaded

  def _reload_one(self, path: str, mtime_attr: str, con_attr: str) -> bool:
    if not path:
      return False
    try:
      mtime = os.path.getmtime(path)
    except OSError:
      return False
    if mtime == getattr(self, mtime_attr):
      return False

    con = None
    try:
      con = self._open(path)
      cam_has_kind = has_camera_kind(con) if con_attr == "cam" else None
      cam_has_facing = has_camera_facing(con) if con_attr == "cam" else None
    except (sqlite3.Error, ValueError):
      if con is not None:
        con.close()
      # stdlib logging on purpose: openpilot's cloudlog pulls in zmq, and this module has
      # to stay importable under a bare interpreter so its tests run without the device stack.
      logging.getLogger(__name__).exception("korea db: keeping the old %s database", con_attr)
      setattr(self, mtime_attr, mtime)  # don't retry the same bad file every tick
      return False

    old = getattr(self, con_attr)
    if old is not None:
      old.close()
    setattr(self, con_attr, con)
    setattr(self, mtime_attr, mtime)
    if con_attr == "cam":
      # A refresh replaces a file from before the kind or facing column with one that has it.
      self._cam_has_kind = cam_has_kind
      self._cam_has_facing = cam_has_facing
    if con_attr == "lnk":
      # The builder assigns link ids by insertion order, so the same id names a different
      # road after a rebuild. Inside the tie band a surviving id would pick that road.
      self._last_link_id = None
    return True

  def close(self) -> None:
    # Every connection gets its close() attempted even if an earlier one raises: the link
    # database is 220 MB of mapped sqlite, and leaking it because the camera handle
    # objected would be the expensive half of the failure.
    for con in (self.cam, self.lnk, self.bmp):
      if con is None:
        continue
      try:
        con.close()
      except sqlite3.Error:
        logging.getLogger(__name__).exception("korea db: a connection failed to close")

  def current_link(self, lat: float, lon: float, heading_deg: float | None = None,
                   route: list[tuple[float, float]] | None = None) -> Link | None:
    """Nearest road segment we are plausibly driving on, or None when off the network.

    Ties (an overpass, a ramp, two links meeting at a node -- all within TIE_DISTANCE_M
    of each other) are broken toward the higher max_spd: guessing low makes speed limit
    assist brake for a limit that does not apply, guessing high only means it assists
    less, which is where the driver already is without this feature. The previous match
    is held only while it stays tied with the nearest candidate, so the pick does not
    flap between tied links frame to frame; it releases as soon as a clearly nearer link
    appears, not merely when it falls out of LINK_MAX_DISTANCE_M or fails the heading check.
    A link with a lower limit than the previous match must also be LINK_SWITCH_MARGIN_M
    nearer before it takes over, so a fix drifting toward a slower side road keeps the road
    we are on.

    While the car is on the route (within ROUTE_CORRIDOR_M of it), only the candidates within
    ROUTE_FILTER_M of its line count, and the rules above pick among them -- all of them when none
    is that near. Picking the candidate nearest the line instead took ramp limits (40-60) on
    highways on 2026-10-03.
    """
    rows = self.lnk.execute(
      "SELECT l.id, l.max_spd, l.name, l.geom FROM links_idx i JOIN links l ON l.id = i.id " + _RTREE_OVERLAP,
      (lat - LINK_SEARCH_DEG, lat + LINK_SEARCH_DEG, lon - LINK_SEARCH_DEG, lon + LINK_SEARCH_DEG),
    ).fetchall()

    # Collect every link in range with its own closest distance BEFORE deciding anything.
    # A running minimum made the outcome depend on the order sqlite returned rows in,
    # which let a stale sticky link outrank a clearly nearer road.
    candidates: dict[int, tuple[float, int, str]] = {}
    segments: dict[int, tuple[float, float, float, float]] = {}
    for link_id, max_spd, name, blob in rows:
      points = _unpack_geom(blob)
      for (alat, alon), (blat, blon) in itertools.pairwise(points):
        if heading_deg is not None and not _heading_matches(heading_deg, alat, alon, blat, blon):
          continue
        distance = point_segment_distance(lat, lon, alat, alon, blat, blon)
        if distance >= LINK_MAX_DISTANCE_M:
          continue
        previous = candidates.get(link_id)
        if previous is None or distance < previous[0]:
          candidates[link_id] = (distance, max_spd, name)
          segments[link_id] = (alat, alon, blat, blon)

    if not candidates:
      self._last_link_id = None
      return None

    if route and distance_to_route(route, lat, lon) <= ROUTE_CORRIDOR_M:
      near = {link_id: value for link_id, value in candidates.items()
              if distance_to_route(route, *closest_point_on_segment(lat, lon, *segments[link_id])) <= ROUTE_FILTER_M}
      best_id = self._pick_off_route(near or candidates)
    else:
      best_id = self._pick_off_route(candidates)

    self._last_link_id = best_id
    _, max_spd, name = candidates[best_id]
    return Link(max_spd=max_spd, name=name)

  def _pick_off_route(self, candidates: dict[int, tuple[float, int, str]]) -> int:
    nearest = min(distance for distance, _, _ in candidates.values())
    # Everything inside the tie band is the same place as far as float32 geometry can tell.
    tied = {link_id: value for link_id, value in candidates.items()
            if value[0] <= nearest + TIE_DISTANCE_M}

    if self._last_link_id in tied:
      # Hold the previous match, but only against links it is genuinely tied with.
      # Anything beyond the tie band is a different road and must outrank stickiness.
      return self._last_link_id

    # Prefer the higher limit among tied candidates, nearest first as a deterministic
    # tiebreak so the result never depends on row order.
    best_id = max(tied, key=lambda link_id: (tied[link_id][1], -tied[link_id][0]))

    held = candidates.get(self._last_link_id)
    if held is not None and candidates[best_id][1] < held[1] and held[0] - candidates[best_id][0] < LINK_SWITCH_MARGIN_M:
      return self._last_link_id
    return best_id

  def next_camera(self, lat: float, lon: float, heading_deg: float | None,
                  route: list[tuple[float, float]] | None = None,
                  kinds: Collection[int] | None = None,
                  corridor_m: float | None = None,
                  exclude: Collection[tuple[float, float]] = (),
                  grade_separated: Collection[list[tuple[float, float]]] = ()) -> Camera | None:
    """Nearest speed camera ahead of us, or None. Needs a heading to know what 'ahead' means.

    With a route, 'ahead' stops being a bearing cone and becomes the road we will actually
    drive: the cone alone accepts a camera on the far side of a fork, which is the single
    most visible wrong slowdown this database produces.

    kinds, when given, is the set of db.CAMERA_* the driver has on. Other kinds are skipped
    before the distance comparison, so a nearer camera of a kind that is off never hides a
    farther one that is on. A camera of unknown kind (a database built before the column)
    passes any non-empty set. None means every kind; an empty set means no camera at all,
    which is how a driver turns camera slowdown off.

    corridor_m, when given, also rejects a camera farther than that from the heading line
    (see _on_path). korea_map_data passes CAMERA_CORRIDOR_M for the camera it brakes for when
    the car is not on a route, and nothing for the speed limit ahead sign.

    exclude holds (lat, lon) points of cameras the driver has found not to enforce
    (KoreaCameraExclude). A camera within CAMERA_EXCLUDE_M of one is skipped before it can
    become the best, so like a kind that is off it never hides the camera behind it.

    grade_separated holds the route's tunnel, overpass and underpass spans (RouteSource.latest).
    A STREET_LEVEL_KINDS camera whose nearest route point lies on one is skipped the same way:
    the route passes it on another level.
    """
    if heading_deg is None:
      return None
    if kinds is not None and not kinds:
      return None  # every kind off: no camera at all, an old kind-less database included

    kind_column = "c.kind" if self._cam_has_kind else "NULL"
    facing_column = "c.facing" if self._cam_has_facing else str(FACING_UNKNOWN)
    rows = self.cam.execute(
      f"SELECT c.lat, c.lon, c.limit_kph, c.section_m, {kind_column}, {facing_column} " +
      "FROM cameras_idx i JOIN cameras c ON c.id = i.id " + _RTREE_OVERLAP,
      (lat - CAMERA_SEARCH_DEG, lat + CAMERA_SEARCH_DEG, lon - CAMERA_SEARCH_DEG, lon + CAMERA_SEARCH_DEG),
    ).fetchall()

    best: Camera | None = None

    for clat, clon, limit_kph, section_m, kind, facing in rows:
      if kinds is not None and kind is not None and kind not in kinds:
        continue
      distance = haversine(lat, lon, clat, clon)
      if distance > CAMERA_MAX_DISTANCE_M or (best is not None and distance >= best.distance_m):
        continue
      if excluded(clat, clon, exclude):
        continue
      if not _on_path(lat, lon, clat, clon, heading_deg, route, CAMERA_AHEAD_TOLERANCE, corridor_m=corridor_m):
        continue
      if kind in STREET_LEVEL_KINDS and on_grade_separated(route, grade_separated, clat, clon):
        continue
      best = Camera(lat=clat, lon=clon, limit_kph=limit_kph, distance_m=distance, section_m=section_m, kind=kind, facing=facing)

    return best

  def cameras_near(self, lat: float, lon: float, limit_kph: int, radius_m: float) -> list[Camera]:
    """Every camera within radius_m of (lat, lon) with this limit, nearest first. Any kind: the caller
    reads the kind and facing off them. distance_m is from (lat, lon)."""
    kind_column = "c.kind" if self._cam_has_kind else "NULL"
    facing_column = "c.facing" if self._cam_has_facing else str(FACING_UNKNOWN)
    dlat, dlon = radius_m / M_PER_DEG_LAT, radius_m / M_PER_DEG_LON_MIN  # the box only; haversine decides
    rows = self.cam.execute(
      f"SELECT c.lat, c.lon, c.section_m, {kind_column}, {facing_column} " +
      "FROM cameras_idx i JOIN cameras c ON c.id = i.id " + _RTREE_OVERLAP + " AND c.limit_kph = ?",
      (lat - dlat, lat + dlat, lon - dlon, lon + dlon, limit_kph),
    ).fetchall()
    cameras = [Camera(lat=clat, lon=clon, limit_kph=limit_kph, distance_m=haversine(lat, lon, clat, clon), section_m=section_m,
                      kind=kind, facing=facing) for clat, clon, section_m, kind, facing in rows]
    return sorted((c for c in cameras if c.distance_m <= radius_m), key=lambda c: c.distance_m)

  def next_bump(self, lat: float, lon: float, heading_deg: float | None,
                route: list[tuple[float, float]] | None = None) -> Bump | None:
    """Nearest physical speed bump ahead of us, or None. Same route rule as next_camera."""
    if self.bmp is None or heading_deg is None:
      return None

    rows = self.bmp.execute(
      "SELECT b.lat, b.lon, b.kind FROM bumps_idx i JOIN bumps b ON b.id = i.id " + _RTREE_OVERLAP,
      (lat - BUMP_SEARCH_DEG, lat + BUMP_SEARCH_DEG, lon - BUMP_SEARCH_DEG, lon + BUMP_SEARCH_DEG),
    ).fetchall()

    best: Bump | None = None

    for blat, blon, kind in rows:
      if kind == BUMP_VIRTUAL:
        continue
      distance = haversine(lat, lon, blat, blon)
      if distance > BUMP_MAX_DISTANCE_M or (best is not None and distance >= best.distance_m):
        continue
      if not _on_path(lat, lon, blat, blon, heading_deg, route, BUMP_AHEAD_TOLERANCE,
                      corridor_m=BUMP_CORRIDOR_M):
        continue
      best = Bump(lat=blat, lon=blon, kind=kind, distance_m=distance)

    return best

  def section_starts_near(self, lat: float, lon: float) -> list[Camera]:
    """구간단속 start cameras within SECTION_PASS_M: the ones we are passing right now."""
    return self._section_cameras(lat, lon, CAMERA_SECTION, SECTION_NEAR_DEG, SECTION_PASS_M)

  def section_end_ahead(self, lat: float, lon: float, heading_deg: float | None, limit_kph: int,
                        route: list[tuple[float, float]] | None = None) -> Camera | None:
    """The end camera of the 구간단속 section we would be entering here, or None.

    Same limit, SECTION_MIN_M to SECTION_MAX_M away, and ahead on our road: along the route
    while the car is on it, else within SECTION_AHEAD_TOLERANCE of our heading. Nearest wins, so
    the ends are tried nearest first and the first one ahead is the answer: the route checks are
    the costly part.
    """
    if heading_deg is None:
      return None
    on_route = bool(route) and distance_to_route(route, lat, lon) <= ROUTE_CORRIDOR_M
    car_progress = route_progress(route, lat, lon) if on_route else 0.
    ends = self._section_cameras(lat, lon, CAMERA_SECTION_END, SECTION_SEARCH_DEG, SECTION_MAX_M)
    for camera in sorted(ends, key=lambda c: c.distance_m):
      if camera.limit_kph != limit_kph or camera.distance_m < SECTION_MIN_M:
        continue
      if on_route:
        if distance_to_route(route, camera.lat, camera.lon) > ROUTE_CORRIDOR_M or \
           route_progress(route, camera.lat, camera.lon) < car_progress + SECTION_MIN_M:
          continue
      elif bearing_delta(heading_deg, bearing(lat, lon, camera.lat, camera.lon)) > SECTION_AHEAD_TOLERANCE:
        continue
      return camera
    return None

  def section_start_between(self, lat: float, lon: float, heading_deg: float, end: Camera,
                            route: list[tuple[float, float]], passed_end: tuple[float, float]) -> bool:
    """Does a start camera lie on the route between the car and end?

    Then end closes the section that starts there, not one starting here. Sections do not overlap, so
    a start of any limit tells. The starts standing with passed_end (the end camera just passed, see
    at_section_end) or within twice SECTION_PASS_M of end do not count: the other direction's start
    stands there, and so may the start of a section that begins where the last one ends.
    """
    car_progress = route_progress(route, lat, lon)
    end_progress = route_progress(route, end.lat, end.lon)
    # a camera within ROUTE_CORRIDOR_M of the route between the car and end (both within it too) is
    # at most this far from the two, together
    reach = end_progress - car_progress + 4 * ROUTE_CORRIDOR_M
    for start in self._section_cameras(lat, lon, CAMERA_SECTION, reach / M_PER_DEG_LON_MIN, reach):
      if start.distance_m + haversine(start.lat, start.lon, end.lat, end.lon) > reach:
        continue
      if at_section_end(start, passed_end, heading_deg) or \
         haversine(start.lat, start.lon, end.lat, end.lon) <= 2 * SECTION_PASS_M:
        continue
      if distance_to_route(route, start.lat, start.lon) <= ROUTE_CORRIDOR_M and \
         car_progress < route_progress(route, start.lat, start.lon) < end_progress:
        return True
    return False

  def _section_cameras(self, lat: float, lon: float, kind: int, box_deg: float, max_m: float) -> list[Camera]:
    if not self._cam_has_kind:
      return []
    rows = self.cam.execute(
      "SELECT c.lat, c.lon, c.limit_kph, c.section_m, c.kind FROM cameras_idx i JOIN cameras c ON c.id = i.id " +
      _RTREE_OVERLAP + " AND c.kind = ?",
      (lat - box_deg, lat + box_deg, lon - box_deg, lon + box_deg, kind),
    ).fetchall()
    cameras = []
    for clat, clon, limit_kph, section_m, camera_kind in rows:
      distance = haversine(lat, lon, clat, clon)
      if distance <= max_m:
        cameras.append(Camera(lat=clat, lon=clon, limit_kph=limit_kph, distance_m=distance, section_m=section_m, kind=camera_kind))
    return cameras


def _heading_matches(heading_deg: float, alat: float, alon: float, blat: float, blon: float) -> bool:
  """A two-way road may be digitised in either direction, so accept the reverse too."""
  segment = bearing(alat, alon, blat, blon)
  forward = bearing_delta(heading_deg, segment)
  backward = bearing_delta(heading_deg, (segment + 180.) % 360.)
  return min(forward, backward) <= LINK_BEARING_TOLERANCE


def _on_path(lat: float, lon: float, tlat: float, tlon: float, heading_deg: float,
             route: list[tuple[float, float]] | None, tolerance_deg: float,
             corridor_m: float | None = None) -> bool:
  """Is the target ahead of us on the road we are driving?

  The route NARROWS the existing test, never widens it. Every check that runs without a
  route still runs with one, and the corridor is added on top. Ordered that way on purpose:
  ROUTE_CORRIDOR_M (30 m) is looser than BUMP_CORRIDOR_M (20 m), so letting the route
  replace the corridor would start accepting bumps on parallel streets that are rejected
  today -- a regression dressed up as a feature.

  The bearing cone stays in the with-route case too, because a route that doubles back (a
  U-turn, a loop ramp) passes within the corridor of a point we already drove past.
  """
  delta = bearing_delta(heading_deg, bearing(lat, lon, tlat, tlon))
  if delta > tolerance_deg:
    return False

  if corridor_m is not None and \
     haversine(lat, lon, tlat, tlon) * math.sin(math.radians(delta)) > corridor_m:
    return False

  if route:
    return distance_to_route(route, tlat, tlon) <= ROUTE_CORRIDOR_M

  return True
