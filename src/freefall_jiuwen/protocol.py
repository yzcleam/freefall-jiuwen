"""Strict Freefall v1 client-brain WebSocket protocol builders and parsers.

Every envelope emitted by this module conforms to
``third_party/freefall/protocol/freefall-protocol.v1.json`` (additionalProperties: false).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import struct
import uuid
from typing import Any

# 13-byte big-endian media header: uint8 kind, float64 ts, uint32 seq.
MEDIA_HEADER = struct.Struct(">BdI")
MEDIA_KIND_SCREEN = 1
MEDIA_KIND_AUDIO_IN = 2
MEDIA_KIND_VOICE_OUT = 3

OWNER_APP_ROLE = b"freefall owner app\n"
OWNER_BRAIN_ROLE = b"freefall owner brain\n"

VALID_MODES = frozenset({"dry-run", "background", "drive", "guide"})
VALID_PLATFORMS = frozenset({"macos", "windows", "linux"})


def make_envelope(
    event_type: str,
    data: dict[str, Any],
    *,
    session: str | None = None,
    ts: float | None = None,
    event_id: str | None = None,
) -> dict[str, Any]:
    """Build a Freefall v1 JSON envelope."""
    env: dict[str, Any] = {
        "type": event_type,
        "id": event_id or f"cli_{uuid.uuid4().hex}",
        "data": data,
    }
    if session is not None:
        env["session"] = session
    if ts is not None:
        env["ts"] = float(ts)
    return env


def encode_envelope(
    event_type: str,
    data: dict[str, Any],
    *,
    session: str | None = None,
    ts: float | None = None,
    event_id: str | None = None,
) -> str:
    """Serialize a Freefall v1 JSON envelope with strict finite numbers."""
    return json.dumps(
        make_envelope(event_type, data, session=session, ts=ts, event_id=event_id),
        allow_nan=False,
        separators=(",", ":"),
    )


def decode_envelope(raw: str) -> dict[str, Any]:
    """Parse an incoming JSON text frame from the Freefall Brain."""
    parsed = json.loads(raw)
    if not isinstance(parsed, dict) or "type" not in parsed or not isinstance(parsed.get("data"), dict):
        raise ValueError("malformed Freefall envelope")
    return parsed


def pack_media(kind: int, ts: float, seq: int, payload: bytes) -> bytes:
    """Pack a 13-byte Freefall binary media frame."""
    if kind not in (MEDIA_KIND_SCREEN, MEDIA_KIND_AUDIO_IN, MEDIA_KIND_VOICE_OUT):
        raise ValueError(f"unsupported media kind: {kind}")
    if seq < 0 or seq > 0xFFFFFFFF:
        raise ValueError(f"media seq out of uint32 range: {seq}")
    return MEDIA_HEADER.pack(kind, float(ts), seq) + payload


def unpack_media(raw: bytes) -> tuple[int, float, int, bytes]:
    """Unpack a 13-byte Freefall binary media frame."""
    if len(raw) < MEDIA_HEADER.size:
        raise ValueError("binary media frame shorter than 13-byte header")
    kind, ts, seq = MEDIA_HEADER.unpack_from(raw)
    return kind, ts, seq, raw[MEDIA_HEADER.size :]


def owner_hmac(token: str, role: bytes, nonce: str) -> str:
    """Compute Freefall owner authentication HMAC proof."""
    return hmac.new(token.encode("utf-8"), role + nonce.encode("utf-8"), hashlib.sha256).hexdigest()


def build_session_create(
    *,
    mode: str,
    modes: list[str],
    platform: str,
    displays: list[dict[str, Any]],
    capabilities: list[str],
    client_name: str = "freefall-jiuwen/0.1",
    input_backend: str = "openjiuwen",
    target_app: str | None = None,
    capture: str | None = None,
    drive_consent: bool = False,
    confirmations: bool = True,
    app_notes: bool = True,
    owner_nonce: str | None = None,
    owner_proof: str | None = None,
) -> dict[str, Any]:
    """Build a schema-compliant `session.create` payload."""
    if mode not in VALID_MODES:
        raise ValueError(f"invalid mode: {mode}")
    if platform not in VALID_PLATFORMS:
        raise ValueError(f"invalid platform: {platform}")
    data: dict[str, Any] = {
        "client": client_name,
        "displays": displays,
        "modes": modes,
        "mode": mode,
        "input_backend": input_backend,
        "capabilities": capabilities,
        "drive_consent": drive_consent,
        "confirmations": confirmations,
        "platform": platform,
        "app_notes": app_notes,
    }
    if target_app is not None:
        data["target_app"] = target_app
    if capture is not None:
        data["capture"] = capture
    if owner_nonce is not None and owner_proof is not None:
        data["owner_nonce"] = owner_nonce
        data["owner_proof"] = owner_proof
    return data


def build_frame_meta(
    *,
    seq: int,
    width: int,
    height: int,
    display: int = 0,
    scale: float = 1.0,
    changed_rect: list[int] | None = None,
    captured: float | None = None,
    windows: int | None = None,
) -> dict[str, Any]:
    """Build a schema-compliant `media.frame.meta` payload."""
    data: dict[str, Any] = {
        "seq": int(seq),
        "width": int(width),
        "height": int(height),
        "display": int(display),
        "scale": float(scale),
        "changed_rect": list(changed_rect) if changed_rect is not None else [],
    }
    if captured is not None:
        data["captured"] = float(captured)
    if windows is not None:
        data["windows"] = int(windows)
    return data


def build_client_state(
    *,
    held: list[str],
    pointer: tuple[float, float],
    frontmost_app: str | None = None,
    frontmost_bundle: str | None = None,
    drive_consent: bool | None = None,
    ax_focus: dict[str, Any] | None = None,
    frames_held: str | None = None,
    frames_held_since: float | None = None,
) -> dict[str, Any]:
    """Build a schema-compliant `client.state` payload."""
    data: dict[str, Any] = {
        "held": list(held),
        "pointer": {"x": float(pointer[0]), "y": float(pointer[1])},
        "frontmost_app": frontmost_app,
    }
    if frontmost_bundle is not None:
        data["frontmost_bundle"] = frontmost_bundle
    if drive_consent is not None:
        data["drive_consent"] = bool(drive_consent)
    if ax_focus is not None:
        data["ax_focus"] = ax_focus
    if frames_held is not None:
        data["frames_held"] = frames_held[:200]
    if frames_held_since is not None:
        data["frames_held_since"] = float(frames_held_since)
    return data


def build_command_results(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a schema-compliant `computer.command.results` payload."""
    return {"results": results}


def build_command_result(
    *,
    cmd_id: str,
    ok: bool,
    at: float,
    error: str | None = None,
    observed: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one `CommandResult` item inside `computer.command.results`."""
    item: dict[str, Any] = {
        "cmd_id": cmd_id,
        "ok": bool(ok),
        "at": float(at),
    }
    if error is not None:
        item["error"] = error
    if observed is not None:
        item["observed"] = observed
    return item


def build_input_nack(
    *,
    scope: str,
    cmd_ids: list[str],
    released: list[str],
) -> dict[str, Any]:
    """Build a schema-compliant `computer.input.nack` payload."""
    if scope not in ("user-input", "escape", "permission"):
        raise ValueError(f"invalid nack scope: {scope}")
    return {
        "scope": scope,
        "cmd_ids": list(cmd_ids),
        "released": list(released),
    }


def build_confirm_reply(*, confirm_id: str, approved: bool) -> dict[str, Any]:
    """Build a schema-compliant `confirm.reply` payload."""
    return {"confirm_id": confirm_id, "approved": bool(approved)}
