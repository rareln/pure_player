"""COVER VIEW — Luxe Gallery redesign (v1.6.8).

Highlights:
- Seamless full-window ambient backdrop: soft multi-pass blurred jacket
  color mesh + deep studio dark veil + vignette + micro film-grain dither
  (eliminates 8-bit color banding) with smooth 450 ms track crossfade.
  When hosted inside MainWindow's seamless root, the backdrop extends
  continuously behind the transparent HeaderBar and PlayerBar.
- Hero artwork: large rounded 1:1 jacket (~54% viewport height, up to
  560 px) with soft multi-layer ambient shadow and a subtle 1 px inner
  edge highlight (no rectangular card/frame).
- Editorial typography column (strictly optical left-aligned):
    Context (NOW PLAYING • TRACK 03 / 09) -> Title -> Album -> Artist
    -> dark-glass format pill -> subtle UP NEXT preview.
- Time-synchronized 60 fps visualizer (zero FFT on the audio thread) with
  4 user-selectable modes persisted in settings:
    1. ``silk``  (Silk Horizon, default): 3-layer organic frequency veil
       + luminous edge line driven strictly by live audio dynamics.
    2. ``meter`` (Studio Meter): RME-inspired precision L/R horizontal
       RMS + peak-hold dBFS meter.
    3. ``bars``  (Minimal Spectrum): 48 refined warm monochrome/amber
       low-profile bars with peak caps.
    4. ``off``   (Pure Minimal): visualizer hidden; artwork centers
       vertically (also engaged automatically during Pure Silence).
- Always-visible ArrowCursor (never BlankCursor).
"""
from __future__ import annotations

import math

import numpy as np
from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QIcon,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from pure_player.core.audio_tap import EMPTY_FRAME, SPEC_BANDS, VisualizerFrame
from pure_player.ui import icons

# No-artwork default palette: warm charcoal + dark amber + deep slate.
DEFAULT_PALETTE = [
    QColor("#2A1D12"),
    QColor("#20262E"),
    QColor("#15161A"),
]

VIS_MODES = ("silk", "meter", "bars", "off")
VIS_LABELS = {
    "silk": "Silk Horizon",
    "meter": "Studio Meter",
    "bars": "Minimal Spectrum",
    "off": "Pure Minimal (OFF)",
}
VIS_SHORT = {
    "silk": "SILK",
    "meter": "METER",
    "bars": "BARS",
    "off": "MINIMAL",
}

_GRAIN_TILE: QPixmap | None = None


def _grain_tile() -> QPixmap:
    """Pre-generated 128x128 subtle monochrome noise tile to break up
    8-bit gradient banding on dark ambient backgrounds (generated once)."""
    global _GRAIN_TILE
    if _GRAIN_TILE is not None:
        return _GRAIN_TILE
    rng = np.random.default_rng(168)
    # Signed micro-jitter mapped onto translucent black/white dots
    noise = rng.integers(0, 256, size=(128, 128), dtype=np.uint8)
    rgba = np.zeros((128, 128, 4), dtype=np.uint8)
    bright = noise > 128
    rgba[bright, 0] = 255
    rgba[bright, 1] = 255
    rgba[bright, 2] = 255
    rgba[bright, 3] = 5
    rgba[~bright, 3] = 6
    img = QImage(rgba.data, 128, 128, 128 * 4,
                 QImage.Format.Format_RGBA8888).copy()
    _GRAIN_TILE = QPixmap.fromImage(img)
    return _GRAIN_TILE


def _clamp_dark(col: QColor) -> QColor:
    """Force one sampled colour into the readable dark band
    (HSV value 18-32 %); hue/saturation kept, near-grays get a
    faint tint floor so they read as charcoal, never mud."""
    h = col.hslHue()
    s = col.hslSaturationF()
    v = col.valueF()
    s = max(0.05, min(0.82, s))
    v = max(0.18, min(0.32, v))
    if h < 0:
        h = 0
    return QColor.fromHsvF(h / 360.0, s, v)


def extract_palette(img, n: int = 3) -> list[QColor]:
    """Dominant colours of a jacket image by coarse HSV bucketing
    of a 64x64 fast downscale (colour-weighted so chromatic areas win)."""
    if img is None or img.isNull() or img.width() < 8:
        return []
    small = img.scaled(64, 64, Qt.AspectRatioMode.IgnoreAspectRatio,
                       Qt.TransformationMode.FastTransformation)
    small = small.convertToFormat(QImage.Format.Format_RGB32)
    buckets: dict[tuple, list] = {}
    total = 0
    chroma = 0
    for y in range(small.height()):
        for x in range(small.width()):
            col = QColor(small.pixel(x, y))
            if col.valueF() < 0.05:
                continue
            total += 1
            s = col.hslSaturationF()
            if s > 0.25:
                chroma += 1
            key = ((round(col.hslHue() / 40.0) % 9,
                    1 if s > 0.25 else 0)
                   if s > 0.12 else ("n", 0))
            b = buckets.get(key)
            if b is None:
                b = [0.0, 0.0, 0.0, 0.0]
                buckets[key] = b
            b[0] += 1.0
            b[1] += col.red()
            b[2] += col.green()
            b[3] += col.blue()
    color_first = chroma >= 0.02 * max(1, total)
    ranked = []
    for key, b in buckets.items():
        cnt = b[0]
        avg = QColor(int(b[1] / cnt), int(b[2] / cnt), int(b[3] / cnt))
        chromatic = avg.hslSaturationF() > 0.18
        if color_first:
            weight = cnt * (1.9 if chromatic else 0.25)
        else:
            weight = cnt * (1.2 if chromatic else 1.0)
        ranked.append((weight, key, avg))
    ranked.sort(key=lambda t: -t[0])
    out: list[QColor] = []
    seen: set = set()
    for _w, key, avg in ranked:
        if key in seen:
            continue
        seen.add(key)
        out.append(_clamp_dark(avg))
        if len(out) >= n:
            break
    return out


def _accent(palette: list[QColor]) -> QColor:
    """Most chromatic palette colour lifted to a luminous mid-value;
    falls back to the house amber #D4A359 for neutral artwork."""
    best: QColor | None = None
    best_s = -1.0
    for c in palette:
        s = c.hslSaturationF()
        if s > best_s:
            best_s, best = s, c
    if best is None or best_s < 0.12:
        return QColor("#D4A359")
    h = best.hslHue()
    if h < 0:
        h = 0
    s = min(0.95, max(0.42, best_s * 1.18))
    return QColor.fromHslF(h / 360.0, s, 0.58)


def build_ambient_pixmap(img: QImage | None, palette: list[QColor],
                         w: int, h: int,
                         art_center_frac: tuple[float, float] = (0.31, 0.48),
                         ) -> QPixmap:
    """Render an organic low-luminance ambient color mesh (cached once per
    track/resize). Uses half-resolution multi-stage smooth scaling + dark
    studio veil + vignette + micro grain so 8-bit banding never appears."""
    bw = max(160, min(960, int(w * 0.5)))
    bh = max(120, min(540, int(h * 0.5)))
    pm = QPixmap(bw, bh)
    pm.fill(QColor("#0C0D11"))
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    pal = palette or DEFAULT_PALETTE
    acc = _accent(palette or [])
    cx = bw * art_center_frac[0]
    cy = bh * art_center_frac[1]

    if img is not None and not img.isNull() and img.width() >= 8:
        # Multi-pass smooth downscale -> upscale produces a velvety
        # organic color mesh directly from the actual sleeve pigments.
        s1 = img.scaled(28, 28, Qt.AspectRatioMode.IgnoreAspectRatio,
                        Qt.TransformationMode.SmoothTransformation)
        s2 = s1.scaled(10, 10, Qt.AspectRatioMode.IgnoreAspectRatio,
                       Qt.TransformationMode.SmoothTransformation)
        s3 = s2.scaled(48, 48, Qt.AspectRatioMode.IgnoreAspectRatio,
                       Qt.TransformationMode.SmoothTransformation)
        mesh = QPixmap.fromImage(s3).scaled(
            bw, bh,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        ox = (mesh.width() - bw) // 2
        oy = (mesh.height() - bh) // 2
        p.setOpacity(0.56)
        p.drawPixmap(0, 0, mesh, ox, oy, bw, bh)
        p.setOpacity(1.0)
        # Studio dark veil keeps typography effortlessly legible on any art
        p.fillRect(0, 0, bw, bh, QColor(9, 10, 14, 152))
    else:
        # Neutral deep gallery lighting when artwork is absent
        for fx, fy, r, col, alpha in (
            (0.30, 0.44, 0.62, pal[0], 140),
            (0.74, 0.28, 0.52, pal[1 % len(pal)], 105),
            (0.58, 0.78, 0.50, pal[2 % len(pal)], 90),
        ):
            g = QRadialGradient(bw * fx, bh * fy, max(bw, bh) * r)
            c0 = QColor(col)
            c0.setAlpha(alpha)
            c1 = QColor(col)
            c1.setAlpha(int(alpha * 0.35))
            c2 = QColor(col)
            c2.setAlpha(0)
            g.setColorAt(0.0, c0)
            g.setColorAt(0.50, c1)
            g.setColorAt(1.0, c2)
            p.fillRect(0, 0, bw, bh, g)

    # Focused warm/chromatic back-lighting behind the jacket itself
    bloom = QRadialGradient(cx, cy, max(bw, bh) * 0.58)
    b0 = QColor(acc)
    b0.setAlpha(96 if img is not None and not img.isNull() else 72)
    b1 = QColor(acc)
    b1.setAlpha(34)
    b2 = QColor(acc)
    b2.setAlpha(0)
    bloom.setColorAt(0.0, b0)
    bloom.setColorAt(0.45, b1)
    bloom.setColorAt(1.0, b2)
    p.fillRect(0, 0, bw, bh, bloom)

    # Subtle secondary ambient lift on the typography side for depth
    sec_col = QColor(pal[1 % len(pal)])
    sec = QRadialGradient(bw * 0.76, bh * 0.36, max(bw, bh) * 0.52)
    s0 = QColor(sec_col)
    s0.setAlpha(62)
    s1 = QColor(sec_col)
    s1.setAlpha(0)
    sec.setColorAt(0.0, s0)
    sec.setColorAt(1.0, s1)
    p.fillRect(0, 0, bw, bh, sec)

    # Deep cinema vignette toward the edges
    vg = QRadialGradient(bw * 0.46, bh * 0.48, math.hypot(bw, bh) * 0.68)
    vg.setColorAt(0.0, QColor(5, 6, 9, 0))
    vg.setColorAt(0.58, QColor(5, 6, 9, 44))
    vg.setColorAt(1.0, QColor(4, 5, 8, 178))
    p.fillRect(0, 0, bw, bh, vg)

    # Subtle lower floor shading so the visualizer reads cleanly
    bot = QLinearGradient(0, bh * 0.68, 0, bh)
    bot.setColorAt(0.0, QColor(6, 7, 10, 0))
    bot.setColorAt(1.0, QColor(6, 7, 10, 120))
    p.fillRect(0, 0, bw, bh, bot)

    # Micro film grain dithering eliminates 8-bit radial banding
    p.drawTiledPixmap(0, 0, bw, bh, _grain_tile())
    p.end()
    return pm


class CoverVisualizer(QWidget):
    """Time-synchronized 60 fps audio visualizer with 4 selectable modes:
    ``silk`` (Silk Horizon), ``meter`` (Studio L/R dBFS Meter),
    ``bars`` (48 Minimal Spectrum Bars), ``off`` (Pure Minimal).

    Zero timers run while hidden, silenced (Pure Silence), or in ``off``
    mode.  All FFT / RMS work runs outside the audio playback thread.
    """

    BARS = SPEC_BANDS          # 96 core bands (1:1 with AudioSyncTap)
    DISP_BARS = 48             # refined minimal display bar count
    FALL = 0.0045              # peak-hold gravity per 16 ms tick
    TICK_MS = 16               # ~60 fps for silky audio lock

    def __init__(self, player, parent=None, mode: str = "silk"):
        super().__init__(parent)
        self.setObjectName("coverSpectrum")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self.setStyleSheet("background: transparent; border: none;")
        self._player = player
        self._mode = mode if mode in VIS_MODES else "silk"
        self._cur = [0.0] * self.BARS
        self._pk = [0.0] * self.BARS
        self._disp = [0.0] * self.DISP_BARS
        self._disp_pk = [0.0] * self.DISP_BARS
        # Smooth stereo meter state
        self._rms_l = 0.0
        self._rms_r = 0.0
        self._pk_l = 0.0
        self._pk_r = 0.0
        self._hold_l = 0.0
        self._hold_r = 0.0
        self._pk_l_db = -90.0
        self._pk_r_db = -90.0
        self._low = 0.0
        self._mid = 0.0
        self._high = 0.0
        self._phase = 0.0      # kept for backwards compatibility only
        self._accent = QColor("#D4A359")
        self._accent_alt = QColor("#E2C68F")
        self._silenced = False
        self._minimized = False
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._tick)
        for sig_name in ("playStarted", "stateChanged"):
            sig = getattr(self._player, sig_name, None)
            if sig is not None and hasattr(sig, "connect"):
                try:
                    sig.connect(self._wake_timer)
                except (RuntimeError, TypeError):
                    pass
        self._apply_visibility()

    @property
    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        m = mode if mode in VIS_MODES else "silk"
        if m == self._mode:
            return
        self._mode = m
        self._apply_visibility()
        self.update()

    def cycle_mode(self) -> str:
        idx = (VIS_MODES.index(self._mode) + 1) % len(VIS_MODES)
        self.set_mode(VIS_MODES[idx])
        return self._mode

    def _should_run(self) -> bool:
        return (self.isVisible()
                and not self._silenced
                and not self._minimized
                and self._mode != "off")

    def set_minimized(self, on: bool) -> None:
        flag = bool(on)
        if flag == self._minimized:
            return
        self._minimized = flag
        if flag:
            self._timer.stop()
        elif self._should_run() and not self._timer.isActive():
            self._timer.start(self.TICK_MS)

    def _wake_timer(self, *_args) -> None:
        if self._should_run() and not self._timer.isActive():
            self._timer.start(self.TICK_MS)

    def _is_settled_silent(self) -> bool:
        if self._pk_l_db > -89.9 or self._pk_r_db > -89.9:
            return False
        if (self._rms_l > 1e-4 or self._rms_r > 1e-4
                or self._hold_l > 1e-4 or self._hold_r > 1e-4):
            return False
        return (max(self._cur, default=0.0) <= 1e-4
                and max(self._pk, default=0.0) <= 1e-4)

    def _apply_visibility(self) -> None:
        active = (not self._silenced) and (self._mode != "off")
        if not active:
            self.setVisible(False)
            self._timer.stop()
            return
        if self.parentWidget() is not None:
            self.setVisible(True)
        if self.isVisible():
            if not self._timer.isActive():
                self._timer.start(self.TICK_MS)
        else:
            self._timer.stop()

    def set_silenced(self, on: bool) -> None:
        """Pure Silence: halt the 60 fps timer completely and collapse the
        visualizer band so artwork centers cleanly with 0 wakeups/sec."""
        flag = bool(on)
        if flag == self._silenced:
            return
        self._silenced = flag
        if flag:
            self._timer.stop()
            self._zero_state()
        self._apply_visibility()
        self.update()

    def _zero_state(self) -> None:
        self._cur = [0.0] * self.BARS
        self._pk = [0.0] * self.BARS
        self._disp = [0.0] * self.DISP_BARS
        self._disp_pk = [0.0] * self.DISP_BARS
        self._rms_l = self._rms_r = 0.0
        self._pk_l = self._pk_r = 0.0
        self._hold_l = self._hold_r = 0.0
        self._pk_l_db = self._pk_r_db = -90.0
        self._low = self._mid = self._high = 0.0

    def showEvent(self, ev) -> None:  # noqa: N802
        super().showEvent(ev)
        if self._should_run() and not self._timer.isActive():
            self._timer.start(self.TICK_MS)

    def hideEvent(self, ev) -> None:  # noqa: N802
        self._timer.stop()
        super().hideEvent(ev)

    def set_palette(self, palette: list[QColor]) -> None:
        acc = _accent(palette or [])
        self._accent = acc
        h = acc.hslHue()
        if h < 0:
            h = 37
        # Harmonized luminous companion tone for layered Silk Horizon
        s = min(0.65, max(0.28, acc.hslSaturationF() * 0.72))
        self._accent_alt = QColor.fromHslF(((h + 18) % 360) / 360.0, s, 0.74)
        self.update()

    def _apply(self, tgt: list[float], audible: bool) -> None:
        """Deterministic physics step (also callable directly from tests)."""
        cur = self._cur
        pk = self._pk
        n = self.BARS
        atk = 0.56 if audible else 0.14
        rel = 0.16 if audible else 0.12
        for i in range(n):
            tv = tgt[i] if i < len(tgt) else 0.0
            c = cur[i]
            cur[i] = c + (tv - c) * (atk if tv >= c else rel)
            if cur[i] < 1e-4:
                cur[i] = 0.0
            if cur[i] >= pk[i] - 0.002:
                pk[i] = max(pk[i], cur[i])
            else:
                pk[i] = max(0.0, pk[i] - self.FALL)

        # Downsample 96 -> 48 refined display bars (energy-preserving max/avg)
        m = self.DISP_BARS
        for j in range(m):
            b0 = (j * n) // m
            b1 = max(b0 + 1, ((j + 1) * n) // m)
            sl = cur[b0:b1]
            v = 0.65 * max(sl) + 0.35 * (sum(sl) / len(sl))
            self._disp[j] = v
            if v >= self._disp_pk[j] - 0.002:
                self._disp_pk[j] = max(self._disp_pk[j], v)
            else:
                self._disp_pk[j] = max(0.0, self._disp_pk[j] - self.FALL)

    def _apply_frame(self, frame: VisualizerFrame, audible: bool) -> None:
        self._apply(frame.bands, audible)
        atk_m = 0.62 if audible else 0.14
        rel_m = 0.15 if audible else 0.12

        def _step(cur: float, tgt: float) -> float:
            v = cur + (tgt - cur) * (atk_m if tgt >= cur else rel_m)
            return 0.0 if v < 1e-4 else v

        self._rms_l = _step(self._rms_l, frame.rms_l if audible else 0.0)
        self._rms_r = _step(self._rms_r, frame.rms_r if audible else 0.0)
        self._pk_l = _step(self._pk_l, frame.peak_l if audible else 0.0)
        self._pk_r = _step(self._pk_r, frame.peak_r if audible else 0.0)
        self._hold_l = (self._pk_l if self._pk_l >= self._hold_l
                        else max(0.0, self._hold_l - 0.004))
        self._hold_r = (self._pk_r if self._pk_r >= self._hold_r
                        else max(0.0, self._hold_r - 0.004))
        if audible:
            self._pk_l_db = (frame.peak_l_db if frame.peak_l_db > self._pk_l_db
                             else max(-90.0, self._pk_l_db - 0.55))
            self._pk_r_db = (frame.peak_r_db if frame.peak_r_db > self._pk_r_db
                             else max(-90.0, self._pk_r_db - 0.55))
        else:
            self._pk_l_db = max(-90.0, self._pk_l_db - 1.2)
            self._pk_r_db = max(-90.0, self._pk_r_db - 1.2)
        self._low = _step(self._low, frame.low if audible else 0.0)
        self._mid = _step(self._mid, frame.mid if audible else 0.0)
        self._high = _step(self._high, frame.high if audible else 0.0)

    def _tick(self) -> None:
        if (not self.isVisible() or self._silenced or self._minimized
                or self._mode == "off"):
            self._timer.stop()
            return
        audible = False
        try:
            audible = bool(self._player.is_audible())
        except Exception:
            pass
        if audible:
            vf = getattr(self._player, "visualizer_frame", None)
            if callable(vf):
                frame = vf()
                self._apply_frame(frame, True)
            else:
                tgt = self._player.spectrum()
                self._apply(tgt, True)
        else:
            self._apply_frame(EMPTY_FRAME, False)
            if self._is_settled_silent():
                self._timer.stop()
        self.update()

    # ---------- painting ----------
    def paintEvent(self, _ev) -> None:  # noqa: N802
        if self._silenced or self._mode == "off":
            return
        w, h = self.width(), self.height()
        if w < 16 or h < 16:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self._mode == "silk":
            self._paint_silk(p, w, h)
        elif self._mode == "meter":
            self._paint_meter(p, w, h)
        elif self._mode == "bars":
            self._paint_bars(p, w, h)
        p.end()

    @staticmethod
    def _cubic_path(pts: list[tuple[float, float]]) -> QPainterPath:
        path = QPainterPath()
        path.moveTo(float(pts[0][0]), float(pts[0][1]))
        n = len(pts)
        for i in range(1, n):
            x0, y0 = pts[i - 1]
            x1, y1 = pts[i]
            px, py = pts[i - 2] if i >= 2 else pts[i - 1]
            nx, ny = pts[i + 1] if i + 1 < n else pts[i]
            path.cubicTo(
                x0 + (x1 - px) / 6.0, y0 + (y1 - py) / 6.0,
                x1 - (nx - x0) / 6.0, y1 - (ny - y0) / 6.0,
                x1, y1,
            )
        return path

    def _silk_profile(self, stations: int, band_start: int,
                      band_end: int, smooth_passes: int) -> list[float]:
        """Build a spatially smoothed frequency contour from real bands.
        Zero synthetic sine wobble — pure acoustic contour."""
        cur = self._cur
        span = max(1, band_end - band_start)
        raw: list[float] = []
        for i in range(stations):
            f0 = band_start + int(i * span / stations)
            f1 = max(f0 + 1, band_start + int((i + 1) * span / stations))
            seg = cur[f0:min(len(cur), f1)]
            if not seg:
                raw.append(0.0)
            else:
                raw.append(0.55 * max(seg) + 0.45 * (sum(seg) / len(seg)))
        # Gaussian-like binomial smoothing for silk-like curvature
        vals = raw
        for _ in range(smooth_passes):
            nxt = [0.0] * stations
            for i in range(stations):
                l_v = vals[i - 1] if i > 0 else vals[0] * 0.4
                r_v = vals[i + 1] if i + 1 < stations else vals[-1] * 0.4
                nxt[i] = 0.25 * l_v + 0.50 * vals[i] + 0.25 * r_v
            vals = nxt
        # Taper gently at far left/right edges so the veil floats naturally
        for i in range(stations):
            t = i / max(1, stations - 1)
            env = math.sin(t * math.pi) ** 0.42
            vals[i] *= env
        return vals

    def _paint_silk(self, p: QPainter, w: int, h: int) -> None:
        """Silk Horizon: 3 overlapping translucent acoustic veils + luminous
        hairline crest. Calm in quiet passages, expansive on musical peaks."""
        base_y = float(h)
        max_rise = h * 0.84

        # Layer 1 (back): broad bass/low-mid veil in jacket accent hue
        p_back = self._silk_profile(22, 0, 76, smooth_passes=3)
        pts_back = [
            (w * i / (len(p_back) - 1),
             base_y - max(2.0, v * max_rise * 0.96))
            for i, v in enumerate(p_back)
        ]
        self._fill_veil(p, pts_back, w, base_y, self._accent,
                        top_alpha=56, mid_alpha=24, bot_alpha=0)

        # Layer 2 (mid): full-spectrum harmonic veil in companion champagne
        p_mid = self._silk_profile(28, 4, 92, smooth_passes=2)
        pts_mid = [
            (w * i / (len(p_mid) - 1),
             base_y - max(1.5, v * max_rise * 0.78))
            for i, v in enumerate(p_mid)
        ]
        self._fill_veil(p, pts_mid, w, base_y, self._accent_alt,
                        top_alpha=68, mid_alpha=28, bot_alpha=0)

        # Layer 3 (front): crisp brilliance ribbon + luminous 1.5 px edge
        p_hi = self._silk_profile(34, 12, 96, smooth_passes=2)
        pts_hi = [
            (w * i / (len(p_hi) - 1),
             base_y - max(1.0, v * max_rise * 0.58))
            for i, v in enumerate(p_hi)
        ]
        crest = self._cubic_path(pts_hi)
        fill_hi = QPainterPath(crest)
        fill_hi.lineTo(float(w), base_y)
        fill_hi.lineTo(0.0, base_y)
        fill_hi.closeSubpath()
        g_hi = QLinearGradient(0, base_y - max_rise * 0.65, 0, base_y)
        g_hi.setColorAt(0.0, QColor(248, 250, 252, 34))
        g_hi.setColorAt(0.6, QColor(212, 163, 89, 16))
        g_hi.setColorAt(1.0, QColor(212, 163, 89, 0))
        p.fillPath(fill_hi, g_hi)

        # Soft halo along the crest
        energy = max(self._low, self._mid, self._high,
                     max(self._cur) if self._cur else 0.0)
        line_alpha = int(52 + 155 * min(1.0, energy * 1.15))
        halo = QColor(self._accent_alt)
        halo.setAlpha(int(line_alpha * 0.25))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(halo, 4.5, Qt.PenStyle.SolidLine,
                      Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.drawPath(crest)

        # Razor-sharp luminous hairline crest
        edge = QLinearGradient(0, 0, w, 0)
        c_end = QColor(248, 250, 252, int(line_alpha * 0.22))
        c_mid = QColor(253, 240, 200, line_alpha)
        edge.setColorAt(0.0, c_end)
        edge.setColorAt(0.25, c_mid)
        edge.setColorAt(0.75, c_mid)
        edge.setColorAt(1.0, c_end)
        p.setPen(QPen(edge, 1.5, Qt.PenStyle.SolidLine,
                      Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.drawPath(crest)

    def _fill_veil(self, p: QPainter, pts: list[tuple[float, float]],
                   w: int, base_y: float, col: QColor,
                   top_alpha: int, mid_alpha: int, bot_alpha: int) -> None:
        curve = self._cubic_path(pts)
        path = QPainterPath(curve)
        path.lineTo(float(w), base_y)
        path.lineTo(0.0, base_y)
        path.closeSubpath()
        min_y = min(y for _x, y in pts)
        g = QLinearGradient(0, min_y, 0, base_y)
        c0 = QColor(col)
        c0.setAlpha(top_alpha)
        c1 = QColor(col)
        c1.setAlpha(mid_alpha)
        c2 = QColor(col)
        c2.setAlpha(bot_alpha)
        g.setColorAt(0.0, c0)
        g.setColorAt(0.58, c1)
        g.setColorAt(1.0, c2)
        p.fillPath(path, g)
        # Ultra-thin subtle top rim
        rim = QColor(col)
        rim.setAlpha(min(255, int(top_alpha * 1.4)))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(rim, 1.0))
        p.drawPath(curve)

    def _paint_meter(self, p: QPainter, w: int, h: int) -> None:
        """Studio Meter: RME-inspired precision stereo L/R RMS + peak-hold."""
        from pure_player.ui import styles as S
        mw = min(780.0, max(280.0, w * 0.62))
        x0 = (w - mw) / 2.0
        lbl_w = 24.0
        db_w = 64.0
        bar_x = x0 + lbl_w
        bar_w = max(120.0, mw - lbl_w - db_w)
        bar_h = 8.0
        gap = 12.0
        cy = h * 0.54
        y_l = cy - gap / 2.0 - bar_h
        y_r = cy + gap / 2.0

        f_mono = QFont(S.mono_family())
        f_mono.setPixelSize(11)
        p.setFont(f_mono)

        # Top dBFS scale ticks (-48 .. 0 dB)
        ticks = (-48, -36, -24, -18, -12, -6, -3, 0)
        p.setPen(QColor(203, 213, 225, 115))
        tick_y = y_l - 8.0
        for db in ticks:
            frac = (db + 54.0) / 54.0
            tx = bar_x + frac * bar_w
            p.drawText(QRectF(tx - 18.0, tick_y - 14.0, 36.0, 14.0),
                       Qt.AlignmentFlag.AlignHCenter
                       | Qt.AlignmentFlag.AlignBottom,
                       f"{db}")
            p.fillRect(QRectF(tx, y_l - 4.0, 1.0, bar_h * 2 + gap + 8.0),
                       QColor(255, 255, 255, 18))

        def _draw_ch(tag: str, y: float, rms: float, pk: float,
                     hold: float, pk_db: float) -> None:
            # Channel tag
            p.setPen(QColor(226, 232, 240, 175))
            p.drawText(QRectF(x0, y - 3.0, lbl_w - 6.0, bar_h + 6.0),
                       Qt.AlignmentFlag.AlignVCenter
                       | Qt.AlignmentFlag.AlignRight,
                       tag)
            # Recessed dark track
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(10, 12, 16, 155))
            p.drawRoundedRect(QRectF(bar_x, y, bar_w, bar_h), 4.0, 4.0)
            p.setPen(QPen(QColor(255, 255, 255, 22), 1.0))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(QRectF(bar_x, y, bar_w, bar_h), 4.0, 4.0)

            # Studio gradient (emerald -> amber @ -12 dB -> soft coral @ -2 dB)
            g = QLinearGradient(bar_x, 0, bar_x + bar_w, 0)
            g.setColorAt(0.0, QColor(52, 211, 153, 215))
            g.setColorAt(0.76, QColor(212, 163, 89, 230))
            g.setColorAt(0.95, QColor(248, 113, 113, 235))
            g.setColorAt(1.0, QColor(248, 113, 113, 255))

            # Peak translucent tail + solid RMS core
            p.setPen(Qt.PenStyle.NoPen)
            pw = max(0.0, min(1.0, pk)) * bar_w
            if pw > 1.0:
                p.setOpacity(0.38)
                p.setBrush(g)
                p.drawRoundedRect(QRectF(bar_x, y, pw, bar_h), 4.0, 4.0)
                p.setOpacity(1.0)
            rw = max(0.0, min(1.0, rms)) * bar_w
            if rw > 1.0:
                p.setBrush(g)
                p.drawRoundedRect(QRectF(bar_x, y, rw, bar_h), 4.0, 4.0)

            # Razor peak-hold indicator
            if hold > 0.02:
                hx = bar_x + min(1.0, hold) * (bar_w - 2.0)
                p.setBrush(QColor(248, 250, 252, 230))
                p.drawRoundedRect(QRectF(hx, y - 1.0, 2.0, bar_h + 2.0),
                                  1.0, 1.0)

            # Live dBFS readout
            txt = "−∞ dB" if pk_db <= -85.0 else f"{pk_db:+.1f} dB"
            p.setPen(QColor(203, 213, 225, 165))
            p.drawText(QRectF(bar_x + bar_w + 8.0, y - 3.0,
                              db_w - 8.0, bar_h + 6.0),
                       Qt.AlignmentFlag.AlignVCenter
                       | Qt.AlignmentFlag.AlignLeft,
                       txt)

        _draw_ch("L", y_l, self._rms_l, self._pk_l, self._hold_l,
                 self._pk_l_db)
        _draw_ch("R", y_r, self._rms_r, self._pk_r, self._hold_r,
                 self._pk_r_db)

    def _paint_bars(self, p: QPainter, w: int, h: int) -> None:
        """Minimal Spectrum: 48 refined warm monochrome/amber low-profile
        bars with subtle peak caps — clean, restrained, and audio-locked."""
        n = self.DISP_BARS
        span_w = min(float(w) * 0.88, 1280.0)
        x0 = (w - span_w) / 2.0
        slot = span_w / n
        bw = min(9.0, max(3.0, slot * 0.42))
        maxh = h * 0.78
        base = float(h) - 8.0
        p.setPen(Qt.PenStyle.NoPen)

        # Subtle baseline hairline
        p.fillRect(QRectF(x0, base + 1.0, span_w, 1.0),
                   QColor(255, 255, 255, 22))

        acc = self._accent
        for i in range(n):
            v = self._disp[i]
            bh = max(2.0, v * maxh)
            y1 = base - bh
            x = x0 + i * slot + (slot - bw) / 2.0
            g = QLinearGradient(0, base, 0, y1)
            c_bot = QColor(acc)
            c_bot.setAlpha(42)
            c_mid = QColor(acc)
            c_mid.setAlpha(155)
            c_top = QColor(248, 250, 252, int(135 + 90 * min(1.0, v)))
            g.setColorAt(0.0, c_bot)
            g.setColorAt(0.60, c_mid)
            g.setColorAt(1.0, c_top)
            p.setBrush(g)
            r = min(bw / 2.0, 2.5)
            p.drawRoundedRect(QRectF(x, y1, bw, bh), r, r)

            pk = self._disp_pk[i]
            if pk > 0.04 and pk > v + 0.02:
                py = max(2.0, base - pk * maxh - 4.0)
                p.setBrush(QColor(248, 250, 252, int(90 + 110 * min(1.0, pk))))
                p.drawRoundedRect(QRectF(x, py, bw, 1.8), 0.9, 0.9)

    def sizeHint(self):  # noqa: N802
        return QSize(600, 136)

    def minimumSizeHint(self):  # noqa: N802
        return QSize(200, 120)


# Backwards-compatible alias used by tests & docs
SpectrumGraphic = CoverVisualizer


def _fullscreen_icon(exit_mode: bool, px: int = 16,
                     col: str = "#CBD5E1") -> QIcon:
    """Crisp vector corner brackets for fullscreen enter/exit (font-independent)."""
    pm = QPixmap(px, px)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setPen(QPen(QColor(col), 1.6, Qt.PenStyle.SolidLine,
                  Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    m = 2.5
    L = px * 0.28
    if not exit_mode:
        # Outward corner brackets
        for sx, sy, dx, dy in (
            (m, m, L, L),
            (px - m, m, -L, L),
            (m, px - m, L, -L),
            (px - m, px - m, -L, -L),
        ):
            p.drawLine(QPointF(sx, sy), QPointF(sx + dx, sy))
            p.drawLine(QPointF(sx, sy), QPointF(sx, sy + dy))
    else:
        # Inward corner brackets (exit fullscreen)
        c1, c2 = px * 0.36, px * 0.64
        for sx, sy, dx, dy in (
            (c1, c1, -L, -L),
            (c2, c1, L, -L),
            (c1, c2, -L, L),
            (c2, c2, L, L),
        ):
            p.drawLine(QPointF(sx, sy), QPointF(sx + dx, sy))
            p.drawLine(QPointF(sx, sy), QPointF(sx, sy + dy))
    p.end()
    return QIcon(pm)


class CoverArt(QLabel):
    """Hero rounded 1:1 album artwork floating cleanly on the ambient
    backdrop with soft multi-layer depth shadow and a delicate 1 px
    inner edge highlight (no rectangular outer panel or box frame)."""

    PAD = 40

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("coverArt")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._raw = None
        self._scaled_cache = None
        self._scaled_side = 0
        self._side = 440
        self._palette: list[QColor] = []

    def set_art(self, pix, palette: list[QColor], side: int) -> None:
        self._raw = pix
        self._scaled_cache = None
        self._scaled_side = 0
        self._palette = list(palette)
        self._side = side
        self.setFixedSize(side + 2 * self.PAD, side + 2 * self.PAD)
        self.update()

    def paintEvent(self, _ev) -> None:  # noqa: N802
        w, h = self.width(), self.height()
        s = self._side
        x0, y0 = (w - s) / 2.0, (h - s) / 2.0
        radius = min(16.0, max(10.0, s * 0.028))

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        # Edgeless multi-layer soft drop shadow strictly contained inside
        # PAD so no arc or box edge is ever clipped at the widget boundary.
        p.setPen(Qt.PenStyle.NoPen)
        for expand, dy, alpha in (
            (32.0, 18.0, 12),
            (22.0, 14.0, 18),
            (14.0, 10.0, 26),
            (7.0, 6.0, 38),
            (2.5, 3.0, 52),
        ):
            p.setBrush(QColor(0, 0, 0, alpha))
            p.drawRoundedRect(
                QRectF(x0 - expand * 0.5, y0 + dy - expand * 0.35,
                       s + expand, s + expand * 0.72),
                radius + expand * 0.45, radius + expand * 0.45,
            )

        if self._raw is None or self._raw.isNull():
            art = icons.vinyl(s)
        else:
            if (self._scaled_cache is None
                    or self._scaled_side != s
                    or self._scaled_cache.isNull()):
                self._scaled_cache = self._raw.scaled(
                    s, s,
                    Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    Qt.TransformationMode.SmoothTransformation,
                )
                self._scaled_side = s
            art = self._scaled_cache
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(x0, y0, s, s), radius, radius)
        p.setClipPath(clip)
        ox = (art.width() - s) // 2
        oy = (art.height() - s) // 2
        p.drawPixmap(int(x0), int(y0), art, ox, oy, s, s)

        # Delicate 1 px studio glass/sleeve inner rim (top slightly brighter)
        rim_g = QLinearGradient(x0, y0, x0, y0 + s)
        rim_g.setColorAt(0.0, QColor(255, 255, 255, 58))
        rim_g.setColorAt(0.35, QColor(255, 255, 255, 20))
        rim_g.setColorAt(1.0, QColor(255, 255, 255, 10))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(rim_g, 1.0))
        p.drawRoundedRect(QRectF(x0 + 0.5, y0 + 0.5, s - 1.0, s - 1.0),
                          radius - 0.5, radius - 0.5)
        p.setClipping(False)
        p.end()


class CoverView(QWidget):
    """Luxe Gallery COVER VIEW with seamless backdrop support, 4 visualizer
    modes, and fullscreen theater controls."""

    visualizerModeChanged = Signal(str)
    fullscreenRequested = Signal()
    ambientUpdated = Signal()

    def __init__(self, player, parent=None, vis_mode: str = "silk"):
        super().__init__(parent)
        self.setObjectName("coverView")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self._player = player
        self._palette: list[QColor] = []
        self._art_img: QImage | None = None
        self._art_side = 440
        # Seamless host mode: when True, MainWindow's root widget paints the
        # ambient backdrop across the full window (behind Header & PlayerBar)
        # so CoverView itself stays transparent and never double-paints.
        self._seamless_host = False
        self._bg_cache: QPixmap | None = None
        self._bg_prev: QPixmap | None = None
        self._bg_size = QSize(0, 0)
        self._fade = 1.0
        self._fade_timer = QTimer(self)
        self._fade_timer.setInterval(20)
        self._fade_timer.timeout.connect(self._step_fade)
        self._silenced = False
        self._fullscreen = False
        self._chrome_visible = True
        self._full_text: dict[str, str] = {}
        self._spec = None

        # Always-visible arrow cursor (user rule: never BlankCursor)
        self.setCursor(Qt.CursorShape.ArrowCursor)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.addStretch(3)
        self.art = CoverArt()
        self.art.setCursor(Qt.CursorShape.ArrowCursor)
        body.addWidget(self.art, 0, Qt.AlignmentFlag.AlignVCenter)
        body.addSpacing(72)

        text = QVBoxLayout()
        text.setContentsMargins(0, 0, 0, 0)
        text.setSpacing(8)
        text.addStretch(5)

        self.lblContext = QLabel("NOW PLAYING")
        self.lblContext.setObjectName("coverContext")
        self.lblContext.setIndent(0)
        self.lblContext.setMargin(0)
        self.lblContext.setCursor(Qt.CursorShape.ArrowCursor)

        self.lblTitle = QLabel("")
        self.lblTitle.setObjectName("coverTitle")
        self.lblArtist = QLabel("")
        self.lblArtist.setObjectName("coverArtist")
        self.lblAlbum = QLabel("")
        self.lblAlbum.setObjectName("coverAlbum")
        for wdg in (self.lblTitle, self.lblArtist, self.lblAlbum):
            wdg.setWordWrap(True)
            wdg.setIndent(0)
            wdg.setMargin(0)
            wdg.setTextInteractionFlags(
                Qt.TextInteractionFlag.NoTextInteraction)
            wdg.setCursor(Qt.CursorShape.ArrowCursor)

        self.lblContext.setStyleSheet(
            "background: transparent; color: rgba(226, 232, 240, 140);"
            "font-size: 11px; font-weight: 700; letter-spacing: 2.5px;"
            "margin: 0px; padding: 0px 0px 4px 0px;")
        self.lblTitle.setStyleSheet(
            "background: transparent; color:#F8FAFC;"
            "font-weight:700; margin:0px; padding:0px;")
        self.lblArtist.setStyleSheet(
            "background: transparent; color:#D4A359;"
            "margin:0px; padding:0px;")
        self.lblAlbum.setStyleSheet(
            "background: transparent; color:#CBD5E1;"
            "margin:0px; padding:0px;")

        self.pill = QFrame()
        self.pill.setObjectName("coverFormatPill")
        self.pill.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        row = QHBoxLayout(self.pill)
        row.setContentsMargins(14, 6, 14, 6)
        row.setSpacing(8)
        self.badgeIn = QLabel("—")
        self.badgeIn.setObjectName("directBadgeIn")
        arrow = QLabel("➔", self.pill)
        arrow.setObjectName("coverPathArrow")
        arrow.setVisible(False)
        self._arrow = arrow
        self.badgeOut = QLabel("", self.pill)
        self.badgeOut.setObjectName("directBadgeOut")
        self.badgeOut.setVisible(False)
        for wdg in (self.badgeIn, arrow, self.badgeOut):
            wdg.setStyleSheet(
                "background: transparent; color:#9AA3B5;")
            wdg.setProperty("cls", "mono")
        row.addWidget(self.badgeIn)
        self.pill.setCursor(Qt.CursorShape.ArrowCursor)

        self.lblUpNext = QLabel("")
        self.lblUpNext.setObjectName("coverUpNext")
        self.lblUpNext.setIndent(0)
        self.lblUpNext.setMargin(0)
        self.lblUpNext.setVisible(False)
        self.lblUpNext.setCursor(Qt.CursorShape.ArrowCursor)
        self.lblUpNext.setStyleSheet(
            "background: transparent; color: rgba(203, 213, 225, 130);"
            "font-size: 13px; font-weight: 400;"
            "margin: 0px; padding: 6px 0px 0px 0px;")

        # Order: Context -> Title -> Album -> Artist -> Format Pill -> Up Next
        text.addWidget(self.lblContext)
        text.addWidget(self.lblTitle)
        text.addWidget(self.lblAlbum)
        text.addWidget(self.lblArtist)
        text.addSpacing(12)
        text.addWidget(self.pill, 0, Qt.AlignmentFlag.AlignLeft)
        text.addWidget(self.lblUpNext)
        text.addStretch(6)

        tw = QWidget()
        tw.setLayout(text)
        tw.setObjectName("coverTextPanel")
        self._tw = tw
        tw.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        tw.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        tw.setAutoFillBackground(False)
        tw.setStyleSheet("background: transparent; border: none;")
        tw.setCursor(Qt.CursorShape.ArrowCursor)
        body.addWidget(tw, 4, Qt.AlignmentFlag.AlignVCenter)
        body.addStretch(2)
        lay.addLayout(body, 1)

        self.spectrum = CoverVisualizer(player, mode=vis_mode)
        lay.addWidget(self.spectrum, 0)

        # Subtle bottom-right floating controls (visualizer switcher + fullscreen)
        self._ctrlBar = QWidget(self)
        self._ctrlBar.setObjectName("coverCtrlBar")
        self._ctrlBar.setAttribute(
            Qt.WidgetAttribute.WA_StyledBackground, False)
        self._ctrlBar.setStyleSheet("background: transparent; border: none;")
        cl = QHBoxLayout(self._ctrlBar)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(8)

        self.btnVis = QPushButton(self._vis_btn_text())
        self.btnVis.setObjectName("btnCoverVis")
        self.btnVis.setCursor(Qt.CursorShape.ArrowCursor)
        self.btnVis.setToolTip(
            "Visualizer Mode (click to select / press V to cycle)")
        self.btnVis.clicked.connect(self._open_vis_menu)

        self.btnFull = QPushButton("")
        self.btnFull.setObjectName("btnCoverFull")
        self.btnFull.setCursor(Qt.CursorShape.ArrowCursor)
        self.btnFull.setIcon(_fullscreen_icon(False, 14))
        self.btnFull.setIconSize(QSize(14, 14))
        self.btnFull.setFixedSize(32, 30)
        self.btnFull.setToolTip("Fullscreen Theater Mode (F)")
        self.btnFull.clicked.connect(self.fullscreenRequested.emit)

        self._style_float_btns()
        cl.addWidget(self.btnVis)
        cl.addWidget(self.btnFull)
        self._ctrlBar.adjustSize()
        self._position_ctrls()

    def _vis_btn_text(self) -> str:
        return f"∿  {VIS_SHORT.get(self.spectrum.mode, 'SILK')}"

    def _style_float_btns(self) -> None:
        css = (
            "QPushButton {"
            " background: rgba(12, 14, 20, 118);"
            " color: rgba(226, 232, 240, 175);"
            " border: 1px solid rgba(255, 255, 255, 26);"
            " border-radius: 13px;"
            " padding: 3px 11px;"
            " min-height: 24px;"
            " font-size: 11px; font-weight: 600; letter-spacing: 1px; }"
            "QPushButton:hover {"
            " background: rgba(24, 28, 38, 185);"
            " color: #F8FAFC;"
            " border-color: rgba(212, 163, 89, 180); }"
        )
        self.btnVis.setStyleSheet(css)
        self.btnFull.setStyleSheet(
            css.replace("padding: 3px 11px;", "padding: 0px;")
        )

    def _position_ctrls(self) -> None:
        self._ctrlBar.adjustSize()
        cw = self._ctrlBar.width()
        ch = self._ctrlBar.height()
        x = max(12, self.width() - cw - 20)
        y = max(12, self.height() - ch - 14)
        self._ctrlBar.move(x, y)
        self._ctrlBar.raise_()

    def _open_vis_menu(self) -> None:
        menu = QMenu(self)
        for m in VIS_MODES:
            act = menu.addAction(VIS_LABELS[m])
            act.setCheckable(True)
            act.setChecked(self.spectrum.mode == m)
            act.triggered.connect(
                lambda _c=False, mode=m: self.set_visualizer_mode(mode))
        pos = self.btnVis.mapToGlobal(self.btnVis.rect().topLeft())
        pos.setY(pos.y() - menu.sizeHint().height() - 4)
        menu.exec(pos)

    def set_visualizer_mode(self, mode: str, emit: bool = True) -> None:
        self.spectrum.set_mode(mode)
        self.btnVis.setText(self._vis_btn_text())
        self._position_ctrls()
        if emit:
            self.visualizerModeChanged.emit(self.spectrum.mode)

    def cycle_visualizer_mode(self) -> str:
        m = self.spectrum.cycle_mode()
        self.btnVis.setText(self._vis_btn_text())
        self._position_ctrls()
        if getattr(self, "_spec", None) is not None:
            self.apply_spec(self._spec)
        self.visualizerModeChanged.emit(m)
        return m

    def set_window_minimized(self, on: bool) -> None:
        self.spectrum.set_minimized(on)
        if on and self._fade_timer.isActive():
            self._fade_timer.stop()
            self._fade = 1.0
            self._bg_prev = None

    def hideEvent(self, ev) -> None:  # noqa: N802
        if self._fade_timer.isActive():
            self._fade_timer.stop()
            self._fade = 1.0
            self._bg_prev = None
        super().hideEvent(ev)

    def set_seamless_host(self, enabled: bool) -> None:
        self._seamless_host = bool(enabled)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground,
                          self._seamless_host)
        self.update()

    def set_fullscreen_state(self, on: bool) -> None:
        self._fullscreen = bool(on)
        self.btnFull.setIcon(_fullscreen_icon(self._fullscreen, 14))
        self.btnFull.setToolTip(
            "Exit Fullscreen (Esc / F)" if on
            else "Fullscreen Theater Mode (F)")

    def set_chrome_visible(self, visible: bool) -> None:
        """Hide/show floating Cover View buttons in sync with fullscreen
        auto-hide."""
        self._chrome_visible = bool(visible)
        self._ctrlBar.setVisible(self._chrome_visible)

    def set_silenced(self, on: bool) -> None:
        self._silenced = bool(on)
        self.spectrum.set_silenced(on)
        if on and self._fade_timer.isActive():
            self._fade_timer.stop()
            self._fade = 1.0
            self._bg_prev = None
        if getattr(self, "_spec", None) is not None:
            self.apply_spec(self._spec)

    def set_context(self, context_text: str, up_next: str = "") -> None:
        self.lblContext.setText((context_text or "NOW PLAYING").upper())
        nxt = (up_next or "").strip()
        if nxt:
            self.lblUpNext.setText(f"UP NEXT  ·  {nxt}")
            self.lblUpNext.setVisible(True)
        else:
            self.lblUpNext.setText("")
            self.lblUpNext.setVisible(False)

    # ---------- ambient backdrop cache & crossfade ----------
    def _ensure_bg(self, size: QSize) -> QPixmap:
        if (self._bg_cache is not None
                and self._bg_size == size
                and not self._bg_cache.isNull()):
            return self._bg_cache
        w = max(160, size.width())
        h = max(120, size.height())
        fx = 0.31
        fy = 0.48
        if self.width() > 20 and self.art.width() > 10 and self.art.x() > 0:
            fx = (self.art.x() + self.art.width() * 0.5) / float(self.width())
            fy = (self.art.y() + self.art.height() * 0.5) / float(
                max(1, self.height()))
        self._bg_cache = build_ambient_pixmap(
            self._art_img, self._palette, w, h, (fx, fy))
        self._bg_size = QSize(size)
        return self._bg_cache

    def _start_bg_transition(self) -> None:
        old = self._bg_cache
        self._bg_cache = None
        if (old is not None and not old.isNull()
                and self.isVisible() and not self._silenced):
            self._bg_prev = old
            self._fade = 0.0
            if not self._fade_timer.isActive():
                self._fade_timer.start()
        else:
            self._bg_prev = None
            self._fade = 1.0
            self._fade_timer.stop()
        self.ambientUpdated.emit()
        self.update()

    def _step_fade(self) -> None:
        self._fade = min(1.0, self._fade + 0.055)
        if self._fade >= 1.0:
            self._fade_timer.stop()
            self._bg_prev = None
        self.ambientUpdated.emit()
        if not self._seamless_host:
            self.update()

    def paint_ambient(self, p: QPainter, rect) -> None:
        """Draw the organic ambient backdrop into ``rect`` (shared by both
        MainWindow's seamless root and standalone CoverView)."""
        p.save()
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        cur = self._ensure_bg(rect.size())
        if self._bg_prev is not None and self._fade < 1.0:
            p.drawPixmap(rect, self._bg_prev)
            p.setOpacity(self._fade)
            p.drawPixmap(rect, cur)
            p.setOpacity(1.0)
        else:
            p.drawPixmap(rect, cur)
        p.restore()

    def paintEvent(self, _ev) -> None:  # noqa: N802
        if self._seamless_host:
            return
        p = QPainter(self)
        self.paint_ambient(p, self.rect())
        p.end()

    # ---------- content & typography ----------
    def _refit_lines(self) -> None:
        """Show at most two clean lines per text row (word wrap, never
        cutting mid-word; optical left edge alignment preserved)."""
        for lbl, key in ((self.lblTitle, "t"),
                         (self.lblArtist, "a"),
                         (self.lblAlbum, "l")):
            full = self._full_text.get(key, "")
            if not full or self._spec is None:
                continue
            fm = lbl.fontMetrics()
            w = max(60, lbl.width())
            flags = (Qt.AlignmentFlag.AlignLeft
                     | Qt.TextFlag.TextWordWrap)
            cap_h = 2 * fm.lineSpacing() + max(4, fm.descent())
            if fm.boundingRect(0, 0, w, 10000, flags,
                               full).height() <= cap_h:
                lbl.setText(full)
                continue
            suf = "\u2026"
            lo, hi = 0, len(full)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if fm.boundingRect(0, 0, w, 10000, flags,
                                   full[:mid] + suf).height() <= cap_h:
                    lo = mid
                else:
                    hi = mid - 1
            cut = full.rfind(" ", 0, max(1, lo))
            if cut > int(len(full) * 0.5):
                lo = cut
            lbl.setText(full[:lo].rstrip() + suf)
        self._align_optical_left()

    def _align_optical_left(self) -> None:
        """Optically align painted left ink edges of Title / Album / Artist."""
        labels = (self.lblTitle, self.lblAlbum, self.lblArtist)
        lbs: list[int] = []
        for lbl in labels:
            txt = lbl.text()
            if txt:
                lb = max(0, lbl.fontMetrics().tightBoundingRect(txt[:1]).x())
            else:
                lb = 0
            lbs.append(lb)
        base = max(lbs) if lbs else 0
        for lbl, lb in zip(labels, lbs, strict=True):
            lbl.setContentsMargins(base - lb, 0, 0, 0)

    def set_track(self, title, artist, album, in_text, out_text,
                  pixmap=None, art_path="",
                  context_text: str | None = None,
                  up_next: str | None = None) -> None:
        self._full_text = {"t": title or "", "a": artist or "",
                           "l": album or ""}
        self.lblTitle.setText(title or "")
        self.lblArtist.setText(artist or "")
        self.lblAlbum.setText(album or "")
        self._refit_lines()
        self.badgeIn.setText((in_text or "—").strip())
        self.badgeOut.setText((out_text or "").strip())
        if context_text is not None or up_next is not None:
            self.set_context(
                context_text if context_text is not None else "NOW PLAYING",
                up_next or "",
            )
        img = None
        pix = None
        if art_path:
            from pure_player.ui.library_view import load_cover
            pix = load_cover(art_path, max(self._art_side, 560))
            if pix is None or pix.isNull():
                pix = None
        if pix is None and pixmap is not None and not pixmap.isNull():
            pix = pixmap
        if pix is not None and not pix.isNull():
            img = pix.toImage()
        self._art_img = img
        self._palette = extract_palette(img)
        self.spectrum.set_palette(self._palette)
        self.art.set_art(pix, self._palette, self._art_side)
        self._start_bg_transition()

    def set_paths(self, in_text: str, out_text: str) -> None:
        self.badgeIn.setText((in_text or "—").strip())
        self.badgeOut.setText((out_text or "").strip())

    # ---------- sizing ----------
    def apply_spec(self, spec) -> None:
        self._spec = spec
        vis_h = 136 if (self.spectrum.mode != "off"
                        and not self._silenced) else 24
        avail_h = max(240, self.height() - vis_h - 84)
        avail_w = max(240, int(self.width() * 0.34))
        side = min(560, max(280, min(avail_w, int(avail_h * 0.86))))
        if self.width() < 1000:
            side = min(side, max(240, int(self.width() * 0.32)))
        self._art_side = side
        self.art.set_art(self.art._raw, self._palette, side)

        title_px = 44 if self.width() >= 1400 else 38
        artist_px = 24
        album_px = 19

        self.lblTitle.setStyleSheet(
            "background: transparent; color:#F8FAFC;"
            f"font-size:{title_px}px;font-weight:700;"
            "margin:0px;padding:0px 0px 4px 0px;")
        self.lblArtist.setStyleSheet(
            "background: transparent; color:#D4A359;"
            f"font-size:{artist_px}px;font-weight:600;"
            "margin:0px;padding:0px 0px 4px 0px;")
        self.lblAlbum.setStyleSheet(
            "background: transparent; color:#CBD5E1;"
            f"font-size:{album_px}px;font-weight:400;"
            "margin:0px;padding:0px 0px 4px 0px;")

        def _cap2(lbl: QLabel, px: int, bold: bool = False) -> None:
            f = QFont(lbl.font())
            f.setPixelSize(px)
            f.setBold(bold)
            lbl.setFont(f)
            fm = lbl.fontMetrics()
            lbl.setMaximumHeight(2 * fm.lineSpacing() + fm.descent() + 10)

        _cap2(self.lblTitle, title_px, bold=True)
        _cap2(self.lblArtist, artist_px, bold=True)
        _cap2(self.lblAlbum, album_px, bold=False)

        avail_tw = max(320, self.width() - side - 72 - 160)
        self._tw.setMinimumWidth(min(int(640 * spec.factor), avail_tw))
        self._refit_lines()

        self.pill.setStyleSheet(
            "QFrame#coverFormatPill {"
            " background: rgba(12, 14, 20, 128);"
            " border: 1px solid rgba(255, 255, 255, 30);"
            " border-radius: 13px; }")
        from pure_player.ui import styles as S
        mono = ("background: transparent; color:#CBD5E1;"
                f"font-family:{S.mono_font()};"
                "font-size:13px;font-weight:400;")
        for wdg in (self.badgeIn, self.badgeOut):
            wdg.setStyleSheet(mono)
        arrow = self.findChild(QLabel, "coverPathArrow")
        if arrow is not None:
            arrow.setStyleSheet(
                mono.replace("color:#CBD5E1", "color:#D4A359"))
        self._position_ctrls()

    def mouseDoubleClickEvent(self, ev) -> None:  # noqa: N802
        if ev.button() == Qt.MouseButton.LeftButton:
            self.fullscreenRequested.emit()
            ev.accept()
            return
        super().mouseDoubleClickEvent(ev)

    def resizeEvent(self, ev) -> None:  # noqa: N802
        self._bg_cache = None
        if self._spec is not None:
            self.apply_spec(self._spec)
        self._position_ctrls()
        super().resizeEvent(ev)
