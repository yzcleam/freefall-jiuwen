"""Hybrid Execution Router: prefer structured CLI/DOM/MCP routes, fallback to GUI.

GUI pixel clicking should be the fallback, not the first choice. Register fast,
deterministic structured handlers (shell/file ops, browser CDP, MCP tools, or
openJiuwen compiled app methods) so matching tasks bypass cloud VLM latency
completely while anything else falls through to ``JiuwenFreefallClient``.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from .adapter import JiuwenFreefallClient, TaskRunSummary

RouteHandler = Callable[[str, re.Match[str]], Any | Awaitable[Any]]


@dataclass(frozen=True)
class HybridRouteMatch:
    """Result when a structured fast route handled the request directly."""

    route_name: str
    output: Any
    via: str = "structured"


@dataclass
class _RegisteredRoute:
    name: str
    pattern: re.Pattern[str]
    handler: RouteHandler
    priority: int = 0


@dataclass
class HybridRouter:
    """Routes user intents to structured tools first, falling back to GUI streaming."""

    gui_client: JiuwenFreefallClient | None = None
    _routes: list[_RegisteredRoute] = field(default_factory=list, init=False)

    def register(
        self,
        name: str,
        pattern: str | re.Pattern[str],
        handler: RouteHandler,
        *,
        priority: int = 0,
    ) -> None:
        """Register a structured fast-path route (higher priority checked first)."""
        compiled = re.compile(pattern, re.I) if isinstance(pattern, str) else pattern
        self._routes.append(_RegisteredRoute(name=name, pattern=compiled, handler=handler, priority=priority))
        self._routes.sort(key=lambda r: r.priority, reverse=True)

    async def execute(self, request: str, *, timeout: float = 90.0) -> HybridRouteMatch | TaskRunSummary:
        """Execute ``request`` via the highest-priority structured route, else GUI."""
        for route in self._routes:
            match = route.pattern.search(request)
            if match is None:
                continue
            out = route.handler(request, match)
            if inspect.isawaitable(out):
                out = await out
            return HybridRouteMatch(route_name=route.name, output=out)

        if self.gui_client is None:
            raise RuntimeError(f"no structured route matched {request!r} and no gui_client is attached")
        return await self.gui_client.run_task(request, timeout=timeout)
