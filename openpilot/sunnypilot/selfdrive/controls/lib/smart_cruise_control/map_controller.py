import json
import math
import platform

from openpilot.cereal import custom
from openpilot.common.params import Params
from openpilot.common.realtime import DT_MDL
from openpilot.selfdrive.car.cruise import V_CRUISE_UNSET
from openpilot.sunnypilot import PARAMS_UPDATE_PERIOD
from openpilot.sunnypilot.mapd import MapSource
from openpilot.sunnypilot.mapd.korea.db import CAMERA_KIND_PARAMS, CAMERA_MAX_DISTANCE_M
from openpilot.sunnypilot.navd.helpers import coordinate_from_param, Coordinate
from openpilot.sunnypilot.selfdrive.controls.lib.smart_cruise_control import MIN_V

MapState = VisionState = custom.LongitudinalPlanSP.SmartCruiseControl.MapState

ACTIVE_STATES = (MapState.turning, )
ENABLED_STATES = (MapState.enabled, MapState.overriding, *ACTIVE_STATES)

R = 6373000.0  # approximate radius of earth in meters
TO_RADIANS = math.pi / 180
TO_DEGREES = 180 / math.pi
TARGET_OFFSET = 1.0  # seconds - This controls how soon before the curve you reach the target velocity. It also helps
                     # reach the target velocity when inaccuracies in the distance modeling logic would cause overshoot.
                     # The value is multiplied against the target velocity to determine the additional distance. This is
                     # done to keep the distance calculations consistent but results in the offset actually being less
                     # time than specified depending on how much of a speed differential there is between v_ego and the
                     # target velocity.

# m/s^2. MapSlowdownDecel bounds. The target comes down along v = sqrt(v_point^2 + 2 * decel * d), so the
# car eases in early at this decel instead of braking late at the planner's 1.2 m/s^2 cruise cap, which
# every camera slowdown hit on 2026-10-03.
SLOWDOWN_DECEL_MIN = 0.5
SLOWDOWN_DECEL_MAX = 1.2
# m/s^2. A camera point says when its slowdown starts (start_s: seconds before the camera at the car's speed);
# the decel is then what takes that speed down to the camera's limit from there, never firmer than
# MapSlowdownDecel and never softer than this.
RAMP_DECEL_MIN = 0.05
# s: how long the car is carried on from one LastGPSPosition (_carried). mapd writes it once a second (p99 1.03 s,
# max 1.23 s on 2026-10-17/18); held longer than this, mapd has stalled and the distances hold, as before.
POSITION_CARRY_MAX_S = 1.5


def velocities_from_param(param: str, params: Params):
  if params is None:
    params = Params()

  json_str = params.get(param)
  if json_str is None:
    return None

  velocities = json.loads(json_str)

  return velocities




# points should be in radians
# output is meters
def distance_to_point(ax, ay, bx, by):
  a = math.sin((bx-ax)/2)*math.sin((bx-ax)/2) + math.cos(ax) * math.cos(bx)*math.sin((by-ay)/2)*math.sin((by-ay)/2)
  c = 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))

  return R * c  # in meters


def allowed_speed(tv: float, decel: float, d: float) -> float:
  """The speed allowed d metres before a point so that a steady decel still reaches tv TARGET_OFFSET seconds early."""
  return math.sqrt(tv ** 2 + 2. * decel * max(d - tv * TARGET_OFFSET, 0.))


class SmartCruiseControlMap:
  v_target: float = 0
  a_target: float = 0.
  v_ego: float = 0.
  a_ego: float = 0.
  output_v_target: float = V_CRUISE_UNSET
  output_a_target: float = 0.

  def __init__(self):
    self.params = Params()
    self.mem_params = Params("/dev/shm/params") if platform.system() != "Darwin" else self.params
    self.enabled = self._get_enabled()
    self.long_enabled = False
    self.long_override = False
    self.is_enabled = False
    self.is_active = False
    self.state = MapState.disabled
    self.v_cruise = 0
    self.target_lat = 0.0
    self.target_lon = 0.0
    self.frame = -1
    # the camera point being slowed for (its lat, lon) and the speed its slowdown is worked out from: the car's
    # own (or the speed whose start is here, if higher) until the slowdown starts, then held (_camera_allowed)
    self._camera_key: tuple[float, float] | None = None
    self._camera_v = 0.
    self._camera_started = False
    # the ramp's length, fixed for a camera first seen inside its own start (_camera_allowed); None: from the start
    self._camera_ramp: float | None = None
    # LastGPSPosition as last read, and how far and for how long the car has gone on from it since (_carried)
    self._position_key: tuple[float, float] | None = None
    self._carried_m = 0.
    self._carried_s = 0.

    self.last_position = coordinate_from_param("LastGPSPosition", self.mem_params) or Coordinate(0.0, 0.0)
    self.target_velocities = velocities_from_param("MapTargetVelocities", self.mem_params) or []
    self.slowdown_decel = self._read_slowdown_decel()

  def get_v_target_from_control(self) -> float:
    if self.is_active:
      return max(self.v_target, MIN_V)

    return V_CRUISE_UNSET

  def get_a_target_from_control(self) -> float:
    return self.a_ego

  def _get_enabled(self) -> bool:
    """One set of toggles per source, because the two sources fill this controller differently.

    OSM: the native mapd binary streams curve target velocities, gated by
    SmartCruiseControlMap. Korea: korea_map_data writes the next speed bump, the next speed
    camera and the curves ahead, so any Korea toggle that feeds one of them enables this:
    KoreaSpeedBumpEnabled, the four camera kind toggles, or KoreaExternalNavEnabled -- curve
    targets need a fetched route, and KoreaExternalNavEnabled is what starts the route
    thread. An empty MapTargetVelocities list still leaves the state machine a no-op, so
    enabling on a toggle whose feature has nothing ahead costs nothing. Neither source's
    toggles may enable the other source -- the danger is a snapshot that stops advancing
    after a source switch, and each writer is only trusted to keep its own param fresh.
    """
    source = self.params.get("MapDataSource", return_default=True)
    if source == MapSource.osm:
      return self.params.get_bool("SmartCruiseControlMap")
    if source == MapSource.korea:
      keys = ("KoreaSpeedBumpEnabled", "KoreaExternalNavEnabled", *CAMERA_KIND_PARAMS.values())
      return any(self.params.get_bool(key) for key in keys)
    return False

  def _read_slowdown_decel(self) -> float:
    # argument order: a NaN param falls through to the max, the firm slowdown this replaced
    value = float(self.params.get("MapSlowdownDecel", return_default=True))
    return max(SLOWDOWN_DECEL_MIN, min(SLOWDOWN_DECEL_MAX, value))

  def update_params(self):
    if self.frame % int(PARAMS_UPDATE_PERIOD / DT_MDL) == 0:
      self.enabled = self._get_enabled()
      self.slowdown_decel = self._read_slowdown_decel()

  def _carried(self, lat: float, lon: float, bearing: float | None) -> tuple[float, float]:
    """How far north and east the car has gone since mapd wrote this position, along the bearing written with it.

    mapd writes the position once a second. Distances read from it alone fell in 1 s steps, and the planner's 1 s
    speed response turned each step into a brake and a release: through SCC-Map slowdowns the car's accel swung
    every second, by up to about 0.5 m/s^2 (2026-10-17/18). Carried on at the car's speed, the distances shrink
    every tick."""
    if (lat, lon) != self._position_key:
      self._position_key, self._carried_m, self._carried_s = (lat, lon), 0., 0.
    elif self._carried_s < POSITION_CARRY_MAX_S:
      self._carried_m += self.v_ego * DT_MDL
      self._carried_s += DT_MDL
    if bearing is None:
      return 0., 0.  # no heading written with it: the distances hold until the next one, as before
    return self._carried_m * math.cos(math.radians(bearing)), self._carried_m * math.sin(math.radians(bearing))

  def update_calculations(self) -> None:
    position = json.loads(self.mem_params.get("LastGPSPosition") or "{}")
    if "latitude" in position and "longitude" in position:
      self.last_position = Coordinate(position["latitude"], position["longitude"])
    else:
      self.last_position = Coordinate(0.0, 0.0)
    lat = self.last_position.latitude
    lon = self.last_position.longitude
    north_m, east_m = self._carried(lat, lon, position.get("bearing"))

    self.target_velocities = velocities_from_param("MapTargetVelocities", self.mem_params) or []

    if self.last_position is None or self.target_velocities is None:
      return

    min_dist = 1000
    min_idx = 0
    distances = []

    # find our location in the path
    for i in range(len(self.target_velocities)):
      target_velocity = self.target_velocities[i]
      tlat = target_velocity["latitude"]
      tlon = target_velocity["longitude"]
      d = distance_to_point(lat * TO_RADIANS, lon * TO_RADIANS, tlat * TO_RADIANS, tlon * TO_RADIANS)
      if d > 0.:  # less the way the car has come towards the point since that position; one at the car stays due
        towards_m = ((tlat - lat) * north_m + (tlon - lon) * math.cos(lat * TO_RADIANS) * east_m) * TO_RADIANS * R / d
        d = max(d - towards_m, 0.)
      distances.append(d)
      if d < min_dist:
        min_dist = d
        min_idx = i

    # only look at values from our current position forward
    forward_points = self.target_velocities[min_idx:]
    forward_distances = distances[min_idx:]

    # The speed allowed here so that a steady decel still reaches each point's speed TARGET_OFFSET seconds
    # before the point; the lowest of them is the target. Bumps and curves slow at slowdown_decel, a camera at
    # what its start works out to (_camera_allowed). A point above the current speed counts too: it keeps the
    # car from speeding up past what it can shed in time.
    min_v = 100.0
    target_lat = 0.0
    target_lon = 0.0
    for target_velocity, d in zip(forward_points, forward_distances, strict=True):
      tv = target_velocity["velocity"]
      if tv <= 0.:
        continue  # no speed to slow to: the old state machine ignored a 0 target too
      if "start_s" in target_velocity:
        v_allowed = self._camera_allowed(target_velocity, tv, d)
      else:
        v_allowed = allowed_speed(tv, self.slowdown_decel, d)
      if v_allowed < min_v:
        min_v = v_allowed
        target_lat, target_lon = target_velocity["latitude"], target_velocity["longitude"]

    self.v_target = min_v
    self.target_lat = target_lat
    self.target_lon = target_lon

  def _camera_allowed(self, point: dict, tv: float, d: float) -> float:
    """A camera's slowdown starts start_s seconds before it at the car's speed (1 km at 100 km/h by default,
    capped where cameras come into view) and is as gentle as reaching tv by the point allows: a little too
    fast eases off over the whole stretch, far too fast starts earlier at MapSlowdownDecel.

    The speed is the car's until the slowdown starts, then held for this camera. Worked out afresh from a
    speed the slowdown itself lowers, the start would keep moving in with the car and the braking would bunch
    up at the camera. Not the set speed: under auto SLA the car often runs well under it, and a start worked
    out from the set speed came late (615 m instead of 1150 m at 115 under a 125 set speed).

    Before the start it is never under the speed whose start is where the car is: slowed by traffic or a red
    light short of the start, the car may pick up to that speed, as one arriving at it would. Worked out from
    the lower speed, the slowdown came out at its gentlest and held the car a few km/h over the camera's
    limit all the way in (39 km/h 650 m before a 30 camera after a red light, 2026-10-09).

    A camera first seen already inside its start, too fast for it, ramps from where it was seen instead: mapd hands
    over only the nearest camera, so the next one shows up as the car passes the one in front of it, and a turn or
    an engagement can put the car inside a start too. Ramped from the start, the target stepped down at once and
    the rest came too soft (60 km/h, a 30 camera seen 190 m before its point: 60 to 45 at once, then 0.24 m/s^2
    where an even 0.57 would do)."""
    margin = point.get("margin_m", 0.)
    if point["start_s"] <= 0.:
      return allowed_speed(tv, self.slowdown_decel, d)  # no start set: the strength alone, as before 2026-10-07
    key = (point["latitude"], point["longitude"])
    if key != self._camera_key:
      self._camera_key, self._camera_started, self._camera_ramp = key, False, None
      if self.v_ego > tv and d + margin < min(point["start_s"] * self.v_ego, CAMERA_MAX_DISTANCE_M):
        self._camera_v, self._camera_started, self._camera_ramp = self.v_ego, True, d
    if not self._camera_started:
      self._camera_v = max(self.v_ego, (d + margin) / point["start_s"])
    start = min(point["start_s"] * self._camera_v, CAMERA_MAX_DISTANCE_M)
    ramp = self._camera_ramp if self._camera_ramp is not None else max(start - margin, 0.)
    needed = (self._camera_v ** 2 - tv ** 2) / (2. * max(ramp - tv * TARGET_OFFSET, 1.))
    v_allowed = allowed_speed(tv, max(RAMP_DECEL_MIN, min(needed, self.slowdown_decel)), d)
    if v_allowed < self.v_ego:
      self._camera_started = True  # the slowdown has begun: it holds the car under its own speed
    return v_allowed

  def _update_state_machine(self) -> tuple[bool, bool]:
    # ENABLED, TURNING
    if self.state != MapState.disabled:
      if not self.long_enabled or not self.enabled:
        self.state = MapState.disabled
      elif self.long_override:
        self.state = MapState.overriding

      else:
        # ENABLED
        if self.state == MapState.enabled:
          if self.v_cruise > self.v_target != 0:
            self.state = MapState.turning

        # TURNING
        elif self.state == MapState.turning:
          if self.v_cruise <= self.v_target or self.v_target == 0:
            self.state = MapState.enabled

        # OVERRIDING
        elif self.state == MapState.overriding:
          if not self.long_override:
            if self.v_cruise > self.v_target != 0:
              self.state = MapState.turning
            else:
              self.state = MapState.enabled

    # DISABLED
    elif self.state == MapState.disabled:
      if self.long_enabled and self.enabled:
        if self.long_override:
          self.state = MapState.overriding
        else:
          self.state = MapState.enabled

    enabled = self.state in ENABLED_STATES
    active = self.state in ACTIVE_STATES

    return enabled, active

  def update(self, long_enabled: bool, long_override: bool, v_ego, a_ego, v_cruise) -> None:
    self.long_enabled = long_enabled
    self.long_override = long_override
    self.v_ego = v_ego
    self.a_ego = a_ego
    self.v_cruise = v_cruise

    self.update_params()
    self.update_calculations()

    self.is_enabled, self.is_active = self._update_state_machine()

    self.output_v_target = self.get_v_target_from_control()
    self.output_a_target = self.get_a_target_from_control()

    self.frame += 1
