"""Freefall × openJiuwen streaming async computer-use integration.

Combines:
- Freefall Brain: line-by-line streaming command dispatch, 1ms local instant
  commands, fast Decision/Planner cloud split, safety gate, and 6-clock telemetry.
- openJiuwen ComputerUseEngine: cross-platform (macOS / Windows / Linux) desktop
  observation, accessibility tree, DPI-aware coordinate mapping, and clipboard-safe
  text injection.
"""

from .adapter import AdapterConfig, JiuwenFreefallClient, TaskRunSummary
from .elements import ElementBinding, ElementBridge, ElementSnapshot
from .engine import (
    DesktopEngine,
    EngineActionResult,
    EngineAppInfo,
    EngineObservation,
    OpenJiuwenEngine,
    SimulatedEngine,
)
from .frames import ChangeGatedFrameProcessor, FramePacket, RedactRect
from .hybrid import HybridRouteMatch, HybridRouter
from .keys import translate_combo, translate_key
from .protocol import MEDIA_HEADER, MEDIA_KIND_AUDIO_IN, MEDIA_KIND_SCREEN, MEDIA_KIND_VOICE_OUT
from .safety import ClientSafetyBarrier, ConfirmDecision, ConfirmPolicy

__version__ = "0.1.0"

__all__ = [
    "AdapterConfig",
    "ChangeGatedFrameProcessor",
    "ClientSafetyBarrier",
    "ConfirmDecision",
    "ConfirmPolicy",
    "DesktopEngine",
    "ElementBinding",
    "ElementBridge",
    "ElementSnapshot",
    "EngineActionResult",
    "EngineAppInfo",
    "EngineObservation",
    "FramePacket",
    "HybridRouteMatch",
    "HybridRouter",
    "JiuwenFreefallClient",
    "MEDIA_HEADER",
    "MEDIA_KIND_AUDIO_IN",
    "MEDIA_KIND_SCREEN",
    "MEDIA_KIND_VOICE_OUT",
    "OpenJiuwenEngine",
    "RedactRect",
    "SimulatedEngine",
    "TaskRunSummary",
    "__version__",
    "translate_combo",
    "translate_key",
]
