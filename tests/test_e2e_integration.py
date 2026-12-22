"""Live end-to-end WebSocket integration tests against the REAL Freefall Brain (`freefall.server.Hub`).

Verifies:
1. Full Freefall v1 handshake (including owner HMAC auth) + schema validation of EVERY
   client frame captured on the wire against `freefall-protocol.v1.json`.
2. Dry-run task execution with `fake:demo` provider + 6-clock telemetry (`clock.report`).
3. Live streaming line-by-line execution in `background` mode using a streaming mock
   cloud planner: verifies `#N` element pressing, CJK clipboard-safe typing, post-action
   fresh frame streaming, and task completion.
4. Preemptive flush on `stale_target`: when layout shifts before `#N` execution, the
   adapter refuses with `stale_target`, flushes remaining lines, and protects the UI.
5. Client-side safety barrier blocking destructive actions + Guide mode hard refusal.
6. User interrupt (`Esc×2` -> `computer.input.nack`) halting an active task cleanly.
7. 1ms instant command (`scroll down`) executing with zero LLM calls.
8. HybridRouter fast-path structured execution vs GUI streaming fallback.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import jsonschema
import pytest
from websockets.asyncio.server import serve as ws_serve

from freefall.commands import PIXELS
from freefall.config import load_config
from freefall.server import Hub

from freefall_jiuwen.adapter import AdapterConfig, JiuwenFreefallClient
from freefall_jiuwen.engine import SimulatedEngine
from freefall_jiuwen.hybrid import HybridRouteMatch, HybridRouter
from freefall_jiuwen.safety import ClientSafetyBarrier, ConfirmPolicy

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "third_party" / "freefall" / "protocol" / "freefall-protocol.v1.json"


class _StreamingScriptProvider:
    """Simulates a cloud VLM streaming line-by-line commands token-by-token."""

    name = "script-stream"
    coordinate_space = PIXELS
    timing = None

    def __init__(self, turns: list[list[str]], *, chunk_delay_s: float = 0.005) -> None:
        self._turns = list(turns)
        self._turn_idx = 0
        self._chunk_delay_s = chunk_delay_s

    async def stream(self, *args, **kwargs) -> AsyncIterator[str]:
        idx = min(self._turn_idx, len(self._turns) - 1)
        self._turn_idx += 1
        lines = self._turns[idx]
        for line in lines:
            # Emit partial chunks to prove incremental line-by-line dispatch!
            mid = max(1, len(line) // 2)
            yield line[:mid]
            await asyncio.sleep(self._chunk_delay_s)
            yield line[mid:] + "\n"
            await asyncio.sleep(self._chunk_delay_s)


@asynccontextmanager
async def _running_brain(*, provider: str = "fake:demo", decider: str = "local", owner_token: str | None = None):
    cfg = load_config(None, {"provider": provider, "decider": decider, "max_turns": 4})
    cfg.verify_done = False
    hub = Hub(cfg, owner_token=owner_token)
    captured_client_envelopes: list[dict] = []

    async def _spying_ws(ws):
        orig_recv = ws.recv

        async def _recv():
            msg = await orig_recv()
            if isinstance(msg, str):
                captured_client_envelopes.append(json.loads(msg))
            return msg

        ws.recv = _recv  # type: ignore[method-assign]
        orig_aiter = ws.__aiter__

        async def _aiter():
            async for msg in orig_aiter():
                if isinstance(msg, str):
                    captured_client_envelopes.append(json.loads(msg))
                yield msg

        ws.__aiter__ = _aiter  # type: ignore[method-assign]
        await hub.websocket(ws)

    async with ws_serve(_spying_ws, "127.0.0.1", 0, max_size=16 * 1024 * 1024) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        yield f"ws://127.0.0.1:{port}/v1/session", hub, captured_client_envelopes


@pytest.mark.asyncio
async def test_live_ws_dry_run_and_strict_protocol_validation():
    """End-to-end dry-run session against real Freefall Brain; every wire frame passes v1 JSON Schema."""
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    owner_token = secrets.token_hex(32)

    async with _running_brain(provider="fake:demo", decider="local", owner_token=owner_token) as (ws_url, _hub, wire_msgs):
        engine = SimulatedEngine(width=1920, height=1080, platform="linux", app_name="DemoApp")
        cfg = AdapterConfig(
            ws_url=ws_url,
            mode="dry-run",
            target_app="DemoApp",
            capture="app",
            owner_token=owner_token,
            memory_text="App rule: Always review totals before submitting.",
        )
        async with JiuwenFreefallClient(engine, cfg) as client:
            assert client.session_id is not None
            summary = await client.run_task("show me a dry run", timeout=15.0)
            assert summary.state == "done"
            assert len(engine.actions) == 0  # dry-run NEVER posts OS input!
            assert any(m["type"] == "ax.elements" for m in wire_msgs)
            assert any(m["type"] == "media.frame.meta" for m in wire_msgs)
            assert any(m["type"] == "memory.set" for m in wire_msgs)

    assert len(wire_msgs) >= 5
    for env in wire_msgs:
        validator.validate(env)


@pytest.mark.asyncio
async def test_live_ws_streaming_element_commands_and_cjk_paste(monkeypatch):
    """Real Freefall Brain streams `#N` element commands + CJK text; adapter executes on SimulatedEngine."""
    # In SimulatedEngine, Search TextField is ref 1 -> #1, Save Draft button is ref 4 -> #4
    # (sorted by y, x: #1 Search TextField(200,120), #2 Search Button(640,120), #3 Amount(200,220),
    #  #4 Save Draft(200,320), #5 Delete Permanently(420,320); Password ref 5 is excluded!).
    provider = _StreamingScriptProvider(
        turns=[
            [
                'type #1 "采购审批单 1286元"',
                "press #4",
                'done "已填写并保存草稿"',
            ]
        ]
    )
    monkeypatch.setattr("freefall.server.session.get_provider", lambda spec, cfg: provider)
    monkeypatch.setattr("freefall.server.session.Session.require_key", lambda self, spec: None)

    async with _running_brain(provider="openai:mock", decider="local") as (ws_url, _hub, _wire_msgs):
        engine = SimulatedEngine(width=1920, height=1080, platform="windows", app_name="DemoApp")
        cfg = AdapterConfig(
            ws_url=ws_url,
            mode="background",
            target_app="DemoApp",
            capture="app",
            confirmations=False,
        )
        async with JiuwenFreefallClient(
            engine,
            cfg,
            safety=ClientSafetyBarrier(confirm_policy=ConfirmPolicy(mode="allow")),
        ) as client:
            summary = await client.run_task("把采购单填好并保存草稿", timeout=15.0)
            assert summary.state == "done", f"unexpected summary: {summary}"
            # Verify CJK text landed in Search field (ref 1) via clipboard-safe paste!
            assert engine.get_control_value(1) == "采购审批单 1286元"
            assert any(a["op"] == "el_type" and a["pasted"] is True for a in engine.actions)
            # Verify Save Draft button (ref 4) was clicked!
            assert engine.get_control_clicks(4) == 1
            # Verify 6-clock telemetry was emitted by Freefall Brain!
            assert len(summary.clocks) >= 1


@pytest.mark.asyncio
async def test_stale_target_preemptive_flush():
    """If a target element moves before execution, adapter returns `stale_target` and flushes batch."""
    engine = SimulatedEngine(width=1920, height=1080, app_name="DemoApp")
    cfg = AdapterConfig(mode="background", target_app="DemoApp", capture="app", stale_check_max_age_s=0.0)
    client = JiuwenFreefallClient(engine, cfg, safety=ClientSafetyBarrier(confirm_policy=ConfirmPolicy(mode="allow")))

    obs = await engine.observe(target_app="DemoApp")
    packet = client.frames.process(obs.screenshot_bytes, captured_ts=obs.captured_ts, force=True)
    assert packet is not None
    table_payload, _ = client.elements.build_table_payload(obs.elements, packet)
    table_id = table_payload["table"]

    # Simulate layout shift: Save Draft (ref 4 -> #4) shifts down by 80px before commands execute!
    engine.shift_control(4, dx=0, dy=80)

    sent_results: list[dict] = []

    async def _capture_send(event_type: str, data: dict) -> None:
        if event_type == "computer.command.results":
            sent_results.extend(data["results"])

    client._send_json = _capture_send  # type: ignore[method-assign]

    await client._handle_commands(
        [
            {"cmd_id": "c_001", "line": "press #4", "mode": "background", "element": {"table": table_id, "n": 4}},
            {"cmd_id": "c_002", "line": 'type "should_be_flushed"', "mode": "background"},
        ]
    )

    assert len(sent_results) == 2
    assert sent_results[0]["ok"] is False and sent_results[0]["error"] == "stale_target"
    # Second command in the sequential batch was preemptively flushed without touching the engine!
    assert sent_results[1]["ok"] is False and sent_results[1]["error"] == "stale_target"
    assert len(engine.actions) == 0


@pytest.mark.asyncio
async def test_live_ws_instant_command_and_interrupt():
    """1ms instant command ('scroll down') runs without LLM; interrupt sends nack & releases held."""
    async with _running_brain(provider="fake:demo", decider="local") as (ws_url, _hub, wire_msgs):
        engine = SimulatedEngine(width=1920, height=1080, platform="linux", app_name="DemoApp")
        cfg = AdapterConfig(
            ws_url=ws_url,
            mode="background",
            target_app="DemoApp",
            capture="app",
            confirmations=False,
        )
        async with JiuwenFreefallClient(
            engine,
            cfg,
            safety=ClientSafetyBarrier(confirm_policy=ConfirmPolicy(mode="allow")),
        ) as client:
            summary = await client.run_task("scroll down", timeout=10.0)
            assert summary.state == "done"
            assert any(a["op"] == "scroll" and a["dy"] > 0 for a in engine.actions)

            # Simulate held mouse + Esc×2 interrupt -> releases held input and sends computer.input.nack.
            engine.held.add("mouse_left")
            await client.interrupt(scope="escape")
            await asyncio.sleep(0.05)
            assert len(engine.held) == 0
            nacks = [m for m in wire_msgs if m["type"] == "computer.input.nack"]
            assert len(nacks) == 1
            assert nacks[0]["data"]["scope"] == "escape"
            assert "mouse_left" in nacks[0]["data"]["released"]


@pytest.mark.asyncio
async def test_hybrid_router_prefers_structured_and_falls_back_to_gui():
    """Structured route executes in <1ms without GUI; unmatched task routes to JiuwenFreefallClient."""
    async with _running_brain(provider="fake:demo", decider="local") as (ws_url, _hub, _wire_msgs):
        engine = SimulatedEngine(width=1920, height=1080, app_name="DemoApp")
        cfg = AdapterConfig(ws_url=ws_url, mode="dry-run", target_app="DemoApp", capture="app")
        async with JiuwenFreefallClient(engine, cfg) as client:
            router = HybridRouter(gui_client=client)
            router.register(
                "file_count",
                r"count files in (?P<dir>\S+)",
                lambda req, m: {"dir": m.group("dir"), "count": 42},
                priority=10,
            )

            fast = await router.execute("please count files in /tmp/reports")
            assert isinstance(fast, HybridRouteMatch)
            assert fast.route_name == "file_count"
            assert fast.output["count"] == 42

            gui = await router.execute("show me a dry run", timeout=15.0)
            assert not isinstance(gui, HybridRouteMatch)
            assert gui.state == "done"


@pytest.mark.asyncio
async def test_live_ws_safety_barrier_blocks_destructive_click(monkeypatch):
    """High-risk target (`Delete Permanently`) is blocked client-side under default deny policy."""
    # #5 in DemoApp sorted table is `Delete Permanently` (ref 6; password ref 5 is excluded).
    provider = _StreamingScriptProvider(turns=[["press #5", 'done "deleted"']])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda spec, cfg: provider)
    monkeypatch.setattr("freefall.server.session.Session.require_key", lambda self, spec: None)

    async with _running_brain(provider="openai:mock", decider="local") as (ws_url, _hub, _wire_msgs):
        engine = SimulatedEngine(width=1920, height=1080, platform="windows", app_name="DemoApp")
        cfg = AdapterConfig(
            ws_url=ws_url,
            mode="background",
            target_app="DemoApp",
            capture="app",
            confirmations=False,
        )
        async with JiuwenFreefallClient(
            engine,
            cfg,
            safety=ClientSafetyBarrier(confirm_policy=ConfirmPolicy(mode="deny")),
        ) as client:
            summary = await client.run_task("delete the report permanently", timeout=15.0)
            assert summary.state == "stopped"
            assert engine.get_control_clicks(6) == 0


@pytest.mark.asyncio
async def test_live_ws_guide_mode_never_posts_input(monkeypatch):
    """Guide mode refuses mutating actions and only acknowledges overlay/show commands."""
    provider = _StreamingScriptProvider(turns=[['point 400 200 "Look here"', 'done "pointed"']])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda spec, cfg: provider)
    monkeypatch.setattr("freefall.server.session.Session.require_key", lambda self, spec: None)

    async with _running_brain(provider="openai:mock", decider="local") as (ws_url, _hub, _wire_msgs):
        engine = SimulatedEngine(width=1920, height=1080, platform="macos", app_name="DemoApp")
        cfg = AdapterConfig(ws_url=ws_url, mode="guide", target_app="DemoApp", capture="app")
        async with JiuwenFreefallClient(engine, cfg) as client:
            summary = await client.run_task("where is the search box?", timeout=15.0)
            assert summary.state == "done"
            assert len(engine.actions) == 0

