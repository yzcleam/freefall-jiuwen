"""Key and chord translation between Freefall grammar and openJiuwen SDK.

Key semantic differences handled explicitly:
- Freefall uses macOS-style names: ``delete`` means BackSpace, ``forwarddelete``
  means Delete, and modifiers are ``cmd``, ``control``, ``option``, ``shift``.
- openJiuwen's ``normalize_key`` uses X11/cross-platform names: ``BackSpace``,
  ``Delete``, ``Return``, ``Page_Up``, ``Page_Down``, and modifiers ``super``,
  ``ctrl``, ``alt``, ``shift``.
"""

from __future__ import annotations

from collections.abc import Sequence

_MODIFIER_MAP: dict[str, str] = {
    "cmd": "super",
    "rightcmd": "super",
    "command": "super",
    "meta": "super",
    "super": "super",
    "win": "super",
    "rightwin": "super",
    "windows": "super",
    "control": "ctrl",
    "rightcontrol": "ctrl",
    "ctrl": "ctrl",
    "rightctrl": "ctrl",
    "ctl": "ctrl",
    "option": "alt",
    "rightoption": "alt",
    "alt": "alt",
    "rightalt": "alt",
    "opt": "alt",
    "shift": "shift",
    "rightshift": "shift",
}

_NAMED_KEY_MAP: dict[str, str] = {
    "return": "Return",
    "enter": "Return",
    "ret": "Return",
    "tab": "Tab",
    "escape": "Escape",
    "esc": "Escape",
    # Critical semantic difference: Freefall's `delete` is BackSpace!
    "delete": "BackSpace",
    "backspace": "BackSpace",
    "bksp": "BackSpace",
    "forwarddelete": "Delete",
    "del": "Delete",
    "space": "space",
    "spacebar": "space",
    "left": "Left",
    "arrowleft": "Left",
    "right": "Right",
    "arrowright": "Right",
    "up": "Up",
    "arrowup": "Up",
    "down": "Down",
    "arrowdown": "Down",
    "home": "Home",
    "end": "End",
    "pageup": "Page_Up",
    "page_up": "Page_Up",
    "pgup": "Page_Up",
    "pagedown": "Page_Down",
    "page_down": "Page_Down",
    "pgdn": "Page_Down",
    "insert": "Insert",
    "ins": "Insert",
    "minus": "-",
    "equal": "=",
    "equals": "=",
    "plus": "+",
    "comma": ",",
    "period": ".",
    "slash": "/",
    "backslash": "\\",
    "semicolon": ";",
    "quote": "'",
    "backtick": "`",
    "grave": "`",
    **{f"f{i}": f"F{i}" for i in range(1, 25)},
}

_MODIFIER_ORDER = ("ctrl", "alt", "shift", "super")


def translate_key(name: str, *, platform: str = "linux") -> str:
    """Translate one Freefall key token into an openJiuwen key token."""
    raw = name.strip()
    if not raw:
        raise ValueError("empty key name")
    low = raw.lower()
    if low in _MODIFIER_MAP:
        return _MODIFIER_MAP[low]
    if low in _NAMED_KEY_MAP:
        mapped = _NAMED_KEY_MAP[low]
        # F13..F24 and Insert are Windows-only in openJiuwen's validator.
        if platform != "windows" and mapped in {"Insert", *(f"F{i}" for i in range(13, 25))}:
            raise ValueError(f"key {name!r} is only supported on windows")
        return mapped
    if len(raw) == 1:
        ch = raw.lower() if raw.isalpha() else raw
        if ch.isalnum() or ch in "-=[]\\;',./`+?":
            return ch
    raise ValueError(f"unsupported Freefall key: {name!r}")


def translate_combo(keys: Sequence[str], *, platform: str = "linux") -> str:
    """Translate a Freefall key chord (e.g. ['cmd', 'shift', 't']) to openJiuwen syntax.

    Produces a canonical chord like ``super+shift+t`` or ``ctrl+a`` accepted by
    ``computer_use.protocol.validation.normalize_key``.
    """
    if not keys:
        raise ValueError("empty key combo")

    modifiers: list[str] = []
    regular: list[str] = []

    for token in keys:
        translated = translate_key(token, platform=platform)
        if translated in _MODIFIER_ORDER:
            if translated not in modifiers:
                modifiers.append(translated)
        else:
            regular.append(translated)

    if len(regular) > 1:
        raise ValueError(f"key combo has multiple non-modifier keys: {list(keys)!r}")

    ordered_mods = [m for m in _MODIFIER_ORDER if m in modifiers]
    if not regular:
        if len(ordered_mods) == 1:
            return ordered_mods[0]
        raise ValueError(f"modifier-only combo unsupported by openJiuwen: {list(keys)!r}")

    main_key = regular[0]
    if main_key == "+":
        # openJiuwen handles trailing '++' for '+' key on macOS/Windows, or shift+= on Linux.
        if platform == "linux":
            if "shift" not in ordered_mods:
                ordered_mods = [m for m in _MODIFIER_ORDER if m in (*ordered_mods, "shift")]
            main_key = "="
        elif ordered_mods:
            return "+".join(ordered_mods) + "++"
        else:
            return "+"

    return "+".join((*ordered_mods, main_key))
