"""The three buttons for the SIM's monthly data limit. sunnypilot/system/cellular_limit.py reads what they write."""
import re
from collections.abc import Callable

import raylib_nb as rl

from openpilot.selfdrive.ui.mici.widgets.button import BigButton
from openpilot.selfdrive.ui.mici.widgets.dialog import BigInputDialog
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.sunnypilot.system.cellular_limit import GB
from openpilot.system.ui.lib.application import gui_app

REFRESH_S = 1.


def parse_gb(text: str) -> float | None:
  return float(text) if re.fullmatch(r"\d{1,4}(\.\d{1,3})?", text) else None


class NumberButton(BigButton):
  """Shows a number. A tap opens the keyboard, which only confirms a text that parse() takes."""

  def __init__(self, text: str, hint: str, shown: Callable[[], str], prefill: Callable[[], str],
               parse: Callable[[str], float | None], save: Callable[[float], None], description: str):
    super().__init__(text, shown(), description=description)
    self._shown = shown
    self._refreshed_t = rl.get_time()

    def confirm(typed: str):
      if (number := parse(typed)) is not None:
        save(number)

    self.set_click_callback(lambda: gui_app.push_widget(BigInputDialog(
      hint, prefill(), minimum_length=0, text_validator=lambda typed: parse(typed) is not None, confirm_callback=confirm)))

  def _update_state(self):
    super()._update_state()
    if rl.get_time() - self._refreshed_t >= REFRESH_S:
      self._refreshed_t = rl.get_time()
      self.set_value(self._shown())


def data_limit_buttons() -> list[NumberButton]:
  params = ui_state.params

  def limit() -> float:
    return params.get("CellularDataLimit", return_default=True)

  def reset_day() -> int:
    return params.get("CellularDataResetDay", return_default=True)

  def used() -> float:
    typed = params.get("CellularDataUsageEdit")
    return typed if typed is not None else (params.get("CellularDataUsage") or {}).get("used", 0) / GB

  return [
    NumberButton("data limit", "GB a month, 0 = off",
                 shown=lambda: f"{limit():g} GB" if limit() else "off",
                 prefill=lambda: f"{limit():g}" if limit() else "",
                 parse=lambda t: parse_gb(t) if t else 0.,
                 save=lambda gb: params.put("CellularDataLimit", gb),
                 description="Cut the hotspot's internet until the next reset day once it and the device have used this much. The device stays online."),
    NumberButton("data used", "GB used, 0 = start over",
                 shown=lambda: f"{used():.1f}" + (f" / {limit():g} GB" if limit() else " GB"),
                 prefill=lambda: "",
                 parse=parse_gb,
                 save=lambda gb: params.put("CellularDataUsageEdit", gb),
                 description="What the SIM has carried since the reset day. Tap to correct it to your carrier's number."),
    NumberButton("data reset day", "day of the month, 1 to 31",
                 shown=lambda: str(reset_day()),
                 prefill=lambda: str(reset_day()),
                 parse=lambda t: int(t) if re.fullmatch(r"0?[1-9]|[12]\d|3[01]", t) else None,
                 save=lambda day: params.put("CellularDataResetDay", day),
                 description="Data used goes back to 0 on this day of each month, Korean time."),
  ]
