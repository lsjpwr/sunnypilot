"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import base64
import gzip
import json
import re

from openpilot.common.params import Params
from openpilot.common.test import OpenpilotTestCase
from openpilot.sunnypilot.sunnylink.athena.sunnylinkd import getParamsMetadata
from openpilot.sunnypilot.sunnylink.tools.generate_settings_schema import KOREAN_PATH, _map_text, generate_schema


def sent_cruise_label() -> str:
  schema = json.loads(gzip.decompress(base64.b64decode(getParamsMetadata())))
  return next(panel["label"] for panel in schema["panels"] if panel["id"] == "cruise")


class TestSettingsKorean(OpenpilotTestCase):
  def test_the_app_gets_korean_unless_english_is_picked(self):
    assert sent_cruise_label() == "크루즈"
    Params().put("SunnylinkLanguage", 1, block=True)
    assert sent_cruise_label() == "Cruise"

  def test_every_text_has_korean_and_no_korean_is_left_over(self):
    """The keys are the English texts, so a text that is added or reworded shows in English until it gets its Korean."""
    texts: set[str] = set()
    _map_text(generate_schema(), lambda text: texts.add(text) or text)
    with open(KOREAN_PATH, encoding="utf-8") as f:
      korean = json.load(f)
    missing = {text for text in texts - korean.keys() if re.search("[A-Za-z]{2}", text)}  # "50-69" and "m" need none
    assert not missing, f"no Korean in settings_ui_ko.json: {sorted(missing)}"
    assert not korean.keys() - texts, f"settings_ui_ko.json translates texts the app no longer has: {sorted(korean.keys() - texts)}"
