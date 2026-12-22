"""Unified CLI for launching Freefall Brain + openJiuwen Desktop Adapter.

Subcommands:
- ``freefall-jiuwen run``    Start Freefall Brain (in-process) + JiuwenFreefallClient and run a task or REPL.
- ``freefall-jiuwen client`` Connect JiuwenFreefallClient to an external running Freefall Brain WebSocket.
- ``freefall-jiuwen doctor`` Verify environment, Freefall Brain, openJiuwen SDK, and API keys.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import sys
from contextlib import suppress
from pathlib import Path
from typing import Literal

from websockets.asyncio.server import serve as ws_serve

from freefall.config import load_config
from freefall.server import Hub

from .adapter import AdapterConfig, JiuwenFreefallClient
from .engine import DesktopEngine, OpenJiuwenEngine, SimulatedEngine
from .safety import ClientSafetyBarrier, ConfirmPolicy, interactive_cli_confirm


def _build_engine(
    engine_name: str,
    *,
    platform: Literal["macos", "windows", "linux"] | None,
    skills_dir: str | None,
) -> DesktopEngine:
    if engine_name == "simulated":
        return SimulatedEngine(platform=platform or "linux")
    return OpenJiuwenEngine(platform=platform, skills_dir=skills_dir)


def _build_safety(confirm_mode: str) -> ClientSafetyBarrier:
    if confirm_mode == "allow":
        policy = ConfirmPolicy(mode="allow")
    elif confirm_mode == "prompt":
        policy = ConfirmPolicy(mode="callback", callback=interactive_cli_confirm)
    else:
        policy = ConfirmPolicy(mode="deny")
    return ClientSafetyBarrier(confirm_policy=policy)


async def _run_integrated(args: argparse.Namespace) -> int:
    cfg = load_config(
        args.config,
        {
            "provider": args.provider,
            "decider": args.decider,
            "max_turns": args.max_turns,
            "fps": args.fps,
        },
    )
    owner_token = secrets.token_hex(32)
    hub = Hub(cfg, owner_token=owner_token)

    engine = _build_engine(args.engine, platform=args.platform, skills_dir=args.skills_dir)
    memory_text = Path(args.skill_file).read_text(encoding="utf-8") if args.skill_file else ""

    async with ws_serve(hub.websocket, "127.0.0.1", args.port, max_size=16 * 1024 * 1024) as server:
        sock = next(iter(server.sockets))
        bound_port = sock.getsockname()[1]
        ws_url = f"ws://127.0.0.1:{bound_port}/v1/session"

        adapter_cfg = AdapterConfig(
            ws_url=ws_url,
            mode=args.mode,
            target_app=args.target_app,
            drive_consent=args.drive_consent,
            confirmations=not args.no_confirmations,
            max_width=args.max_width,
            active_fps=args.fps,
            visual_ocr=args.visual,
            owner_token=owner_token,
            memory_text=memory_text,
        )

        def _printer(env: dict) -> None:
            if not args.verbose:
                return
            t = env.get("type")
            if t in ("computer.label.updated", "say", "error", "clock.report", "task.updated"):
                print(f"[{t}] {json.dumps(env.get('data', {}), ensure_ascii=False)}", flush=True)

        async with JiuwenFreefallClient(
            engine,
            adapter_cfg,
            safety=_build_safety(args.confirm_policy),
            on_event=_printer,
        ) as client:
            if args.text:
                summary = await client.run_task(args.text, timeout=args.timeout)
                print(
                    json.dumps(
                        {
                            "task_id": summary.task_id,
                            "state": summary.state,
                            "elapsed_ms": round(summary.elapsed_ms, 1),
                            "notes": summary.notes,
                            "said": summary.said,
                            "errors": summary.errors,
                            "clocks": summary.clocks,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 0 if summary.state == "done" else 1

            print(
                f"freefall-jiuwen ready | engine={args.engine} | provider={cfg.provider} "
                f"| decider={cfg.decider} | mode={args.mode}"
            )
            print("Type a task and press Enter (type /stop to interrupt, /quit to exit).")
            while True:
                try:
                    line = (await asyncio.to_thread(input, "\n> ")).strip()
                except (EOFError, KeyboardInterrupt):
                    break
                if not line:
                    continue
                if line in ("/quit", "/exit"):
                    break
                if line == "/stop":
                    await client.interrupt(scope="escape")
                    print("Interrupted current task.")
                    continue
                summary = await client.run_task(line, timeout=args.timeout)
                print(f"state={summary.state} elapsed={summary.elapsed_ms:.0f}ms notes={summary.notes}")
                if summary.said:
                    print("say:", " | ".join(summary.said))
                if summary.errors:
                    print("errors:", summary.errors)
            return 0


async def _run_client_only(args: argparse.Namespace) -> int:
    engine = _build_engine(args.engine, platform=args.platform, skills_dir=args.skills_dir)
    memory_text = Path(args.skill_file).read_text(encoding="utf-8") if args.skill_file else ""
    adapter_cfg = AdapterConfig(
        ws_url=args.url,
        mode=args.mode,
        target_app=args.target_app,
        drive_consent=args.drive_consent,
        confirmations=not args.no_confirmations,
        max_width=args.max_width,
        active_fps=args.fps,
        visual_ocr=args.visual,
        memory_text=memory_text,
    )
    async with JiuwenFreefallClient(
        engine,
        adapter_cfg,
        safety=_build_safety(args.confirm_policy),
    ) as client:
        if args.text:
            summary = await client.run_task(args.text, timeout=args.timeout)
            print(json.dumps(summary.__dict__, ensure_ascii=False, indent=2))
            return 0 if summary.state == "done" else 1
        print(f"Connected to {args.url} (session={client.session_id}). Ctrl+C to disconnect.")
        stop = asyncio.Event()
        with suppress(KeyboardInterrupt):
            await stop.wait()
        return 0


def _run_doctor() -> int:
    checks: list[tuple[str, str, str]] = []
    checks.append(("Python", "ok", sys.version.split()[0]))
    try:
        import freefall

        checks.append(("freefall", "ok", f"v{getattr(freefall, '__version__', 'unknown')}"))
    except Exception as exc:
        checks.append(("freefall", "MISSING", str(exc)))

    try:
        import computer_use

        checks.append(("openJiuwen computer_use", "ok", f"v{getattr(computer_use, '__version__', 'unknown')}"))
    except Exception as exc:
        checks.append(
            (
                "openJiuwen computer_use",
                "NOT INSTALLED (simulated engine still works)",
                f"{type(exc).__name__}: {exc}",
            )
        )

    for env_name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "DEEPSEEK_API_KEY", "OPENROUTER_API_KEY"):
        present = bool(os.environ.get(env_name))
        checks.append((env_name, "set" if present else "unset", "cloud provider key"))

    for name, status, detail in checks:
        print(f"  {name:<26} [{status}]  {detail}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="freefall-jiuwen", description="Freefall Brain × openJiuwen Desktop Adapter")
    sub = p.add_subparsers(dest="cmd", required=True)

    def _add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--engine", choices=("jiuwen", "simulated"), default="jiuwen")
        sp.add_argument("--mode", choices=("dry-run", "background", "drive", "guide"), default="dry-run")
        sp.add_argument("--platform", choices=("macos", "windows", "linux"), default=None)
        sp.add_argument("--target-app", default=None, help="Bind capture & AX elements to one target app")
        sp.add_argument("--drive-consent", action="store_true", help="Explicitly allow live Drive mode")
        sp.add_argument("--no-confirmations", action="store_true")
        sp.add_argument("--confirm-policy", choices=("deny", "prompt", "allow"), default="prompt")
        sp.add_argument("--max-width", type=int, default=1280)
        sp.add_argument("--fps", type=float, default=3.0)
        sp.add_argument("--visual", choices=("never", "auto", "always"), default="never")
        sp.add_argument("--skills-dir", default=None, help="Directory of per-app Markdown skills/rules")
        sp.add_argument("--skill-file", default=None, help="Single Markdown file injected via memory.set")
        sp.add_argument("--text", default=None, help="One-shot task text (omit for interactive REPL)")
        sp.add_argument("--timeout", type=float, default=90.0)
        sp.add_argument("-v", "--verbose", action="store_true")

    sp_run = sub.add_parser("run", help="Run in-process Freefall Brain + Jiuwen adapter together")
    _add_common(sp_run)
    sp_run.add_argument("--provider", default="fake:demo", help="e.g. openai:gpt-6-luna, anthropic:claude-haiku-5-5, gemini:gemini-3.1-flash-lite, fake:demo")
    sp_run.add_argument("--decider", default="local", help="e.g. local, openai-decisions, jev, gemini-decision")
    sp_run.add_argument("--max-turns", type=int, default=8)
    sp_run.add_argument("--port", type=int, default=0, help="Loopback WebSocket port (0 = ephemeral)")
    sp_run.add_argument("--config", default=None)

    sp_client = sub.add_parser("client", help="Connect Jiuwen adapter to an existing Freefall Brain WS")
    _add_common(sp_client)
    sp_client.add_argument("--url", default="ws://127.0.0.1:8765/v1/session")

    sub.add_parser("doctor", help="Check environment, SDKs, and API keys")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "doctor":
        return _run_doctor()
    if args.cmd == "run":
        return asyncio.run(_run_integrated(args))
    if args.cmd == "client":
        return asyncio.run(_run_client_only(args))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
