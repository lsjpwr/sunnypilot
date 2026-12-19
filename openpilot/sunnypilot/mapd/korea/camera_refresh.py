"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

camera_refresh: keeps korea_cameras.sqlite current from the data.go.kr open API.

Speed cameras move. The link database does not -- ITS republishes quarterly and is
220 MB, so it ships with the device (see the deploy task). Cameras are 3 MB and change
often enough to be worth fetching, which is exactly why the two live in separate files.

The swap is atomic: write_db builds a sibling .tmp and os.replace()s it in, so a reader
mid-query keeps its old inode and KoreaMapDB.reload_if_changed() picks the new file up
on its next tick. Nothing here needs a lock.

stdlib only, on purpose -- this module runs on the device, where pyshp and pyproj are
not installed.
"""
import collections
import json
import logging
import os
import sqlite3
import threading
import time
import urllib.parse
import urllib.request

from openpilot.sunnypilot.mapd.korea import police_cameras
from openpilot.sunnypilot.mapd.korea.build_db import (CAMERA_API_KIND_FIELDS, SCHEMA_CAMERAS, inherit_facing, insert_cameras,
                                                      load_cameras_api, write_db)
from openpilot.sunnypilot.mapd.korea.db import (FACING_BOTH, FACING_FRONT, FACING_REAR, FACING_UNKNOWN, has_camera_facing,
                                                 has_camera_kind, has_split_sections)

API_URL = "https://api.data.go.kr/openapi/tn_pubr_public_unmanned_traffic_camera_api"
PAGE_SIZE = 1000
MAX_PAGES = 200          # 44 pages in 2026-08; a runaway loop guard, not a real limit
HTTP_TIMEOUT_S = 30.

REFRESH_INTERVAL_S = 7 * 24 * 3600.   # the dataset's referenceDate moves monthly at most
RETRY_INTERVAL_S = 3600.
# The first tick after every boot has no deviceState yet (sm.update(0) on a socket opened
# microseconds earlier). That is a startup race, not a failure, so it must not cost the
# full retry interval. Same as map_download.STARTUP_WAIT_S.
STARTUP_WAIT_S = 30.

# Refuse a result this much smaller than what we already have. A partial API outage
# answers 200 with a short page; without this it would quietly wipe the cameras.
MIN_KEEP_RATIO = 0.8

# police_facing's last good answer, beside the camera database
POLICE_CACHE = "korea_police_facing.json"

LOG = logging.getLogger(__name__)


def fetch_all(api_key: str, opener=urllib.request.urlopen) -> list[dict]:
  """Every page of the camera dataset, as raw API items.

  Raises RuntimeError on an API-level error and OSError on a transport failure. The
  caller keeps the existing database in both cases.
  """
  items: list[dict] = []
  for page_no in range(1, MAX_PAGES + 1):
    # unquote first: data.go.kr hands out the key in two forms, "일반 인증키(Encoding)"
    # with %2F/%3D already escaped and "일반 인증키(Decoding)" raw. urlencode would escape
    # the percent signs of the first one again (%2F -> %252F) and the server answers 403.
    # A decoded key holds only base64 characters, so unquote is a no-op on it -- this
    # accepts either form.
    query = urllib.parse.urlencode({"serviceKey": urllib.parse.unquote(api_key), "pageNo": page_no,
                                    "numOfRows": PAGE_SIZE, "type": "json"})
    with opener(f"{API_URL}?{query}", timeout=HTTP_TIMEOUT_S) as response:
      payload = json.loads(response.read())

    code = payload.get("header", {}).get("resultCode")
    if code != "00":
      # deliberately not logging the url -- it carries the service key
      raise RuntimeError(f"camera api: resultCode {code!r}: {payload.get('header', {}).get('resultMsg')!r}")

    page = payload.get("body", {}).get("items", {}).get("item", [])
    # data.go.kr collapses a one-element list into a bare object. extend() on a dict would
    # silently append its KEYS, so normalise before anything downstream sees it.
    if isinstance(page, dict):
      page = [page]
    items.extend(page)
    if len(page) < PAGE_SIZE:
      return items

  raise RuntimeError(f"camera api: still paging after {MAX_PAGES} pages")


def _read_live(path: str, read, default):
  """read(con) against the live database, or default when there is no usable database."""
  try:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
  except sqlite3.Error:
    return default
  try:
    return read(con)
  except sqlite3.Error:
    return default
  finally:
    con.close()


def current_row_count(path: str) -> int:
  """How many cameras the live database holds. 0 if there is no usable database yet."""
  return _read_live(path, lambda con: con.execute("SELECT COUNT(*) FROM cameras").fetchone()[0], 0)


def current_has_kind(path: str) -> bool:
  """Whether the live database carries the kind column. False when there is no usable database."""
  return _read_live(path, has_camera_kind, False)


def current_has_facing(path: str) -> bool:
  """Whether the live database carries the facing column. False when there is no usable database."""
  return _read_live(path, has_camera_facing, False)


def police_facing(cache_path: str, opener) -> dict[str, int]:
  """The 경기남부 police list's facings by number (police_cameras.fetch), cached. When the website fails,
  the cache's, or none at all: every camera unknown, so korea_map_data holds past all of them, or with
  KoreaCameraPassHoldRearOnly past none. Either way the refresh goes on."""
  try:
    facing = police_cameras.fetch(opener)
    police_cameras.save_cache(cache_path, facing)
    return facing
  except Exception:
    facing = police_cameras.load_cache(cache_path)
    LOG.warning("camera refresh: the police list failed, using %d cached facings", len(facing), exc_info=True)
    return facing


def current_has_split_sections(path: str) -> bool:
  """Whether the live database tells 구간단속 ends from starts. True when there is no usable
  database or no kind column: the age and kind checks already fetch those."""
  return _read_live(path, has_split_sections, True)


def refresh(cameras_path: str, api_key: str, opener=urllib.request.urlopen) -> int:
  """Rebuild the camera database from the API. Returns the new row count, or 0 if it kept
  the old one.

  Never raises: a failed refresh is not worth taking the mapd process down for. Every
  return path leaves a usable database behind -- either the new one or the old one.
  """
  try:
    items = fetch_all(api_key, opener=opener)
  except Exception:
    # the api key is in no exception message we raise, and urllib puts the url only in
    # HTTPError.filename, which %s of the exception does not print
    LOG.warning("camera refresh: fetch failed, keeping the existing database", exc_info=True)
    return 0

  missing = [field for field in CAMERA_API_KIND_FIELDS if not any(field in item for item in items)]
  if items and missing:
    if current_row_count(cameras_path) > 0:
      # A renamed field reads as None on every item, which files every camera under
      # CAMERA_SPEED: a database that looks fine and ignores the kind toggles. load_cameras
      # raises on the CSV equivalent; this path keeps the database it has instead.
      LOG.warning("camera refresh: the api stopped sending %s -- keeping the existing database", missing)
      return 0
    # Nothing to keep: open_db needs a camera file, so refusing would leave the device with no
    # Korean map data at all. Only the missing field's kind is lost until the weekly refresh --
    # without regltSe, for one, signal cameras fall back to CAMERA_SPEED.
    LOG.warning("camera refresh: the api stopped sending %s -- building a first database without kinds", missing)

  facing = police_facing(os.path.join(os.path.dirname(cameras_path), POLICE_CACHE), opener)
  rows = inherit_facing(list(load_cameras_api(items, facing)))
  floor = int(current_row_count(cameras_path) * MIN_KEEP_RATIO)
  if len(rows) < floor:
    LOG.warning("camera refresh: got %d rows, need at least %d -- keeping the existing database",
                len(rows), floor)
    return 0
  if not rows:
    LOG.warning("camera refresh: the api returned no usable rows")
    return 0

  try:
    count = write_db(cameras_path, SCHEMA_CAMERAS, lambda con: insert_cameras(con, rows))
  except Exception:
    LOG.exception("camera refresh: failed to write %s", cameras_path)
    return 0
  faces = collections.Counter(row[5] for row in rows)
  LOG.info("camera refresh: %d cameras, facing front %d, rear %d, both %d, unknown %d", count,
           faces[FACING_FRONT], faces[FACING_REAR], faces[FACING_BOTH], faces[FACING_UNKNOWN])
  return count


class CameraRefresher:
  """Background thread that refreshes the camera database roughly weekly.

  Owns no database handle. It only replaces the file; KoreaMapDB notices on its own.
  """

  def __init__(self, cameras_path: str):
    self.cameras_path = cameras_path
    self._stop = threading.Event()
    self._thread: threading.Thread | None = None

  def start(self) -> None:
    if self._thread is not None:
      return
    self._thread = threading.Thread(target=self._loop, daemon=True)
    self._thread.start()

  def stop(self) -> None:
    self._stop.set()
    if self._thread is not None:
      self._thread.join(timeout=2.)
      self._thread = None

  def _due(self) -> bool:
    try:
      # TID251 bans time.time() because a monotonic clock is what you want for measuring
      # a duration. This is not that: it compares two wall-clock instants, one of which is
      # a file mtime. time.monotonic() has an arbitrary epoch, so subtracting an mtime from
      # it yields a meaningless number. Wall clock is the correct clock here.
      age = time.time() - os.path.getmtime(self.cameras_path)  # noqa: TID251
    except OSError:
      return True  # no database at all: fetch one
    # A database from before the kind column, or from before section ends got their own kind,
    # opens fine but cannot do what the toggles ask, so replace it on the next unmetered tick. One
    # from before the facing column holds the car past every camera, front-facing ones included, or with
    # KoreaCameraPassHoldRearOnly past none, rear-facing ones included.
    return age >= REFRESH_INTERVAL_S or not current_has_kind(self.cameras_path) or \
      not current_has_split_sections(self.cameras_path) or not current_has_facing(self.cameras_path)

  def _loop(self) -> None:
    # imported here so the module stays importable without the device stack, which is
    # what lets the tests above run under a bare interpreter
    from openpilot.cereal import messaging
    from openpilot.common.params import Params

    params = Params()
    sm = messaging.SubMaster(['deviceState'])

    while not self._stop.is_set():
      wait = RETRY_INTERVAL_S
      try:
        if self._due():
          sm.update(0)
          api_key = params.get("KoreaMapApiKey", return_default=True) or ""
          if not api_key:
            LOG.info("camera refresh: no KoreaMapApiKey set")
          elif not sm.recv_frame['deviceState']:
            # A SubMaster that has received nothing reports networkMetered False, which is
            # the capnp default, not an answer. On the first tick after boot that would
            # start a multi-megabyte download over a metered link.
            LOG.info("camera refresh: no deviceState yet, waiting")
            wait = STARTUP_WAIT_S
          elif sm['deviceState'].networkMetered:
            LOG.info("camera refresh: network is metered, waiting")
          elif refresh(self.cameras_path, api_key):
            wait = REFRESH_INTERVAL_S
      except Exception:
        # This thread has no supervisor. Anything that escapes here ends camera refreshes
        # for the life of the process, silently -- so the guard goes around the whole body
        # rather than around whichever call raised today.
        LOG.exception("camera refresh: unexpected error, retrying later")
      self._stop.wait(wait)
