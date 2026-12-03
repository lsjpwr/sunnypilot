"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

external_source: a UDP JSON sink a phone-side navigation app can push into. Nothing
ships that app yet -- this is the socket it will connect to; the caller is responsible
for only starting it when KoreaExternalNavEnabled is set.

Wire format, one JSON object per datagram, every key optional:

  {"speed_limit_kph": 60,
   "destination_lat": 37.4979, "destination_lon": 127.0276}

destination_lat/lon is where the phone app guides to; 0/0 means guidance ended. The route itself stays on the phone.
destination_name and via (up to 5 {"lat", "lon", "name"}, in order) come with them from the
phone app, which sends its trip to the car through tesla.py.

The phone app sp-knavlink-tesla (TMAP and Kakao Navi SDKs) adds, twice a second (its README has the full format):

  {"v": 1, "gps_age_ms": 800, "tmap_age_ms": 300, "kakao_age_ms": 400,
   "items": [{"k": "cam", "lat": 37.5, "lon": 127.0, "d": 211, "lim": 50, "age": 300, "rear": true, "sig": true}]}

items become ExternalNav.items, nearest first: speed cameras, 구간단속 start and end cameras and speed bumps, each
where it stands. An item with no place is skipped (the app's "sec", the section the car is in: sections come from the
camera database), and so is a bad one, never the datagram.

A datagram with a "seq" is answered with {"ack": seq}, sent back to where it came from: the app shows the driver
whether the comma hears it. Once the comma knows what the car's navigation guides to, the answer carries it too,
{"ack": seq, "car": {"lat": 37.5, "lon": 127.0, "name": "강남역"}} or "car": null for no route, and the app follows
it. The answer is never bigger than the datagram, so it cannot amplify anything: the name goes first, then the place.
"f" is Fleet state: 0 available/recovered, 1 refusal, 2 daily cap, 3 monthly cap, 4 budget storage failure.
Car detail yields to f and route_ack. Tiny replies may omit f; absence never means recovery.

Unknown keys are kept in ExternalNav.raw so a future app can extend the payload
without a wire-format change.

These values reach longitudinal control, so treat every datagram as untrusted:
implausible numbers become 0 rather than being passed through. Only the paired phone is heard: every datagram carries
phone_bridge's pairing token as "tok", and one without it is dropped unanswered. The token goes in the clear, like the
bridge's own.
"""
import hmac
import json
import socket
import threading
import time
from dataclasses import dataclass, field

from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.sunnypilot.mapd.korea.route import in_korea
from openpilot.sunnypilot.mapd.korea.tesla import CAR_UNKNOWN, MAX_PLACE_NAME
from openpilot.sunnypilot.system.phone_bridge import TOKEN_PARAM

MAX_DATAGRAM = 8192
EXTERNAL_PORT = 5555
EXTERNAL_TTL = 5.  # s, treat anything older as gone
RECV_TIMEOUT = .25  # s, how long recvfrom holds the socket before letting stop() have it

MAX_SPEED_LIMIT_KPH = 130.
MAX_DISTANCE_M = 10000.

ITEM_KINDS = frozenset({"cam", "sec_start", "sec_end", "bump"})
MAX_ITEMS = 10
MAX_AGE_MS = 600000.  # 10 min; the app drops an item after 5
MAX_VIAS = 5  # TMAP's own limit
# The app's "c" of an item is the SDK code it came from, "t<nSdiType>" (TMAP) or "k<KNSafetyCode>" (Kakao), merged items joined
# with "+". These are the 이동식 (mobile) speed enforcement spots; a box-type camera is not one.
MOBILE_CODES = frozenset({"t7", "kMovableSpeedViolationCamera"})


@dataclass(frozen=True)
class PhoneItem:
  """One thing ahead on the car's road, as the phone's navigation SDKs see it: a speed camera ("cam"), a 구간단속
  start or end camera, or a speed bump."""
  kind: str
  lat: float
  lon: float
  limit_kph: int  # 0 for a bump
  distance_m: float  # along the road, age_s ago
  age_s: float
  rear: bool = False  # the camera photographs the car's back
  signal: bool = False  # it enforces red lights too
  mobile: bool = False  # an 이동식 spot, not a fixed camera (MOBILE_CODES)


@dataclass
class ExternalNav:
  speed_limit_kph: float = 0.
  destination: tuple[float, float] | None = None
  destination_name: str = ""
  vias: tuple[tuple[float, float, str], ...] = ()  # (lat, lon, name) in the order the trip passes them
  received_at: float = 0.
  raw: dict = field(default_factory=dict)
  # None when the sender keeps no item list (not the phone app); () when it sees nothing ahead
  items: tuple[PhoneItem, ...] | None = None
  gps_age_s: float | None = None  # since the phone's last GPS fix
  sdk_age_s: float | None = None  # since the fresher of its two SDKs last spoke


def _bounded(payload: dict, key: str, upper: float) -> float:
  """Numbers only, and only inside (0, upper]. Anything else is 0."""
  value = payload.get(key)
  if isinstance(value, bool) or not isinstance(value, int | float):
    return 0.
  return float(value) if 0. < value <= upper else 0.


def _destination(payload: dict) -> tuple[float, float] | None:
  """The destination, or None for 'no destination' -- which 0/0 deliberately means.

  Not built on _bounded: that helper's (0, upper] range would wrongly reject any
  legitimate negative coordinate, which only fails to matter here because Korea's own
  box happens to be all-positive. in_korea is the real validity check for a coordinate,
  and it already excludes (0, 0), so a phone saying guidance ended lands here as None --
  the same value as never having sent a destination, and the caller needs no third case.
  """
  lat, lon = payload.get("destination_lat"), payload.get("destination_lon")
  for value in (lat, lon):
    if isinstance(value, bool) or not isinstance(value, int | float):
      return None
  return (float(lat), float(lon)) if in_korea(lat, lon) else None


def _name(value) -> str:
  return value[:MAX_PLACE_NAME] if isinstance(value, str) else ""


def _vias(payload: dict) -> tuple[tuple[float, float, str], ...]:
  """The trip's vias; a bad one is skipped, the same as a bad item."""
  entries = payload.get("via")
  vias = []
  for entry in entries[:MAX_VIAS] if isinstance(entries, list) else ():
    lat, lon = (entry.get("lat"), entry.get("lon")) if isinstance(entry, dict) else (None, None)
    if not any(isinstance(v, bool) or not isinstance(v, int | float) for v in (lat, lon)) and in_korea(lat, lon):
      vias.append((float(lat), float(lon), _name(entry.get("name"))))
  return tuple(vias)


def answer(seq: int, car, limit: int, route_ack=None, fleet_status=None) -> bytes:
  """{"ack": seq}, with car: what the car's navigation guides to, (lat, lon, name), None for no
  route, or CAR_UNKNOWN to leave it out. Never more than limit bytes -- the datagram being
  answered -- so the name goes first, then the place; {"ack": n} is never longer than the
  {"seq": n} it answers."""
  headers = [{"ack": seq}]
  if type(fleet_status) is int and 0 <= fleet_status <= 4:
    headers.insert(0, {"ack": seq, "f": fleet_status})
  if route_ack is not None:
    headers = [{**out, "route_ack": route_ack} for out in headers] + headers
  places = [{}]
  if car is None:
    places.insert(0, {"car": None})
  elif car != CAR_UNKNOWN:
    place = {"lat": round(car[0], 6), "lon": round(car[1], 6)}
    places[:0] = [{"car": {**place, "name": car[2]}}, {"car": place}]
  for header in headers:
    for place in places:
      data = json.dumps({**header, **place}, separators=(",", ":"), ensure_ascii=False).encode()
      if len(data) <= limit:
        return data
  return b""


def _in_range(value, lower: float, upper: float) -> float | None:
  """A number inside [lower, upper], else None. Unlike _bounded, 0 is a real value here: at the camera, just now."""
  if isinstance(value, bool) or not isinstance(value, int | float) or not lower <= value <= upper:
    return None
  return float(value)


def _age_s(payload: dict, key: str) -> float | None:
  age = _in_range(payload.get(key), 0., MAX_AGE_MS)  # the app sends -1 for never
  return age / 1000. if age is not None else None


def _mobile(code) -> bool:
  return isinstance(code, str) and not MOBILE_CODES.isdisjoint(code.split("+"))


def _item(entry) -> PhoneItem | None:
  """One entry of items, or None when any part of it is implausible."""
  if not isinstance(entry, dict) or not isinstance(entry.get("k"), str) or entry["k"] not in ITEM_KINDS:
    return None
  lat, lon = entry.get("lat"), entry.get("lon")
  if any(isinstance(v, bool) or not isinstance(v, int | float) for v in (lat, lon)) or not in_korea(lat, lon):
    return None
  distance = _in_range(entry.get("d"), 0., MAX_DISTANCE_M)
  age = _age_s(entry, "age")
  if distance is None or age is None:
    return None
  return PhoneItem(kind=entry["k"], lat=float(lat), lon=float(lon),
                   limit_kph=int(_bounded(entry, "lim", MAX_SPEED_LIMIT_KPH)), distance_m=distance, age_s=age,
                   rear=entry.get("rear") is True, signal=entry.get("sig") is True, mobile=_mobile(entry.get("c")))


def _items(payload: dict) -> tuple[PhoneItem, ...] | None:
  entries = payload.get("items")
  if not isinstance(entries, list):
    return None
  return tuple(item for item in map(_item, entries[:MAX_ITEMS]) if item is not None)


def paired(payload: dict, token: str | None) -> bool:
  """The datagram carries the phone's pairing token. Without one on the comma, nothing is heard."""
  tok = payload.get("tok")
  return bool(token) and isinstance(tok, str) and hmac.compare_digest(tok.encode(), token.encode())


def phone_token() -> str | None:
  return Params().get(TOKEN_PARAM)


def parse_payload(payload: dict) -> ExternalNav:
  sdk_ages = [age for age in (_age_s(payload, "tmap_age_ms"), _age_s(payload, "kakao_age_ms")) if age is not None]
  return ExternalNav(
    speed_limit_kph=_bounded(payload, "speed_limit_kph", MAX_SPEED_LIMIT_KPH),
    destination=_destination(payload),
    destination_name=_name(payload.get("destination_name")),
    vias=_vias(payload),
    received_at=time.monotonic(),
    raw=payload,
    items=_items(payload),
    gps_age_s=_age_s(payload, "gps_age_ms"),
    sdk_age_s=min(sdk_ages) if sdk_ages else None,
  )


class ExternalNavSource:
  def __init__(self, port: int = EXTERNAL_PORT, car=None, route_source=None, fleet_status=None, token=phone_token):
    self.port = port
    self.token = token  # the pairing token the datagrams must carry, read for each one, so a new pairing applies at once
    self.car = car  # TeslaDestinationSource.car, for the answers; None leaves the car out
    self.route_source = route_source
    self.fleet_status = fleet_status
    self._lock = threading.Lock()
    self._latest = ExternalNav()
    self._sock: socket.socket | None = None
    self._thread: threading.Thread | None = None

  def start(self) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", self.port))
    # Not a receive deadline -- it is what makes stop() able to give the port back. A
    # thread parked in a blocking recvfrom holds the file description open right through
    # close(), so the next source to enable this gets EADDRINUSE. socket.timeout is an
    # OSError, so the loop below already treats a wakeup the same as any other.
    sock.settimeout(RECV_TIMEOUT)
    self.port = sock.getsockname()[1]  # resolves port 0 to what the OS picked
    self._sock = sock
    self._thread = threading.Thread(target=self._recv_loop, args=(sock,), daemon=True)
    self._thread.start()

  def stop(self) -> None:
    sock, self._sock = self._sock, None
    if sock is not None:
      sock.close()
    thread, self._thread = self._thread, None
    if thread is not None:
      thread.join(timeout=2.)  # the port is not free until the recv thread has let go of it

  def latest(self) -> ExternalNav | None:
    """Most recent payload, or None when nothing has arrived inside EXTERNAL_TTL."""
    with self._lock:
      nav = self._latest
    if nav.received_at == 0. or time.monotonic() - nav.received_at > EXTERNAL_TTL:
      return None
    return nav

  def _recv_loop(self, sock: socket.socket) -> None:
    while True:
      try:
        data, sender = sock.recvfrom(MAX_DATAGRAM + 1)
        if len(data) > MAX_DATAGRAM:
          continue
      except OSError:
        if self._sock is None:
          return  # socket closed by stop()
        # The RECV_TIMEOUT wakeup arrives here a few times a second while nothing is sent,
        # and a datagram bigger than MAX_DATAGRAM also raises OSError here (WSAEMSGSIZE on
        # Windows) while the socket is still open -- drop it and keep listening rather
        # than let an oversize hostile packet kill the loop the same way.
        # ponytail: no backoff here. Every OSError reachable on an unconnected UDP socket
        # is one-shot per datagram (recvfrom blocks again next iteration), and on Linux --
        # the actual device -- an oversize datagram truncates silently instead of raising,
        # so this branch should never fire in production. Add a sleep only if a persistent
        # non-blocking error is ever observed spinning here.
        continue

      try:
        payload = json.loads(data)
        if not isinstance(payload, dict) or not paired(payload, self.token()):
          continue
        del payload["tok"]
        accepted = self.route_source.receive(payload) if self.route_source is not None else True
        if accepted and self.route_source is not None and payload.get("trip", 0) and self.route_source.closed():
          payload = {**payload, "destination_lat": 0, "destination_lon": 0}
        nav = parse_payload(payload) if "route" not in payload and accepted else None
      except Exception:
        # One datagram must never kill this loop. Deeply nested JSON raises
        # RecursionError (a RuntimeError, not a ValueError), and anything uncaught
        # here silently disables the feature until the process restarts.
        continue

      resumed = False
      if nav is not None:
        with self._lock:
          resumed = nav.received_at - self._latest.received_at > EXTERNAL_TTL
          self._latest = nav
      if resumed:
        # the only trace of the link itself: the switch to the phone's cameras also needs a fresh SDK
        cloudlog.info("korea_map: datagrams arriving from the phone app")
      seq = payload.get("seq")
      if isinstance(seq, int) and not isinstance(seq, bool) and 0 <= seq < 2 ** 53:
        try:
          route_ack = self.route_source.applied() if self.route_source is not None else None
          status = None if self.fleet_status is None else self.fleet_status()
          sock.sendto(answer(seq, CAR_UNKNOWN if self.car is None else self.car(), len(data), route_ack, status), sender)
        except OSError:
          pass  # the sender went away; it hears from us again with its next datagram
