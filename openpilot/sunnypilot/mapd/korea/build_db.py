#!/usr/bin/env python3
"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

build_db: turns the Korean public map datasets into the sqlite files the device
reads -- one for cameras, one for links, built and refreshed independently. Runs
on a PC, never on the comma device -- shapefile and pyproj are imported lazily
inside the link loader so the device never needs them.

  cameras: 전국무인교통단속카메라표준데이터  https://www.data.go.kr/data/15028200/standard.do
  links:   전국표준노드링크                  https://www.its.go.kr/nodelink/
  bumps:   전국과속방지턱표준데이터    https://www.data.go.kr/data/15028195/standard.do

Usage:
  pip install pyshp pyproj
  python -m openpilot.sunnypilot.mapd.korea.build_db \
      --cameras 전국무인교통단속카메라표준데이터.csv --out-cameras korea_cameras.sqlite
  python -m openpilot.sunnypilot.mapd.korea.build_db \
      --links MOCT_LINK.shp --out-links korea_links.sqlite
  python -m openpilot.sunnypilot.mapd.korea.build_db \
      --bumps 전국과속방지턱표준데이터.csv --out-bumps korea_bumps.sqlite
"""
import argparse
import csv
import math
import os
import sqlite3
import struct
from collections.abc import Iterator

from openpilot.sunnypilot.mapd.korea.db import (BUMP_ARCH, BUMP_TRAPEZOID, BUMP_VIRTUAL, CAMERA_SECTION,
                                                 CAMERA_SECTION_END, CAMERA_SIGNAL, CAMERA_SPEED, CAMERA_ZONE, FACING_UNKNOWN)
from openpilot.sunnypilot.mapd.korea.geo import haversine
from openpilot.sunnypilot.mapd.korea.police_cameras import POLICE_INSTITUTIONS

SCHEMA_VERSION = "1"

MAX_SPEED_LIMIT_KPH = 130
KOREA_LAT = (33.0, 39.0)
KOREA_LON = (124.0, 132.0)

CSV_ENCODINGS = ("cp949", "utf-8-sig")

# Column names of the CSV distribution on data.go.kr. The open API for the same dataset
# romanises them (latitude/longitude/lmttVe/ovrspdRegltSctnLt); load_cameras_api reads those.
# Verified against the 2026-08 release; re-check if a load returns 0 rows.
CAMERA_COLUMNS = {
  "lat": "위도",
  "lon": "경도",
  "limit": "제한속도",
  "section": "과속단속구간길이",
}

# 단속구분 / 단속구간위치구분 / 보호구역구분 in the order classify_camera takes them: the CSV's
# Korean headers, then the API's romanised keys for the same three fields.
CAMERA_KIND_COLUMNS = ("단속구분", "단속구간위치구분", "보호구역구분")
CAMERA_API_KIND_FIELDS = ("regltSe", "regltSctnLcSe", "prtcareaType")

# What those codes mean. data.go.kr publishes no codebook for them, so each set is read off
# the 2026-08 API snapshot; the evidence and per-kind counts are in
# docs/superpowers/specs/2026-09-24-korea-camera-kinds-design.md.
#   단속구분: 1 과속, 2 신호 -- every 신호 row carries a speed limit, so these are the
#     multi-function 신호·과속 cameras. '01+02' and '1+2' name both. 3/4/99 are other kinds.
#   단속구간위치구분: 1 시점, 2 종점 of a 구간단속 section, blank for a point camera.
#   보호구역구분: 1 노인, 2 어린이 보호구역, 99 none, blank unrecorded.
SIGNAL_CODES = frozenset({2})
SECTION_START_CODES = frozenset({1})
SECTION_END_CODES = frozenset({2})
ZONE_CODES = frozenset({1, 2})

# A city often lists a police camera again: in the 2026-08 snapshot 145 of 경기's 781 city rows with a
# limit had a police camera this near at the same limit, nearly all of them the same camera.
INHERIT_FACING_M = 20.

# an r-tree entry needs a non-degenerate box; ~0.1 m is far below GPS noise
POINT_BOX_DEG = 1e-6

# verified against the 2026 release; re-check with the inspection step if a load returns 0 rows
LINK_COLUMNS = {
  "max_spd": "MAX_SPD",
  "name": "ROAD_NAME",
}

# Column names of the 전국과속방지턱표준데이터 CSV distribution
# (https://file.localdata.go.kr/file/download/speed_bump_info/info -- 141140 rows in the
# 2026-05-15 release, cp949). Note the WGS84 prefix on the coordinate columns: this
# dataset does not use the bare 위도/경도 the camera dataset does.
# Verified against that release; re-check with the header dump in the plan if a load raises.
BUMP_COLUMNS = {
  "lat": "WGS84위도",
  "lon": "WGS84경도",
  "kind": "과속방지턱형태구분",
}

SHP_ENCODING = "cp949"

# Last-resort fallback only. The real ITS 표준노드링크 ships a .prj reading
# PROJCS["ITRF2000_Central_Belt_60", ...] -- a Transverse Mercator on the ITRF2000 datum
# that pyproj cannot map to ANY epsg code (to_epsg() returns None), so no constant here
# could ever be right for it. make_to_wgs84 therefore reads the .prj and this value is
# never used in practice. If a distribution ever ships without a .prj, expect load_links
# to raise rather than silently produce garbage.
FALLBACK_PROJECTED_EPSG = 5179
WGS84_EPSG = 4326

_META = "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);"

SCHEMA_CAMERAS = _META + """
CREATE TABLE cameras(
  id        INTEGER PRIMARY KEY,
  lat       REAL    NOT NULL,
  lon       REAL    NOT NULL,
  limit_kph INTEGER NOT NULL,
  -- NOT A USABLE DISTANCE. Carried through verbatim from 과속단속구간길이 for provenance
  -- only. In the 2026-08 dataset just 1120 of 43347 rows populate it at all, and the unit
  -- is inconsistent between submitting agencies: values run 1, 2, 3 ... 45, 200, 18637,
  -- and 99999 as a sentinel. Never feed this to anything that computes a distance.
  section_m INTEGER NOT NULL,
  -- db.CAMERA_*, from classify_camera. A file built before this column still opens:
  -- KoreaMapDB treats its cameras as kind unknown (db.has_camera_kind).
  kind      INTEGER NOT NULL,
  -- db.FACING_*, from the 경기남부 police list (police_cameras). A file built before this
  -- column still opens: KoreaMapDB reads every camera as facing unknown (db.has_camera_facing).
  facing    INTEGER NOT NULL
);
CREATE VIRTUAL TABLE cameras_idx USING rtree(id, minlat, maxlat, minlon, maxlon);
"""

SCHEMA_LINKS = _META + """
CREATE TABLE links(
  id      INTEGER PRIMARY KEY,
  max_spd INTEGER NOT NULL,
  name    TEXT    NOT NULL,
  geom    BLOB    NOT NULL
);
CREATE VIRTUAL TABLE links_idx USING rtree(id, minlat, maxlat, minlon, maxlon);
"""

SCHEMA_BUMPS = _META + """
CREATE TABLE bumps(
  id   INTEGER PRIMARY KEY,
  lat  REAL    NOT NULL,
  lon  REAL    NOT NULL,
  -- 과속방지턱형태구분. Virtual bumps (road markings, no physical rise) are stored, not
  -- dropped, so including them later is a query change rather than a 141k-row rebuild.
  kind INTEGER NOT NULL
);
CREATE VIRTUAL TABLE bumps_idx USING rtree(id, minlat, maxlat, minlon, maxlon);
"""


def to_float(value) -> float:
  try:
    return float(str(value).strip())
  except (TypeError, ValueError):
    return 0.


def to_int(value) -> int:
  return int(to_float(value))


def in_korea(lat: float, lon: float) -> bool:
  return KOREA_LAT[0] <= lat <= KOREA_LAT[1] and KOREA_LON[0] <= lon <= KOREA_LON[1]


def read_csv_rows(path: str) -> list[dict]:
  """공공데이터 CSVs are CP949 more often than not; fall back to UTF-8."""
  last_error: UnicodeDecodeError | None = None
  for encoding in CSV_ENCODINGS:
    try:
      with open(path, newline="", encoding=encoding) as f:
        return list(csv.DictReader(f))
    except UnicodeDecodeError as e:
      last_error = e
  raise last_error


def load_cameras(path: str) -> Iterator[tuple[float, float, int, int, int]]:
  """Yield (lat, lon, limit_kph, section_m, kind) for every usable speed-enforcement camera.

  Rows without a speed limit are red-light or parking cameras: they carry no target
  speed, so there is nothing for the longitudinal controller to do with them. That filter
  keeps 33415 of the 43347 rows in the 2026-08 dataset. A speed limit is still the only
  test for "enforces speed" -- the three CAMERA_KIND_COLUMNS only pick which toggle a kept
  camera answers to (classify_camera).

  section_m is passed through unvalidated -- see the schema comment. Treat it as a label,
  never as metres.
  """
  rows = read_csv_rows(path)
  expected = [*CAMERA_COLUMNS.values(), *CAMERA_KIND_COLUMNS]
  if rows and not set(expected) <= set(rows[0]):
    # Every column, not just lat: a renamed code column reads as None on every row and would
    # file every camera under CAMERA_SPEED instead of failing loudly -- the trap load_bumps
    # guards against for its kind column.
    raise KeyError(f"expected columns {expected!r}, got {list(rows[0])}")

  for row in rows:
    limit_kph = to_int(row.get(CAMERA_COLUMNS["limit"]))
    lat = to_float(row.get(CAMERA_COLUMNS["lat"]))
    lon = to_float(row.get(CAMERA_COLUMNS["lon"]))
    if keep_camera(lat, lon, limit_kph):
      yield (lat, lon, limit_kph, to_int(row.get(CAMERA_COLUMNS["section"])),
             classify_camera(*(row.get(column) for column in CAMERA_KIND_COLUMNS)))


def keep_camera(lat: float, lon: float, limit_kph: int) -> bool:
  """The one filter both the CSV and the API path apply. Two copies would drift."""
  return 0 < limit_kph <= MAX_SPEED_LIMIT_KPH and in_korea(lat, lon)


def to_codes(value) -> set[int]:
  """'2', '02', '01+02', '1+2' -> {2}, {2}, {1, 2}, {1, 2}. Pieces that are not integers drop out."""
  codes = set()
  for piece in str(value or "").split("+"):
    try:
      codes.add(int(piece))
    except ValueError:
      pass
  return codes


def classify_camera(enforcement, section_position, zone) -> int:
  """단속구분, 단속구간위치구분, 보호구역구분 -> one db.CAMERA_* kind.

  The most specific kind wins: zone > section > signal > speed, so a section camera in a
  school zone is a zone one and answers to the camera slowdown toggle. Anything unrecognised
  is CAMERA_SPEED, so a code this build has never seen keeps the slowdown every camera had
  before kinds existed.
  """
  if to_codes(zone) & ZONE_CODES:
    return CAMERA_ZONE
  position = to_codes(section_position)
  if position & SECTION_START_CODES:
    return CAMERA_SECTION
  if position & SECTION_END_CODES:
    return CAMERA_SECTION_END
  if to_codes(enforcement) & SIGNAL_CODES:
    return CAMERA_SIGNAL
  return CAMERA_SPEED


def load_cameras_api(items, facing_by_no: dict[str, int] | None = None) -> Iterator[tuple[float, float, int, int, int, int]]:
  """Same rows as load_cameras, from the data.go.kr JSON API instead of the CSV, each with its db.FACING_*.

  The API romanises every field name -- latitude/longitude/lmttVe/ovrspdRegltSctnLt and
  CAMERA_API_KIND_FIELDS -- where the CSV uses the Korean headers. Verified against the
  2026-08 snapshot: both paths yield the identical 33415 rows out of 43347.

  facing_by_no is police_cameras.fetch's answer, looked up by mnlssRegltCameraManageNo for the
  police's own rows (POLICE_INSTITUTIONS) only. Every other row's facing is unknown.
  """
  facing_by_no = facing_by_no or {}
  for item in items:
    limit_kph = to_int(item.get("lmttVe"))
    lat = to_float(item.get("latitude"))
    lon = to_float(item.get("longitude"))
    if keep_camera(lat, lon, limit_kph):
      police = any(name in str(item.get("institutionNm") or "") for name in POLICE_INSTITUTIONS)
      number = str(item.get("mnlssRegltCameraManageNo") or "").strip()
      yield (lat, lon, limit_kph, to_int(item.get("ovrspdRegltSctnLt")),
             classify_camera(*(item.get(field) for field in CAMERA_API_KIND_FIELDS)),
             facing_by_no.get(number, FACING_UNKNOWN) if police else FACING_UNKNOWN)


def inherit_facing(rows: list[tuple], radius_m: float = INHERIT_FACING_M) -> list[tuple]:
  """load_cameras_api's rows, a camera of unknown facing given the nearest known one's within radius_m at the
  same limit: the same camera listed again by a city."""
  def cell(lat: float, lon: float) -> tuple[int, int]:
    return math.floor(lat * 1000), math.floor(lon * 1000)  # ~110 x 90 m, so a camera within radius_m is a neighbour

  known: dict[tuple[int, int], list[tuple]] = {}
  for row in rows:
    if row[5] != FACING_UNKNOWN:
      known.setdefault(cell(row[0], row[1]), []).append(row)

  def facing(lat: float, lon: float, limit_kph: int, _section_m: int, _kind: int, own: int) -> int:
    if own != FACING_UNKNOWN:
      return own
    clat, clon = cell(lat, lon)
    near = min(((haversine(lat, lon, other[0], other[1]), other[5]) for i in (-1, 0, 1) for j in (-1, 0, 1)
                for other in known.get((clat + i, clon + j), ()) if other[2] == limit_kph), default=(math.inf, own))
    return near[1] if near[0] <= radius_m else own

  return [(*row[:5], facing(*row)) for row in rows]


def classify_kind(text: str) -> int:
  """과속방지턱형태구분 -> BUMP_*.

  Substring matching, not equality: agencies spell the same shape several ways
  (사다리꼴형 / 사다리꼴 / 사다리꼴식) and the standard has been revised. Anything
  unrecognised falls through to BUMP_ARCH, a real bump the car slows for -- guessing that
  only costs comfort, guessing BUMP_VIRTUAL, which next_bump skips, costs the suspension.
  """
  t = (text or "").strip()
  if "가상" in t:
    return BUMP_VIRTUAL
  if "사다리" in t:
    return BUMP_TRAPEZOID
  return BUMP_ARCH


def load_bumps(path: str) -> Iterator[tuple[float, float, int]]:
  """Yield (lat, lon, kind) for every bump with a usable coordinate.

  There is no speed limit column in this dataset -- a bump carries no legal target speed,
  so the target comes from a user parameter and only the shape is stored here.
  """
  rows = read_csv_rows(path)
  if rows and not set(BUMP_COLUMNS.values()) <= set(rows[0]):
    # All three columns, not just lat: this dataset has already renamed its coordinate
    # columns once, and a renamed kind column alone would silently classify every row as
    # BUMP_ARCH (classify_kind's own unknown-shape fallback) instead of failing loudly.
    raise KeyError(f"expected columns {list(BUMP_COLUMNS.values())!r}, got {list(rows[0])}")

  for row in rows:
    lat = to_float(row.get(BUMP_COLUMNS["lat"]))
    lon = to_float(row.get(BUMP_COLUMNS["lon"]))
    if in_korea(lat, lon):
      yield lat, lon, classify_kind(row.get(BUMP_COLUMNS["kind"], ""))


def insert_bumps(con: sqlite3.Connection, bumps) -> int:
  count = 0
  for lat, lon, kind in bumps:
    cur = con.execute("INSERT INTO bumps(lat, lon, kind) VALUES (?, ?, ?)", (lat, lon, kind))
    con.execute("INSERT INTO bumps_idx VALUES (?, ?, ?, ?, ?)",
                (cur.lastrowid, lat - POINT_BOX_DEG, lat + POINT_BOX_DEG,
                 lon - POINT_BOX_DEG, lon + POINT_BOX_DEG))
    count += 1
  return count


def insert_cameras(con: sqlite3.Connection, cameras) -> int:
  """(lat, lon, limit_kph, section_m, kind, facing) rows. The CSV path's carry no facing: unknown."""
  count = 0
  for lat, lon, limit_kph, section_m, kind, *facing in cameras:
    cur = con.execute("INSERT INTO cameras(lat, lon, limit_kph, section_m, kind, facing) VALUES (?, ?, ?, ?, ?, ?)",
                      (lat, lon, limit_kph, section_m, kind, facing[0] if facing else FACING_UNKNOWN))
    con.execute("INSERT INTO cameras_idx VALUES (?, ?, ?, ?, ?)",
                (cur.lastrowid, lat - POINT_BOX_DEG, lat + POINT_BOX_DEG,
                 lon - POINT_BOX_DEG, lon + POINT_BOX_DEG))
    count += 1
  return count


def pack_geom(points: list[tuple[float, float]]) -> bytes:
  """little-endian float32 (lat, lon) pairs. ~0.5 m at Korean latitudes, plenty for a link."""
  flat = [coord for point in points for coord in point]
  return struct.pack(f"<{len(flat)}f", *flat)


def make_to_wgs84(shp_path: str):
  """Return an (x, y) -> (lat, lon) converter matching the shapefile's own .prj.

  ITS ships UTM-K; some data.go.kr mirrors are already WGS84, so read the .prj
  rather than assuming either one.
  """
  prj_path = os.path.splitext(shp_path)[0] + ".prj"
  wkt = ""
  if os.path.exists(prj_path):
    with open(prj_path, encoding="utf-8", errors="replace") as f:
      wkt = f.read()

  # Only a .prj that exists AND says GEOGCS means the file is already lon/lat degrees.
  # No .prj at all is the ITS-native case, which is UTM-K -- fall through and reproject.
  if wkt and "PROJCS" not in wkt.upper():
    return lambda x, y: (y, x)  # already lon/lat

  from pyproj import CRS, Transformer  # PC-only dependency
  source = CRS.from_wkt(wkt) if wkt else CRS.from_epsg(FALLBACK_PROJECTED_EPSG)
  transformer = Transformer.from_crs(source, CRS.from_epsg(WGS84_EPSG), always_xy=True)

  def to_wgs84(x: float, y: float) -> tuple[float, float]:
    lon, lat = transformer.transform(x, y)
    return lat, lon

  return to_wgs84


def load_links(path: str) -> Iterator[tuple[int, str, list[tuple[float, float]]]]:
  """Yield (max_spd, name, [(lat, lon), ...]) for every link with a usable speed limit."""
  import shapefile  # PC-only dependency

  # `with`, not a bare Reader: this holds the .shp/.shx/.dbf trio open, and on the error
  # path below -- or when the caller abandons the generator early -- nothing else closes
  # them. Windows then refuses to delete or replace the files while the handles live.
  with shapefile.Reader(path, encoding=SHP_ENCODING) as reader:
    fields = [f[0] for f in reader.fields[1:]]
    for key in LINK_COLUMNS.values():
      if key not in fields:
        raise KeyError(f"expected field {key!r}, got {fields}")

    to_wgs84 = make_to_wgs84(path)

    read = kept = 0
    for shape_record in reader.iterShapeRecords():
      read += 1
      max_spd = to_int(shape_record.record[LINK_COLUMNS["max_spd"]])
      if not 0 < max_spd <= MAX_SPEED_LIMIT_KPH:
        continue

      points = [to_wgs84(x, y) for x, y in shape_record.shape.points]
      points = [p for p in points if in_korea(*p)]
      if len(points) < 2:
        continue

      kept += 1
      yield max_spd, str(shape_record.record[LINK_COLUMNS["name"]] or ""), points

    if read and not kept:
      raise ValueError(
        f"{path}: read {read} shapes but kept none -- every coordinate fell outside Korea. " +
        "This usually means the CRS assumption is wrong (no .prj is treated as UTM-K " +
        f"EPSG:{FALLBACK_PROJECTED_EPSG}). Inspect the first few points before rebuilding."
      )


def insert_links(con: sqlite3.Connection, links) -> int:
  count = 0
  for max_spd, name, points in links:
    lats = [p[0] for p in points]
    lons = [p[1] for p in points]
    cur = con.execute("INSERT INTO links(max_spd, name, geom) VALUES (?, ?, ?)",
                      (max_spd, name, pack_geom(points)))
    con.execute("INSERT INTO links_idx VALUES (?, ?, ?, ?, ?)",
                (cur.lastrowid, min(lats), max(lats), min(lons), max(lons)))
    count += 1
  return count


def write_db(out_path: str, schema: str, fill) -> int:
  """Create out_path from scratch and swap it in atomically.

  fill(con) does the inserting and returns a row count. Everything happens in a
  sibling .tmp file, so a crash or an exception leaves the live database exactly as
  it was -- there is never a half-built database on disk for a reader to open.
  """
  tmp = out_path + ".tmp"
  if os.path.exists(tmp):
    os.remove(tmp)

  try:
    con = sqlite3.connect(tmp)
    try:
      con.executescript(schema)
      con.execute("INSERT INTO meta VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
      count = fill(con)
      con.commit()
      con.execute("VACUUM")
    finally:
      con.close()
    os.replace(tmp, out_path)  # atomic on POSIX and Windows
  except BaseException:
    if os.path.exists(tmp):
      os.remove(tmp)
    raise

  return count


def build_cameras(out_path: str, cameras_csv: str) -> int:
  """Rebuild the camera database. Returns the row count."""
  return write_db(out_path, SCHEMA_CAMERAS, lambda con: insert_cameras(con, load_cameras(cameras_csv)))


def build_links(out_path: str, links_shp: str) -> int:
  """Rebuild the link database. Returns the row count. PC only -- needs pyshp and pyproj."""
  return write_db(out_path, SCHEMA_LINKS, lambda con: insert_links(con, load_links(links_shp)))


def build_bumps(out_path: str, bumps_csv: str) -> int:
  """Rebuild the speed bump database. Returns the row count."""
  return write_db(out_path, SCHEMA_BUMPS, lambda con: insert_bumps(con, load_bumps(bumps_csv)))


def main() -> None:
  parser = argparse.ArgumentParser(description="Build the Korean map databases.")
  parser.add_argument("--cameras", help="전국무인교통단속카메라표준데이터 CSV")
  parser.add_argument("--links", help="전국표준노드링크 LINK shapefile (.shp)")
  parser.add_argument("--bumps", help="전국과속방지턱표준데이터 CSV")
  parser.add_argument("--out-cameras", default="korea_cameras.sqlite")
  parser.add_argument("--out-links", default="korea_links.sqlite")
  parser.add_argument("--out-bumps", default="korea_bumps.sqlite")
  args = parser.parse_args()

  if not args.cameras and not args.links and not args.bumps:
    parser.error("at least one of --cameras / --links / --bumps is required")

  if args.cameras:
    n = build_cameras(args.out_cameras, args.cameras)
    print(f"{args.out_cameras}: {n} cameras, {os.path.getsize(args.out_cameras) / 1e6:.1f} MB")
  if args.links:
    n = build_links(args.out_links, args.links)
    print(f"{args.out_links}: {n} links, {os.path.getsize(args.out_links) / 1e6:.1f} MB")
  if args.bumps:
    n = build_bumps(args.out_bumps, args.bumps)
    print(f"{args.out_bumps}: {n} bumps, {os.path.getsize(args.out_bumps) / 1e6:.1f} MB")


if __name__ == "__main__":
  main()
