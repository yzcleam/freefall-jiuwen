"""Client-side defense-in-depth safety barrier and confirmation policies.

Enforces Freefall protocol invariants even if the remote/local Brain sends an
unsafe command:
- ``guide`` mode refuses every mutating command.
- ``dry-run`` mode never posts OS input.
- Destructive shell/command typing and irreversible UI button targets trigger a
  synchronous barrier requiring explicit confirmation (default: deny when headless).
"""

from __future__ import annotations

import asyncio
import inspect
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from .elements import ElementSnapshot

ConfirmPolicyMode = Literal["deny", "allow", "callback"]

_DANGEROUS_TEXT_PATTERNS = (
    re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f\b", re.I),
    re.compile(r"\bsudo\b", re.I),
    re.compile(r"\bmkfs\b", re.I),
    re.compile(r"\bdd\s+if=", re.I),
    re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}", re.I),
    re.compile(r"\bformat\s+[a-z]:", re.I),
    re.compile(r"\bshutdown\b|\breboot\b", re.I),
)

_HIGH_RISK_TARGET_KEYWORDS = (
    "delete permanently",
    "permanently delete",
    "erase",
    "format disk",
    "wire transfer",
    "confirm payment",
    "place order",
    "pay now",
    "send money",
    "永久删除",
    "确认支付",
    "立即付款",
    "提交付款",
    "清空回收站",
)

_MUTATING_VERBS = frozenset(
    {
        "move",
        "click",
        "double",
        "drag",
        "scroll",
        "type",
        "press",
        "hold",
        "release",
        "open",
        "copy",
        "el_press",
        "el_type",
        "el_focus",
    }
)


@dataclass(frozen=True)
class ConfirmDecision:
    """Outcome of a client-side confirmation check."""

    approved: bool
    reason: str = ""


ConfirmCallback = Callable[[str, str], bool | Awaitable[bool]]


@dataclass
class ConfirmPolicy:
    """How the client answers `confirm.request` and local high-risk barriers."""

    mode: ConfirmPolicyMode = "deny"
    callback: ConfirmCallback | None = None

    async def evaluate(self, summary: str, reason: str = "") -> ConfirmDecision:
        if self.mode == "allow":
            return ConfirmDecision(True, "policy=allow")
        if self.mode == "callback" and self.callback is not None:
            result = self.callback(summary, reason)
            if inspect.isawaitable(result):
                result = await result
            return ConfirmDecision(bool(result), "callback")
        return ConfirmDecision(False, "headless_default_deny")


class ClientSafetyBarrier:
    """Client-side synchronous safety barrier checked before every OS action."""

    def __init__(
        self,
        *,
        confirm_policy: ConfirmPolicy | None = None,
        block_dangerous_shell: bool = True,
        confirm_high_risk_targets: bool = True,
    ) -> None:
        self.confirm_policy = confirm_policy or ConfirmPolicy(mode="deny")
        self.block_dangerous_shell = block_dangerous_shell
        self.confirm_high_risk_targets = confirm_high_risk_targets

    async def check(
        self,
        *,
        verb: str,
        raw_line: str,
        mode: str,
        text: str | None = None,
        element: ElementSnapshot | None = None,
    ) -> tuple[bool, str | None]:
        """Check whether a command may execute on the OS.

        Returns ``(allowed, error_message)``.
        """
        # 1. Guide mode NEVER executes mutating commands (Freefall protocol rule).
        if mode == "guide" and verb in _MUTATING_VERBS:
            return False, "guide_mode: Guide never acts"

        # 2. Hard-block clearly destructive shell payloads in live modes.
        if mode != "dry-run" and self.block_dangerous_shell and text:
            for pattern in _DANGEROUS_TEXT_PATTERNS:
                if pattern.search(text):
                    decision = await self.confirm_policy.evaluate(
                        f"Dangerous command text: {raw_line}",
                        reason="dangerous_shell_text",
                    )
                    if not decision.approved:
                        return False, f"safety_barrier: blocked dangerous text ({decision.reason})"

        # 3. High-risk irreversible element barrier (payment / permanent delete).
        if mode != "dry-run" and self.confirm_high_risk_targets and element is not None:
            haystack = " ".join(
                part.lower()
                for part in (element.title, element.label, element.dialog, element.help_text)
                if part
            )
            if any(keyword in haystack for keyword in _HIGH_RISK_TARGET_KEYWORDS):
                decision = await self.confirm_policy.evaluate(
                    f"High-risk target {element.canonical_role} {element.primary_name!r}: {raw_line}",
                    reason="high_risk_target",
                )
                if not decision.approved:
                    return False, f"safety_barrier: high-risk target denied ({decision.reason})"

        return True, None


async def interactive_cli_confirm(summary: str, reason: str = "") -> bool:
    """Prompt the terminal user asynchronously without blocking the event loop."""

    def _prompt() -> bool:
        tag = f" [{reason}]" if reason else ""
        try:
            ans = input(f"\n[Safety Barrier{tag}] Allow `{summary}`? [y/N]: ").strip().lower()
        except EOFError:
            return False
        return ans in {"y", "yes"}

    return await asyncio.to_thread(_prompt)
