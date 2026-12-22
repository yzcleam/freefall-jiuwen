"""Unit tests for protocol v1 schema compliance, key translation, frames, elements, safety, and engine."""

from __future__ import annotations

import json
import sys
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest
from PIL import Image, ImageDraw

from freefall_jiuwen.elements import ElementBridge, ElementSnapshot, extract_elements_from_observation
from freefall_jiuwen.engine import OpenJiuwenEngine, needs_clipboard_paste
from freefall_jiuwen.frames import ChangeGatedFrameProcessor, RedactRect
from freefall_jiuwen.keys import translate_combo, translate_key
from freefall_jiuwen.protocol import (
    MEDIA_HEADER,
    MEDIA_KIND_SCREEN,
    build_client_state,
    build_command_result,
    build_command_results,
    build_confirm_reply,
    build_frame_meta,
    build_input_nack,
    build_session_create,
    make_envelope,
    pack_media,
    unpack_media,
)
from freefall_jiuwen.safety import ClientSafetyBarrier, ConfirmPolicy

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "third_party" / "freefall" / "protocol" / "freefall-protocol.v1.json"
OPENJIUWEN_ENGINE_DIR = ROOT / "third_party" / "openjiuwen-computer-use" / "computer_use_engine"


@pytest.fixture(scope="module")
def protocol_validator():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return jsonschema.Draft202012Validator(schema)


def _make_png(w: int = 1920, h: int = 1080, bg=(240, 240, 240), box=None, box_color=(255, 0, 0)) -> bytes:
    img = Image.new("RGB", (w, h), bg)
    if box is not None:
        ImageDraw.Draw(img).rectangle(box, fill=box_color)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_protocol_envelopes_match_freefall_v1_schema(protocol_validator):
    """Every client-to-brain envelope we generate validates strictly against freefall-protocol.v1.json."""
    samples = [
        make_envelope(
            "session.create",
            build_session_create(
                mode="background",
                modes=["dry-run", "background", "guide"],
                platform="windows",
                displays=[{"id": 0, "width_pt": 1920, "height_pt": 1080, "scale": 1.25, "origin": [0, 0]}],
                capabilities=["ax.query", "ax.elements"],
                target_app="DemoApp",
                capture="app",
            ),
            ts=1.0,
        ),
        make_envelope(
            "media.frame.meta",
            build_frame_meta(seq=1, width=1280, height=720, display=0, scale=1.0, changed_rect=[10, 20, 100, 40], captured=1.0),
            session="s_1",
            ts=1.01,
        ),
        make_envelope(
            "client.state",
            build_client_state(
                held=[],
                pointer=(640, 360),
                frontmost_app="DemoApp",
                ax_focus={"role": "AXButton", "title": "Search", "after_cmd": "c_000000000001"},
            ),
            session="s_1",
            ts=1.02,
        ),
        make_envelope(
            "computer.command.results",
            build_command_results([build_command_result(cmd_id="c_000000000001", ok=True, at=1.05, observed={"via": "ax-press"})]),
            session="s_1",
            ts=1.06,
        ),
        make_envelope(
            "computer.input.nack",
            build_input_nack(scope="escape", cmd_ids=["c_000000000002"], released=["mouse_left"]),
            session="s_1",
            ts=1.07,
        ),
        make_envelope(
            "confirm.reply",
            build_confirm_reply(confirm_id="cfg_1", approved=False),
            session="s_1",
            ts=1.08,
        ),
    ]
    for env in samples:
        protocol_validator.validate(env)

    packed = pack_media(MEDIA_KIND_SCREEN, 12.5, 42, b"\xff\xd8\xff\xd9")
    assert len(packed) == MEDIA_HEADER.size + 4
    kind, ts, seq, body = unpack_media(packed)
    assert (kind, ts, seq, body) == (MEDIA_KIND_SCREEN, 12.5, 42, b"\xff\xd8\xff\xd9")


def test_key_translation_matches_openjiuwen_validator():
    """Verify Freefall->openJiuwen key mapping directly against openJiuwen's own normalize_key."""
    from computer_use.protocol.validation import normalize_key as jiuwen_normalize

    cases = [
        (["delete"], "linux", "BackSpace"),
        (["forwarddelete"], "linux", "Delete"),
        (["return"], "windows", "Return"),
        (["cmd", "shift", "t"], "macos", "shift+super+t"),
        (["control", "a"], "windows", "ctrl+a"),
        (["option", "f4"], "windows", "alt+F4"),
        (["pageup"], "linux", "Page_Up"),
        (["pagedown"], "macos", "Page_Down"),
        (["arrowleft"], "linux", "Left"),
        (["cmd", "+"], "macos", "super++"),
        (["control", "+"], "linux", "ctrl+shift+="),
    ]
    for freefall_keys, plat, expected in cases:
        chord = translate_combo(freefall_keys, platform=plat)
        assert chord == expected
        # Confirm openJiuwen's real validator accepts the translated chord!
        normalized = jiuwen_normalize(chord, macos=(plat == "macos"), windows=(plat == "windows"))
        assert isinstance(normalized, str) and len(normalized) > 0

    assert translate_key("rightctrl", platform="windows") == "ctrl"
    with pytest.raises(ValueError):
        translate_key("f20", platform="linux")


def test_change_gated_frame_processor_diff_redaction_and_scaling():
    proc = ChangeGatedFrameProcessor(max_width=1280, min_change_ratio=0.002, heartbeat_interval_s=5.0)
    png1 = _make_png(1920, 1080, bg=(240, 240, 240), box=[200, 200, 400, 280], box_color=(255, 0, 0))

    # First frame always emitted, downscaled to 1280x720, password region redacted to black.
    p1 = proc.process(
        png1,
        captured_ts=1.0,
        now_ts=1.0,
        redact_rects=[RedactRect(200, 200, 200, 80)],
    )
    assert p1 is not None
    assert (p1.width, p1.height) == (1280, 720)
    assert p1.redacted_count == 1

    # Verify the redacted box center is dark/black in the emitted JPEG.
    with Image.open(BytesIO(p1.jpeg)) as im:
        rx, ry, rw, rh = p1.source_to_frame_rect(200, 200, 200, 80)
        pixel = im.getpixel((rx + rw // 2, ry + rh // 2))
        assert max(pixel) < 15, f"expected redacted black pixel, got {pixel}"

    # Verify coordinate round-trip mapping back to 1920x1080 source space.
    sx, sy = p1.frame_to_source(640, 360)
    assert abs(sx - 960.0) <= 1.0 and abs(sy - 540.0) <= 1.0

    # Identical frame within heartbeat window -> suppressed (returns None).
    p2 = proc.process(png1, captured_ts=1.2, now_ts=1.2, redact_rects=[RedactRect(200, 200, 200, 80)])
    assert p2 is None

    # Meaningful UI change -> emitted with accurate changed_rect.
    png2 = _make_png(1920, 1080, bg=(240, 240, 240), box=[800, 400, 1200, 600], box_color=(0, 128, 255))
    p3 = proc.process(png2, captured_ts=1.5, now_ts=1.5)
    assert p3 is not None
    assert p3.changed is True
    assert p3.changed_rect is not None
    assert p3.seq == 2

    # Heartbeat after 5s -> emitted with unchanged=False and reused cached JPEG bytes.
    p4 = proc.process(png2, captured_ts=7.0, now_ts=7.0)
    assert p4 is not None
    assert p4.changed is False
    assert p4.jpeg == p3.jpeg


def test_element_bridge_filtering_unchanged_and_stale_target(protocol_validator):
    proc = ChangeGatedFrameProcessor(max_width=1280)
    frame = proc.process(_make_png(1920, 1080), captured_ts=1.0, now_ts=1.0)
    assert frame is not None

    bridge = ElementBridge(position_tolerance_px=20.0)
    snaps = [
        ElementSnapshot(role="AXButton", title="Save", x=100, y=100, w=120, h=40, jiuwen_ref=10),
        ElementSnapshot(role="AXSecureTextField", title="Password", x=100, y=200, w=200, h=40, secure=True, jiuwen_ref=11),
        ElementSnapshot(role="AXMenuItem", title="Export", x=300, y=100, w=120, h=30, layer="menu", jiuwen_ref=12),
    ]

    # Password field is extracted for redaction and excluded from ax.elements.
    redacts = bridge.extract_redact_rects(snaps)
    assert len(redacts) == 1 and redacts[0].y == 200

    payload1, changed1 = bridge.build_table_payload(snaps, frame)
    assert changed1 is True
    assert len(payload1["elements"]) == 2
    # Floating layer ("menu") is sorted first!
    assert payload1["elements"][0]["title"] == "Export"
    assert payload1["elements"][0]["layer"] == "menu"
    assert all("Password" not in str(e) for e in payload1["elements"])
    protocol_validator.validate(make_envelope("ax.elements", payload1, session="s_1", ts=1.1))

    # Same elements on next frame -> compact `unchanged: true` delta payload.
    frame2 = proc.process(_make_png(1920, 1080), captured_ts=2.0, now_ts=2.0, force=True)
    assert frame2 is not None
    payload2, changed2 = bridge.build_table_payload(snaps, frame2)
    assert changed2 is False
    assert payload2["unchanged"] is True
    protocol_validator.validate(make_envelope("ax.elements", payload2, session="s_1", ts=2.1))

    # Freshness check succeeds before shift, fails with `stale_target` after 60px layout shift.
    tid = payload1["table"]
    binding, err = bridge.verify_fresh(tid, 2, snaps)
    assert err is None and binding is not None and binding.snapshot.title == "Save"

    shifted = [
        ElementSnapshot(role="AXButton", title="Save", x=100, y=170, w=120, h=40, jiuwen_ref=10),
        snaps[2],
    ]
    binding_bad, err_bad = bridge.verify_fresh(tid, 2, shifted)
    assert binding_bad is None and err_bad == "stale_target"

    # Disabled control triggers `element_disabled`.
    disabled = [
        ElementSnapshot(role="AXButton", title="Save", x=100, y=100, w=120, h=40, enabled=False, jiuwen_ref=10),
        snaps[2],
    ]
    _, err_dis = bridge.verify_fresh(tid, 2, disabled)
    assert err_dis == "element_disabled"


def test_extract_elements_from_visual_and_text_observation():
    visual = SimpleNamespace(
        elements=(SimpleNamespace(ref=1, label="Submit", rect=(100.0, 200.0, 80.0, 32.0)),)
    )
    obs = SimpleNamespace(visual=visual, text="")
    extracted = extract_elements_from_observation(obs)
    assert len(extracted) == 1
    assert extracted[0].title == "Submit" and extracted[0].visual_ref == 1

    obs_text = SimpleNamespace(visual=None, text='[3] AXButton "Confirm" (40, 50, 100, 36)')
    extracted2 = extract_elements_from_observation(obs_text)
    assert len(extracted2) == 1
    assert extracted2[0].jiuwen_ref == 3 and extracted2[0].title == "Confirm"


@pytest.mark.asyncio
async def test_client_safety_barrier():
    barrier_deny = ClientSafetyBarrier(confirm_policy=ConfirmPolicy(mode="deny"))

    # Guide mode always refuses mutating commands.
    ok, err = await barrier_deny.check(verb="click", raw_line="click 10 20", mode="guide")
    assert not ok and "guide_mode" in (err or "")

    # Dangerous shell text blocked under default deny policy.
    ok, err = await barrier_deny.check(verb="type", raw_line='type "rm -rf /tmp/foo"', mode="drive", text="rm -rf /tmp/foo")
    assert not ok and "safety_barrier" in (err or "")

    # High-risk irreversible element blocked under deny, allowed under explicit approval callback.
    danger_btn = ElementSnapshot(role="AXButton", title="Delete Permanently", x=10, y=10, w=100, h=30)
    ok, err = await barrier_deny.check(verb="el_press", raw_line="press #6", mode="background", element=danger_btn)
    assert not ok and "high-risk" in (err or "")

    seen = []

    async def _approve(summary: str, reason: str) -> bool:
        seen.append((summary, reason))
        return True

    barrier_cb = ClientSafetyBarrier(confirm_policy=ConfirmPolicy(mode="callback", callback=_approve))
    ok2, err2 = await barrier_cb.check(verb="el_press", raw_line="press #6", mode="background", element=danger_btn)
    assert ok2 and err2 is None and len(seen) == 1


@pytest.mark.asyncio
async def test_openjiuwen_engine_cjk_paste_and_sdk_calls():
    """Verify OpenJiuwenEngine routes CJK/multiline to paste() and maps clicks/keys cleanly."""
    calls: list[tuple] = []

    class FakeApp:
        def read(self, *, view="both", visual="never"):
            calls.append(("app.read", view, visual))
            return SimpleNamespace(screenshot=bytearray(_make_png(1280, 720)), text='[1] AXButton "Go" (10, 10, 80, 30)', visual=None)

        def point(self, pt):
            return ("app_pt", pt)

        def click(self, opt=None, *, at):
            calls.append(("app.click", at))
            return SimpleNamespace(status="dispatched", detail="ok")

        def paste(self, text):
            calls.append(("app.paste", text))
            return SimpleNamespace(status="verified", detail="pasted")

        def type_text(self, text):
            calls.append(("app.type_text", text))
            return SimpleNamespace(status="dispatched", detail="typed")

        def press_key(self, chord):
            calls.append(("app.press_key", chord))
            return SimpleNamespace(status="dispatched", detail="key")

        def element(self, ref):
            class FakeEl:
                def click(self):
                    calls.append(("el.click", ref))
                    return SimpleNamespace(status="verified", detail="clicked")

                def paste(self, text):
                    calls.append(("el.paste", ref, text))
                    return SimpleNamespace(status="verified", detail="pasted")

            return FakeEl()

    class FakeComputer:
        def app(self, name):
            return FakeApp()

        def close(self):
            calls.append(("computer.close",))

    assert needs_clipboard_paste("报销金额 1286 元") is True
    assert needs_clipboard_paste("line1\nline2") is True
    assert needs_clipboard_paste("hello") is False

    eng = OpenJiuwenEngine(platform="windows", computer_factory=FakeComputer)
    await eng.start()
    obs = await eng.observe(target_app="Excel", include_tree=True)
    assert (obs.width, obs.height) == (1280, 720)
    assert len(obs.elements) == 1

    # CJK text -> routed to paste() automatically!
    r_cjk = await eng.type_text("采购审批单", target_app="Excel")
    assert r_cjk.ok and r_cjk.observed["pasted"] is True
    assert ("app.paste", "采购审批单") in calls

    # Short ASCII -> direct type_text()
    r_asc = await eng.type_text("hello", target_app="Excel")
    assert r_asc.ok and r_asc.observed["pasted"] is False
    assert ("app.type_text", "hello") in calls

    # Key combo translation
    r_key = await eng.press_keys(["control", "delete"], target_app="Excel")
    assert r_key.ok and ("app.press_key", "ctrl+BackSpace") in calls

    # Element press & CJK type
    await eng.element_press(obs.elements[0], target_app="Excel")
    await eng.element_type(obs.elements[0], "测试中文", target_app="Excel")
    assert ("el.click", 1) in calls
    assert ("el.paste", 1, "测试中文") in calls

    await eng.close()
    assert ("computer.close",) in calls
