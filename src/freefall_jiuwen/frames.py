"""CPU-only change-gated screenshot processor, privacy redactor, and coordinate mapper.

Designed for zero-GPU client machines:
- Downscales openJiuwen source screenshots to ``max_width`` (default 1280px) and
  encodes JPEG so cloud VLMs stay fast and cheap.
- Masks sensitive rectangles (password fields, excluded regions) in solid black
  *before* JPEG encoding so secrets never leave the device.
- Computes fast CPU pixel diffs (using a downsampled diff grid + Pillow ``ImageChops``)
  to suppress static frames and tiny cursor-blink / banner-loop noise while preserving
  exact ``changed_rect`` metadata for Freefall's Brain.
- Maintains exact affine mapping between Freefall JPEG frame pixels and openJiuwen
  source screenshot pixels (letting openJiuwen handle OS DPI & window offsets).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from io import BytesIO
from typing import Iterable

from PIL import Image, ImageChops, ImageDraw


@dataclass(frozen=True)
class RedactRect:
    """Rectangle in source screenshot pixels to black out before JPEG encoding."""

    x: int
    y: int
    w: int
    h: int
    reason: str = "secure_field"


@dataclass(frozen=True)
class FramePacket:
    """Processed frame ready for Freefall binary media + `media.frame.meta` emission."""

    seq: int
    jpeg: bytes
    width: int
    height: int
    source_width: int
    source_height: int
    captured_ts: float
    sent_ts: float
    changed: bool
    changed_rect: tuple[int, int, int, int] | None
    change_ratio: float
    scale_x: float
    scale_y: float
    redacted_count: int = 0

    def frame_to_source(self, x: float, y: float) -> tuple[float, float]:
        """Map a coordinate in Freefall JPEG frame pixels back to openJiuwen source pixels."""
        sx = max(0.0, min(float(self.source_width - 1), float(x) * self.scale_x))
        sy = max(0.0, min(float(self.source_height - 1), float(y) * self.scale_y))
        return (sx, sy)

    def source_to_frame_rect(self, x: float, y: float, w: float, h: float) -> tuple[int, int, int, int]:
        """Map a rectangle in openJiuwen source pixels into Freefall JPEG frame pixels."""
        fx = round(x / self.scale_x) if self.scale_x > 0 else round(x)
        fy = round(y / self.scale_y) if self.scale_y > 0 else round(y)
        fw = max(1, round(w / self.scale_x)) if self.scale_x > 0 else max(1, round(w))
        fh = max(1, round(h / self.scale_y)) if self.scale_y > 0 else max(1, round(h))
        return (fx, fy, fw, fh)


@dataclass
class ChangeGatedFrameProcessor:
    """Stateful change-gated frame encoder that suppresses redundant frames."""

    max_width: int = 1280
    jpeg_quality: int = 75
    min_change_ratio: float = 0.0015  # ~0.15% of frame pixels must change
    pixel_delta_threshold: int = 12  # ignore minor JPEG/subpixel jitter
    heartbeat_interval_s: float = 5.0
    suppress_repeat_region_hits: int = 4  # drop looping banners after N identical-bbox hits

    _seq: int = field(default=0, init=False)
    _prev_thumb: Image.Image | None = field(default=None, init=False)
    _prev_jpeg: bytes | None = field(default=None, init=False)
    _prev_size: tuple[int, int] | None = field(default=None, init=False)
    _last_emit_t: float = field(default=0.0, init=False)
    _last_changed_rect: tuple[int, int, int, int] | None = field(default=None, init=False)
    _same_rect_streak: int = field(default=0, init=False)
    _latest_packet: FramePacket | None = field(default=None, init=False)

    @property
    def latest(self) -> FramePacket | None:
        return self._latest_packet

    @property
    def seq(self) -> int:
        return self._seq

    def reset(self) -> None:
        """Clear diff baseline (e.g. when target app or capture mode changes)."""
        self._prev_thumb = None
        self._prev_jpeg = None
        self._prev_size = None
        self._last_changed_rect = None
        self._same_rect_streak = 0

    def process(
        self,
        raw_image_bytes: bytes | bytearray,
        *,
        captured_ts: float,
        now_ts: float | None = None,
        redact_rects: Iterable[RedactRect] = (),
        force: bool = False,
        ui_tree_changed: bool = False,
    ) -> FramePacket | None:
        """Decode, redact, downscale, diff, and optionally emit a `FramePacket`.

        Returns ``None`` if the screen did not change meaningfully (and neither
        ``force`` nor ``ui_tree_changed`` nor heartbeat interval fired).
        """
        now = float(now_ts if now_ts is not None else time.monotonic())
        with Image.open(BytesIO(bytes(raw_image_bytes))) as opened:
            img = opened.convert("RGB")

        src_w, src_h = img.size
        if src_w <= 0 or src_h <= 0:
            raise ValueError(f"invalid source image size: {src_w}x{src_h}")

        # 1. Privacy redaction BEFORE resize/encode so secrets never leak across edges.
        redact_list = list(redact_rects)
        if redact_list:
            drawer = ImageDraw.Draw(img)
            for rect in redact_list:
                x0 = max(0, rect.x)
                y0 = max(0, rect.y)
                x1 = min(src_w, rect.x + max(0, rect.w))
                y1 = min(src_h, rect.y + max(0, rect.h))
                if x1 > x0 and y1 > y0:
                    drawer.rectangle([x0, y0, x1, y1], fill=(0, 0, 0))

        # 2. Downscale long edge to `max_width` preserving aspect ratio.
        long_edge = max(src_w, src_h)
        if self.max_width > 0 and long_edge > self.max_width:
            ratio = self.max_width / float(long_edge)
            dst_w = max(1, round(src_w * ratio))
            dst_h = max(1, round(src_h * ratio))
            resized = img.resize((dst_w, dst_h), Image.Resampling.BILINEAR)
        else:
            dst_w, dst_h = src_w, src_h
            resized = img

        scale_x = src_w / float(dst_w)
        scale_y = src_h / float(dst_h)

        # 3. Fast CPU change detection on a lightweight grayscale thumbnail (max 320px).
        thumb_w = min(dst_w, 320)
        thumb_h = max(1, round(dst_h * (thumb_w / float(dst_w))))
        thumb = resized.convert("L").resize((thumb_w, thumb_h), Image.Resampling.BILINEAR)

        changed = True
        changed_rect: tuple[int, int, int, int] | None = None
        change_ratio = 1.0

        if self._prev_thumb is not None and self._prev_size == (dst_w, dst_h):
            diff = ImageChops.difference(self._prev_thumb, thumb)
            threshold = self.pixel_delta_threshold
            mask = diff.point(lambda p: 255 if p > threshold else 0)
            bbox = mask.getbbox()
            if bbox is None:
                changed = False
                change_ratio = 0.0
            else:
                # Count changed pixels quickly via histogram[255].
                changed_px = mask.histogram()[255]
                total_px = max(1, thumb_w * thumb_h)
                change_ratio = changed_px / float(total_px)
                sx = dst_w / float(thumb_w)
                sy = dst_h / float(thumb_h)
                rx0 = max(0, int(bbox[0] * sx))
                ry0 = max(0, int(bbox[1] * sy))
                rx1 = min(dst_w, int((bbox[2] + 1) * sx))
                ry1 = min(dst_h, int((bbox[3] + 1) * sy))
                changed_rect = (rx0, ry0, max(1, rx1 - rx0), max(1, ry1 - ry0))
                changed = change_ratio >= self.min_change_ratio

        # 4. Suppress looping animations (ads / spinners) when the exact same small
        # bounding box toggles repeatedly and the UI tree did not shift.
        if (
            changed
            and not force
            and not ui_tree_changed
            and changed_rect is not None
            and self._last_changed_rect is not None
            and change_ratio < 0.15
            and _rects_near(changed_rect, self._last_changed_rect, tolerance=8)
        ):
            self._same_rect_streak += 1
            if self._same_rect_streak >= self.suppress_repeat_region_hits:
                changed = False
        elif changed:
            self._last_changed_rect = changed_rect
            self._same_rect_streak = 0

        heartbeat_due = (
            self._prev_jpeg is not None
            and self.heartbeat_interval_s > 0
            and (now - self._last_emit_t) >= self.heartbeat_interval_s
        )

        if not (force or changed or ui_tree_changed or heartbeat_due or self._prev_jpeg is None):
            return None

        # 5. Reuse cached JPEG on pure heartbeat when pixels didn't change (saves CPU & Freefall decode).
        if not changed and not force and self._prev_jpeg is not None and self._prev_size == (dst_w, dst_h):
            jpeg_bytes = self._prev_jpeg
        else:
            buf = BytesIO()
            resized.save(buf, format="JPEG", quality=self.jpeg_quality, optimize=False)
            jpeg_bytes = buf.getvalue()
            self._prev_thumb = thumb
            self._prev_jpeg = jpeg_bytes
            self._prev_size = (dst_w, dst_h)

        self._seq += 1
        self._last_emit_t = now
        packet = FramePacket(
            seq=self._seq,
            jpeg=jpeg_bytes,
            width=dst_w,
            height=dst_h,
            source_width=src_w,
            source_height=src_h,
            captured_ts=min(float(captured_ts), now),
            sent_ts=now,
            changed=changed,
            changed_rect=changed_rect if changed else None,
            change_ratio=change_ratio,
            scale_x=scale_x,
            scale_y=scale_y,
            redacted_count=len(redact_list),
        )
        self._latest_packet = packet
        return packet


def _rects_near(a: tuple[int, int, int, int], b: tuple[int, int, int, int], *, tolerance: int) -> bool:
    return all(abs(av - bv) <= tolerance for av, bv in zip(a, b, strict=True))
