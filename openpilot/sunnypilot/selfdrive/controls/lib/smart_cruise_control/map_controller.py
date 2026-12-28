import json
import math
import platform

from openpilot.cereal import custom
from openpilot.common.params import Params
from openpilot.common.realtime import DT_MDL
from openpilot.selfdrive.car.cruise import V_CRUISE_UNSET
from openpilot.sunnypilot import PARAMS_UPDATE_PERIOD
from openpilot.sunnypilot.mapd import MapSource
from openpilot.sunnypilot.mapd.korea.db import CAMERA_KIND_PARAMS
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

# m/s^2. The target comes down to a camera, bump or curve along v = sqrt(v_point^2 + 2 * decel * d), so where a slowdown
# starts follows from the speed to lose. It stays under the planner's A_CRUISE_MIN (0.5) with room to catch up: closed
# loop, 0.4 arrives within 1 km/h of the point's speed from 40 to 130 km/h, and 0.5 up to 5 over.
SLOWDOWN_DECEL = 0.4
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
    # LastGPSPosition as last read, and how far and for how long the car has gone on from it since (_carried)
    self._position_key: tuple[float, float] | None = None
    self._carried_m = 0.
    self._carried_s = 0.

    self.last_position = coordinate_from_param("LastGPSPosition", self.mem_params) or Coordinate(0.0, 0.0)
    self.target_velocities = velocities_from_param("MapTargetVelocities", self.mem_params) or []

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
    KoreaSpeedBumpEnabled, the two camera toggles, or KoreaExternalNavEnabled -- curve
    targets need the phone app's route line, and KoreaExternalNavEnabled is what lets it
    in. An empty MapTargetVelocities list still leaves the state machine a no-op, so
    enabling on a toggle whose feature has nothing ahead costs nothing. Neither source's
    toggles may enable the other source -- the danger is a snapshot that stops advancing
    after a source switch, and each writer is only trusted to keep its own param fresh.
    """
    source = self.params.get("MapDataSource", return_default=True)
    if source == MapSource.osm:
      return self.params.get_bool("SmartCruiseControlMap")
    if source == MapSource.korea:
      keys = ("KoreaSpeedBumpEnabled", "KoreaExternalNavEnabled", *set(CAMERA_KIND_PARAMS.values()))
      return any(self.params.get_bool(key) for key in keys)
    return False

  def update_params(self):
    if self.frame % int(PARAMS_UPDATE_PERIOD / DT_MDL) == 0:
      self.enabled = self._get_enabled()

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
    # before the point; the lowest of them is the target. A point above the current speed counts too: it keeps
    # the car from speeding up past what it can shed in time.
    min_v = 100.0
    target_lat = 0.0
    target_lon = 0.0
    for target_velocity, d in zip(forward_points, forward_distances, strict=True):
      tv = target_velocity["velocity"]
      if tv <= 0.:
        continue  # no speed to slow to: the old state machine ignored a 0 target too
      v_allowed = allowed_speed(tv, SLOWDOWN_DECEL, d)
      if v_allowed < min_v:
        min_v = v_allowed
        target_lat, target_lon = target_velocity["latitude"], target_velocity["longitude"]

    self.v_target = min_v
    self.target_lat = target_lat
    self.target_lon = target_lon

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
