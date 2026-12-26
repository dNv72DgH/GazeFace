"""Long-press mode of the left / middle / right click gestures.

User request 2026-12-20 ("左中右クリック 機能オプション 長押しモード"):
while the click gesture is held, the function it will run steps through a
list every `interval_ms`; its name is shown beside the pointer (after the
last one it starts again from the first). Letting go runs the function
shown. Function 1 is always the click itself; functions 2-20 are a drag,
a key macro, or any function a gesture can be bound to, in the user's
order.

First click ("first"):
  * "press" (default, as before): the click is sent on the press, then
    the stepping starts; letting go on function 1 sends nothing more.
  * "release": nothing is sent on the press; letting go on function 1
    clicks.

Settings (profile config, CONFIG_KEY): {button: {"on": bool,
"interval_ms": int, "first": "press" | "release", "devices": bool (real
mouse buttons too, src/device_clicks.py), "funcs": [spec, ...]}}
with a spec one of
  {"type": "action", "action": "<mouse action id>"}
  {"type": "drag", "button": "left" | "middle" | "right"}
  {"type": "macro", "title": str, "steps": [<launcher macro steps>]}
Off by default. The Keybinder runs it (mouse_action; for an external
switch switch_action / switch_tick, with the same settings).
"""

from src.config_manager import ConfigManager

CONFIG_KEY = "click_longpress"
BUTTONS = ("left", "middle", "right")
INTERVAL_DEFAULT_MS = 1000
INTERVAL_MIN_MS = 300
INTERVAL_MAX_MS = 5000
MAX_FUNCS = 20              # including function 1 (the click)
DRAG_LABELS = {"left": "Drag left", "middle": "Drag middle",
               "right": "Drag right"}
CLICK_LABELS = {"left": "Mouse left click", "middle": "Mouse middle click",
                "right": "Mouse right click"}


def settings(button, cfg=None) -> dict:
    """This click's long-press settings, filled with the defaults."""
    if cfg is None:
        cfg = ConfigManager().config
    raw = ((cfg or {}).get(CONFIG_KEY, {}) or {}).get(button, {}) or {}
    try:
        ms = int(raw.get("interval_ms", INTERVAL_DEFAULT_MS))
    except (TypeError, ValueError):
        ms = INTERVAL_DEFAULT_MS
    funcs = [f for f in (raw.get("funcs") or []) if isinstance(f, dict)]
    # Never on the sign-in screen / a UAC prompt: the functions can start
    # programs (src/lite_mode.py). Plain clicks there.
    from src import lite_mode
    return {
        "on": bool(raw.get("on", False)) and not lite_mode.ACTIVE,
        "interval_ms": max(INTERVAL_MIN_MS, min(INTERVAL_MAX_MS, ms)),
        "first": "release" if raw.get("first") == "release" else "press",
        "devices": bool(raw.get("devices", False)),
        "funcs": funcs[:MAX_FUNCS - 1],
    }


def save(button, **changes) -> None:
    """Store changed fields of this click's long-press settings."""
    cfg = ConfigManager().config
    allm = dict((cfg or {}).get(CONFIG_KEY, {}) or {})
    cur = dict(allm.get(button, {}) or {})
    cur.update(changes)
    allm[button] = cur
    ConfigManager().set_temp_config(CONFIG_KEY, allm)
    ConfigManager().apply_config()


def action_label(action_id):
    """The source (untranslated) name of a mouse action id."""
    import src.shape_list as shape_list
    for label, v in shape_list.available_actions.items():
        if v[1] == action_id:
            return label
    return action_id


def func_name(spec) -> str:
    """Translated display name of a function spec."""
    from src.i18n import t
    kind = spec.get("type")
    if kind == "action":
        return t(action_label(spec.get("action", "")))
    if kind == "drag":
        return t(DRAG_LABELS.get(spec.get("button"), "Drag left"))
    if kind == "macro":
        return str(spec.get("title") or "").strip() or t("Key macro")
    return "?"


def click_name(button) -> str:
    from src.i18n import t
    return t(CLICK_LABELS.get(button, "Mouse left click"))
