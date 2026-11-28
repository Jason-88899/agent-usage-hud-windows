"""Official-logo-to-bot morph & motion engine adapted from jazzenchen/agent-hud-open.

Loads the official 640x640 PNG brand icons (``chatgpt.png``, ``antigravity.png``,
``deepseek.png``), computes 360-sample radial contours and 60x60 diffused color
fields (``bot-field.ts`` / ``bot-form.ts``), and drives the 60fps hover morph,
greeting hop, DeepSeek fin wave, spherical eye gaze, blinking, and random
micro-acts (``bot-motion.ts`` / ``bot-acts.ts`` / ``bot-pose.ts`` / ``bot-face.ts``).

At rest (``hovered == False``), ``morph`` converges to ``0.0`` so each slot shows
its crisp official model logo in both Light and Dark themes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import math
from pathlib import Path
import random
from typing import Sequence

from PIL import Image
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen

from agent_hud.models import AgentStatus
from agent_hud.ui.theme import LIGHT_PALETTE, ThemePalette

_ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"

_ASSET_FILES: dict[str, str] = {
    "openai": "chatgpt.png",
    "antigravity": "antigravity.png",
    "deepseek": "deepseek.png",
}

# ---------------------------------------------------------------------------
# Easing & BotMoves curves (ported from bot-moves.ts)
# ---------------------------------------------------------------------------


def ease_in_out(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return 2.0 * x * x if x < 0.5 else 1.0 - ((-2.0 * x + 2.0) ** 2) / 2.0


def ease_out(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return 1.0 - (1.0 - x) ** 3


def ease_out_back(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return 1.0 + 2.70158 * ((x - 1.0) ** 3) + 1.70158 * ((x - 1.0) ** 2)


class BotMoves:
    """Timing and curve constants matching BotMoves.swift / bot-moves.ts."""

    PONDER_GAZE = (0.4, -0.7)
    PONDER_TILT = 5.0
    PONDER_PERIOD = 2.5
    BEAT = 0.125
    BURST = 3.0
    CYCLE = 4.5
    BUSY_SPIN = 14.0
    FULL_WAIT = 8.0
    FIRST_MOVE = 1.2
    HOP_SECONDS = 0.30
    PADDLE = 14.0
    FIN_WAVE_SECONDS = 0.90
    CHEER_START = 0.30
    CHEER_SECONDS = 1.20

    @staticmethod
    def ponder_side(now: float) -> int:
        return 1 if int(math.floor(now / 2.5 + 1e-6)) % 2 == 0 else -1

    @staticmethod
    def in_burst(elapsed: float) -> bool:
        return (max(0.0, elapsed) % 4.5) < (3.0 - 1e-6)

    @classmethod
    def bob(cls, elapsed: float) -> float:
        t = max(0.0, elapsed)
        if cls.in_burst(t) and int(math.floor(t / 0.125 + 1e-6)) % 2 == 1:
            return 0.04
        return 0.0

    @staticmethod
    def hop(elapsed: float) -> float:
        if elapsed < 0.0 or elapsed >= 0.3:
            return 0.0
        x = elapsed / 0.3
        return -0.06 * 4.0 * x * (1.0 - x)

    @staticmethod
    def shake(elapsed: float) -> float:
        if 0.0 <= elapsed < 0.5:
            return 0.05 * math.sin(2.0 * math.pi * 6.0 * elapsed) * (1.0 - elapsed / 0.5)
        return 0.0

    @staticmethod
    def fin_flap(elapsed: float) -> float:
        if 0.0 <= elapsed < 0.3:
            return 32.0 * math.sin((math.pi * elapsed) / 0.3)
        return 0.0

    @staticmethod
    def fin_wave(elapsed: float) -> float:
        if elapsed < 0.0 or elapsed >= 0.9:
            return 0.0
        up = ease_in_out(min(1.0, elapsed / 0.18)) * ease_in_out(
            min(1.0, (0.9 - elapsed) / 0.18)
        )
        return up * (34.0 + 12.0 * math.sin((2.0 * math.pi * (elapsed - 0.18)) / 0.27))

    @staticmethod
    def cheer(age: float) -> float:
        t = age - 0.3
        if 0.0 <= t < 1.2:
            return 30.0 * abs(math.sin((math.pi * t) / 0.4))
        return 0.0


# ---------------------------------------------------------------------------
# Bot specifications & BotForm loader (ported from bot-spec.ts, bot-form.ts, bot-field.ts)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FinSpec:
    root: tuple[float, float]
    angle: float
    length: float
    base: float
    tip: float
    sweep: float
    hand: int  # -1 left, 1 right, 0 tail


@dataclass(frozen=True)
class EyeSpec:
    height: float = 0.62
    width: float = 0.25
    round: float = 1.0
    spread: float = 0.34
    across: float | None = None


@dataclass(frozen=True)
class BotSpec:
    key: str
    radius: float = 0.36
    center: tuple[float, float] = (0.5, 0.5)
    reach: float = 1.0
    face: tuple[float, float] = (0.0, 0.0)
    eye: EyeSpec = field(default_factory=EyeSpec)
    spin: float = 0.0
    settle: float = 0.0
    outline_keep: float | None = None
    outline_smooth: int = 0
    crosses_eyes: bool = False
    fins: tuple[FinSpec, ...] = ()
    soft_boxes: tuple[tuple[float, float, float, float], ...] = ()
    soft_color: str = "#c9d4ff"


BOT_SPECS: dict[str, BotSpec] = {
    "openai": BotSpec(
        key="openai",
        radius=0.37,
        center=(0.5, 0.5),
        reach=1.0,
        face=(0.0, 0.0),
        eye=EyeSpec(height=0.62, width=0.25, round=1.0, spread=0.34),
        spin=7.0,
        outline_keep=1.1,
        outline_smooth=5,
        crosses_eyes=True,
    ),
    "antigravity": BotSpec(
        key="antigravity",
        radius=0.36,
        center=(0.5, 0.5),
        reach=0.75,
        face=(0.0, -0.2),
        eye=EyeSpec(height=0.62, width=0.25, round=1.0, spread=0.34),
        settle=0.093,
        outline_keep=0.5,
        outline_smooth=16,
    ),
    "deepseek": BotSpec(
        key="deepseek",
        radius=0.36,
        center=(0.5, 0.5),
        reach=1.0,
        face=(0.0, -0.14),
        eye=EyeSpec(height=0.62, width=0.25, round=1.0, spread=0.34),
        crosses_eyes=True,
        fins=(
            FinSpec(root=(-0.5, 0.38), angle=142.0, length=0.7, base=0.27, tip=0.06, sweep=0.0, hand=-1),
            FinSpec(root=(0.5, 0.38), angle=38.0, length=0.7, base=0.27, tip=0.06, sweep=0.0, hand=1),
            FinSpec(root=(-0.12, -0.7), angle=-100.0, length=0.64, base=0.34, tip=0.15, sweep=0.22, hand=0),
        ),
        soft_boxes=((-0.86, 0.34, 0.86, 1.9),),
        soft_color="#c9d4ff",
    ),
}


def get_bot_spec(agent_id: str) -> BotSpec:
    """Return the ``BotSpec`` for ``openai``, ``antigravity``, or ``deepseek``."""
    return BOT_SPECS.get(agent_id, BOT_SPECS["antigravity"])


def get_asset_path(agent_id: str) -> Path:
    """Resolve the packaged PNG asset path for an agent id independent of cwd."""
    key = agent_id if agent_id in _ASSET_FILES else "antigravity"
    return _ASSETS_DIR / _ASSET_FILES[key]


@dataclass(frozen=True)
class BotForm:
    """Cached official-logo artwork, 360 radial reaches, and 60x60 color field."""

    key: str
    spec: BotSpec
    is_light: bool
    ink: str
    artwork: QImage
    artwork_hi: QImage
    field: QImage | None
    logo_radii: tuple[float, ...]
    body_radii: tuple[float, ...]


def _pil_to_qimage(img: Image.Image) -> QImage:
    """Convert an RGBA Pillow image into an owned, detached ``QImage``."""
    rgba = img.convert("RGBA")
    data = rgba.tobytes("raw", "RGBA")
    qimg = QImage(data, rgba.width, rgba.height, rgba.width * 4, QImage.Format.Format_RGBA8888)
    return qimg.copy()


def _reaches(rgba_256: Image.Image, center: tuple[float, float]) -> tuple[float, ...]:
    """Port of ``reaches()`` from ``bot-form.ts``: 360 radial alpha contour reaches."""
    alpha = rgba_256.getchannel("A").tobytes()
    cx_px = center[0] * 256.0
    cy_px = center[1] * 256.0
    radii: list[float] = []
    for deg in range(360):
        a = math.radians(deg)
        dx = math.cos(a)
        dy = math.sin(a)
        last = 0
        for d in range(384):
            x = int(round(cx_px + dx * d))
            y = int(round(cy_px + dy * d))
            if x < 0 or y < 0 or x >= 256 or y >= 256:
                break
            if alpha[y * 256 + x] > 127:
                last = d
        radii.append(max(0.02, last / 256.0))
    return tuple(radii)


def _body_reaches(spec: BotSpec, logo_radii: Sequence[float]) -> tuple[float, ...]:
    """Port of ``bodyReaches()`` from ``bot-form.ts``."""
    if spec.outline_keep is None:
        return tuple([spec.radius] * 360)

    current = list(logo_radii)
    width = spec.outline_smooth
    denom = width * 2 + 1
    for _ in range(2):
        nxt: list[float] = []
        for i in range(360):
            total = 0.0
            for off in range(-width, width + 1):
                total += current[(i + off) % 360]
            nxt.append(total / denom)
        current = nxt

    mean = sum(current) / 360.0
    keep = spec.outline_keep
    return tuple(
        max(spec.radius * 0.55, spec.radius * (1.0 + keep * (val / mean - 1.0)))
        for val in current
    )


def _build_color_field(rgba_256: Image.Image) -> QImage | None:
    """Port of ``colorField()`` from ``bot-field.ts``: 60x60 diffusion + 3 box-blur passes."""
    raw = rgba_256.tobytes("raw", "RGBA")
    values = [0.0] * (60 * 60 * 3)
    known = [0] * (60 * 60)
    seen = 0
    low = [255, 255, 255]
    high = [0, 0, 0]
    total = [0, 0, 0]

    for y in range(40):
        sy = int(math.floor(((y + 0.5) * 256.0) / 40.0))
        for x in range(40):
            sx = int(math.floor(((x + 0.5) * 256.0) / 40.0))
            src = (sy * 256 + sx) * 4
            if raw[src + 3] <= 200:
                continue
            target = (y + 10) * 60 + (x + 10)
            known[target] = 1
            for ch in range(3):
                val = raw[src + ch]
                values[target * 3 + ch] = float(val)
                if val < low[ch]:
                    low[ch] = val
                if val > high[ch]:
                    high[ch] = val
                total[ch] += val
            seen += 1

    if not seen:
        return None

    # Uniform solid color (e.g., DeepSeek cobalt blue): fill smooth 60x60 swatch
    if all(high[ch] - low[ch] < 14 for ch in range(3)):
        avg = [int(round(total[ch] / seen)) for ch in range(3)]
        img = QImage(60, 60, QImage.Format.Format_RGBA8888)
        img.fill(QColor(avg[0], avg[1], avg[2], 255))
        return img

    # Horizontal then vertical linear interpolation across unknown cells
    for vertical in (0, 1):
        filled = list(known)
        for row in range(60):
            before = -1
            pos = 0
            while pos < 60:
                idx = pos * 60 + row if vertical else row * 60 + pos
                if known[idx]:
                    before = pos
                    pos += 1
                    continue
                after = pos
                while after < 60:
                    a_idx = after * 60 + row if vertical else row * 60 + after
                    if known[a_idx]:
                        break
                    after += 1
                if before >= 0 or after < 60:
                    from_idx = (
                        (after * 60 + row if vertical else row * 60 + after)
                        if before < 0
                        else (before * 60 + row if vertical else row * 60 + before)
                    )
                    to_idx = (
                        (after * 60 + row if vertical else row * 60 + after)
                        if after < 60
                        else from_idx
                    )
                    for x in range(pos, after):
                        if before < 0:
                            share = 1.0
                        elif after >= 60:
                            share = 0.0
                        else:
                            share = (x - before) / (after - before)
                        out_idx = x * 60 + row if vertical else row * 60 + x
                        for ch in range(3):
                            values[out_idx * 3 + ch] = (
                                values[from_idx * 3 + ch] * (1.0 - share)
                                + values[to_idx * 3 + ch] * share
                            )
                        filled[out_idx] = 1
                pos = after
        known = filled

    # 3 separable 3x3 box-blur passes
    other = list(values)
    for _ in range(3):
        for y in range(60):
            base = y * 60
            for x in range(60):
                xm = max(0, x - 1)
                xp = min(59, x + 1)
                dst = (base + x) * 3
                i0 = (base + xm) * 3
                i1 = (base + x) * 3
                i2 = (base + xp) * 3
                for ch in range(3):
                    other[dst + ch] = (values[i0 + ch] + values[i1 + ch] + values[i2 + ch]) / 3.0
        for y in range(60):
            ym = max(0, y - 1) * 60
            y0 = y * 60
            yp = min(59, y + 1) * 60
            for x in range(60):
                dst = (y0 + x) * 3
                i0 = (ym + x) * 3
                i1 = (y0 + x) * 3
                i2 = (yp + x) * 3
                for ch in range(3):
                    values[dst + ch] = (other[i0 + ch] + other[i1 + ch] + other[i2 + ch]) / 3.0

    buf = bytearray(60 * 60 * 4)
    for i in range(60 * 60):
        buf[i * 4 + 0] = max(0, min(255, int(round(values[i * 3 + 0]))))
        buf[i * 4 + 1] = max(0, min(255, int(round(values[i * 3 + 1]))))
        buf[i * 4 + 2] = max(0, min(255, int(round(values[i * 3 + 2]))))
        buf[i * 4 + 3] = 255
    qimg = QImage(bytes(buf), 60, 60, 60 * 4, QImage.Format.Format_RGBA8888)
    return qimg.copy()


@lru_cache(maxsize=16)
def load_bot_form(agent_id: str, is_light: bool) -> BotForm:
    """Load and cache ``BotForm`` for ``(agent_id, is_light)``."""
    key = agent_id if agent_id in BOT_SPECS else "antigravity"
    spec = get_bot_spec(key)
    ink = "#1d1d1f" if is_light else "#ffffff"
    path = get_asset_path(key)

    with Image.open(path) as raw_img:
        src = raw_img.convert("RGBA")
        if key == "openai":
            rgb = (29, 29, 31) if is_light else (255, 255, 255)
            tinted = Image.new("RGBA", src.size, (*rgb, 255))
            tinted.putalpha(src.getchannel("A"))
            src = tinted

        img_256 = src.resize((256, 256), Image.Resampling.LANCZOS)
        img_128 = src.resize((128, 128), Image.Resampling.LANCZOS)

    logo_radii = _reaches(img_256, spec.center)
    body_radii = _body_reaches(spec, logo_radii)
    field_img = None if key == "openai" else _build_color_field(img_256)

    return BotForm(
        key=key,
        spec=spec,
        is_light=is_light,
        ink=ink,
        artwork=_pil_to_qimage(img_128),
        artwork_hi=_pil_to_qimage(img_256),
        field=field_img,
        logo_radii=logo_radii,
        body_radii=body_radii,
    )


# ---------------------------------------------------------------------------
# Motion state machine (ported from bot-motion.ts, bot-pose.ts, bot-face.ts, bot-acts.ts)
# ---------------------------------------------------------------------------


@dataclass
class BotFace:
    open: float = 1.0
    look: float = 0.0
    look_y: float = 0.0
    wide: float = 1.0
    happy: float = 0.0
    lean: float = 0.0
    crossed: float = 0.0


@dataclass
class BotPose:
    x: float = 0.0
    y: float = 0.0
    rotation: float = 0.0
    scale_x: float = 1.0
    scale_y: float = 1.0


@dataclass
class BotFlap:
    left: float = 0.0
    right: float = 0.0


SIGN_ROWS: dict[str, tuple[str, ...]] = {
    "exclamation": (".###.", ".###.", ".###.", ".###.", ".....", ".###.", ".###."),
    "question": (".###.", "##.##", "...##", "..##.", "..##.", ".....", "..##."),
    "cross": (".....", "#...#", ".#.#.", "..#..", ".#.#.", "#...#", "....."),
    "hourglass": ("#####", ".#.#.", "..#..", "..#..", ".#.#.", "#####", "....."),
    "ellipsis": (".....", ".....", ".....", ".....", ".....", ".....", "#.#.#"),
    "z": (".....", ".....", "#####", "...#.", "..#..", ".#...", "#####"),
}


def _mix_pose(a: BotPose, b: BotPose, t: float) -> BotPose:
    return BotPose(
        x=a.x + (b.x - a.x) * t,
        y=a.y + (b.y - a.y) * t,
        rotation=a.rotation + (b.rotation - a.rotation) * t,
        scale_x=a.scale_x + (b.scale_x - a.scale_x) * t,
        scale_y=a.scale_y + (b.scale_y - a.scale_y) * t,
    )


class BotMotion:
    """Per-bot logo-to-bot morph and procedural animation state machine."""

    MORPH_SECONDS = 0.45

    def __init__(self, agent_id: str, seed: int | None = None) -> None:
        self.spec = get_bot_spec(agent_id)
        self.rng = random.Random(seed if seed is not None else hash(agent_id))
        self.status: AgentStatus = AgentStatus.IDLE
        self.look: str = "idle"
        self.hovered: bool = False
        self.morph: float = 0.0
        self.has_badge: bool = False
        self.since: float = 0.0
        self.beats_from: float = 0.0
        self.last_time: float | None = None
        self.turn: float = 0.0
        self.period: float = 3.0
        self.face = BotFace()
        self.pose = BotPose()
        self.flap = BotFlap()
        self.sign: str | None = None
        self.lit: int = 0
        self.opacity: float = 1.0
        self.blinks: list[float] = [-1.0, -1.0]
        self.next_blink: float = 2.0 + self.rng.uniform(0.0, 2.0)
        self.greet_after: float | None = None
        self.greeting: float | None = None
        self.greet_side: int = 1
        self.act_kind: str | None = None
        self.act_start: float = 0.0
        self.act_length: float = 0.8
        self.act_side: int = 1
        self.act_gaze: tuple[float, float] = (0.0, 0.0)
        self.act_from: float = 0.0
        self.next_act: float = 1.5 + self.rng.uniform(0.5, 2.0)
        self._has_fins = len(self.spec.fins) > 0

    def set_status(self, status: AgentStatus, now: float) -> None:
        """Update high-level agent status without forcing unhovered morph."""
        if status == self.status:
            return
        self.status = status
        self.since = now
        self.beats_from = math.ceil((now - 0.004) / BotMoves.BEAT) * BotMoves.BEAT
        self.act_kind = None
        if status == AgentStatus.WORKING:
            self.look = "tool-command"
            self.has_badge = False
            self.next_act = now + 0.9 + self.rng.random() * 1.2
        elif status == AgentStatus.DONE:
            self.look = "done"
            self.has_badge = False
        elif status == AgentStatus.WARNING:
            self.look = "question"
            self.has_badge = True
        elif status == AgentStatus.OFFLINE:
            self.look = "asleep"
            self.has_badge = False
        else:
            self.look = "idle"
            self.has_badge = False
            self.next_act = now + 1.4 + self.rng.random() * 1.8

    def set_hovered(self, hovered: bool, now: float, aim_x: float = 0.0) -> None:
        """Toggle hover morph, scheduling greeting hop/fin-wave on enter or clearing on leave."""
        if hovered == self.hovered:
            return
        self.hovered = hovered
        if hovered:
            self.greet_after = now + BotMoves.HOP_SECONDS
            self.greet_side = -1 if aim_x < 0 else 1
            self.next_act = now + 0.9 + self.rng.random() * 1.2
            if self.next_blink < now:
                self.next_blink = now + self.rng.uniform(1.0, 2.5)
        else:
            self.greet_after = None
            self.greeting = None
            self.act_kind = None

    def is_animating_actively(self) -> bool:
        """Return True while hovered, morphing back to 0, or finishing greeting/acts."""
        return (
            self.hovered
            or self.morph > 0.0
            or self.greeting is not None
            or self.act_kind is not None
        )

    def step(self, now: float, aim: tuple[float, float] = (0.0, 0.0)) -> None:
        """Advance morph and procedural animation state to monotonic timestamp ``now``."""
        if self.last_time is None:
            dt = 0.0
        else:
            gap = max(0.0, now - self.last_time)
            dt = 0.0 if gap > 0.35 else min(1.0 / 6.0, gap)
        self.last_time = now
        age = max(0.0, now - self.since)

        # Morph strictly towards 1.0 when hovered, 0.0 at rest
        wanted = 1.0 if self.hovered else 0.0
        stride = dt / self.MORPH_SECONDS if self.MORPH_SECONDS > 0 else 1.0
        if abs(wanted - self.morph) <= stride:
            self.morph = wanted
        else:
            self.morph += stride if wanted > self.morph else -stride

        # Reset spin angle once fully returned to resting logo
        if self.morph == 0.0 and not self.hovered:
            self.turn = 0.0

        dozing = self.look == "asleep" and not self.hovered
        self.opacity = 1.0

        # Scheduled greeting after hover settle (0.30s -> hop + DeepSeek fin_wave)
        if (
            self.hovered
            and self.greet_after is not None
            and now >= self.greet_after
            and self.morph >= 0.65
        ):
            self.greet_after = None
            self.greeting = now
            self.greet_side = -1 if aim[0] < 0 else 1

        greet_len = (
            max(BotMoves.HOP_SECONDS, BotMoves.FIN_WAVE_SECONDS)
            if self._has_fins
            else BotMoves.HOP_SECONDS
        )
        if self.greeting is not None and (now - self.greeting) >= greet_len:
            self.greeting = None

        # Random micro-acts while hovered and morphed in
        if self.act_kind is not None and (now - self.act_start) >= self.act_length:
            if self.act_kind == "turn":
                self.turn = (self.act_from + 60.0 * self.act_side) % 360.0
            self.act_kind = None

        if (
            self.hovered
            and self.morph > 0.9
            and not dozing
            and self.greeting is None
            and self.act_kind is None
            and now >= self.next_act
        ):
            self._pick_act(now)

        act_progress = (
            max(0.0, min(1.0, (now - self.act_start) / max(0.01, self.act_length)))
            if self.act_kind is not None
            else 0.0
        )
        swell = (
            ease_in_out(min(1.0, min(act_progress / 0.22, (1.0 - act_progress) / 0.22)))
            if self.act_kind is not None
            else 0.0
        )

        # OpenAI rosette spin (while morphed > 0.5)
        if self.spec.spin != 0.0 and self.morph > 0.5 and not dozing:
            if self.act_kind == "turn":
                self.turn = (
                    self.act_from + 60.0 * self.act_side * ease_in_out(act_progress)
                ) % 360.0
            elif self.status == AgentStatus.WORKING:
                rate = (
                    BotMoves.BUSY_SPIN
                    if BotMoves.in_burst(now - self.beats_from)
                    else self.spec.spin
                )
                self.turn = (self.turn + rate * dt) % 360.0
            else:
                self.turn = (self.turn + self.spec.spin * dt) % 360.0

        # Pose (breathing, bobbing, tilt, stretch, wiggle, greeting hop) blended by morph
        pose = BotPose()
        if self.hovered and not dozing:
            breath = (2.0 * math.pi * age) / self.period
            pose.scale_x = 1.0 + 0.03 * math.sin(2.0 * breath)
            pose.scale_y = 1.0 - 0.03 * math.sin(2.0 * breath)
            if self.look == "question":
                pose.rotation = 7.0 * math.sin(now * 2.2) * math.exp(-0.08 * min(age, 6.0))
            if self.act_kind == "tilt":
                pose.rotation += self.act_side * 9.0 * swell
            elif self.act_kind == "stretch":
                arc = math.sin(math.pi * act_progress)
                pose.scale_y *= 1.0 + 0.06 * arc
                pose.scale_x *= 1.0 - 0.04 * arc
            elif self.act_kind == "wiggle":
                pose.rotation += (
                    8.0 * math.sin(2.0 * math.pi * 3.0 * act_progress) * (1.0 - act_progress)
                )

        pose = _mix_pose(BotPose(), pose, self.morph)
        if self.status == AgentStatus.WORKING and self.hovered:
            pose.y += BotMoves.bob(now - self.beats_from) * self.morph
        if self.greeting is not None:
            pose.y += BotMoves.hop(now - self.greeting) * self.morph
        self.pose = pose

        # DeepSeek fin animation (scaled by morph)
        if self._has_fins and self.morph > 0.0:
            left = 0.0
            right = 0.0
            if self.greeting is not None:
                wave = BotMoves.fin_wave(now - self.greeting) * self.morph
                if self.greet_side < 0:
                    left = wave
                else:
                    right = wave
            elif self.status == AgentStatus.WORKING and self.hovered:
                paddle = BotMoves.PADDLE * self.morph if BotMoves.bob(now - self.beats_from) > 0 else 0.0
                left = paddle
                right = paddle
            elif self.look == "done" and self.hovered:
                left = right = BotMoves.cheer(age) * self.morph
            self.flap = BotFlap(left=left, right=right)
        else:
            self.flap = BotFlap()

        # Face gaze, blinking & expressions (active when morph > 0)
        if self.morph > 0.0:
            target = BotFace()
            blink_range: tuple[float, float] | None = (2.2, 4.5)

            if dozing:
                target.open = 0.0
                blink_range = None
            elif self.look == "question":
                target.wide = 1.22
                if self.spec.crosses_eyes and (age % 6.0) < 0.9:
                    target.crossed = 0.85
                target.look = aim[0]
                target.look_y = aim[1]
            else:
                target.look = aim[0]
                target.look_y = aim[1]
                if self.act_kind == "glance":
                    target.look += (self.act_gaze[0] * 0.8 - target.look) * swell
                    target.look_y += (self.act_gaze[1] - target.look_y) * swell
                elif self.act_kind == "squint":
                    target.open = 1.0 - 0.55 * swell
                elif self.act_kind == "widen":
                    target.wide = 1.0 + 0.2 * swell
                elif self.act_kind == "smile":
                    target.happy = 1.0 if swell > 0.4 else 0.0
                elif self.act_kind == "inspect":
                    target.lean = self.act_side * swell
                    target.look += (self.act_side * 0.6 - target.look) * swell
                    target.look_y -= target.look_y * swell

            eyes_ease = 1.0 - math.exp(-dt * 18.0) if dt > 0 else 1.0
            head_ease = 1.0 - math.exp(-dt * 9.0) if dt > 0 else 1.0
            self.face.look += (target.look - self.face.look) * head_ease
            self.face.look_y += (target.look_y - self.face.look_y) * head_ease
            self.face.wide += (target.wide - self.face.wide) * eyes_ease
            self.face.happy += (target.happy - self.face.happy) * eyes_ease
            self.face.lean += (target.lean - self.face.lean) * eyes_ease
            self.face.crossed += (target.crossed - self.face.crossed) * eyes_ease

            lid = target.open
            if blink_range is not None:
                if now >= self.next_blink:
                    self.blinks = [now, -1.0]
                    self.next_blink = now + self.rng.uniform(*blink_range)
            elif self.next_blink < now:
                self.next_blink = now + 1.2

            for start in self.blinks:
                if start >= 0.0:
                    blink = (now - start) / 0.17
                    if 0.0 <= blink < 1.0:
                        lid *= 1.0 - math.sin(math.pi * blink)

            lid_ease = 1.0 - math.exp(-dt * 60.0) if dt > 0 else 1.0
            self.face.open += (lid - self.face.open) * lid_ease

        # Status sign only shown while morphed or attention
        if self.morph > 0.0 and self.look == "question":
            self.sign = "question"
        elif self.morph > 0.0 and self.status == AgentStatus.WORKING:
            self.sign = "ellipsis"
            self.lit = int(math.floor(now * 3.0 + 1e-6)) % 3
        else:
            self.sign = None

    def _pick_act(self, now: float) -> None:
        """Weighted random act selector matching ``bot-acts.ts``."""
        pool: list[tuple[str, float, float]] = [
            ("glance", 5.0, 1.1 + self.rng.random() * 0.7),
            ("blink-twice", 2.0, 0.5),
            ("squint", 2.0, 1.2),
            ("widen", 2.0, 0.9),
            ("smile", 2.0, 1.1),
            ("inspect", 2.0, 1.5),
            ("tilt", 3.0, 1.1),
            ("stretch", 2.0, 0.55),
            ("wiggle", 2.0, 0.6),
        ]
        if self.spec.spin != 0.0:
            pool.append(("turn", 3.0, 0.7))

        total_w = sum(w for _, w, _ in pool)
        roll = self.rng.random() * total_w
        kind, _, length = pool[0]
        for cand_kind, weight, cand_len in pool:
            roll -= weight
            if roll < 0.0:
                kind = cand_kind
                length = cand_len
                break

        angle = self.rng.random() * 2.0 * math.pi
        self.act_kind = kind
        self.act_start = now
        self.act_length = length
        self.act_side = -1 if self.rng.random() < 0.5 else 1
        self.act_gaze = (math.cos(angle), math.sin(angle) * 0.7)
        self.act_from = self.turn
        self.next_act = now + length + 0.5 + self.rng.random() * 1.9
        if kind == "blink-twice":
            self.blinks = [now, now + 0.24]


# ---------------------------------------------------------------------------
# QPainter morph & official logo rendering (ported from bot-body.ts & bot-eyes.ts)
# ---------------------------------------------------------------------------


def _build_form_outline_path(form: BotForm, eased: float, turn_deg: float) -> QPainterPath:
    """Port of ``formOutline()`` from ``bot-form.ts`` interpolating logo -> body radii."""
    cx, cy = form.spec.center
    logo = form.logo_radii
    body = form.body_radii
    path = QPainterPath()

    # Sample every 2 degrees (180 points) for crisp HiDPI silhouette
    for i in range(0, 360, 2):
        sample = (i - turn_deg) % 360.0
        low = int(math.floor(sample)) % 360
        high = (low + 1) % 360
        frac = sample - math.floor(sample)
        body_r = body[low] + (body[high] - body[low]) * frac
        r = logo[i] + (body_r - logo[i]) * eased
        rad = math.radians(i)
        pt = QPointF(cx + math.cos(rad) * r, cy + math.sin(rad) * r)
        if i == 0:
            path.moveTo(pt)
        else:
            path.lineTo(pt)
    path.closeSubpath()
    return path


def _build_fin_path(fin: FinSpec, grown: float, raised_deg: float) -> QPainterPath:
    """Port of ``finPath()`` from ``bot-fins.ts`` (tangent-disc capsule in body radii)."""
    angle = math.radians(fin.angle - fin.hand * raised_deg)
    along_x, along_y = math.cos(angle), math.sin(angle)
    across_x, across_y = math.sin(angle), -math.cos(angle)
    length = fin.length * grown
    ax, ay = fin.root
    ra = fin.base * grown
    rb = fin.tip * grown
    bx = ax + along_x * (length - rb) + across_x * fin.sweep * grown
    by = ay + along_y * (length - rb) + across_y * fin.sweep * grown

    dx = bx - ax
    dy = by - ay
    dist = max(1e-6, math.hypot(dx, dy))
    s = max(-1.0, min(1.0, (ra - rb) / dist))
    c = math.sqrt(max(0.0, 1.0 - s * s))
    toward = math.atan2(dy, dx)
    spread = math.atan2(c, s)

    path = QPainterPath()
    empty = True

    def add_arc(cx: float, cy: float, radius: float, start: float, end: float) -> None:
        nonlocal empty
        count = max(2, int(math.ceil((end - start) / (math.pi / 16.0))))
        for idx in range(count + 1):
            a = start + ((end - start) * idx) / count
            px = cx + radius * math.cos(a)
            py = cy + radius * math.sin(a)
            if empty:
                path.moveTo(px, py)
                empty = False
            else:
                path.lineTo(px, py)

    add_arc(bx, by, rb, toward - spread, toward + spread)
    add_arc(ax, ay, ra, toward + spread, toward + 2.0 * math.pi - spread)
    path.closeSubpath()
    return path


def _draw_eyes(
    painter: QPainter,
    spec: BotSpec,
    face: BotFace,
    eye_color: QColor,
    awake: float,
    base_opacity: float,
) -> None:
    """Port of ``eyes()`` from ``bot-eyes.ts`` with spherical projection and dressed scaling."""
    r = spec.radius
    turn = spec.reach * 0.72
    yaw = max(-1.15, min(1.15, face.look)) * turn
    pitch = max(-1.15, min(1.15, face.look_y)) * turn
    size = 0.78
    spread = spec.eye.spread
    apart = (math.sin(yaw + spread) - math.sin(yaw - spread)) * r * 0.76

    for side in (-1, 1):
        angle = yaw + side * spread
        x = spec.center[0] + spec.face[0] * r + math.sin(angle) * r * 0.76
        y = spec.center[1] + spec.face[1] * r + math.sin(pitch) * 0.62 * r
        narrow = max(0.25, math.cos(angle)) ** 1.4
        tall = (0.72 + 0.28 * math.cos(angle)) * math.sqrt(max(0.05, math.cos(pitch)))
        big = (1.0 + 0.26 * side * face.lean) * face.wide * (0.6 + 0.4 * awake) * size
        width = spec.eye.width * r * big * narrow
        height = spec.eye.height * r * big * tall * max(0.08, face.open) * awake

        painter.save()
        painter.translate(x, y)

        if face.happy < 0.98 and face.crossed < 0.98:
            alpha = max(0.0, (1.0 - face.happy) * (1.0 - face.crossed))
            painter.setOpacity(base_opacity * alpha)
            painter.setBrush(eye_color)
            painter.setPen(Qt.PenStyle.NoPen)
            h_draw = max(height, width * 0.16)
            corner = (min(width, h_draw) / 2.0) * spec.eye.round
            painter.drawRoundedRect(
                QRectF(-width / 2.0, -h_draw / 2.0, width, h_draw),
                corner,
                corner,
            )

        if face.crossed > 0.02:
            reach = spec.eye.height * r * size * 0.32 * (0.6 + 0.4 * awake)
            painter.setOpacity(base_opacity * min(1.0, face.crossed))
            pen = QPen(eye_color, spec.eye.width * r * size * 0.55)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawLine(QPointF(-reach, -reach), QPointF(reach, reach))
            painter.drawLine(QPointF(-reach, reach), QPointF(reach, -reach))

        if face.happy > 0.02:
            stroke = min(spec.eye.width * r * 0.58 * size, max(0.01, apart * 0.2))
            half = max(
                stroke * 0.7,
                min(spec.eye.width * r * 0.8 * size, apart / 2.0 - stroke * 1.05),
            ) * max(0.6, narrow)
            rise = half * 0.95
            painter.setOpacity(base_opacity * min(1.0, face.happy))
            pen = QPen(eye_color, stroke)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            arc = QPainterPath()
            arc.moveTo(-half, rise * 0.45)
            arc.quadTo(0.0, -rise * 1.1, half, rise * 0.45)
            painter.drawPath(arc)

        painter.restore()


def _draw_sign(
    painter: QPainter,
    sign: str,
    lit: int,
    rect: QRectF,
    palette: ThemePalette,
) -> None:
    """Draw compact pixel-grid status sign (ellipsis, ?, z) cleanly above-right."""
    rows = SIGN_ROWS.get(sign)
    if not rows:
        return
    cell = max(1.1, min(rect.width(), rect.height()) * 0.044)
    w = 5.0 * cell
    h = 7.0 * cell
    left = rect.right() - w - rect.width() * 0.02
    top = rect.top() + rect.height() * 0.02

    fg = QColor(palette.bot_sign_fg)
    halo = QColor(255, 255, 255, 190) if palette.is_light else QColor(13, 13, 15, 190)

    painter.save()
    painter.setPen(Qt.PenStyle.NoPen)
    for ry, row in enumerate(rows):
        for rx, ch in enumerate(row):
            if ch != "#":
                continue
            is_dim = sign == "ellipsis" and rx != 2 * lit
            px = left + rx * cell
            py = top + ry * cell
            if not is_dim:
                painter.setBrush(halo)
                painter.drawRect(QRectF(px - 0.6, py - 0.6, cell + 1.2, cell + 1.2))
            col = QColor(fg)
            if is_dim:
                col.setAlphaF(0.35)
            painter.setBrush(col)
            painter.drawRect(QRectF(px, py, cell * 0.92, cell * 0.92))
    painter.restore()


def _eye_color_for_bot(spec: BotSpec, palette: ThemePalette) -> QColor:
    """High-contrast eye cut color matching ``agent-hud-open`` per bot and theme."""
    if spec.key == "openai":
        return QColor("#f5f5f7" if palette.is_light else "#0d0d0f")
    # Antigravity (luminous gradient) & DeepSeek (#4d6bfe) use crisp #0d0d0f eyes
    return QColor("#0d0d0f")


def paint_bot(
    painter: QPainter,
    motion: BotMotion,
    rect: QRectF,
    palette: ThemePalette = LIGHT_PALETTE,
    draw_sign: bool = True,
) -> None:
    """Render official resting logo (morph<=0.001) or live morphed bot inside ``rect``."""
    spec = motion.spec
    side = min(rect.width(), rect.height())
    if side <= 1.0:
        return

    form = load_bot_form(spec.key, is_light=palette.is_light)
    # Clean breathing room (~7% each side) so edge-to-edge 640x640 PNGs sit inside rings
    unit_side = side * 0.86
    cx_px = rect.center().x()
    cy_px = rect.center().y()
    art_img = form.artwork_hi if unit_side > 56.0 else form.artwork

    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    share = max(0.0, min(1.0, motion.morph))
    if share <= 0.001:
        painter.setOpacity(motion.opacity)
        target = QRectF(
            cx_px - unit_side / 2.0,
            cy_px - unit_side / 2.0,
            unit_side,
            unit_side,
        )
        painter.drawImage(target, art_img)
        painter.restore()
        return

    eased = ease_in_out(share)
    solid = min(1.0, share / 0.22)
    dressed = max(0.0, min(1.0, (share - 0.45) / 0.45))
    artwork_alpha = 1.0 - min(1.0, share / 0.4)

    # Normalized [0, 1] unit box centered in rect with pose transform around (0.5, 0.5)
    painter.translate(cx_px, cy_px)
    painter.scale(unit_side, unit_side)
    painter.translate(motion.pose.x, motion.pose.y)
    if motion.pose.rotation != 0.0:
        painter.rotate(motion.pose.rotation)
    painter.scale(motion.pose.scale_x, motion.pose.scale_y)
    painter.translate(-0.5, -0.5)

    # 1. Crossfading official PNG artwork (0 -> 0.4)
    if artwork_alpha > 0.001:
        painter.save()
        painter.setOpacity(motion.opacity * artwork_alpha)
        painter.drawImage(QRectF(0.0, 0.0, 1.0, 1.0), art_img)
        painter.restore()

    # Apply Antigravity settle offset smoothly across morph
    if spec.settle != 0.0:
        painter.translate(0.0, spec.settle * eased)

    # 2. Cobalt-blue fins behind DeepSeek body (dressed > 0)
    if spec.fins and dressed > 0.0:
        painter.save()
        painter.translate(spec.center[0], spec.center[1])
        painter.scale(spec.radius, spec.radius)
        painter.setOpacity(motion.opacity * dressed)
        painter.setBrush(QColor("#3f5ae6"))
        painter.setPen(Qt.PenStyle.NoPen)
        grown = 0.3 + 0.7 * dressed
        for fin in spec.fins:
            raised = (
                motion.flap.left
                if fin.hand < 0
                else (motion.flap.right if fin.hand > 0 else 0.0)
            )
            painter.drawPath(_build_fin_path(fin, grown, raised))
        painter.restore()

    # 3. Morphed body silhouette filled with diffused colorField or crisp ink
    outline = _build_form_outline_path(form, eased, motion.turn)
    painter.save()
    painter.setOpacity(motion.opacity * solid)
    painter.setClipPath(outline)
    if form.field is not None:
        painter.drawImage(QRectF(-0.25, -0.25, 1.5, 1.5), form.field)
    else:
        painter.fillRect(QRectF(-0.3, -0.3, 1.6, 1.6), QColor(form.ink))

    # 4. Soft clipped belly patch (DeepSeek)
    if spec.soft_boxes and dressed > 0.0:
        painter.save()
        painter.translate(spec.center[0], spec.center[1])
        painter.scale(spec.radius, spec.radius)
        painter.setOpacity(motion.opacity * dressed)
        painter.setBrush(QColor(spec.soft_color))
        painter.setPen(Qt.PenStyle.NoPen)
        for x0, y0, x1, y1 in spec.soft_boxes:
            w = x1 - x0
            h = y1 - y0
            rad = min(w, h) / 2.0
            painter.drawRoundedRect(QRectF(x0, y0, w, h), rad, rad)
        painter.restore()
    painter.restore()

    # 5. Expressive spherical-projected eyes (dressed > 0)
    if dressed > 0.0:
        _draw_eyes(
            painter,
            spec,
            motion.face,
            _eye_color_for_bot(spec, palette),
            awake=dressed,
            base_opacity=motion.opacity,
        )

    painter.restore()

    # 6. Optional status sign (ellipsis / ? / z) in pixel space
    if draw_sign and motion.sign:
        _draw_sign(painter, motion.sign, motion.lit, rect, palette)
