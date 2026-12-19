"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

Per-bug regression tests for the Raylib-vs-schema parity audit. Each test
isolates one of the gating bugs that the design-overhaul branch fixes so a
future regression is loud and obvious. These tests are intentionally narrow
and additive — they do not replace the broader test_settings_schema.py.
"""
from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
from typing import Any

from openpilot.common.parameterized import parameterized

from openpilot.sunnypilot.sunnylink.tools.generate_settings_schema import (
  DEFINITION_PATH,
  SCHEMA_VERSION,
  TORQUE_VERSIONS_PATH,
  _build_torque_options,
  _load_definition,
  _load_torque_versions,
  generate_schema,
)
from openpilot.sunnypilot.sunnylink.tools.validate_settings_ui import (
  VALID_WIDGETS,
  ValidationResult,
  check_text_items,
)
from openpilot.sunnypilot.selfdrive.controls.lib.long_cost_tuning import (
  LEAD_EQUIV_FACTOR_MAX,
  LEAD_EQUIV_FACTOR_MIN,
  LEAD_VELOCITY_COST_MAX,
  LEAD_VELOCITY_COST_MIN,
)
from openpilot.sunnypilot.mapd.korea.db import CAMERA_KIND_PARAMS
from openpilot.sunnypilot.mapd.live_map_data.korea_map_data import CAMERA_MARGIN_RANGE, CAMERA_PASS_HOLD_RANGE
from openpilot.common.params import Params
from openpilot.common.test import OpenpilotTestCase


SCHEMA_VALIDATOR_PATH = os.path.join(os.path.dirname(DEFINITION_PATH), "settings_ui.schema.json")
PAGE_SCHEMA_PATH = os.path.join(
  os.path.dirname(DEFINITION_PATH), "settings_ui_src", "_schemas", "page.schema.json"
)


def _walk_items(schema: dict[str, Any]):
  """Yield every item dict from the schema."""
  def _yield(item: dict[str, Any]):
    yield item
    for sub in item.get("sub_items", []):
      yield from _yield(sub)

  for panel in schema.get("panels", []):
    for section in panel.get("sections", []):
      for item in section.get("items", []):
        yield from _yield(item)
      for sp in section.get("sub_panels", []):
        for item in sp.get("items", []):
          yield from _yield(item)
    for item in panel.get("items", []):
      yield from _yield(item)
    for sp in panel.get("sub_panels", []):
      for item in sp.get("items", []):
        yield from _yield(item)
  for brand in schema.get("vehicle_settings", {}).values():
    items = brand.get("items", []) if isinstance(brand, dict) else brand
    for item in items:
      yield from _yield(item)


def _find_item(schema: dict[str, Any], key: str) -> dict[str, Any] | None:
  for item in _walk_items(schema):
    if item.get("key") == key:
      return item
  return None


def _find_section(schema: dict[str, Any], panel_id: str, section_id: str) -> dict[str, Any] | None:
  for panel in schema.get("panels", []):
    if panel.get("id") != panel_id:
      continue
    for section in panel.get("sections", []):
      if section.get("id") == section_id:
        return section
  return None


def _find_panel(schema: dict[str, Any], panel_id: str) -> dict[str, Any] | None:
  for panel in schema.get("panels", []):
    if panel.get("id") == panel_id:
      return panel
  return None


def _panel_item_keys(schema: dict[str, Any], panel_id: str) -> set[str]:
  """Every param key reachable inside one panel."""
  panel = _find_panel(schema, panel_id)
  if panel is None:
    return set()
  return {item["key"] for item in _walk_items({"panels": [panel]}) if "key" in item}


def _flatten_rule_types(rules: list[dict[str, Any]] | None) -> set[str]:
  out: set[str] = set()

  def _walk(rule: dict[str, Any]) -> None:
    out.add(rule.get("type", ""))
    if rule.get("type") == "not" and "condition" in rule:
      _walk(rule["condition"])
    elif rule.get("type") in ("any", "all"):
      for c in rule.get("conditions", []):
        _walk(c)

  for rule in rules or []:
    _walk(rule)
  return out


def _references_capability_field(rules: list[dict[str, Any]] | None, field: str) -> bool:
  found = False

  def _walk(rule: dict[str, Any]) -> None:
    nonlocal found
    if rule.get("type") == "capability" and rule.get("field") == field:
      found = True
    elif rule.get("type") == "not" and "condition" in rule:
      _walk(rule["condition"])
    elif rule.get("type") in ("any", "all"):
      for c in rule.get("conditions", []):
        _walk(c)

  for rule in rules or []:
    _walk(rule)
  return found


def _references_param_equals(rules: list[dict[str, Any]] | None, key: str, equals: Any) -> bool:
  """True if some (possibly nested, under any/all/not) rule is `type: param, key: <key>, equals: <equals>`."""
  found = False

  def _walk(rule: dict[str, Any]) -> None:
    nonlocal found
    if rule.get("type") == "param" and rule.get("key") == key and rule.get("equals") == equals:
      found = True
    elif rule.get("type") == "not" and "condition" in rule:
      _walk(rule["condition"])
    elif rule.get("type") in ("any", "all"):
      for c in rule.get("conditions", []):
        _walk(c)

  for rule in rules or []:
    _walk(rule)
  return found


def schema():
  return generate_schema()


class TestMadsBrandGates(OpenpilotTestCase):
  def test_mads_main_cruise_has_brand_gate(self, schema):
    """MadsMainCruiseAllowed must gate on brand and tesla_has_vehicle_bus."""
    item = _find_item(schema, "MadsMainCruiseAllowed")
    assert item is not None
    assert _references_capability_field(item.get("enablement"), "brand")
    assert _references_capability_field(item.get("enablement"), "tesla_has_vehicle_bus")

  def test_mads_unified_engagement_has_brand_gate(self, schema):
    """MadsUnifiedEngagementMode must mirror MadsMainCruiseAllowed brand-gate."""
    item = _find_item(schema, "MadsUnifiedEngagementMode")
    assert item is not None
    assert _references_capability_field(item.get("enablement"), "brand")
    assert _references_capability_field(item.get("enablement"), "tesla_has_vehicle_bus")


class TestTestManeuversSection(OpenpilotTestCase):
  def test_lateral_maneuver_mode_in_test_maneuvers(self, schema):
    section = _find_section(schema, "developer", "test_maneuvers")
    assert section is not None, "developer.test_maneuvers section missing"
    keys = {item["key"] for item in section.get("items", [])}
    assert "LateralManeuverMode" in keys
    assert "LongitudinalManeuverMode" in keys

  def test_test_maneuvers_section_requires_attestation(self, schema):
    section = _find_section(schema, "developer", "test_maneuvers")
    assert section is not None
    assert section.get("attestation_required") is True

  def test_test_maneuvers_section_visibility_gate(self, schema):
    section = _find_section(schema, "developer", "test_maneuvers")
    assert section is not None
    visibility = section.get("visibility")
    assert visibility, "test_maneuvers must have visibility gate"
    vis_refs = json.dumps(visibility)
    assert "is_development" in vis_refs
    assert "is_sp_release" in vis_refs
    enablement = section.get("enablement") or []
    enable_refs = json.dumps(enablement)
    assert "ShowAdvancedControls" in enable_refs, \
      "test_maneuvers must gate ShowAdvancedControls via enablement"


class TestValidator(OpenpilotTestCase):
  def test_validator_accepts_real_json(self):
    """settings_ui.json validates against settings_ui.schema.json."""
    try:
      jsonschema = importlib.import_module("jsonschema")
    except ImportError:
      self.skipTest("jsonschema not installed")
    with open(DEFINITION_PATH) as f:
      data = json.load(f)
    with open(SCHEMA_VALIDATOR_PATH) as f:
      validator = json.load(f)
    jsonschema.validate(instance=data, schema=validator)


class TestTorqueOptionGeneration(OpenpilotTestCase):
  def test_torque_versions_match_generated_options(self, schema):
    versions = _load_torque_versions()
    assert versions, "latcontrol_torque_versions.json must have at least one version"
    expected = _build_torque_options(versions)
    item = _find_item(schema, "TorqueControlTune")
    assert item is not None, "TorqueControlTune item must be present"
    assert item.get("options") == expected

  def test_torque_versions_path_resolves(self):
    assert os.path.exists(TORQUE_VERSIONS_PATH), (
      f"latcontrol_torque_versions.json not found at {TORQUE_VERSIONS_PATH}"
    )


class TestReleaseBranchGates(OpenpilotTestCase):
  @parameterized.expand([
    "EnableGithubRunner",
    "QuickBootToggle",
  ], names=["key"])
  def test_sp_dev_items_gate_on_is_sp_release(self, schema, key):
    """sunnypilot dev items must hide on sunnypilot release branches (is_sp_release gate)."""
    item = _find_item(schema, key)
    assert item is not None, f"{key} not found in schema"
    rules = (item.get("visibility") or []) + (item.get("enablement") or [])
    assert _references_capability_field(rules, "is_sp_release"), f"{key} missing is_sp_release gate"


class TestSpuriousOffroadGatesDropped(OpenpilotTestCase):
  def test_disengage_on_accelerator_has_no_offroad_only(self, schema):
    item = _find_item(schema, "DisengageOnAccelerator")
    assert item is not None
    assert "offroad_only" not in _flatten_rule_types(item.get("enablement"))


class TestNotEngagedReplacement(OpenpilotTestCase):
  @parameterized.expand([
    "AlphaLongitudinalEnabled",
    "ToyotaEnforceStockLongitudinal",
    "ToyotaStopAndGoHack",
    "ToyotaTSS2Smooth",
  ], names=["key"])
  def test_offroad_only_replaced_with_not_engaged(self, schema, key):
    """These items should use not_engaged, not offroad_only."""
    item = _find_item(schema, key)
    assert item is not None, f"{key} not found"
    rule_types = _flatten_rule_types(item.get("enablement"))
    assert "offroad_only" not in rule_types, f"{key} still uses offroad_only"
    assert "not_engaged" in rule_types, f"{key} missing not_engaged"


class TestDriverMonitoringModeRemote(OpenpilotTestCase):
  def test_driver_monitoring_mode_present(self, schema):
    """DriverMonitoringMode must be remotely configurable, not device-only."""
    item = _find_item(schema, "DriverMonitoringMode")
    assert item is not None, "DriverMonitoringMode missing from settings_ui schema"
    assert item.get("widget") == "multiple_button"
    assert [o["value"] for o in item.get("options", [])] == [0, 1, 2]

  def test_driver_monitoring_mode_is_offroad_only(self, schema):
    """Never let a phone weaken driver monitoring on a car that is driving."""
    item = _find_item(schema, "DriverMonitoringMode")
    assert item is not None
    assert "offroad_only" in _flatten_rule_types(item.get("enablement"))

  def test_driver_monitoring_mode_requires_attestation(self, schema):
    """Each remote write needs an explicit confirmation modal."""
    item = _find_item(schema, "DriverMonitoringMode")
    assert item is not None
    assert item.get("requires_attestation") is True


class TestKoreaMapRemote(OpenpilotTestCase):
  def test_external_nav_toggle_present(self, schema):
    item = _find_item(schema, "KoreaExternalNavEnabled")
    assert item is not None, "KoreaExternalNavEnabled missing from settings_ui schema"
    assert item.get("widget") == "toggle"

  def test_the_korea_map_settings_apply_without_a_cycle(self, schema):
    """Both are read every tick by mapd_manager's supervisor loop, which tears the running
    source down and starts the one the params now name. An onroad/offroad cycle would not
    help anyway: mapd_manager is registered always_run, so it never stops."""
    for key in ("MapDataSource", "KoreaExternalNavEnabled"):
      item = _find_item(schema, key)
      assert item is not None
      assert not item.get("needs_onroad_cycle"), f"{key} claims it takes an onroad cycle"

  def test_external_nav_toggle_is_offroad_only(self, schema):
    """Opening a control-plane UDP port mid-drive from a phone is not allowed."""
    item = _find_item(schema, "KoreaExternalNavEnabled")
    assert item is not None
    assert "offroad_only" in _flatten_rule_types(item.get("enablement"))

  def test_external_nav_toggle_requires_korea_map_source(self, schema):
    """Both device UIs additionally gate this on MapDataSource == korea (speed_limit_settings.py
    and mici toggles.py) -- the remote must not allow enabling it while OSM is the active source."""
    item = _find_item(schema, "KoreaExternalNavEnabled")
    assert item is not None
    assert _references_param_equals(item.get("enablement"), "MapDataSource", 1), \
      "KoreaExternalNavEnabled missing MapDataSource == korea (1) gate"


class TestKoreaSpeedBumpRemote(OpenpilotTestCase):
  def test_speed_bump_toggle_present(self, schema):
    item = _find_item(schema, "KoreaSpeedBumpEnabled")
    assert item is not None, "KoreaSpeedBumpEnabled missing from settings_ui schema"
    assert item.get("widget") == "toggle"

  def test_speed_bump_toggle_requires_korea_map_source(self, schema):
    """The bump database only exists on the Korea source; offering the toggle under OSM
    would be a switch that silently does nothing."""
    item = _find_item(schema, "KoreaSpeedBumpEnabled")
    assert item is not None
    assert _references_param_equals(item.get("enablement"), "MapDataSource", 1), \
      "KoreaSpeedBumpEnabled missing MapDataSource == korea (1) gate"

  @parameterized.expand([
    "KoreaSpeedBumpEnabled",
    "KoreaSpeedBumpArchSpeed",
    "KoreaSpeedBumpTrapezoidSpeed",
  ], names=["key"])
  def test_bump_settings_require_a_capability(self, schema, key):
    """KoreaSpeedBumpEnabled ultimately drives SmartCruiseControlMap through the korea
    branch of map_controller._get_enabled(), which cannot act without longitudinal control
    or ICBM -- same requirement as SmartCruiseControlMap itself (see
    TestSmartCruiseControlMapRemote below), and the tici/mici device gates
    (speed_limit_settings.py, mici toggles.py). Without this, a stock-ACC car could turn
    the toggle on, set both target speeds, and nothing would ever happen."""
    item = _find_item(schema, key)
    assert item is not None, f"{key} not found"
    assert _references_capability_field(item.get("enablement"), "has_longitudinal_control")
    assert _references_capability_field(item.get("enablement"), "has_icbm")
    # The capability gate must not have replaced the existing MapDataSource == korea gate.
    assert _references_param_equals(item.get("enablement"), "MapDataSource", 1)

  def test_speed_bump_toggle_is_not_offroad_only(self, schema):
    """Unlike KoreaExternalNavEnabled this opens no port and touches no credential --
    it only stops a comfort slowdown, so it stays writable onroad."""
    item = _find_item(schema, "KoreaSpeedBumpEnabled")
    assert item is not None
    assert "offroad_only" not in _flatten_rule_types(item.get("enablement"))

  def test_bump_speed_options_are_present_and_bounded(self, schema):
    for key, low, high in (("KoreaSpeedBumpArchSpeed", 20, 40),
                           ("KoreaSpeedBumpTrapezoidSpeed", 20, 50)):
      item = _find_item(schema, key)
      assert item is not None, f"{key} missing from settings_ui schema"
      assert item.get("widget") == "option"
      # The floor is SmartCruiseControl.MIN_V (20 km/h): the controller discards anything
      # lower, so a remote surface offering it would be lying about what it does.
      assert item.get("min") == low, f"{key} min is {item.get('min')}, expected {low}"
      assert item.get("max") == high, f"{key} max is {item.get('max')}, expected {high}"

  def test_bump_speed_options_hide_when_the_feature_is_off(self, schema):
    for key in ("KoreaSpeedBumpArchSpeed", "KoreaSpeedBumpTrapezoidSpeed"):
      item = _find_item(schema, key)
      assert item is not None
      assert _references_param_equals(item.get("visibility"), "KoreaSpeedBumpEnabled", True), \
        f"{key} must be hidden while KoreaSpeedBumpEnabled is off"

  def test_bump_settings_apply_without_a_cycle(self, schema):
    """korea_map_data reads all three every tick, so none of them needs a restart."""
    for key in ("KoreaSpeedBumpEnabled", "KoreaSpeedBumpArchSpeed", "KoreaSpeedBumpTrapezoidSpeed"):
      item = _find_item(schema, key)
      assert item is not None
      assert not item.get("needs_onroad_cycle"), f"{key} claims it takes an onroad cycle"


class TestKoreaMapDownloadRemote(OpenpilotTestCase):
  def test_auto_download_toggle_present(self, schema):
    assert _find_item(schema, "KoreaMapAutoDownload") is not None

  def test_auto_download_requires_korea_map_source(self, schema):
    """The manifest names only the korea databases. Offering it under OSM would download
    220 MB the OSM path never reads."""
    item = _find_item(schema, "KoreaMapAutoDownload")
    assert _references_param_equals(item.get("enablement"), "MapDataSource", 1)

  def test_auto_download_is_offroad_only(self, schema):
    """220 MB over the car's link while driving competes with everything else on it."""
    item = _find_item(schema, "KoreaMapAutoDownload")
    assert "offroad_only" in _flatten_rule_types(item.get("enablement"))


class TestKoreaMapSettings(OpenpilotTestCase):
  """The source selector and the external-nav toggle must exist on the remote surface.
  A raylib-only setting is invisible to sunnylink users."""

  def test_the_remote_settings_are_in_the_schema(self):
    schema = generate_schema()
    for key in ("MapDataSource", "KoreaExternalNavEnabled"):
      self.assertIsNotNone(_find_item(schema, key), f"{key} missing from the sunnylink schema")

  def test_the_source_selector_offers_exactly_two_sources(self):
    """The option values are the button indices the raylib widget writes to the param.
    A third option here without a MapSource member would write a value nothing handles."""
    item = _find_item(generate_schema(), "MapDataSource")
    self.assertEqual([o["value"] for o in item["options"]], [0, 1])


class TestSmartCruiseControlMapRemote(OpenpilotTestCase):
  """SmartCruiseControlMap consumes map curve geometry that only the OSM path produces
  (cruise.py:175-176 additionally disables the tici toggle when not OSM). mici has no
  SCC-Map surface, so the remote must independently match the tici rule."""

  def test_smart_cruise_control_map_requires_osm_source(self, schema):
    """MapDataSource == osm must be a top-level enablement item, ANDed with the existing
    any(has_longitudinal_control, has_icbm) block -- not folded inside that any block's own
    conditions list, which would let MapDataSource == osm alone satisfy the whole rule with
    no capability check at all."""
    item = _find_item(schema, "SmartCruiseControlMap")
    assert item is not None
    enablement = item.get("enablement") or []
    assert any(r.get("type") == "param" and r.get("key") == "MapDataSource" and r.get("equals") == 0
               for r in enablement), "MapDataSource == osm (0) missing as a top-level (ANDed) enablement item"

  def test_smart_cruise_control_map_still_requires_a_capability(self, schema):
    """The MapDataSource gate must not have replaced the capability check."""
    item = _find_item(schema, "SmartCruiseControlMap")
    assert item is not None
    assert _references_capability_field(item.get("enablement"), "has_longitudinal_control")
    assert _references_capability_field(item.get("enablement"), "has_icbm")


def _text_item_schema(**extra: Any) -> dict[str, Any]:
  """Minimal one-item schema for exercising check_text_items in isolation."""
  item: dict[str, Any] = {"key": "SomeString", "widget": "text", "title": "Some String"}
  item.update(extra)
  return {"panels": [{"id": "p", "label": "P", "icon": "device", "order": 1,
                      "sections": [{"id": "s", "title": "S", "items": [item]}]}]}


def _check_text_items_quietly(data: dict[str, Any]) -> ValidationResult:
  """ValidationResult prints every pass and failure as it goes -- that is the validator
  script's user interface, but in a test run it leaves stray OK:/ERROR: lines after the
  unittest summary, and a green suite that prints ERROR: reads as broken."""
  result = ValidationResult()
  with contextlib.redirect_stdout(io.StringIO()):
    check_text_items(data, result)
  return result


class TestTextWidget(OpenpilotTestCase):
  def test_text_is_a_valid_widget_everywhere(self):
    """Three files carry their own widget list -- the validator, the output JSON schema, and
    the input page schema. A widget one accepts and another rejects is an authoring trap: the
    compile succeeds, then the compiled file fails validation. tests/test_settings_schema.py
    used to carry a fourth copy; it now imports VALID_WIDGETS, so these three are all of
    them."""
    assert "text" in VALID_WIDGETS
    with open(SCHEMA_VALIDATOR_PATH) as f:
      out_enum = json.load(f)["$defs"]["SchemaItem"]["properties"]["widget"]["enum"]
    assert "text" in out_enum
    with open(PAGE_SCHEMA_PATH) as f:
      in_enum = json.load(f)["$defs"]["Item"]["properties"]["widget"]["enum"]
    assert "text" in in_enum

  def test_secret_and_max_length_are_declared(self):
    """settings_ui.schema.json sets additionalProperties: false on items, so an undeclared
    field does not get ignored -- it fails validation of the compiled file."""
    with open(SCHEMA_VALIDATOR_PATH) as f:
      props = json.load(f)["$defs"]["SchemaItem"]["properties"]
    assert props["secret"]["type"] == "boolean"
    assert props["max_length"]["type"] == "integer"
    with open(PAGE_SCHEMA_PATH) as f:
      page_props = json.load(f)["$defs"]["Item"]["properties"]
    assert page_props["secret"]["type"] == "boolean"
    assert page_props["max_length"]["type"] == "integer"

  def test_schema_version_is_not_bumped(self):
    """getParamsMetadata() takes no arguments (sunnylinkd.py:204), so the device never learns
    which app version it is talking to. A bump cannot gate anything; it can only give an
    older app a reason to reject the whole file."""
    assert SCHEMA_VERSION == "1.0"


class TestTextItemValidation(OpenpilotTestCase):
  @parameterized.expand(["options", "min", "max", "step"], names=["field"])
  def test_text_item_rejects_numeric_fields(self, field):
    """min/max/step/options belong to option and multiple_button. On a text item they are an
    authoring mistake the frontend has no way to act on."""
    assert not _check_text_items_quietly(_text_item_schema(**{field: 1})).success

  def test_plain_text_item_passes(self):
    assert _check_text_items_quietly(_text_item_schema(secret=True, max_length=255)).success

  def test_non_text_items_keep_their_numeric_fields(self):
    """The rule must key on the widget, not on the mere presence of min/max -- otherwise it
    would reject every slider in the schema."""
    data = _text_item_schema(min=1)
    data["panels"][0]["sections"][0]["items"][0]["widget"] = "option"
    assert _check_text_items_quietly(data).success


KOREA_SECTIONS = ("korea_speed_cameras", "korea_speed_bumps", "korea_route_map_data")


def _section_keys(schema: dict[str, Any], panel_id: str, section_id: str) -> list[str]:
  section = _find_section(schema, panel_id, section_id)
  return [item["key"] for item in section.get("items", [])] if section else []


class TestKoreaSectionsOnCruise(OpenpilotTestCase):
  """The app's settings sidebar is hardcoded (sunnylink-frontend src/routes/+layout.svelte),
  so a korea page was never reachable. Its items, and the Korea items that sat in the speed
  limit sub-panel, now live in three cruise sections grouped by what they do. A text item
  the app cannot render shows as an empty row (SchemaItemRenderer.svelte has no branch for
  it) and takes nothing else on the page down, so the keys no longer need a page of their own."""

  def test_there_is_no_korea_panel(self, schema):
    assert _find_panel(schema, "korea") is None

  def test_the_three_sections_sit_between_speed_limits_and_smart_cruise(self, schema):
    ids = [s["id"] for s in _find_panel(schema, "cruise")["sections"]]
    start = ids.index("speed_limits")
    assert ids[start:start + 5] == ["speed_limits", *KOREA_SECTIONS, "smart_cruise"], ids

  def test_each_section_holds_its_items_in_order(self, schema):
    assert _section_keys(schema, "cruise", "korea_speed_cameras") == [
      "KoreaCameraSpeedEnabled", "KoreaCameraSignalEnabled", "KoreaCameraSectionEnabled",
      "KoreaCameraZoneEnabled", "KoreaCameraMobileExclude", "KoreaCameraMargin", "KoreaCameraPassHold",
      "KoreaCameraPassHoldRearOnly", "KoreaCameraSlowdownDistance", "MapSlowdownDecel",
      "KoreaCameraExcludePick", "KoreaCameraExcludeCount", "KoreaCameraExcludeUndo",
      "KoreaMapApiKey"]
    assert _section_keys(schema, "cruise", "korea_speed_bumps") == [
      "KoreaSpeedBumpEnabled", "KoreaSpeedBumpArchSpeed", "KoreaSpeedBumpTrapezoidSpeed"]
    assert _section_keys(schema, "cruise", "korea_route_map_data") == [
      "KoreaExternalNavEnabled", "KoreaRouteCurveEnabled", "KoreaMapAutoDownload"]

  def test_the_speed_limit_sub_panel_keeps_only_speed_limit_settings(self, schema):
    section = _find_section(schema, "cruise", "speed_limits")
    keys = [item["key"] for sub_panel in section["sub_panels"] for item in sub_panel["items"]]
    assert keys == ["SpeedLimitMode", "SpeedLimitPolicy", "MapDataSource", "SpeedLimitOffsetType",
                    "SpeedLimitValueOffset", "SpeedLimitOffsetBelow50", "SpeedLimitOffset60", "SpeedLimitOffset70",
                    "SpeedLimitOffset80", "SpeedLimitOffsetAbove90", "TeslaAutoSpeedLimitAssist", "TeslaAutoSpeedLimitRoadMode",
                    "TeslaAutoSpeedLimitDelay", "TeslaAutoSpeedLimitMax"], keys


class TestHighwayDriveSettings(OpenpilotTestCase):
  """The three settings from the 2026-10-03 highway drives."""

  def test_the_road_limit_mode_offers_always_30_and_under_never(self, schema):
    item = _find_item(schema, "TeslaAutoSpeedLimitRoadMode")
    assert item is not None
    assert item["widget"] == "multiple_button"
    assert [(o["value"], o["label"]) for o in item["options"]] == [(0, "Always"), (1, "30 and Under"), (2, "Never")]

  def test_the_slowdown_strength_spans_0_5_to_1_2(self, schema):
    item = _find_item(schema, "MapSlowdownDecel")
    assert item is not None
    assert (item["widget"], item["min"], item["max"], item["step"]) == ("option", 0.5, 1.2, 0.1)

  def test_route_curves_have_their_own_toggle(self, schema):
    item = _find_item(schema, "KoreaRouteCurveEnabled")
    assert item is not None
    assert item["widget"] == "toggle"


class TestKoreaApiKeyRemote(OpenpilotTestCase):
  def test_api_key_item_shape(self, schema):
    item = _find_item(schema, "KoreaMapApiKey")
    assert item is not None, "KoreaMapApiKey missing from settings_ui schema"
    assert item.get("widget") == "text"
    assert item.get("secret") is True
    assert item.get("max_length") == 255

  def test_api_key_requires_attestation(self, schema):
    """requires_attestation is the only gate on this write. KoreaMapApiKey is deliberately
    left out of SENSITIVE_PARAMS, so nothing device-side asks a second time."""
    item = _find_item(schema, "KoreaMapApiKey")
    assert item is not None
    assert item.get("requires_attestation") is True

  def test_api_keys_require_korea_map_source(self, schema):
    """Both device UIs gate the keys on MapDataSource == korea (speed_limit_settings.py, mici
    toggles.py). The korea page carried that gate on its section; on cruise each item carries
    its own, like every other Korea item."""
    for key in ("KoreaMapApiKey",):
      item = _find_item(schema, key)
      assert item is not None, f"{key} missing from settings_ui schema"
      assert _references_param_equals(item.get("enablement"), "MapDataSource", 1), \
        f"{key} missing MapDataSource == korea (1) gate"


class TestKoreaCameraKindsRemote(OpenpilotTestCase):
  @parameterized.expand(list(CAMERA_KIND_PARAMS.values()), names=["key"])
  def test_kind_toggle_needs_only_the_korea_source(self, schema, key):
    """Not the longitudinal capability: a kind that is off also leaves the speed limit ahead
    sign, which a stock-ACC car shows too. Not offroad-only: it opens no port and touches no
    credential. No onroad cycle: korea_map_data rereads it every tick."""
    item = _find_item(schema, key)
    assert item is not None, f"{key} missing from settings_ui schema"
    assert item.get("widget") == "toggle"
    assert _references_param_equals(item.get("enablement"), "MapDataSource", 1)
    assert not _references_capability_field(item.get("enablement"), "has_longitudinal_control")
    assert "offroad_only" not in _flatten_rule_types(item.get("enablement"))
    assert not item.get("needs_onroad_cycle")

  @parameterized.expand([("KoreaCameraMargin", CAMERA_MARGIN_RANGE), ("KoreaCameraPassHold", CAMERA_PASS_HOLD_RANGE)],
                        names=["key", "bounds"])
  def test_margin_matches_the_backend_range(self, schema, key, bounds):
    """korea_map_data clamps to these ranges; a wider remote range would offer values
    that silently snap back."""
    item = _find_item(schema, key)
    assert item is not None, f"{key} missing from settings_ui schema"
    assert item.get("widget") == "option"
    assert (item.get("min"), item.get("max")) == bounds
    assert item.get("step") == 10
    assert item.get("unit") == "m"

  @parameterized.expand(["KoreaCameraMargin", "KoreaCameraPassHold"], names=["key"])
  def test_margin_needs_a_capability_and_the_korea_source(self, schema, key):
    """Both only move the SmartCruiseControlMap slowdown, which cannot act without
    longitudinal control or ICBM -- the same gate as Speed Bump Slowdown."""
    item = _find_item(schema, key)
    assert item is not None
    assert _references_capability_field(item.get("enablement"), "has_longitudinal_control")
    assert _references_capability_field(item.get("enablement"), "has_icbm")
    assert _references_param_equals(item.get("enablement"), "MapDataSource", 1)

  def test_the_rear_only_choice_is_a_toggle_gated_like_the_pass_hold(self, schema):
    item = _find_item(schema, "KoreaCameraPassHoldRearOnly")
    assert item is not None
    assert item.get("widget") == "toggle"
    assert item.get("enablement") == _find_item(schema, "KoreaCameraPassHold").get("enablement")


class TestKoreaCameraExcludeRemote(OpenpilotTestCase):
  """KoreaCameraExclude from a phone. The app has no text widget, so it picks one of the last cameras the car
  slowed for from a dropdown the device fills when the app fetches the schema (KoreaCameraExcludeOptions,
  which korea_map_data writes), and brings them back with buttons. korea_map_data carries both out and
  sets them back to 0."""

  CAMERAS = [[12, "1. 10-13 17:46 · 30"], [-11, "2. 10-13 17:40 · 50 ✕"]]

  def pick_options(self, schema):
    item = _find_item(schema, "KoreaCameraExcludePick")
    assert item is not None, "KoreaCameraExcludePick missing from settings_ui schema"
    return [(o["value"], o["label"]) for o in item["options"]]

  def test_the_count_is_an_info_row(self, schema):
    item = _find_item(schema, "KoreaCameraExcludeCount")
    assert item is not None
    assert item["widget"] == "info"

  def test_the_pick_is_a_dropdown_with_nothing_before_a_drive(self, schema):
    item = _find_item(schema, "KoreaCameraExcludePick")
    assert item is not None
    assert item["widget"] == "option"
    assert "min" not in item and "max" not in item  # with them the app draws a stepper, not a dropdown
    assert self.pick_options(schema) == [(0, "-")]

  def test_the_dropdown_lists_the_cameras_korea_map_data_wrote(self):
    import jsonschema
    Params().put("KoreaCameraExcludeOptions", json.dumps(self.CAMERAS, ensure_ascii=False), block=True)
    assert self.pick_options(generate_schema()) == [(0, "-"), *map(tuple, self.CAMERAS)]
    with open(SCHEMA_VALIDATOR_PATH) as f:
      jsonschema.validate(instance=_load_definition(), schema=json.load(f))  # settings_ui.json plus the cameras
    assert self.pick_options(generate_schema()) == [(0, "-"), *map(tuple, self.CAMERAS)]  # not twice

  def test_an_unreadable_list_leaves_the_dropdown_empty_and_the_schema_whole(self):
    """No schema, no sunnylink settings page at all."""
    for raw in ("nope", "null", "[[1]]", '[["a", "b"]]'):
      Params().put("KoreaCameraExcludeOptions", raw, block=True)
      assert self.pick_options(generate_schema()) == [(0, "-")], raw

  def test_the_buttons_bring_back_the_last_or_all(self, schema):
    undo = _find_item(schema, "KoreaCameraExcludeUndo")
    assert undo is not None
    assert undo["widget"] == "multiple_button"
    assert [(o["value"], o["label"]) for o in undo["options"]] == [(0, "-"), (1, "Last"), (2, "All")]

  def test_the_pick_and_the_buttons_grey_out_while_engaged(self, schema):
    """sunnylinkd.saveParams drops every write while engaged, so a live pick would do nothing."""
    for key in ("KoreaCameraExcludePick", "KoreaCameraExcludeUndo"):
      assert "not_engaged" in _flatten_rule_types(_find_item(schema, key).get("enablement")), key

  @parameterized.expand(["KoreaCameraExcludePick", "KoreaCameraExcludeCount", "KoreaCameraExcludeUndo"], names=["key"])
  def test_each_row_needs_only_the_korea_source(self, schema, key):
    """Like the kind toggles: an excluded camera leaves the speed limit ahead sign too, so no
    longitudinal gate. korea_map_data reads the pick and the buttons every tick, offroad too, so no cycle."""
    item = _find_item(schema, key)
    assert item is not None, f"{key} missing from settings_ui schema"
    assert _references_param_equals(item.get("enablement"), "MapDataSource", 1)
    assert not _references_capability_field(item.get("enablement"), "has_longitudinal_control")
    assert "offroad_only" not in _flatten_rule_types(item.get("enablement"))
    assert not item.get("needs_onroad_cycle")


class TestLongitudinalCostSplit(OpenpilotTestCase):
  def test_the_cost_split_widgets_are_present(self, schema):
    for key in ("LeadEquivFactor", "LeadVelocityCost"):
      item = _find_item(schema, key)
      assert item is not None, f"{key} missing from settings_ui schema"
      assert item.get("widget") == "option"

  def test_the_cost_split_widgets_reach_the_neutral_defaults(self, schema):
    """Neutral is the factor's ceiling and the weight's floor. A range that excluded either
    would leave stock behavior unreachable from the UI."""
    factor = _find_item(schema, "LeadEquivFactor")
    assert factor is not None
    assert factor.get("min") == LEAD_EQUIV_FACTOR_MIN and factor.get("max") == LEAD_EQUIV_FACTOR_MAX

    cost = _find_item(schema, "LeadVelocityCost")
    assert cost is not None
    assert cost.get("min") == LEAD_VELOCITY_COST_MIN and cost.get("max") == LEAD_VELOCITY_COST_MAX

  def test_the_widgets_live_on_the_developer_page(self, schema):
    """Cost-function coefficients, not a user setting: a wrong value changes longitudinal
    behavior at once, so they do not belong on the cruise page next to Stop Distance."""
    section = _find_section(schema, "developer", "longitudinal_tuning")
    assert section is not None, "longitudinal_tuning section missing from the developer panel"
    assert {item["key"] for item in section.get("items", [])} == {"LeadEquivFactor", "LeadVelocityCost"}
