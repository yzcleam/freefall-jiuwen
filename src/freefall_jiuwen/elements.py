"""openJiuwen Observation -> Freefall `ax.elements` bridge & stale-target guard.

Responsibilities:
1. Convert openJiuwen structured accessibility / visual OCR elements into Freefall's
   strict `ax.elements` schema (max 150 elements, floating layers first, password
   fields strictly excluded).
2. Deduplicate unchanged UI trees via deterministic fingerprinting so the adapter
   emits compact `{table, frame_seq, frame, unchanged: true}` updates.
3. Verify element freshness immediately before acting (`verify_fresh`) and return
   standard Freefall errors (`stale_target`, `element_disabled`, `off_target_element`)
   so Freefall Brain immediately flushes remaining commands in the turn and replans.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Iterable

from .frames import FramePacket, RedactRect

MAX_ELEMENTS = 150
LAYERS = ("menu", "popover", "sheet", "dialog")

# Roles treated as sensitive/secure: NEVER sent to Freefall Brain in `ax.elements`,
# and automatically exported as `RedactRect`s to black out on the screenshot.
SECURE_ROLE_KEYWORDS = (
    "securetextfield",
    "password",
    "secret",
    "passcode",
)

ACTIONABLE_ROLES = frozenset(
    {
        "button",
        "checkbox",
        "radiobutton",
        "menuitem",
        "menubutton",
        "popupbutton",
        "link",
        "tab",
        "textfield",
        "textarea",
        "searchfield",
        "combobox",
        "field",
        "edit",
        "slider",
        "cell",
        "row",
        "togglebutton",
        "switch",
        "listitem",
        "treeitem",
    }
)


@dataclass(frozen=True)
class ElementSnapshot:
    """Normalized UI control extracted from openJiuwen (AX tree or VisualIndex OCR)."""

    role: str
    x: int  # source screenshot pixels
    y: int
    w: int
    h: int
    title: str | None = None
    label: str | None = None
    placeholder: str | None = None
    identifier: str | None = None
    value: str | None = None
    help_text: str | None = None
    ancestor: str | None = None
    dialog: str | None = None
    layer: str | None = None
    enabled: bool = True
    secure: bool = False
    jiuwen_ref: int | None = None
    visual_ref: int | None = None

    @property
    def is_secure(self) -> bool:
        if self.secure:
            return True
        low_role = self.role.lower().replace(" ", "").replace("_", "")
        if any(k in low_role for k in SECURE_ROLE_KEYWORDS):
            return True
        for text in (self.title, self.label, self.placeholder, self.identifier):
            if text and "password" in text.lower():
                return True
        return False

    @property
    def canonical_role(self) -> str:
        r = self.role.strip()
        if r.startswith("AX"):
            return r
        low = r.lower().replace(" ", "").replace("_", "")
        role_map = {
            "button": "AXButton",
            "pushbutton": "AXButton",
            "checkbox": "AXCheckBox",
            "radiobutton": "AXRadioButton",
            "menuitem": "AXMenuItem",
            "menubutton": "AXMenuButton",
            "popupbutton": "AXPopUpButton",
            "link": "AXLink",
            "hyperlink": "AXLink",
            "tab": "AXTab",
            "tabitem": "AXTab",
            "textfield": "AXTextField",
            "edit": "AXTextField",
            "field": "AXTextField",
            "entry": "AXTextField",
            "textarea": "AXTextArea",
            "document": "AXTextArea",
            "searchfield": "AXSearchField",
            "combobox": "AXComboBox",
            "slider": "AXSlider",
            "cell": "AXCell",
            "row": "AXRow",
        }
        return role_map.get(low, r or "element")

    @property
    def primary_name(self) -> str:
        for val in (self.title, self.label, self.placeholder, self.help_text, self.identifier):
            if val and val.strip():
                return val.strip()
        return ""

    @property
    def center_source(self) -> tuple[float, float]:
        return (self.x + self.w / 2.0, self.y + self.h / 2.0)

    def identity_key(self) -> tuple[str, str, str]:
        return (self.canonical_role.lower(), self.primary_name.lower(), (self.identifier or "").lower())


@dataclass(frozen=True)
class ElementBinding:
    """Client-side binding for one numbered `#N` element in a published Freefall table."""

    table_id: str
    n: int
    snapshot: ElementSnapshot
    frame_rect: tuple[int, int, int, int]  # (x, y, w, h) in Freefall JPEG frame pixels


class ElementBridge:
    """Translates openJiuwen elements into Freefall `ax.elements` tables and checks freshness."""

    def __init__(self, *, position_tolerance_px: float = 24.0, max_elements: int = MAX_ELEMENTS) -> None:
        self.position_tolerance_px = position_tolerance_px
        self.max_elements = min(MAX_ELEMENTS, max(1, max_elements))
        self._table_counter = 0
        self._last_fingerprint: str | None = None
        self._last_table_id: str | None = None
        self._last_frame_size: tuple[int, int] | None = None
        self._tables: dict[str, dict[int, ElementBinding]] = {}
        self._max_tables_kept = 4

    @property
    def latest_table_id(self) -> str | None:
        return self._last_table_id

    def extract_redact_rects(self, snapshots: Iterable[ElementSnapshot]) -> list[RedactRect]:
        """Return source-pixel redaction boxes for every secure/password element."""
        rects: list[RedactRect] = []
        for snap in snapshots:
            if snap.is_secure and snap.w > 0 and snap.h > 0:
                rects.append(RedactRect(snap.x, snap.y, snap.w, snap.h, reason="secure_field"))
        return rects

    def build_table_payload(
        self,
        snapshots: Iterable[ElementSnapshot],
        frame: FramePacket,
    ) -> tuple[dict[str, Any], bool]:
        """Build a Freefall `ax.elements` payload for ``frame``.

        Returns ``(payload, changed)`` where ``changed=False`` means an
        `unchanged: true` delta envelope was produced.
        """
        filtered: list[ElementSnapshot] = []
        for snap in snapshots:
            if snap.is_secure:
                continue  # Protocol rule: secure fields are NEVER listed.
            if snap.w <= 0 or snap.h <= 0:
                continue
            filtered.append(snap)

        # Sort floating layers first, then actionable enabled controls, preserving reading order.
        def _sort_key(s: ElementSnapshot) -> tuple[int, int, int, int, int]:
            layer_rank = 0 if s.layer in LAYERS else 1
            role_low = s.canonical_role.removeprefix("AX").lower()
            actionable_rank = 0 if role_low in ACTIONABLE_ROLES else 1
            enabled_rank = 0 if s.enabled else 1
            return (layer_rank, actionable_rank, enabled_rank, s.y, s.x)

        filtered.sort(key=_sort_key)

        wire_elements: list[dict[str, Any]] = []
        bindings: dict[int, ElementBinding] = {}
        truncated = False

        for snap in filtered:
            fx, fy, fw, fh = frame.source_to_frame_rect(snap.x, snap.y, snap.w, snap.h)
            cx = fx + fw // 2
            cy = fy + fh // 2
            if not (0 <= cx < frame.width and 0 <= cy < frame.height):
                continue
            if len(wire_elements) >= self.max_elements:
                truncated = True
                break
            n = len(wire_elements) + 1
            el: dict[str, Any] = {
                "n": n,
                "role": snap.canonical_role[:64],
                "x": fx,
                "y": fy,
                "w": fw,
                "h": fh,
            }
            if snap.title:
                el["title"] = _clean_wire_text(snap.title)
            if snap.label:
                el["label"] = _clean_wire_text(snap.label)
            if snap.placeholder:
                el["placeholder"] = _clean_wire_text(snap.placeholder)
            if snap.identifier:
                el["id"] = _clean_wire_text(snap.identifier)
            if snap.value:
                el["value"] = _clean_wire_text(snap.value)
            if snap.help_text:
                el["help"] = _clean_wire_text(snap.help_text)
            if snap.ancestor:
                el["ancestor"] = _clean_wire_text(snap.ancestor)
            if snap.dialog:
                el["dialog"] = _clean_wire_text(snap.dialog)
            if snap.layer in LAYERS:
                el["layer"] = snap.layer
            if not snap.enabled:
                el["enabled"] = False
            wire_elements.append(el)
            bindings[n] = ElementBinding(
                table_id="",  # filled once table_id is determined
                n=n,
                snapshot=snap,
                frame_rect=(fx, fy, fw, fh),
            )

        fingerprint = hashlib.sha256(
            json.dumps(wire_elements, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        if (
            self._last_table_id is not None
            and self._last_fingerprint == fingerprint
            and self._last_frame_size == (frame.width, frame.height)
        ):
            return (
                {
                    "table": self._last_table_id,
                    "frame_seq": frame.seq,
                    "frame": [frame.width, frame.height],
                    "unchanged": True,
                },
                False,
            )

        self._table_counter += 1
        table_id = f"t{self._table_counter}"
        final_bindings = {
            n: ElementBinding(table_id=table_id, n=n, snapshot=b.snapshot, frame_rect=b.frame_rect)
            for n, b in bindings.items()
        }
        self._tables[table_id] = final_bindings
        while len(self._tables) > self._max_tables_kept:
            oldest = next(iter(self._tables))
            self._tables.pop(oldest, None)

        self._last_table_id = table_id
        self._last_fingerprint = fingerprint
        self._last_frame_size = (frame.width, frame.height)

        payload: dict[str, Any] = {
            "table": table_id,
            "frame_seq": frame.seq,
            "frame": [frame.width, frame.height],
            "elements": wire_elements,
        }
        if truncated:
            payload["truncated"] = True
        return payload, True

    def build_ax_result(
        self,
        *,
        query_id: str,
        app_name: str | None,
        snapshots: Iterable[ElementSnapshot],
        frame: FramePacket | None,
    ) -> dict[str, Any]:
        """Build a Freefall `ax.result` response for an incoming `ax.query`."""
        elements: list[dict[str, Any]] = []
        for idx, snap in enumerate(snapshots, start=1):
            if snap.is_secure or snap.w <= 0 or snap.h <= 0:
                continue
            if frame is not None:
                fx, fy, fw, fh = frame.source_to_frame_rect(snap.x, snap.y, snap.w, snap.h)
            else:
                fx, fy, fw, fh = snap.x, snap.y, snap.w, snap.h
            item: dict[str, Any] = {
                "n": idx,
                "role": snap.canonical_role[:64],
                "x": fx,
                "y": fy,
                "w": fw,
                "h": fh,
            }
            if snap.title:
                item["title"] = _clean_wire_text(snap.title)
            if snap.label:
                item["label"] = _clean_wire_text(snap.label)
            if not snap.enabled:
                item["enabled"] = False
            elements.append(item)
            if len(elements) >= self.max_elements:
                break
        res: dict[str, Any] = {
            "query_id": query_id,
            "app": app_name,
            "elements": elements,
        }
        if frame is not None:
            res["frame"] = [frame.width, frame.height]
        return res

    def resolve_binding(self, table_id: str, n: int) -> ElementBinding | None:
        table = self._tables.get(table_id)
        return table.get(n) if table is not None else None

    def verify_fresh(
        self,
        table_id: str,
        n: int,
        live_snapshots: Iterable[ElementSnapshot],
    ) -> tuple[ElementBinding | None, str | None]:
        """Re-check `#N` against live UI elements right before acting.

        Returns ``(binding, None)`` when safe to act, or ``(None, error_code)``
        where ``error_code`` is a standard Freefall client error:
        - ``stale_target``: table expired, element vanished, role/title changed, or moved
        - ``element_disabled``: element became disabled
        """
        binding = self.resolve_binding(table_id, n)
        if binding is None:
            return None, "stale_target"

        expected = binding.snapshot
        live_list = [s for s in live_snapshots if not s.is_secure]
        if not live_list:
            return None, "stale_target"

        # Match by openJiuwen ref first if present, otherwise by (role, name, id) + nearest center.
        match: ElementSnapshot | None = None
        if expected.jiuwen_ref is not None:
            for cand in live_list:
                if cand.jiuwen_ref == expected.jiuwen_ref:
                    match = cand
                    break

        if match is None:
            exp_key = expected.identity_key()
            ex, ey = expected.center_source
            best_dist = float("inf")
            for cand in live_list:
                if cand.identity_key() != exp_key:
                    continue
                cx, cy = cand.center_source
                dist = ((cx - ex) ** 2 + (cy - ey) ** 2) ** 0.5
                if dist < best_dist:
                    best_dist = dist
                    match = cand

        if match is None:
            return None, "stale_target"

        # Role / primary name drift check (Freefall protocol invariant).
        if match.canonical_role != expected.canonical_role:
            return None, "stale_target"
        if expected.primary_name and match.primary_name != expected.primary_name:
            return None, "stale_target"

        # Center drift check.
        ex, ey = expected.center_source
        cx, cy = match.center_source
        if ((cx - ex) ** 2 + (cy - ey) ** 2) ** 0.5 > self.position_tolerance_px:
            return None, "stale_target"

        if not match.enabled:
            return None, "element_disabled"

        return (
            ElementBinding(
                table_id=table_id,
                n=n,
                snapshot=match,
                frame_rect=binding.frame_rect,
            ),
            None,
        )


_TREE_LINE_RE = re.compile(
    r"^\s*\[(?P<ref>\d+)\]\s+"
    r'(?P<role>[A-Za-z0-9_-]+(?:\s+(?![("])[A-Za-z0-9_-]+)*)'
    r'(?:\s+"(?P<title>[^"]*)")?'
    r"(?:[^\n]*?\((?P<x>-?\d+),\s*(?P<y>-?\d+),\s*(?P<w>\d+),\s*(?P<h>\d+)\))?"
)


def extract_elements_from_observation(observation: Any) -> list[ElementSnapshot]:
    """Best-effort extractor from an openJiuwen ``Observation`` object.

    Extraction priority:
    1. Structured openJiuwen ``LazyObservation._document`` / ``DisplayTree`` node views.
    2. openJiuwen ``Observation.visual`` (``VisualIndex`` OCR regions).
    3. Rendered ``Observation.text`` fallback parser.
    """
    elements: list[ElementSnapshot] = []

    # 1. Try structured DisplayTree nodes from openJiuwen LazyObservation.
    doc = getattr(observation, "_document", None)
    parts = getattr(doc, "parts", None) if doc is not None else None
    if parts:
        for part in parts:
            prepared = getattr(part, "prepared", None)
            snapshot = getattr(prepared, "snapshot", None) if prepared is not None else None
            capture = getattr(snapshot, "capture", None) if snapshot is not None else None
            refs = getattr(snapshot, "refs", None) if snapshot is not None else None
            if capture is not None and isinstance(refs, dict):
                for ref_key, token in refs.items():
                    try:
                        node = capture.node_view(token, None)
                    except Exception:
                        continue
                    if not isinstance(node, dict):
                        continue
                    snap = _node_dict_to_snapshot(node, ref_key)
                    if snap is not None:
                        elements.append(snap)

    # 2. Merge openJiuwen VisualIndex OCR regions (great for canvas/custom UI).
    visual = getattr(observation, "visual", None)
    visual_items = getattr(visual, "elements", None) if visual is not None else None
    if visual_items:
        for item in visual_items:
            rect = getattr(item, "rect", None)
            if not rect or len(rect) != 4:
                continue
            x, y, w, h = (round(float(v)) for v in rect)
            if w <= 0 or h <= 0:
                continue
            elements.append(
                ElementSnapshot(
                    role="AXStaticText",
                    title=str(getattr(item, "label", "") or "") or None,
                    x=x,
                    y=y,
                    w=w,
                    h=h,
                    visual_ref=int(getattr(item, "ref", 0)) or None,
                )
            )

    # 3. Fallback: parse textual observation lines if structured extraction yielded nothing.
    if not elements:
        text = getattr(observation, "text", None)
        if isinstance(text, str) and text.strip():
            for line in text.splitlines():
                m = _TREE_LINE_RE.match(line)
                if not m or m.group("x") is None:
                    continue
                ref = int(m.group("ref"))
                role = m.group("role").strip()
                title = m.group("title")
                x, y, w, h = int(m.group("x")), int(m.group("y")), int(m.group("w")), int(m.group("h"))
                if w <= 0 or h <= 0:
                    continue
                elements.append(
                    ElementSnapshot(
                        role=role,
                        title=title,
                        x=x,
                        y=y,
                        w=w,
                        h=h,
                        enabled="disabled" not in line.lower(),
                        jiuwen_ref=ref,
                    )
                )

    return elements


def _node_dict_to_snapshot(node: dict[str, Any], ref_key: Any) -> ElementSnapshot | None:
    geom = node.get("geometry") if isinstance(node.get("geometry"), dict) else {}
    bounds = geom.get("bounds") or geom.get("client") or node.get("bounds")
    if not (isinstance(bounds, (list, tuple)) and len(bounds) == 4):
        return None
    try:
        x, y, w, h = (round(float(v)) for v in bounds)
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None

    role = str(node.get("role") or node.get("type") or "element")
    title = _opt_str(node.get("name") or node.get("title"))
    label = _opt_str(node.get("description") or node.get("label"))
    placeholder = _opt_str(node.get("placeholder"))
    identifier = _opt_str(node.get("identifier") or node.get("automationId"))
    value = _opt_str(node.get("value"))
    help_text = _opt_str(node.get("help"))
    states = node.get("states") if isinstance(node.get("states"), dict) else {}
    enabled = states.get("enabled", node.get("enabled", True)) is not False
    secure = bool(states.get("protected") or states.get("password") or node.get("isPassword"))
    layer = _opt_str(node.get("layer"))
    if layer not in LAYERS:
        layer = None

    try:
        ref_int = int(ref_key)
    except (TypeError, ValueError):
        ref_int = None

    return ElementSnapshot(
        role=role,
        x=x,
        y=y,
        w=w,
        h=h,
        title=title,
        label=label,
        placeholder=placeholder,
        identifier=identifier,
        value=None if secure else value,
        help_text=help_text,
        layer=layer,
        enabled=enabled,
        secure=secure,
        jiuwen_ref=ref_int,
    )


def _opt_str(val: Any) -> str | None:
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None


def _clean_wire_text(val: str) -> str:
    return " ".join(val.split())[:200]
