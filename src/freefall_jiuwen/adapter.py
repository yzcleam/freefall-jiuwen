"""Async WebSocket client bridging Freefall Brain with openJiuwen DesktopEngine.

Architecture:
- Connects to Freefall Brain at ``ws://127.0.0.1:8765/v1/session`` using the
  strict v1 protocol (``freefall-protocol.v1.json``).
- Streams CPU change-gated JPEG frames (with privacy redaction), `media.frame.meta`
  capture timestamps, `ax.elements` tables (with `unchanged` delta suppression),
  and `client.state` focus reports.
- Executes Brain's line-by-line streamed `computer.commands` sequentially via
  `DesktopEngine`, checking pre-action element freshness (`stale_target`) and
  client-side safety barriers before posting OS input.
- Supports preemptive queue flushing + held-key release + `computer.input.nack`
  on user takeover or `Esc×2` interrupt.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Literal

import websockets
from websockets.exceptions import ConnectionClosed

from freefall.commands import Command, Rejected, parse_line

from .elements import ElementBridge, ElementSnapshot
from .engine import DesktopEngine, EngineObservation
from .frames import ChangeGatedFrameProcessor, FramePacket
from .protocol import (
    MEDIA_KIND_SCREEN,
    OWNER_APP_ROLE,
    OWNER_BRAIN_ROLE,
    build_client_state,
    build_command_result,
    build_command_results,
    build_confirm_reply,
    build_frame_meta,
    build_input_nack,
    build_session_create,
    decode_envelope,
    encode_envelope,
    owner_hmac,
    pack_media,
)
from .safety import ClientSafetyBarrier, ConfirmPolicy

logger = logging.getLogger(__name__)


@dataclass
class AdapterConfig:
    """Configuration for ``JiuwenFreefallClient``."""

    ws_url: str = "ws://127.0.0.1:8765/v1/session"
    mode: Literal["dry-run", "background", "drive", "guide"] = "dry-run"
    modes: tuple[str, ...] = ("dry-run", "background", "drive", "guide")
    target_app: str | None = None
    capture: Literal["screen", "app"] | None = None
    drive_consent: bool = False
    confirmations: bool = True
    app_notes: bool = True
    max_width: int = 1280
    jpeg_quality: int = 75
    active_fps: float = 3.0
    idle_fps: float = 0.5
    heartbeat_interval_s: float = 4.0
    visual_ocr: Literal["auto", "always", "never"] = "never"
    prefer_paste_cjk: bool = True
    owner_token: str | None = None
    memory_text: str = ""
    stale_check_max_age_s: float = 0.25


@dataclass
class TaskRunSummary:
    """Result & telemetry summary of one submitted task."""

    task_id: int | str | None
    request: str
    state: str
    notes: list[str] = field(default_factory=list)
    said: list[str] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    clocks: list[dict[str, Any]] = field(default_factory=list)
    elapsed_ms: float = 0.0


class _BindingElementLookup:
    """Adapter exposing ``ElementBridge`` bindings to Freefall's ``parse_line``."""

    def __init__(self, bridge: ElementBridge, table_id: str | None) -> None:
        self._bridge = bridge
        self.table = table_id

    def get(self, n: int) -> dict[str, Any] | None:
        if self.table is None:
            return None
        binding = self._bridge.resolve_binding(self.table, n)
        if binding is None:
            return None
        s = binding.snapshot
        fx, fy, fw, fh = binding.frame_rect
        el: dict[str, Any] = {
            "role": s.canonical_role,
            "x": fx,
            "y": fy,
            "w": fw,
            "h": fh,
            "enabled": s.enabled,
        }
        if s.title:
            el["title"] = s.title
        if s.label:
            el["label"] = s.label
        return el


class JiuwenFreefallClient:
    """Full-duplex async client bridging Freefall Brain and openJiuwen DesktopEngine."""

    def __init__(
        self,
        engine: DesktopEngine,
        config: AdapterConfig | None = None,
        *,
        safety: ClientSafetyBarrier | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.engine = engine
        self.config = config or AdapterConfig()
        self.safety = safety or ClientSafetyBarrier(confirm_policy=ConfirmPolicy(mode="deny"))
        self.on_event = on_event

        self.frames = ChangeGatedFrameProcessor(
            max_width=self.config.max_width,
            jpeg_quality=self.config.jpeg_quality,
            heartbeat_interval_s=self.config.heartbeat_interval_s,
        )
        self.elements = ElementBridge()

        self.session_id: str | None = None
        self.brain_info: dict[str, Any] = {}
        self.label: str = "Listening"
        self.clocks: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.said: list[str] = []
        self.errors: list[dict[str, Any]] = []
        self.tasks: dict[int | str, dict[str, Any]] = {}

        self._ws: Any = None
        self._send_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._frame_trigger = asyncio.Event()
        self._epoch: int = 0
        self._pending_cmd_ids: list[str] = []
        self._last_cmd_id: str | None = None
        self._last_obs: EngineObservation | None = None
        self._last_obs_t: float = 0.0
        self._last_client_state_key: tuple[Any, ...] | None = None
        self._held: list[str] = []
        self._pointer: tuple[float, float] = (0.0, 0.0)

        self._recv_task: asyncio.Task[None] | None = None
        self._stream_task: asyncio.Task[None] | None = None
        self._task_done_event = asyncio.Event()
        self._active_task_id: int | str | None = None

    async def __aenter__(self) -> JiuwenFreefallClient:
        await self.connect()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self._stop_event.is_set()

    async def _send_json(self, event_type: str, data: dict[str, Any]) -> None:
        if self._ws is None:
            return
        payload = encode_envelope(event_type, data, session=self.session_id, ts=time.monotonic())
        async with self._send_lock:
            await self._ws.send(payload)

    async def _send_binary(self, data: bytes) -> None:
        if self._ws is None:
            return
        async with self._send_lock:
            await self._ws.send(data)

    async def connect(self) -> dict[str, Any]:
        """Start engine, connect WebSocket, perform `session.create` handshake, and start loops."""
        await self.engine.start()
        initial_obs = await self.engine.observe(
            target_app=self.config.target_app,
            include_tree=True,
            visual=self.config.visual_ocr,
        )
        self._last_obs = initial_obs
        self._last_obs_t = time.monotonic()

        self._ws = await websockets.connect(self.config.ws_url, max_size=16 * 1024 * 1024)
        self._stop_event.clear()

        owner_nonce: str | None = None
        owner_proof_str: str | None = None
        if self.config.owner_token:
            owner_nonce = secrets.token_hex(24)
            owner_proof_str = owner_hmac(self.config.owner_token, OWNER_APP_ROLE, owner_nonce)

        capture_mode = self.config.capture or ("app" if self.config.target_app else "screen")
        capabilities = ["ax.query"]
        if self.config.target_app:
            capabilities.append("ax.elements")

        session_create = build_session_create(
            mode=self.config.mode,
            modes=list(dict.fromkeys(["dry-run", *self.config.modes, self.config.mode])),
            platform=self.engine.platform,
            displays=[
                {
                    "id": 0,
                    "width_pt": initial_obs.width,
                    "height_pt": initial_obs.height,
                    "scale": 1.0,
                    "origin": [0, 0],
                }
            ],
            capabilities=capabilities,
            input_backend="openjiuwen",
            target_app=self.config.target_app,
            capture=capture_mode,
            drive_consent=self.config.drive_consent and self.config.mode == "drive",
            confirmations=self.config.confirmations,
            app_notes=self.config.app_notes,
            owner_nonce=owner_nonce,
            owner_proof=owner_proof_str,
        )
        await self._send_json("session.create", session_create)

        # Wait for `session.created`.
        raw = await asyncio.wait_for(self._ws.recv(), timeout=10.0)
        if not isinstance(raw, str):
            raise RuntimeError("expected JSON session.created frame")
        env = decode_envelope(raw)
        if env["type"] != "session.created":
            raise RuntimeError(f"expected session.created, got {env['type']!r}")

        if owner_nonce and self.config.owner_token:
            expected_brain_proof = owner_hmac(self.config.owner_token, OWNER_BRAIN_ROLE, owner_nonce)
            if env["data"].get("owner_proof") != expected_brain_proof:
                await self.close()
                raise PermissionError("brain owner_proof mismatch")

        self.session_id = env["data"]["session"]
        self.brain_info = dict(env["data"])

        # Push initial frame + element table + client state BEFORE starting tasks.
        await self._push_observation(initial_obs, force=True)

        # Inject app skills / memory if provided or discovered by openJiuwen engine.
        skills_text = self.config.memory_text.strip() or self.engine.load_app_skills(self.config.target_app)
        if skills_text:
            await self._send_json("memory.set", {"text": skills_text[:2000]})

        self._recv_task = asyncio.create_task(self._recv_loop(), name="freefall-jiuwen-recv")
        self._stream_task = asyncio.create_task(self._stream_loop(), name="freefall-jiuwen-stream")
        return self.brain_info

    async def close(self) -> None:
        """Cleanly stop streaming, release held inputs, and close WebSocket & engine."""
        self._stop_event.set()
        self._frame_trigger.set()
        for task in (self._stream_task, self._recv_task):
            if task is not None and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
        self._stream_task = None
        self._recv_task = None
        if self._ws is not None:
            ws = self._ws
            self._ws = None
            with suppress(Exception):
                await ws.close()
        await self.engine.close()

    async def interrupt(self, scope: Literal["escape", "user-input", "permission"] = "escape") -> None:
        """Preemptively flush pending commands, release held input, and notify Brain (`nack`)."""
        self._epoch += 1
        flushed = list(self._pending_cmd_ids)
        self._pending_cmd_ids.clear()
        released = await self.engine.release_all()
        self._held.clear()
        await self._send_json(
            "computer.input.nack",
            build_input_nack(scope=scope, cmd_ids=flushed, released=released),
        )
        self._frame_trigger.set()

    async def set_memory(self, text: str) -> None:
        """Push session memory or app skill hints to Freefall Brain."""
        await self._send_json("memory.set", {"text": text[:2000]})

    async def send_text(self, text: str, *, replay: bool = False) -> None:
        """Submit a natural-language task to Freefall Brain."""
        data: dict[str, Any] = {"text": text}
        if replay:
            data["replay"] = True
        await self._send_json("input.text.append", data)

    async def run_task(self, text: str, *, timeout: float = 90.0) -> TaskRunSummary:
        """Submit a task and await its terminal `task.updated` (`done` or `stopped`)."""
        t0 = time.monotonic()
        start_said = len(self.said)
        start_errors = len(self.errors)
        start_clocks = len(self.clocks)
        self._task_done_event.clear()
        self._active_task_id = None

        # Ensure Brain has a fresh frame right before planning starts.
        await self.capture_now(force=True)
        await self.send_text(text)

        try:
            await asyncio.wait_for(self._task_done_event.wait(), timeout=timeout)
        except TimeoutError:
            await self.interrupt(scope="escape")
            return TaskRunSummary(
                task_id=self._active_task_id,
                request=text,
                state="timeout",
                said=self.said[start_said:],
                errors=self.errors[start_errors:],
                clocks=self.clocks[start_clocks:],
                elapsed_ms=(time.monotonic() - t0) * 1000.0,
            )

        task_info = self.tasks.get(self._active_task_id, {}) if self._active_task_id is not None else {}
        notes = task_info.get("notes", [])
        if isinstance(notes, str):
            notes = [notes]
        return TaskRunSummary(
            task_id=self._active_task_id,
            request=text,
            state=str(task_info.get("state", "done")),
            notes=list(notes),
            said=self.said[start_said:],
            errors=self.errors[start_errors:],
            clocks=self.clocks[start_clocks:],
            elapsed_ms=(time.monotonic() - t0) * 1000.0,
        )

    async def capture_now(self, *, force: bool = False) -> FramePacket | None:
        """Capture one frame via openJiuwen engine and push to Freefall Brain if changed."""
        obs = await self.engine.observe(
            target_app=self.config.target_app,
            include_tree=bool(self.config.target_app),
            visual=self.config.visual_ocr,
        )
        self._last_obs = obs
        self._last_obs_t = time.monotonic()
        return await self._push_observation(obs, force=force)

    async def _push_observation(self, obs: EngineObservation, *, force: bool = False) -> FramePacket | None:
        redact_rects = self.elements.extract_redact_rects(obs.elements)
        packet = self.frames.process(
            obs.screenshot_bytes,
            captured_ts=obs.captured_ts,
            redact_rects=redact_rects,
            force=force,
        )
        if packet is None:
            return None

        # 1. Binary JPEG frame (kind = 1).
        await self._send_binary(pack_media(MEDIA_KIND_SCREEN, packet.sent_ts, packet.seq, packet.jpeg))

        # 2. Frame metadata including `captured` timestamp for Freefall `_settle`.
        await self._send_json(
            "media.frame.meta",
            build_frame_meta(
                seq=packet.seq,
                width=packet.width,
                height=packet.height,
                display=0,
                scale=1.0,
                changed_rect=list(packet.changed_rect) if packet.changed_rect else [],
                captured=packet.captured_ts,
            ),
        )

        # 3. Element table (strictly only when bound to a target_app per Freefall protocol).
        if self.config.target_app:
            el_payload, _changed = self.elements.build_table_payload(obs.elements, packet)
            await self._send_json("ax.elements", el_payload)

        # 4. Client state update on change (including focus report with `after_cmd`).
        ax_focus: dict[str, Any] | None = None
        if obs.focused_element is not None and not obs.focused_element.is_secure:
            ax_focus = {
                "role": obs.focused_element.canonical_role[:64],
                "title": obs.focused_element.primary_name[:200],
            }
            if obs.focused_element.dialog:
                ax_focus["context"] = obs.focused_element.dialog[:200]
            if self._last_cmd_id:
                ax_focus["after_cmd"] = self._last_cmd_id

        frontmost = (
            self.config.target_app
            if (self.config.target_app and obs.frontmost_app == self.config.target_app)
            else (None if self.config.target_app else obs.frontmost_app)
        )
        state_key = (tuple(self._held), frontmost, ax_focus.get("role") if ax_focus else None, ax_focus.get("title") if ax_focus else None)
        if state_key != self._last_client_state_key or force:
            self._last_client_state_key = state_key
            await self._send_json(
                "client.state",
                build_client_state(
                    held=self._held,
                    pointer=self._pointer,
                    frontmost_app=frontmost,
                    ax_focus=ax_focus,
                ),
            )
        return packet

    async def _stream_loop(self) -> None:
        """Adaptive change-gated screen streaming loop."""
        while not self._stop_event.is_set():
            fps = self.config.active_fps if self.label in ("Thinking", "Working") else self.config.idle_fps
            interval = 1.0 / max(0.1, fps)
            self._frame_trigger.clear()
            try:
                await asyncio.wait_for(self._frame_trigger.wait(), timeout=interval)
                forced = True
            except TimeoutError:
                forced = False
            if self._stop_event.is_set():
                break
            try:
                await self.capture_now(force=forced)
            except ConnectionClosed:
                break
            except Exception as exc:
                logger.warning("frame capture error: %s", exc)

    async def _recv_loop(self) -> None:
        """Receive events from Freefall Brain and dispatch commands/confirmations."""
        assert self._ws is not None
        try:
            async for raw in self._ws:
                if isinstance(raw, bytes):
                    # Binary kind=3 is optional voice_out PCM16; ignore in headless/text adapter.
                    continue
                env = decode_envelope(raw)
                self.events.append(env)
                if self.on_event is not None:
                    try:
                        self.on_event(env)
                    except Exception:
                        pass
                await self._handle_brain_event(env)
        except ConnectionClosed:
            pass
        finally:
            self._task_done_event.set()

    async def _handle_brain_event(self, env: dict[str, Any]) -> None:
        etype = env["type"]
        data = env["data"]

        if etype == "computer.label.updated":
            self.label = str(data.get("label", "Listening"))
            if self.label in ("Listening", "Paused"):
                # Protocol rule: drop pending commands & release held inputs on resting labels.
                self._epoch += 1
                self._pending_cmd_ids.clear()
                if self._held:
                    await self.engine.release_all()
                    self._held.clear()
        elif etype == "computer.commands":
            await self._handle_commands(data.get("cmds", []))
        elif etype == "confirm.request":
            confirm_id = str(data["confirm_id"])
            summary = str(data.get("summary", ""))
            decision = await self.safety.confirm_policy.evaluate(summary, reason="brain_confirm_request")
            await self._send_json(
                "confirm.reply",
                build_confirm_reply(confirm_id=confirm_id, approved=decision.approved),
            )
        elif etype == "ax.query":
            query_id = str(data["query_id"])
            obs = await self.engine.observe(
                target_app=self.config.target_app,
                include_tree=True,
                visual=self.config.visual_ocr,
            )
            self._last_obs = obs
            self._last_obs_t = time.monotonic()
            res = self.elements.build_ax_result(
                query_id=query_id,
                app_name=self.config.target_app or obs.frontmost_app,
                snapshots=obs.elements,
                frame=self.frames.latest,
            )
            await self._send_json("ax.result", res)
        elif etype == "clock.report":
            self.clocks.append(dict(data))
        elif etype == "say":
            self.said.append(str(data.get("text", "")))
        elif etype == "error":
            self.errors.append(dict(data))
        elif etype == "task.updated":
            tid = data.get("task_id")
            if tid is not None:
                self.tasks[tid] = dict(data)
                if self._active_task_id is None or tid == self._active_task_id:
                    self._active_task_id = tid
                    if data.get("state") in ("done", "stopped"):
                        self._task_done_event.set()

    async def _handle_commands(self, cmds: list[dict[str, Any]]) -> None:
        """Execute one `computer.commands` payload sequentially with epoch/stale guards."""
        batch_epoch = self._epoch
        self._pending_cmd_ids.extend(str(c["cmd_id"]) for c in cmds if "cmd_id" in c)
        results: list[dict[str, Any]] = []
        mutated = False
        aborted_error: str | None = None

        for item in cmds:
            cmd_id = str(item["cmd_id"])
            if cmd_id in self._pending_cmd_ids:
                self._pending_cmd_ids.remove(cmd_id)

            # Preemptive flush check: if an interrupt or earlier stale_target happened, drop rest!
            if self._epoch != batch_epoch or aborted_error is not None:
                results.append(
                    build_command_result(
                        cmd_id=cmd_id,
                        ok=False,
                        at=time.monotonic(),
                        error=aborted_error or "stale_target",
                    )
                )
                continue

            res = await self._execute_one(item)
            results.append(res)
            self._last_cmd_id = cmd_id
            if not res["ok"]:
                aborted_error = str(res.get("error") or "command_failed")
                self._pending_cmd_ids.clear()
            else:
                via = (res.get("observed") or {}).get("via")
                if via not in ("dry-run", "noop", "overlay"):
                    mutated = True

        await self._send_json("computer.command.results", build_command_results(results))

        # Trigger immediate post-action frame capture so Brain `_settle` observes the change fast.
        if mutated and not self._stop_event.is_set():
            self._frame_trigger.set()

    async def _execute_one(self, item: dict[str, Any]) -> dict[str, Any]:
        cmd_id = str(item["cmd_id"])
        raw_line = str(item["line"])
        mode = str(item.get("mode") or self.config.mode)
        latest_frame = self.frames.latest
        w = latest_frame.width if latest_frame else None
        h = latest_frame.height if latest_frame else None

        el_ref = item.get("element")
        table_id = str(el_ref["table"]) if isinstance(el_ref, dict) and "table" in el_ref else self.elements.latest_table_id
        lookup = _BindingElementLookup(self.elements, table_id) if table_id else None

        parsed = parse_line(raw_line, width=w, height=h, elements=lookup)
        if parsed is None or isinstance(parsed, Rejected):
            reason = parsed.reason if isinstance(parsed, Rejected) else "unrecognized line"
            return build_command_result(cmd_id=cmd_id, ok=False, at=time.monotonic(), error=f"bad_command: {reason}")

        cmd: Command = parsed

        # Guide mode never acts (client-side enforcement).
        if mode == "guide" and cmd.verb in {
            "point_at",
            "el_point",
            "circle",
            "arrow",
            "highlight",
            "clear",
            "box",
            "ellipse",
            "line",
            "stroke",
            "step",
            "label",
            "card",
            "text",
            "pen",
            "marker",
            "erase",
            "answer",
            "say",
            "done",
            "note",
            "task",
            "inspect",
            "wait",
        }:
            return build_command_result(
                cmd_id=cmd_id,
                ok=True,
                at=time.monotonic(),
                observed={"via": "overlay", "line": raw_line},
            )

        # Element freshness verification BEFORE acting (`stale_target` / `element_disabled`).
        verified_snapshot: ElementSnapshot | None = None
        if isinstance(el_ref, dict) and "table" in el_ref and "n" in el_ref:
            obs = await self._fresh_elements_observation()
            binding, err = self.elements.verify_fresh(str(el_ref["table"]), int(el_ref["n"]), obs.elements)
            if err is not None or binding is None:
                return build_command_result(
                    cmd_id=cmd_id,
                    ok=False,
                    at=time.monotonic(),
                    error=err or "stale_target",
                )
            verified_snapshot = binding.snapshot

        # Client-side defense-in-depth safety barrier.
        allowed, safety_err = await self.safety.check(
            verb=cmd.verb,
            raw_line=raw_line,
            mode=mode,
            text=cmd.args.get("text") if isinstance(cmd.args.get("text"), str) else None,
            element=verified_snapshot,
        )
        if not allowed:
            return build_command_result(
                cmd_id=cmd_id,
                ok=False,
                at=time.monotonic(),
                error=safety_err or "safety_barrier: denied",
            )

        # Dry-run: plan & acknowledge without posting OS input.
        if mode == "dry-run":
            return build_command_result(
                cmd_id=cmd_id,
                ok=True,
                at=time.monotonic(),
                observed={"via": "dry-run", "planned": [raw_line]},
            )

        # Live execution via openJiuwen DesktopEngine.
        try:
            at = time.monotonic()
            eng_res = await self._dispatch_to_engine(cmd, latest_frame, verified_snapshot, item)
            return build_command_result(
                cmd_id=cmd_id,
                ok=eng_res.ok,
                at=at,
                error=eng_res.error,
                observed=eng_res.observed or {"via": eng_res.via},
            )
        except Exception as exc:
            logger.exception("engine execution failed for %s", raw_line)
            return build_command_result(
                cmd_id=cmd_id,
                ok=False,
                at=time.monotonic(),
                error=f"engine_error: {type(exc).__name__}: {exc}",
            )

    async def _fresh_elements_observation(self) -> EngineObservation:
        now = time.monotonic()
        if self._last_obs is not None and (now - self._last_obs_t) <= self.config.stale_check_max_age_s:
            return self._last_obs
        obs = await self.engine.observe(
            target_app=self.config.target_app,
            include_tree=True,
            visual=self.config.visual_ocr,
        )
        self._last_obs = obs
        self._last_obs_t = time.monotonic()
        return obs

    def _map_point(self, x: float, y: float, frame: FramePacket | None) -> tuple[float, float]:
        if frame is None:
            return (float(x), float(y))
        return frame.frame_to_source(x, y)

    async def _dispatch_to_engine(
        self,
        cmd: Command,
        frame: FramePacket | None,
        verified_snapshot: ElementSnapshot | None,
        wire_item: dict[str, Any],
    ):
        from .engine import EngineActionResult

        v, a = cmd.verb, cmd.args
        target_app = self.config.target_app

        if v == "wait":
            ms = int(a.get("ms", 0))
            await asyncio.sleep(max(0.0, ms / 1000.0))
            return EngineActionResult(ok=True, via="noop", observed={"via": "noop", "waited_ms": ms})

        if v in ("say", "done", "note", "task", "inspect", "point_at", "el_point", "clear", "circle", "arrow", "highlight"):
            return EngineActionResult(ok=True, via="noop", observed={"via": "noop"})

        if v == "move":
            sx, sy = self._map_point(a["x"], a["y"], frame)
            self._pointer = (sx, sy)
            return await self.engine.move(sx, sy, target_app=target_app)

        if v == "click":
            sx, sy = self._map_point(a["x"], a["y"], frame)
            self._pointer = (sx, sy)
            return await self.engine.click(
                sx,
                sy,
                button=a.get("button", "left"),
                count=int(a.get("count", 1)),
                target_app=target_app,
            )

        if v == "double":
            sx, sy = self._map_point(a["x"], a["y"], frame)
            self._pointer = (sx, sy)
            return await self.engine.click(sx, sy, button="left", count=2, target_app=target_app)

        if v == "drag":
            x1, y1 = self._map_point(a["x1"], a["y1"], frame)
            x2, y2 = self._map_point(a["x2"], a["y2"], frame)
            self._pointer = (x2, y2)
            return await self.engine.drag(x1, y1, x2, y2, target_app=target_app)

        if v == "scroll":
            sx, sy = self._map_point(a["x"], a["y"], frame)
            self._pointer = (sx, sy)
            return await self.engine.scroll(sx, sy, float(a["dx"]), float(a["dy"]), target_app=target_app)

        if v == "type":
            return await self.engine.type_text(
                str(a["text"]),
                target_app=target_app,
                prefer_paste_cjk=self.config.prefer_paste_cjk,
            )

        if v == "press":
            return await self.engine.press_keys(list(a["keys"]), target_app=target_app)

        if v == "hold":
            if a.get("key") == "mouse":
                self._held.append("mouse_left")
                return await self.engine.begin_drag(self._pointer[0], self._pointer[1], target_app=target_app)
            key_name = str(a.get("key", ""))
            if key_name and key_name not in self._held:
                self._held.append(key_name)
            return EngineActionResult(ok=True, via="noop", observed={"via": "noop", "held": key_name})

        if v == "release":
            if a.get("key") in ("mouse", "all"):
                if "mouse_left" in self._held:
                    self._held.remove("mouse_left")
                if a.get("key") == "all":
                    await self.engine.release_all()
                    self._held.clear()
                    return EngineActionResult(ok=True, via="hid-events", observed={"via": "hid-events"})
                return await self.engine.release_drag()
            key_name = str(a.get("key", ""))
            if key_name in self._held:
                self._held.remove(key_name)
            return EngineActionResult(ok=True, via="noop", observed={"via": "noop", "released": key_name})

        if v == "open":
            if self.config.target_app and self.config.capture == "app":
                return EngineActionResult(ok=False, via="noop", error="off_target_app")
            return await self.engine.open_target(str(a["text"]))

        if v == "el_press":
            if verified_snapshot is None:
                return EngineActionResult(ok=False, via="ax-press", error="stale_target")
            return await self.engine.element_press(verified_snapshot, target_app=target_app)

        if v == "el_type":
            if verified_snapshot is None:
                return EngineActionResult(ok=False, via="ax-insert", error="stale_target")
            return await self.engine.element_type(
                verified_snapshot,
                str(a["text"]),
                target_app=target_app,
                prefer_paste_cjk=self.config.prefer_paste_cjk,
            )

        if v == "el_focus":
            if verified_snapshot is None:
                return EngineActionResult(ok=False, via="ax-focus", error="stale_target")
            res = await self.engine.element_focus(verified_snapshot, target_app=target_app)
            if not res.ok and wire_item.get("ax_only"):
                return EngineActionResult(ok=False, via="ax-focus", error="ax_focus_failed")
            return res

        if v == "copy":
            # Brain already cropped PNG into `wire_item["image"]`; acknowledge cleanly.
            return EngineActionResult(ok=True, via="noop", observed={"via": "noop", "copied": True})

        return EngineActionResult(ok=False, via="noop", error=f"bad_command: unsupported verb {v}")
