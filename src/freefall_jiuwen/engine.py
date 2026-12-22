"""Cross-platform DesktopEngine abstraction with openJiuwen SDK and Simulated backends.

- ``OpenJiuwenEngine`` wraps ``openJiuwen-ai/computer-use``'s synchronous ``Computer``
  and ``App`` SDK on a dedicated single worker thread (per openJiuwen AGENTS.md:
  the host owns the execution thread & cancellation channel). It automatically routes
  CJK / non-ASCII / multiline text through openJiuwen's clipboard-safe ``paste()``
  to prevent IME garbling.
- ``SimulatedEngine`` renders a real stateful Pillow desktop image with interactive
  buttons, text fields, password fields, and dialogs — ideal for headless Linux CI,
  end-to-end WebSocket tests against Freefall Brain, and latency benchmarking.
"""

from __future__ import annotations

import asyncio
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from PIL import Image, ImageDraw

from .elements import ElementSnapshot, extract_elements_from_observation
from .keys import translate_combo


@dataclass(frozen=True)
class EngineAppInfo:
    app_id: int
    display_name: str
    is_running: bool
    identifier: str | None = None


@dataclass(frozen=True)
class EngineObservation:
    """One desktop or app observation from the underlying engine."""

    screenshot_bytes: bytes
    width: int
    height: int
    captured_ts: float
    elements: tuple[ElementSnapshot, ...] = ()
    text: str = ""
    frontmost_app: str | None = None
    focused_element: ElementSnapshot | None = None


@dataclass(frozen=True)
class EngineActionResult:
    """Structured execution receipt mapped back to Freefall's `CommandResult`."""

    ok: bool
    via: str
    error: str | None = None
    detail: str = ""
    observed: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class DesktopEngine(Protocol):
    """Unified async desktop engine interface consumed by ``JiuwenFreefallClient``."""

    platform: Literal["macos", "windows", "linux"]

    async def start(self) -> None: ...
    async def close(self) -> None: ...
    async def list_apps(self) -> list[EngineAppInfo]: ...
    async def observe(
        self,
        *,
        target_app: str | None = None,
        include_tree: bool = True,
        visual: Literal["auto", "always", "never"] = "never",
    ) -> EngineObservation: ...

    async def click(
        self,
        x: float,
        y: float,
        *,
        button: Literal["left", "right", "middle"] = "left",
        count: int = 1,
        target_app: str | None = None,
    ) -> EngineActionResult: ...

    async def move(self, x: float, y: float, *, target_app: str | None = None) -> EngineActionResult: ...
    async def drag(
        self, x1: float, y1: float, x2: float, y2: float, *, target_app: str | None = None
    ) -> EngineActionResult: ...
    async def begin_drag(
        self, x: float, y: float, *, target_app: str | None = None
    ) -> EngineActionResult: ...
    async def release_drag(self) -> EngineActionResult: ...

    async def scroll(
        self, x: float, y: float, dx: float, dy: float, *, target_app: str | None = None
    ) -> EngineActionResult: ...

    async def type_text(
        self, text: str, *, target_app: str | None = None, prefer_paste_cjk: bool = True
    ) -> EngineActionResult: ...

    async def press_keys(self, keys: list[str], *, target_app: str | None = None) -> EngineActionResult: ...
    async def open_target(self, name: str) -> EngineActionResult: ...

    async def element_press(
        self, snapshot: ElementSnapshot, *, target_app: str | None = None
    ) -> EngineActionResult: ...
    async def element_type(
        self,
        snapshot: ElementSnapshot,
        text: str,
        *,
        target_app: str | None = None,
        prefer_paste_cjk: bool = True,
    ) -> EngineActionResult: ...
    async def element_focus(
        self, snapshot: ElementSnapshot, *, target_app: str | None = None
    ) -> EngineActionResult: ...

    async def release_all(self) -> list[str]: ...
    def load_app_skills(self, app_name: str | None = None) -> str: ...


def needs_clipboard_paste(text: str, *, max_direct_ascii_len: int = 64) -> bool:
    """True when text should be pasted instead of typed char-by-char (CJK / multiline / long)."""
    if not text:
        return False
    if "\n" in text or "\r" in text or "\t" in text:
        return True
    if len(text) > max_direct_ascii_len:
        return True
    return any(ord(ch) > 127 for ch in text)


def _detect_platform() -> Literal["macos", "windows", "linux"]:
    if sys.platform == "darwin":
        return "macos"
    if sys.platform == "win32":
        return "windows"
    return "linux"


class OpenJiuwenEngine:
    """Real cross-platform desktop backend powered by ``openJiuwen-ai/computer-use`` SDK."""

    def __init__(
        self,
        *,
        allow_global_input: bool = True,
        platform: Literal["macos", "windows", "linux"] | None = None,
        computer_factory: Any = None,
        skills_dir: str | Path | None = None,
    ) -> None:
        self.platform: Literal["macos", "windows", "linux"] = platform or _detect_platform()
        self._allow_global_input = allow_global_input
        self._computer_factory = computer_factory
        self._skills_dir = Path(skills_dir) if skills_dir else None
        # Dedicated single-thread executor keeps openJiuwen's internal session loop affine.
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jiuwen-sdk")
        self._computer: Any = None
        self._apps: dict[str, Any] = {}
        self._active_drag: Any = None
        self._pointer: tuple[float, float] = (0.0, 0.0)
        self._held: set[str] = set()

    async def _run(self, fn, *args, **kwargs):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._pool, lambda: fn(*args, **kwargs))

    async def start(self) -> None:
        if self._computer is not None:
            return

        def _init():
            if self._computer_factory is not None:
                return self._computer_factory()
            from computer_use import Computer

            return Computer(allow_global_input=self._allow_global_input)

        self._computer = await self._run(_init)

    async def close(self) -> None:
        await self.release_all()
        if self._computer is not None:
            comp = self._computer
            self._computer = None
            self._apps.clear()
            try:
                await self._run(comp.close)
            except Exception:
                pass
        self._pool.shutdown(wait=False)

    def _get_app_sync(self, target_app: str | None) -> Any | None:
        if not target_app or self._computer is None:
            return None
        app = self._apps.get(target_app)
        if app is None:
            app = self._computer.app(target_app)
            self._apps[target_app] = app
        return app

    async def list_apps(self) -> list[EngineAppInfo]:
        def _list():
            items = self._computer.list_apps()
            return [
                EngineAppInfo(
                    app_id=int(getattr(a, "id", 0)),
                    display_name=str(getattr(a, "display_name", "")),
                    is_running=bool(getattr(a, "is_running", False)),
                    identifier=getattr(a, "identifier", None),
                )
                for a in items
            ]

        return await self._run(_list)

    async def observe(
        self,
        *,
        target_app: str | None = None,
        include_tree: bool = True,
        visual: Literal["auto", "always", "never"] = "never",
    ) -> EngineObservation:
        def _observe() -> EngineObservation:
            captured_ts = time.monotonic()
            view = "both" if include_tree else "image"
            app = self._get_app_sync(target_app)
            if app is not None:
                obs = app.read(view=view, visual=visual)
                frontmost = target_app
            else:
                obs = self._computer.read(view=view, visual=visual)
                frontmost = None

            raw_img = getattr(obs, "source_screenshot", None) or getattr(obs, "screenshot", None)
            if not raw_img:
                raise RuntimeError("openJiuwen observation returned no screenshot bytes")
            raw_bytes = bytes(raw_img)
            with Image.open(BytesIO(raw_bytes)) as im:
                w, h = im.size
            elements = tuple(extract_elements_from_observation(obs)) if include_tree else ()
            obs_text = str(getattr(obs, "text", "") or "")
            return EngineObservation(
                screenshot_bytes=raw_bytes,
                width=w,
                height=h,
                captured_ts=captured_ts,
                elements=elements,
                text=obs_text,
                frontmost_app=frontmost,
            )

        return await self._run(_observe)

    async def click(
        self,
        x: float,
        y: float,
        *,
        button: Literal["left", "right", "middle"] = "left",
        count: int = 1,
        target_app: str | None = None,
    ) -> EngineActionResult:
        def _click() -> EngineActionResult:
            try:
                from computer_use import ClickOption

                opt = ClickOption(button=button, count=2 if count >= 2 else 1)
            except ImportError:
                opt = None

            app = self._get_app_sync(target_app)
            if app is not None:
                pt = app.point((x, y))
                res = app.click(opt, at=pt) if opt is not None else app.click(at=pt)
                via = "pid-events"
            else:
                pt = self._computer.point((x, y))
                res = self._computer.click(opt, target=pt) if opt is not None else self._computer.click(target=pt)
                via = "hid-events"
            self._pointer = (x, y)
            if count == 3:
                # openJiuwen ClickOption supports count 1|2; emit one extra click for triple-click.
                if app is not None:
                    app.click(at=pt)
                else:
                    self._computer.click(target=pt)
            return EngineActionResult(
                ok=True,
                via=via,
                detail=str(getattr(res, "detail", "")),
                observed={"via": via, "status": getattr(res, "status", "dispatched")},
            )

        return await self._run(_click)

    async def move(self, x: float, y: float, *, target_app: str | None = None) -> EngineActionResult:
        def _move() -> EngineActionResult:
            self._pointer = (x, y)
            if self._active_drag is not None:
                app = self._get_app_sync(target_app)
                pt = app.point((x, y)) if app is not None else self._computer.point((x, y))
                self._active_drag.move_to(pt)
                return EngineActionResult(ok=True, via="hid-events", observed={"via": "hid-events", "drag_move": True})
            return EngineActionResult(ok=True, via="noop", observed={"via": "noop"})

        return await self._run(_move)

    async def drag(
        self, x1: float, y1: float, x2: float, y2: float, *, target_app: str | None = None
    ) -> EngineActionResult:
        def _drag() -> EngineActionResult:
            app = self._get_app_sync(target_app)
            if app is not None:
                p1, p2 = app.point((x1, y1)), app.point((x2, y2))
                res = app.drag(p1, p2)
                via = "pid-events"
            else:
                p1, p2 = self._computer.point((x1, y1)), self._computer.point((x2, y2))
                res = self._computer.drag(p1, p2)
                via = "hid-events"
            self._pointer = (x2, y2)
            return EngineActionResult(
                ok=True,
                via=via,
                detail=str(getattr(res, "detail", "")),
                observed={"via": via, "status": getattr(res, "status", "dispatched")},
            )

        return await self._run(_drag)

    async def begin_drag(self, x: float, y: float, *, target_app: str | None = None) -> EngineActionResult:
        def _begin() -> EngineActionResult:
            app = self._get_app_sync(target_app)
            if app is not None:
                pt = app.point((x, y))
                self._active_drag = app.begin_drag(pt)
                via = "pid-events"
            else:
                pt = self._computer.point((x, y))
                self._active_drag = self._computer.begin_drag(pt)
                via = "hid-events"
            self._held.add("mouse_left")
            self._pointer = (x, y)
            return EngineActionResult(ok=True, via=via, observed={"via": via})

        return await self._run(_begin)

    async def release_drag(self) -> EngineActionResult:
        def _release() -> EngineActionResult:
            if self._active_drag is not None:
                gesture = self._active_drag
                self._active_drag = None
                gesture.release()
            self._held.discard("mouse_left")
            return EngineActionResult(ok=True, via="hid-events", observed={"via": "hid-events"})

        return await self._run(_release)

    async def scroll(
        self, x: float, y: float, dx: float, dy: float, *, target_app: str | None = None
    ) -> EngineActionResult:
        def _scroll() -> EngineActionResult:
            # Map Freefall pixel delta (dx, dy) into openJiuwen direction + pages.
            # Freefall convention: positive dy scrolls down; positive dx scrolls right.
            if abs(dy) >= abs(dx):
                direction: Literal["up", "down", "left", "right"] = "down" if dy >= 0 else "up"
                mag = abs(dy)
            else:
                direction = "right" if dx >= 0 else "left"
                mag = abs(dx)
            pages = max(0.1, min(10.0, round(mag / 360.0, 2))) if mag > 0 else 0.5
            app = self._get_app_sync(target_app)
            if app is not None:
                pt = app.point((x, y))
                res = app.scroll(direction, at=pt, pages=pages)
                via = "pid-events"
            else:
                pt = self._computer.point((x, y))
                res = self._computer.scroll(direction, target=pt, pages=pages)
                via = "hid-events"
            self._pointer = (x, y)
            return EngineActionResult(
                ok=True,
                via=via,
                detail=str(getattr(res, "detail", "")),
                observed={"via": via, "direction": direction, "pages": pages},
            )

        return await self._run(_scroll)

    async def type_text(
        self, text: str, *, target_app: str | None = None, prefer_paste_cjk: bool = True
    ) -> EngineActionResult:
        def _type() -> EngineActionResult:
            use_paste = prefer_paste_cjk and needs_clipboard_paste(text)
            app = self._get_app_sync(target_app)
            if app is not None:
                if use_paste:
                    res = app.paste(text)
                    via = "ax-insert"
                else:
                    res = app.type_text(text)
                    via = "pid-events"
            else:
                # Note: openJiuwen Computer.paste supports macOS/Windows; Linux falls back to type_text if no app.
                if use_paste and self.platform != "linux":
                    res = self._computer.paste(text)
                    via = "hid-events"
                else:
                    res = self._computer.type_text(text)
                    via = "hid-events"
            return EngineActionResult(
                ok=True,
                via=via,
                detail=str(getattr(res, "detail", "")),
                observed={"via": via, "pasted": use_paste, "status": getattr(res, "status", "dispatched")},
            )

        return await self._run(_type)

    async def press_keys(self, keys: list[str], *, target_app: str | None = None) -> EngineActionResult:
        chord = translate_combo(keys, platform=self.platform)

        def _press() -> EngineActionResult:
            app = self._get_app_sync(target_app)
            if app is not None:
                res = app.press_key(chord)
                via = "pid-events"
            else:
                res = self._computer.press_key(chord)
                via = "hid-events"
            return EngineActionResult(
                ok=True,
                via=via,
                detail=str(getattr(res, "detail", "")),
                observed={"via": via, "chord": chord, "status": getattr(res, "status", "dispatched")},
            )

        return await self._run(_press)

    async def open_target(self, name: str) -> EngineActionResult:
        def _open() -> EngineActionResult:
            app = self._computer.app(name)
            self._apps[name] = app
            res = app.reopen()
            return EngineActionResult(
                ok=True,
                via="ax-press",
                detail=str(getattr(res, "detail", "")),
                observed={"via": "ax-press", "open": "app", "opened_app": name},
            )

        return await self._run(_open)

    async def element_press(
        self, snapshot: ElementSnapshot, *, target_app: str | None = None
    ) -> EngineActionResult:
        def _el_press() -> EngineActionResult:
            app = self._get_app_sync(target_app)
            if app is not None and snapshot.jiuwen_ref is not None:
                el = app.element(snapshot.jiuwen_ref)
                res = el.click()
                return EngineActionResult(
                    ok=True,
                    via="ax-press",
                    detail=str(getattr(res, "detail", "")),
                    observed={"via": "ax-press", "status": getattr(res, "status", "dispatched")},
                )
            if app is not None and snapshot.visual_ref is not None:
                from computer_use import VisualRef

                el = app.element(VisualRef(snapshot.visual_ref))
                res = el.click()
                return EngineActionResult(
                    ok=True,
                    via="pid-events",
                    detail=str(getattr(res, "detail", "")),
                    observed={"via": "pid-events", "status": getattr(res, "status", "dispatched")},
                )
            cx, cy = snapshot.center_source
            if app is not None:
                res = app.click(at=app.point((cx, cy)))
                via = "pid-events"
            else:
                res = self._computer.click(target=self._computer.point((cx, cy)))
                via = "hid-events"
            return EngineActionResult(
                ok=True,
                via=via,
                detail=str(getattr(res, "detail", "")),
                observed={"via": via},
            )

        return await self._run(_el_press)

    async def element_type(
        self,
        snapshot: ElementSnapshot,
        text: str,
        *,
        target_app: str | None = None,
        prefer_paste_cjk: bool = True,
    ) -> EngineActionResult:
        def _el_type() -> EngineActionResult:
            use_paste = prefer_paste_cjk and needs_clipboard_paste(text)
            app = self._get_app_sync(target_app)
            if app is not None and snapshot.jiuwen_ref is not None:
                el = app.element(snapshot.jiuwen_ref)
                res = el.paste(text) if use_paste else el.type_text(text)
                return EngineActionResult(
                    ok=True,
                    via="ax-insert",
                    detail=str(getattr(res, "detail", "")),
                    observed={"via": "ax-insert", "pasted": use_paste},
                )
            cx, cy = snapshot.center_source
            if app is not None:
                app.click(at=app.point((cx, cy)))
                res = app.paste(text) if use_paste else app.type_text(text)
                via = "pid-events"
            else:
                self._computer.click(target=self._computer.point((cx, cy)))
                res = self._computer.paste(text) if (use_paste and self.platform != "linux") else self._computer.type_text(text)
                via = "hid-events"
            return EngineActionResult(
                ok=True,
                via=via,
                detail=str(getattr(res, "detail", "")),
                observed={"via": via, "pasted": use_paste},
            )

        return await self._run(_el_type)

    async def element_focus(
        self, snapshot: ElementSnapshot, *, target_app: str | None = None
    ) -> EngineActionResult:
        def _el_focus() -> EngineActionResult:
            app = self._get_app_sync(target_app)
            if app is not None and snapshot.jiuwen_ref is not None:
                el = app.element(snapshot.jiuwen_ref)
                res = el.focus()
                return EngineActionResult(
                    ok=True,
                    via="ax-focus",
                    detail=str(getattr(res, "detail", "")),
                    observed={"via": "ax-focus", "status": getattr(res, "status", "dispatched")},
                )
            return EngineActionResult(ok=False, via="ax-focus", error="ax_focus_failed")

        return await self._run(_el_focus)

    async def release_all(self) -> list[str]:
        released: list[str] = []
        if self._active_drag is not None:
            try:
                await self.release_drag()
                released.append("mouse_left")
            except Exception:
                pass
        released.extend(sorted(self._held - set(released)))
        self._held.clear()
        return released

    def load_app_skills(self, app_name: str | None = None) -> str:
        """Load optional local Markdown app skills/notes (openJiuwen compile-style rules)."""
        if self._skills_dir is None or not self._skills_dir.exists():
            return ""
        chunks: list[str] = []
        candidates: list[Path] = []
        if app_name:
            slug = app_name.lower().replace(" ", "-")
            for p in (self._skills_dir / f"{slug}.md", self._skills_dir / f"{app_name}.md"):
                if p.is_file():
                    candidates.append(p)
        general = self._skills_dir / "general.md"
        if general.is_file():
            candidates.append(general)
        for path in candidates:
            chunks.append(path.read_text(encoding="utf-8").strip())
        return "\n\n".join(c for c in chunks if c)[:1900]


@dataclass
class _SimControl:
    ref: int
    role: str
    title: str
    x: int
    y: int
    w: int
    h: int
    value: str = ""
    enabled: bool = True
    secure: bool = False
    layer: str | None = None
    dialog: str | None = None
    clicks: int = 0


class SimulatedEngine:
    """Deterministic headless GUI simulator for integration tests & offline demos.

    Renders genuine Pillow PNG screenshots with interactive controls, tracks every
    dispatched action, supports CJK paste, password redaction, and dynamic UI shifts
    to verify `stale_target` preemptive flushing.
    """

    def __init__(
        self,
        *,
        width: int = 1920,
        height: int = 1080,
        platform: Literal["macos", "windows", "linux"] = "linux",
        app_name: str = "DemoApp",
    ) -> None:
        self.width = width
        self.height = height
        self.platform: Literal["macos", "windows", "linux"] = platform
        self.app_name = app_name
        self.pointer: tuple[float, float] = (width / 2.0, height / 2.0)
        self.focused_ref: int | None = None
        self.scroll_y: int = 0
        self.actions: list[dict[str, Any]] = []
        self.held: set[str] = set()
        self._frame_version: int = 1
        self._controls: dict[int, _SimControl] = {
            1: _SimControl(1, "AXTextField", "Search", 200, 120, 420, 48, value=""),
            2: _SimControl(2, "AXButton", "Search", 640, 120, 140, 48),
            3: _SimControl(3, "AXTextField", "Amount", 200, 220, 300, 48, value="0"),
            4: _SimControl(4, "AXButton", "Save Draft", 200, 320, 180, 48),
            5: _SimControl(5, "AXSecureTextField", "API Password", 200, 420, 300, 48, value="super-secret", secure=True),
            6: _SimControl(
                6,
                "AXButton",
                "Delete Permanently",
                420,
                320,
                220,
                48,
                dialog="Delete report? This cannot be undone.",
            ),
        }

    def shift_control(self, ref: int, dx: int, dy: int) -> None:
        """Move a control to simulate a layout shift (for `stale_target` tests)."""
        ctrl = self._controls[ref]
        ctrl.x += dx
        ctrl.y += dy
        self._frame_version += 1

    def set_control_enabled(self, ref: int, enabled: bool) -> None:
        self._controls[ref].enabled = enabled
        self._frame_version += 1

    def get_control_value(self, ref: int) -> str:
        return self._controls[ref].value

    def get_control_clicks(self, ref: int) -> int:
        return self._controls[ref].clicks

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        await self.release_all()

    async def list_apps(self) -> list[EngineAppInfo]:
        return [EngineAppInfo(app_id=1, display_name=self.app_name, is_running=True, identifier="com.demo.app")]

    def _snapshots(self) -> tuple[ElementSnapshot, ...]:
        return tuple(
            ElementSnapshot(
                role=c.role,
                title=c.title,
                value=None if c.secure else (c.value or None),
                x=c.x,
                y=c.y,
                w=c.w,
                h=c.h,
                enabled=c.enabled,
                secure=c.secure,
                layer=c.layer,
                dialog=c.dialog,
                jiuwen_ref=c.ref,
            )
            for c in self._controls.values()
        )

    def _render_png(self) -> bytes:
        img = Image.new("RGB", (self.width, self.height), (242, 245, 250))
        draw = ImageDraw.Draw(img)
        # Top window chrome with subtle state indicator so visual diff reacts to changes.
        draw.rectangle([0, 0, self.width, 64], fill=(32, 41, 58))
        draw.text((24, 22), f"{self.app_name} v{self._frame_version} scroll={self.scroll_y}", fill=(255, 255, 255))
        for ctrl in self._controls.values():
            fill = (255, 255, 255) if "Text" in ctrl.role else (66, 133, 244)
            if not ctrl.enabled:
                fill = (190, 196, 205)
            elif ctrl.secure:
                fill = (255, 235, 235)
            outline = (255, 165, 0) if ctrl.ref == self.focused_ref else (80, 90, 110)
            draw.rectangle([ctrl.x, ctrl.y, ctrl.x + ctrl.w, ctrl.y + ctrl.h], fill=fill, outline=outline, width=3)
            label = f"{ctrl.title}: {ctrl.value}" if ctrl.value else ctrl.title
            text_color = (20, 20, 20) if "Text" in ctrl.role or not ctrl.enabled else (255, 255, 255)
            draw.text((ctrl.x + 12, ctrl.y + 14), label, fill=text_color)
        # Draw cursor marker.
        px, py = int(self.pointer[0]), int(self.pointer[1])
        draw.ellipse([px - 6, py - 6, px + 6, py + 6], fill=(220, 50, 50))
        buf = BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    async def observe(
        self,
        *,
        target_app: str | None = None,
        include_tree: bool = True,
        visual: Literal["auto", "always", "never"] = "never",
    ) -> EngineObservation:
        snaps = self._snapshots() if include_tree else ()
        focused = next((s for s in snaps if s.jiuwen_ref == self.focused_ref), None)
        return EngineObservation(
            screenshot_bytes=self._render_png(),
            width=self.width,
            height=self.height,
            captured_ts=time.monotonic(),
            elements=snaps,
            text="\n".join(f'[{s.jiuwen_ref}] {s.role} "{s.title}" ({s.x}, {s.y}, {s.w}, {s.h})' for s in snaps),
            frontmost_app=target_app or self.app_name,
            focused_element=focused,
        )

    def _hit_control(self, x: float, y: float) -> _SimControl | None:
        for ctrl in self._controls.values():
            if ctrl.x <= x <= ctrl.x + ctrl.w and ctrl.y <= y <= ctrl.y + ctrl.h:
                return ctrl
        return None

    async def click(
        self,
        x: float,
        y: float,
        *,
        button: Literal["left", "right", "middle"] = "left",
        count: int = 1,
        target_app: str | None = None,
    ) -> EngineActionResult:
        self.pointer = (x, y)
        hit = self._hit_control(x, y)
        if hit is not None and hit.enabled:
            hit.clicks += count
            self.focused_ref = hit.ref
        self._frame_version += 1
        self.actions.append({"op": "click", "x": x, "y": y, "button": button, "count": count, "hit": hit.ref if hit else None})
        via = "pid-events" if target_app else "hid-events"
        return EngineActionResult(ok=True, via=via, observed={"via": via})

    async def move(self, x: float, y: float, *, target_app: str | None = None) -> EngineActionResult:
        self.pointer = (x, y)
        self.actions.append({"op": "move", "x": x, "y": y})
        return EngineActionResult(ok=True, via="hid-events", observed={"via": "hid-events"})

    async def drag(
        self, x1: float, y1: float, x2: float, y2: float, *, target_app: str | None = None
    ) -> EngineActionResult:
        self.pointer = (x2, y2)
        self._frame_version += 1
        self.actions.append({"op": "drag", "x1": x1, "y1": y1, "x2": x2, "y2": y2})
        via = "pid-events" if target_app else "hid-events"
        return EngineActionResult(ok=True, via=via, observed={"via": via})

    async def begin_drag(self, x: float, y: float, *, target_app: str | None = None) -> EngineActionResult:
        self.pointer = (x, y)
        self.held.add("mouse_left")
        self.actions.append({"op": "begin_drag", "x": x, "y": y})
        return EngineActionResult(ok=True, via="hid-events", observed={"via": "hid-events"})

    async def release_drag(self) -> EngineActionResult:
        self.held.discard("mouse_left")
        self.actions.append({"op": "release_drag"})
        return EngineActionResult(ok=True, via="hid-events", observed={"via": "hid-events"})

    async def scroll(
        self, x: float, y: float, dx: float, dy: float, *, target_app: str | None = None
    ) -> EngineActionResult:
        self.pointer = (x, y)
        self.scroll_y += int(dy)
        self._frame_version += 1
        self.actions.append({"op": "scroll", "x": x, "y": y, "dx": dx, "dy": dy})
        via = "pid-events" if target_app else "hid-events"
        return EngineActionResult(ok=True, via=via, observed={"via": via})

    async def type_text(
        self, text: str, *, target_app: str | None = None, prefer_paste_cjk: bool = True
    ) -> EngineActionResult:
        pasted = prefer_paste_cjk and needs_clipboard_paste(text)
        if self.focused_ref is not None and self.focused_ref in self._controls:
            self._controls[self.focused_ref].value += text
        self._frame_version += 1
        self.actions.append({"op": "type", "text": text, "pasted": pasted})
        via = "ax-insert" if pasted else ("pid-events" if target_app else "hid-events")
        return EngineActionResult(ok=True, via=via, observed={"via": via, "pasted": pasted})

    async def press_keys(self, keys: list[str], *, target_app: str | None = None) -> EngineActionResult:
        chord = translate_combo(keys, platform=self.platform)
        self._frame_version += 1
        self.actions.append({"op": "press", "keys": list(keys), "chord": chord})
        via = "pid-events" if target_app else "hid-events"
        return EngineActionResult(ok=True, via=via, observed={"via": via, "chord": chord})

    async def open_target(self, name: str) -> EngineActionResult:
        self.app_name = name
        self._frame_version += 1
        self.actions.append({"op": "open", "name": name})
        return EngineActionResult(ok=True, via="ax-press", observed={"via": "ax-press", "open": "app", "opened_app": name})

    async def element_press(
        self, snapshot: ElementSnapshot, *, target_app: str | None = None
    ) -> EngineActionResult:
        if snapshot.jiuwen_ref in self._controls:
            ctrl = self._controls[snapshot.jiuwen_ref]
            if not ctrl.enabled:
                return EngineActionResult(ok=False, via="ax-press", error="element_disabled")
            ctrl.clicks += 1
            self.focused_ref = ctrl.ref
        self._frame_version += 1
        self.actions.append({"op": "el_press", "ref": snapshot.jiuwen_ref, "title": snapshot.title})
        return EngineActionResult(ok=True, via="ax-press", observed={"via": "ax-press"})

    async def element_type(
        self,
        snapshot: ElementSnapshot,
        text: str,
        *,
        target_app: str | None = None,
        prefer_paste_cjk: bool = True,
    ) -> EngineActionResult:
        pasted = prefer_paste_cjk and needs_clipboard_paste(text)
        if snapshot.jiuwen_ref in self._controls:
            ctrl = self._controls[snapshot.jiuwen_ref]
            ctrl.value += text
            self.focused_ref = ctrl.ref
        self._frame_version += 1
        self.actions.append({"op": "el_type", "ref": snapshot.jiuwen_ref, "text": text, "pasted": pasted})
        return EngineActionResult(ok=True, via="ax-insert", observed={"via": "ax-insert", "pasted": pasted})

    async def element_focus(
        self, snapshot: ElementSnapshot, *, target_app: str | None = None
    ) -> EngineActionResult:
        if snapshot.jiuwen_ref in self._controls:
            self.focused_ref = snapshot.jiuwen_ref
            self._frame_version += 1
            self.actions.append({"op": "el_focus", "ref": snapshot.jiuwen_ref})
            return EngineActionResult(ok=True, via="ax-focus", observed={"via": "ax-focus"})
        return EngineActionResult(ok=False, via="ax-focus", error="ax_focus_failed")

    async def release_all(self) -> list[str]:
        released = sorted(self.held)
        self.held.clear()
        return released

    def load_app_skills(self, app_name: str | None = None) -> str:
        return ""
