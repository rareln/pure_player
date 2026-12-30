"""Library views: Albums grid + inline expansion, Artists two-pane,
Recently Added, Playlist detail (DESIGN.md §2-C, drag sources)."""
from __future__ import annotations

import hashlib
import os
import threading
from collections import OrderedDict, deque

from PySide6.QtCore import (
    QAbstractListModel,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QImageReader,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
)
from PySide6.QtWidgets import QAbstractItemView as QAI
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListView,
    QMenu,
    QPushButton,
    QSlider,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from pure_player.ui.track_table import (
    HOVER_MARK_COLOR as HOVER_MARK_COLOR,
)
from pure_player.ui.track_table import (
    MIME_TRACK as MIME_TRACK,
)
from pure_player.ui.track_table import (
    RowBgDelegate as RowBgDelegate,
)
from pure_player.ui.track_table import (
    TrackTable as TrackTable,
)
from pure_player.ui.track_table import (
    _bitrate_text as _bitrate_text,
)
from pure_player.ui.track_table import (
    _DragAutoScroller as _DragAutoScroller,
)
from pure_player.ui.track_table import (
    _file_type_text as _file_type_text,
)
from pure_player.ui.track_table import (
    _fmt as _fmt,
)
from pure_player.ui.track_table import (
    _fmt_total as _fmt_total,
)
from pure_player.ui.track_table import (
    _fmts as _fmts,
)
from pure_player.ui.track_table import (
    draw_play_pause_glyph as draw_play_pause_glyph,
)

# BOUNDED LRU caches (batch-3; Albums-scroll round raised the caps):
# the old plain dicts grew without a limit — the full grid (1,473
# albums on the real library) pinned one scaled QPixmap per
# (path, size) forever, and the Cover-size slider (120…420 px)
# generated a new full-size ALL artwork per pixel step. Covers are
# now bounded by entry count AND a byte budget (scrolling back up
# must not re-decode), and missing/undecodable paths record the
# _COVER_MISSING sentinel so the paint loop never re-requests them.
COVER_LRU: OrderedDict = OrderedDict()
COVER_LRU_MAX = 2048
COVER_LRU_BYTES_MAX = 384 * 1024 * 1024
_ALL_ART: OrderedDict = OrderedDict()
_ALL_ART_MAX = 128
_COVER_MISSING = object()   # sentinel: path missing / undecodable
_cover_bytes = 0            # live byte total kept by _cover_put
_THUMB_SIDE = 320           # disk thumbnail size (fast reload for all grid sizes)


def _thumb_cache_dir() -> str:
    base = os.environ.get(
        "XDG_CACHE_HOME",
        os.path.join(os.path.expanduser("~"), ".cache"))
    d = os.path.join(base, "pure_player", "thumbs")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        pass
    return d


def _thumb_path(path: str) -> str | None:
    """Stable disk-thumbnail path keyed by realpath + mtime_ns + file size."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = f"{os.path.realpath(path)}|{st.st_mtime_ns}|{st.st_size}|{_THUMB_SIDE}"
    h = hashlib.sha1(key.encode("utf-8", "surrogateescape")).hexdigest()[:24]
    return os.path.join(_thumb_cache_dir(), f"{h}.jpg")


def _lru_put(cache: OrderedDict, key, value, cap: int) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > cap:
        cache.popitem(last=False)  # oldest first — QPixmaps freed


def _cover_put(key, value) -> None:
    """Store a pre-scaled QPixmap (or _COVER_MISSING) in COVER_LRU.
    Jackets are exact px×px squares after the crop, so w*h*4 is an
    exact charge; eviction honours BOTH the entry cap and the
    byte budget."""
    global _cover_bytes
    old = COVER_LRU.pop(key, None)
    if old is not None and old is not _COVER_MISSING:
        _cover_bytes -= old.width() * old.height() * 4
    COVER_LRU[key] = value
    COVER_LRU.move_to_end(key)
    if value is not _COVER_MISSING:
        _cover_bytes += value.width() * value.height() * 4
    while COVER_LRU and (
            len(COVER_LRU) > COVER_LRU_MAX
            or _cover_bytes > COVER_LRU_BYTES_MAX):
        _, old = COVER_LRU.popitem(last=False)
        if old is not _COVER_MISSING:
            _cover_bytes -= old.width() * old.height() * 4


def _cover_get(key):
    """Cache hit only — NO file access (grid paint path rule).
    Returns (hit, value); value may be the _COVER_MISSING
    sentinel."""
    pm = COVER_LRU.get(key)
    if pm is None:
        return False, None
    COVER_LRU.move_to_end(key)
    return True, pm


def clear_cover_cache() -> None:
    """v1.1.0: drop EVERY cached jacket — real pixmaps AND the
    _COVER_MISSING sentinel (both live in COVER_LRU).  A library
    Rescan (manual, or the automatic one after the jacket batch
    fetch) can add/replace/delete cover.jpg on disk; without this
    invalidation the old pixmap — or a "no jacket here" sentinel —
    kept painting until the process restarted.  Callers:
    MainWindow._scan_done."""
    global _cover_bytes
    COVER_LRU.clear()
    _cover_bytes = 0


def _all_artwork(px: int) -> QPixmap:
    """ALL pseudo-card art (round 21): the shared vinyl record with
    a bold ALL centered — composed once per cover size (drawing it
    directly inside the delegate did not flush on real xcb)."""
    pm = _ALL_ART.get(px)
    if pm is not None:
        _ALL_ART.move_to_end(px)
        return pm
    from pure_player.ui import icons
    pm = QPixmap(px, px)
    pm.fill(QColor("#1F2229"))
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    icons.draw_record(p, 0, 0, px)
    f = QFont()
    f.setPixelSize(max(16, int(px * 0.22)))
    f.setBold(True)
    p.setFont(f)
    p.setPen(QColor("#ECEEF2"))
    p.drawText(QRect(0, 0, px, px),
               Qt.AlignmentFlag.AlignCenter, "ALL")
    p.end()
    _lru_put(_ALL_ART, px, pm, _ALL_ART_MAX)
    return pm


def _placeholder(px: int) -> QPixmap:
    """No-jacket placeholder: record disc with grooves (design ref
    docs/ui_reference.jpeg), drawn as a vector (icons.vinyl)."""
    from pure_player.ui.icons import vinyl
    return vinyl(px)


class _CoverLoader(QObject):
    """Decode + pre-scale jackets OFF the GUI thread (Albums-scroll
    round). The worker daemon thread performs the file read, the
    QImage decode (QImage is thread-safe; QPixmap must be created
    on the GUI thread), the square crop and the
    SmoothTransformation downscale — exactly the work that used to
    stall wheel scrolling from data(). The finished image is handed
    back through a QUEUED signal (Qt auto-queues cross-thread
    emits); receivers only run QPixmap.fromImage + the LRU put.

    Dedup: an in-flight (path, px) is never enqueued twice — a
    real wheel scroll asks for the same card dozens of times per
    second. Priority: two strict-FIFO queues — visible-grid
    requests (hot=True: QListView only queries visible items) are
    drained before cold background requests.

    decoded/dropped counters are public (perf tests assert them).
    The thread is a daemon; shutdown needs no handshake — the
    receivers' slots guard against a deleted model (test dispose /
    window close), and an emit without receivers is a no-op."""

    done = Signal(object)   # payload: (path, px, QImage | None)
    _N_WORKERS = 4

    def __init__(self):
        super().__init__()
        self._cv = threading.Condition()
        self._hot: deque = deque()
        self._cold: deque = deque()
        self._inflight: set = set()
        self._threads: list[threading.Thread] = []
        self._count_lock = threading.Lock()
        self.decoded = 0    # real worker decodes performed
        self.dropped = 0    # in-flight/cache dedup rejections

    def request(self, path: str, px: int, hot: bool = False) -> bool:
        """Enqueue unless cached (incl. sentinel) or already
        in-flight. Returns True only when the request was taken."""
        if not path or px <= 0 or _cover_get((path, px))[0]:
            self.dropped += 1
            return False
        key = (path, px)
        with self._cv:
            if key in self._inflight:
                self.dropped += 1
                return False
            self._inflight.add(key)
            (self._hot if hot else self._cold).append(key)
            if not self._threads:
                for i in range(self._N_WORKERS):
                    th = threading.Thread(
                        target=self._run,
                        name=f"pure-player-cover-loader-{i}",
                        daemon=True)
                    th.start()
                    self._threads.append(th)
            self._cv.notify()
        return True

    def _take(self):
        with self._cv:
            while not (self._hot or self._cold):
                self._cv.wait()
            if self._hot:
                # LIFO on hot queue: cards currently on screen jump ahead
                # of cards already scrolled past during fast wheel spins.
                return self._hot.pop()
            return self._cold.popleft()

    @staticmethod
    def _decode(path: str, px: int):
        try:
            tpath = _thumb_path(path) if px <= _THUMB_SIDE else None
            use_src = tpath if (tpath and os.path.isfile(tpath)) else path
            reader = QImageReader(use_src)
            reader.setAutoTransform(True)
            sz = reader.size()
            src_w = sz.width() if sz.isValid() else 0
            src_h = sz.height() if sz.isValid() else 0
            # Fast DCT downscale inside libjpeg/QImageReader when source
            # is larger than target (saves 5-10x decode time on big covers)
            if src_w > 0 and src_h > 0:
                target_side = max(px, _THUMB_SIDE) if (
                    tpath and use_src == path and max(src_w, src_h) > _THUMB_SIDE
                ) else px
                scale = target_side / min(src_w, src_h)
                if scale < 1.0:
                    nw = max(target_side, int(round(src_w * scale)))
                    nh = max(target_side, int(round(src_h * scale)))
                    reader.setScaledSize(QSize(nw, nh))
            img = reader.read()
            if img.isNull():
                if use_src != path:
                    # corrupt disk thumb -> fallback to original
                    reader = QImageReader(path)
                    reader.setAutoTransform(True)
                    img = reader.read()
                if img.isNull():
                    return None
            # Persist compact 320px JPEG thumbnail for instant future loads
            if (tpath and use_src == path
                    and max(src_w, src_h) > _THUMB_SIDE):
                try:
                    timg = img.scaled(
                        _THUMB_SIDE, _THUMB_SIDE,
                        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                        Qt.TransformationMode.SmoothTransformation)
                    timg = timg.copy(
                        (timg.width() - _THUMB_SIDE) // 2,
                        (timg.height() - _THUMB_SIDE) // 2,
                        _THUMB_SIDE, _THUMB_SIDE)
                    tmp = f"{tpath}.{threading.get_ident()}.tmp"
                    if timg.save(tmp, "JPG", 88):
                        os.replace(tmp, tpath)
                    elif os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
            if img.width() != px or img.height() != px:
                img = img.scaled(
                    px, px,
                    Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    Qt.TransformationMode.SmoothTransformation)
                img = img.copy((img.width() - px) // 2,
                               (img.height() - px) // 2, px, px)
            return img
        except Exception:
            return None

    def _run(self) -> None:
        while True:
            path, px = self._take()
            out = self._decode(path, px)
            with self._count_lock:
                self.decoded += 1
            with self._cv:
                self._inflight.discard((path, px))
            try:
                self.done.emit((path, px, out))
            except RuntimeError:
                return


_COVER_LOADER: _CoverLoader | None = None


def get_cover_loader() -> _CoverLoader:
    """Process-wide single loader: one worker thread, shared
    in-flight dedup across every grid page."""
    global _COVER_LOADER
    if _COVER_LOADER is None:
        _COVER_LOADER = _CoverLoader()
    return _COVER_LOADER


def load_cover(path: str, px: int) -> QPixmap:
    """SYNCHRONOUS jacket load for one-shot callers (inline panel,
    COVER VIEW, CD page) — their behaviour is unchanged. Shares
    COVER_LRU and the sentinel with the async grid path, so a
    cover the worker already decoded is reused and a dead path
    short-circuits. Grid drawing must NOT call this — it uses
    AlbumModel._grid_cover (no sync I/O inside data())."""
    key = (path, px)
    if path:
        hit, pm = _cover_get(key)
        if hit:
            if pm is None or pm is _COVER_MISSING:
                return _placeholder(px)
            return pm
        if os.path.exists(path):
            pm = QPixmap(path)
            if not pm.isNull():
                pm = pm.scaled(
                    px, px,
                    Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    Qt.TransformationMode.SmoothTransformation)
                pm = pm.copy((pm.width() - px) // 2,
                             (pm.height() - px) // 2, px, px)
                _cover_put(key, pm)
                return pm
        _cover_put(key, _COVER_MISSING)
    return _placeholder(px)


def _is_all(r) -> bool:
    """rows may be plain dicts (search) or sqlite3.Row (albums) —
    sqlite3.Row has no .get() (measured), so try item access too."""
    try:
        return bool(r.get("all"))
    except AttributeError:
        pass
    try:
        return bool(r["all"])
    except (IndexError, KeyError):
        return False


class AlbumModel(QAbstractListModel):
    ROLES = {Qt.ItemDataRole.DisplayRole: "text",
             "album": Qt.ItemDataRole.UserRole + 1,
             "badge": Qt.ItemDataRole.UserRole + 2}

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows: list = []
        self.px = 190
        # (path, px) -> rows that asked for it, so an async load
        # completion repaints ONLY those cards (Albums-scroll round)
        self._pending: dict = {}
        # Qt auto-disconnects a slot when its QObject receiver is
        # destroyed; _cover_ready additionally tolerates a deleted
        # C++ side (test dispose / window close mid-decode)
        get_cover_loader().done.connect(
            self._cover_ready, Qt.ConnectionType.QueuedConnection)

    def set_flag(self, album_id: int, key: str, value) -> None:
        """Update a live row flag (favorite/…) and repaint. Rows are
        the same dicts paint() receives, so every view sharing this
        model shows the change at once (round 60 phase 3)."""
        for row in self.rows:
            try:
                if int(row.get("id", -1)) == int(album_id):
                    row[key] = value
            except (TypeError, ValueError):
                continue
        self.layoutChanged.emit()

    def set_rows(self, rows, px: int) -> None:
        # rows arrive either as dicts or sqlite3.Row; Row objects are
        # immutable and have no .get — set_flag must be able to write
        # the favorite flag onto the live rows (round 62, phase 3).
        self.beginResetModel()
        self.rows = [r if isinstance(r, dict) else dict(r)
                     for r in rows]
        self.px = px
        # row indices changed — stale pending maps must not repaint
        # wrong cards when an in-flight load lands (the loader's
        # cache/dedup still absorbs the re-request)
        self._pending.clear()
        self.endResetModel()

    def rowCount(self, parent=None) -> int:  # noqa: N802
        return len(self.rows)

    def data(self, idx, role=Qt.ItemDataRole.DisplayRole):
        if not idx.isValid():
            return None
        r = self.rows[idx.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return "ALL" if _is_all(r) else r["title"]
        if role == Qt.ItemDataRole.DecorationRole:
            if _is_all(r):
                return _all_artwork(self.px)
            return self._grid_cover(idx.row(), r["cover_path"] or "")
        if role == Qt.ItemDataRole.UserRole + 1:
            return dict(r)
        if role == Qt.ItemDataRole.UserRole + 2:
            if _is_all(r):
                return ""
            # full notation (user rule): 16bit/44.1kHz - 15 track -
            # CUE — never abbreviate
            return f'{r["fmt"]} - {r["ntracks"]} track' + \
                (" - CUE" if r["has_cue"] else "")
        return None

    # ---- async jackets: data() NEVER touches the disk -----------
    def _grid_cover(self, row: int, path: str) -> QPixmap:
        """LRU hit → the pre-scaled QPixmap the worker decoded.
        Miss → return the placeholder THIS frame and enqueue a hot
        request; the queued completion repaints only the rows that
        asked for this cover. The old sync path (QPixmap(path) +
        SmoothTransformation inside DecorationRole) ran per card
        per frame — measured cause of the wheel-scroll stutter and
        of starving the GUI-thread audio feed (音切れ)."""
        if path:
            key = (path, self.px)
            hit, pm = _cover_get(key)
            if hit:
                if pm is not None and pm is not _COVER_MISSING:
                    return pm
            else:
                self._pending.setdefault(key, set()).add(row)
                get_cover_loader().request(path, self.px, hot=True)
        return _placeholder(self.px)

    def prefetch_range(self, start_row: int, end_row: int) -> int:
        """v1.5.1: enqueue nearby off-screen jackets on the cold worker queue
        so they are already decoded in COVER_LRU before scrolling reaches
        them (keeps GUI thread 100% free of disk I/O)."""
        n = len(self.rows)
        if not n or self.px <= 0:
            return 0
        lo = max(0, int(start_row))
        hi = min(n, int(end_row))
        loader = get_cover_loader()
        queued = 0
        for row in range(lo, hi):
            r = self.rows[row]
            if _is_all(r):
                continue
            path = r.get("cover_path") or ""
            if not path:
                continue
            key = (path, self.px)
            if _cover_get(key)[0]:
                continue
            self._pending.setdefault(key, set()).add(row)
            if loader.request(path, self.px, hot=False):
                queued += 1
        return queued

    def _cover_ready(self, payload) -> None:
        """GUI-thread slot (QueuedConnection): the only conversion
        left is QPixmap.fromImage on the ALREADY downscaled image;
        then LRU put + dataChanged for the pending rows only.
        The RuntimeError guard = model/page destroyed while the
        worker was decoding (test dispose, window close)."""
        try:
            path, px, img = payload
            key = (path, px)
            if not _cover_get(key)[0]:  # another model synced it
                if img is None:
                    _cover_put(key, _COVER_MISSING)
                else:
                    _cover_put(key, QPixmap.fromImage(img))
            rows = self._pending.pop(key, set())
            for row in rows:
                if (0 <= row < len(self.rows)
                        and self.rows[row].get("cover_path")
                        == path):
                    idx = self.index(row, 0)
                    self.dataChanged.emit(idx, idx)
        except RuntimeError:
            pass


def _grid_text_h(spec) -> int:
    """Height of the 3-line text band under a jacket card
    (album / artist / format badge). All three lines are single-line
    elided (no wrap), so keep bottom margin tight while leaving room
    for font descenders across 100%/150%/200% scales. Defined ONCE —
    JacketDelegate.sizeHint, every grid setGridSize and the Artists
    split all use it, so cells can never be smaller than the card
    they contain."""
    return int(spec.font * 3.35) + 18


class JacketDelegate(QStyledItemDelegate):
    """Card: jacket + title + artist + mono format badge, scaled.

    Round 16: hovering a jacket shows a play mark at its lower-right
    inside (same size as the header gear: btn_h*1.25); pressing it
    plays the album. While that album is playing the mark stays
    visible in SUCCESS green, otherwise TEXT_DIM gray. The hover /
    playing state lives on the owning page (survives delegate
    re-creation on scale/cover changes)."""

    def __init__(self, spec, page=None, parent=None):
        super().__init__(parent)
        self.spec = spec
        self.page = page
        self._fonts: tuple | None = None

    def _text_tools(self):
        """QFont/QFontMetrics built ONCE per delegate instance.
        A delegate is rebuilt on every spec / Cover-size change,
        so the cache is always exact, while building three fonts
        plus metrics per card per frame was pure scroll cost.
        Identical objects, identical elision metrics and drawing
        as the old inline construction."""
        if self._fonts is None:
            sp = self.spec
            from pure_player.ui import styles as S
            bold = bool(getattr(sp, "bold_ui", False))
            f1 = QFont()
            f1.setPixelSize(sp.font)
            S.apply_ui_weight(f1, bold, emphasis=True)
            f2 = QFont()
            # Phase 2B (user rule): the artist line reads +2px
            # larger than the old font_sm (more legible, and it
            # now carries the accent colour — see paint()).
            f2.setPixelSize(sp.font_sm + 2)
            S.apply_ui_weight(f2, bold)
            f3 = QFont(S.mono_family())
            f3.setPixelSize(sp.font_sm)
            S.apply_ui_weight(f3, bold)
            self._fonts = (f1, QFontMetrics(f1), f2,
                           QFontMetrics(f2), f3, QFontMetrics(f3))
        return self._fonts

    @staticmethod
    def mark_geo(rect, spec):
        """(cx, cy, d) of the play mark inside the jacket square."""
        px = spec.cover - 20
        x, y = rect.x(), rect.y()
        d = int(spec.btn_h * 1.25)
        inset = d // 2 + max(4, int(spec.font * 0.5))
        cx = x + 10 + px - inset
        cy = y + 10 + px - inset
        return cx, cy, d

    @staticmethod
    def heart_geo(rect, spec):
        """(x, y, side) of the favorite heart at the jacket's upper
        right — the EXACT geometry the Internet Radio cards use
        (radio_view paints at ix + px - font*1.6 - 6, iy + 6).
        Paint and hit-test share this, so Cover size moves both
        together (round 60 phase 3)."""
        px = spec.cover - 20
        side = int(spec.font * 1.6)
        return (rect.x() + 10 + px - side - 6,
                rect.y() + 10 + 6, side)

    @staticmethod
    def _draw_vinyl(painter, ox, oy, side):
        """Shared vinyl placeholder — see icons.draw_record (the
        same art pure_ripper / pure_vinyl use)."""
        from pure_player.ui import icons
        icons.draw_record(painter, ox, oy, side)

    def _draw_mark(self, painter, cx, cy, d, color):
        painter.setPen(QPen(QColor("#121316")))
        disc = QColor("#121316")
        disc.setAlpha(150)
        painter.setBrush(disc)
        painter.drawEllipse(QPoint(cx, cy), d // 2, d // 2)
        pen = QPen(QColor(color))
        pen.setWidthF(max(1.5, d * 0.06))
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(QPoint(cx, cy), d // 2, d // 2)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(color))
        t = d * 0.24
        tri = QPolygonF([
            QPointF(cx - t * 0.6, cy - t),
            QPointF(cx - t * 0.6, cy + t),
            QPointF(cx + t * 0.95, cy)])
        path = QPainterPath()
        path.addPolygon(tri)
        painter.drawPath(path)

    def _draw_heart(self, painter, x, y, size, color, on):
        raise RuntimeError("JacketDelegate._draw_heart is gone: the "
                           "only favorite-heart painter is "
                           "icons.draw_favorite_heart (round 63)")

    def paint(self, painter, option, index):  # noqa: A003
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        sp = self.spec
        x, y = option.rect.x(), option.rect.y()
        px = sp.cover - 20
        r = index.data(Qt.ItemDataRole.UserRole + 1) or {}
        pm = index.data(Qt.ItemDataRole.DecorationRole)
        card = option.rect.adjusted(4, 4, -4, -4)
        painter.setPen(QColor("#2A2E37"))
        painter.setBrush(QColor("#1F2229"))
        painter.drawRoundedRect(card, 8, 8)
        page = self.page
        # hover row maintained by AlbumGridPage (setMouseTracking +
        # MouseMove/HoverMove in eventFilter + Leave clear +
        # _repaint_rows viewport updates) — the SAME contract the play
        # mark below already uses, so hearts follow the real cursor.
        hover = page is not None and \
            getattr(page, "hover_row", -1) == index.row()
        if pm and not pm.isNull():
            painter.drawPixmap(x + 10, y + 10, px, px, pm)
        else:
            self._draw_vinyl(painter, x + 10, y + 10, px)
        # favorite heart at the jacket's upper-right (round 63):
        #   - registered (favorite): ALWAYS visible, cursor-independent
        #   - not registered: visible ONLY while the cursor hovers
        #     this exact card, gone the moment it leaves
        # Shape/size/colors are 1px / 1-color identical to Internet
        # Radio: both call icons.draw_favorite_heart (the radio
        # path copied verbatim).
        if r is not None and not _is_all(r):
            from pure_player.ui import icons
            from pure_player.ui import styles as S
            hx, hy, hs = self.heart_geo(option.rect, sp)
            fav = bool(r.get("favorite"))
            if fav or hover:
                icons.draw_favorite_heart(
                    painter, hx, hy, hs,
                    S.ACCENT if fav else "#565E6E", fav)
        f, fm, f2, fm2, f3, fm3 = self._text_tools()
        painter.setFont(f)
        painter.setPen(QColor("#ECEEF2"))
        ty = y + 14 + px
        t = fm.elidedText(r.get("title", ""),
                          Qt.TextElideMode.ElideRight, px)
        painter.drawText(x + 10, ty + sp.font, t)
        # Phase 2B (user rule): line 2 = artist, +2px and the warm
        # accent colour (the colour line 3 used to carry); line 3 =
        # the mono format badge, now the quiet grey line (the old
        # artist colour).  Each line elides with its OWN metrics —
        # the old code measured everything with `fm` (bold f1).
        # Baselines step +3px further apart so the larger artist
        # glyph never clips or overlaps the badge row.
        painter.setFont(f2)
        painter.setPen(QColor("#D4A359"))
        a = fm2.elidedText(r.get("artist", ""),
                           Qt.TextElideMode.ElideRight, px)
        painter.drawText(x + 10, ty + sp.font * 2 + 5, a)
        from pure_player.ui import styles as S
        painter.setFont(f3)
        painter.setPen(QColor(S.TEXT_DIM))
        badge = index.data(Qt.ItemDataRole.UserRole + 2) or ""
        bd = fm3.elidedText(badge, Qt.TextElideMode.ElideRight, px)
        painter.drawText(x + 10, ty + sp.font * 3 + 9, bd)
        page = self.page
        if page is not None:
            playing = (getattr(page, "playing_id", None) not in
                       (None, 0) and r.get("id") == page.playing_id)
            hover = getattr(page, "hover_row", -1) == index.row()
            if playing or hover:
                cx, cy, d = self.mark_geo(option.rect, sp)
                self._draw_mark(painter, cx, cy, d,
                                S.SUCCESS if playing else S.TEXT_DIM)
        if option.state & QStyle.StateFlag.State_Selected:
            painter.setPen(QColor("#D4A359"))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(card, 8, 8)
        painter.restore()

    def sizeHint(self, _option, _index):
        px = self.spec.cover
        # Phase 2B: the artist line grew +2px and the baselines
        # step slightly further apart — the text band under the
        # jacket grows to match (never clips, never overlaps).
        # The SAME helper sizes the grid cells / the Artists split,
        # so card, cell and row can never drift apart again.
        return QSize(px, px + _grid_text_h(self.spec))



class _FavHotMark:  # marker kept next to the phase-3 hover code
    pass


class AlbumGridPage(QWidget):
    """Albums / Recently-Added: toolbar + grid + inline track panel."""

    albumActivated = Signal(dict)
    albumPlayRequested = Signal(dict)   # play mark pressed (round16)
    albumHovered = Signal(dict)        # steady hover → prefetch
    # round 60 (Phase 3): the heart at the jacket's upper right —
    # id of that album; the page must ONLY toggle the favorite.
    favToggleRequested = Signal(int)
    # round 60 (Phase 2): jacket right-click menu.  This page class
    # backs Albums / Artists(album grid) / Recently Added, so the two
    # menu items behave identically across all three views.
    queueAlbumRequested = Signal(dict)  # "Add to Play Queue"
    openFolderRequested = Signal(dict)  # "Open Folder"
    rescanRequested = Signal()
    musicFolderRequested = Signal()
    coverSizeChanged = Signal(int)

    def __init__(self, db, spec, object_name: str, settings=None,
                 show_bar: bool = True, show_inline: bool = True,
                 parent=None):
        super().__init__(parent)
        self.db = db
        self.spec = spec
        self._inline_on = show_inline
        self.model = AlbumModel(self)
        lay = QVBoxLayout(self)
        # design-finish round 1: unified page content
        # margins (shared constant, see main_window.apply_scale)
        from pure_player.ui import styles as S
        lay.setContentsMargins(*S.page_margins(spec))
        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        cap = QLabel("Cover Size")
        cap.setObjectName(f"{object_name}_coverCap")
        self.coverCap = cap
        self.coverSlider = QSlider(Qt.Orientation.Horizontal)
        self.coverSlider.setObjectName(f"{object_name}_coverSize")
        self.coverSlider.setRange(120, 420)
        self.coverSlider.setValue(spec.cover)
        self.coverSlider.setFixedWidth(int(160 * max(1, spec.factor)))
        self.coverSlider.valueChanged.connect(self._cover_size)
        # v1.5.1: Music Folder / Rescan Library buttons moved exclusively to
        # Settings > Library; the freed right side shows the right-aligned
        # "N albums / M tracks" summary in larger, brighter text.
        self.lblCount = QLabel("")
        self.lblCount.setObjectName(f"{object_name}_count")
        self.lblCount.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._style_bar_labels(spec)
        bar.addWidget(cap)
        bar.addWidget(self.coverSlider)
        bar.addStretch(1)
        bar.addWidget(self.lblCount)
        barw = QWidget()
        barw.setObjectName(f"{object_name}_bar")
        barw.setLayout(bar)
        self.barWidget = barw
        if show_bar:
            lay.addWidget(barw)
        else:
            barw.hide()
            # the Artists page aligns the artist list top with the
            # grid top: no extra margin above the grid (rule 15)
            lay.setContentsMargins(0, 0, 0, 0)
            self.coverSlider.setValue(spec.cover)

        self.split = QSplitter(Qt.Orientation.Vertical)
        self.grid = QListView()
        self.grid.setObjectName(object_name)
        self.grid.setViewMode(QListView.ViewMode.IconMode)
        self.grid.setModel(self.model)
        self._delegate = JacketDelegate(spec, self, parent=self.grid)
        self.grid.setItemDelegate(self._delegate)
        self.grid.setResizeMode(QListView.ResizeMode.Adjust)
        self.grid.setMovement(QListView.Movement.Static)
        self.grid.setSpacing(6)
        self.grid.setSelectionMode(
            QAI.SelectionMode.SingleSelection)
        self.grid.setWrapping(True)
        self.grid.activated.connect(self._selected)
        self.grid.clicked.connect(self._selected)
        # round 60 (Phase 2): jacket context menu — QMenu only over a
        # real card; blank grid area right-click stays silent.
        self.grid.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.grid.customContextMenuRequested.connect(self._grid_menu)
        # round 62 (Phase 3): empty-state overlay for the favorites
        # grid (a child of the grid widget, centered, never clickable
        # — mouse events fall through to the empty grid itself).
        self.lblEmptyHint = QLabel("", self.grid)
        self.lblEmptyHint.setObjectName("gridEmptyHint")
        self.lblEmptyHint.setAlignment(
            Qt.AlignmentFlag.AlignCenter)
        self.lblEmptyHint.setWordWrap(True)
        self.lblEmptyHint.setStyleSheet(
            f"background: transparent; color: {S.TEXT_DIM};")
        self.lblEmptyHint.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.lblEmptyHint.hide()
        self._empty_text = ""
        # hover play-mark support (round 16)
        self.hover_row = -1
        self.playing_id = None
        self._last_mouse = QPoint(-1, -1)
        self.grid.setMouseTracking(True)
        # hover-prefetch: steady hover over a jacket decodes that
        # album's first WAV in the background (round 19)
        self._hoverTimer = QTimer(self)
        self._hoverTimer.setSingleShot(True)
        self._hoverTimer.setInterval(400)
        self._hoverTimer.timeout.connect(self._emit_hover)
        self._hoverTarget = -1
        # v1.5.1: proactive off-screen cover prefetch so scrolled-in
        # jackets are already in COVER_LRU (near-instant display while
        # keeping wheel scrolling 100% smooth & non-blocking).
        self._last_scroll_val = 0
        self._prefetchTimer = QTimer(self)
        self._prefetchTimer.setSingleShot(True)
        self._prefetchTimer.setInterval(20)
        self._prefetchTimer.timeout.connect(self._prefetch_nearby)
        self.grid.verticalScrollBar().valueChanged.connect(
            self._on_grid_scroll)
        self.grid.viewport().installEventFilter(self)
        self.split.addWidget(self.grid)

        if show_inline:
            self.inline = QFrame()
            self.inline.setObjectName(f"{object_name}_inline")
            self.inline.setProperty("cls", "card")
            self.inline.setVisible(False)
            il = QVBoxLayout(self.inline)
            il.setContentsMargins(10, 8, 10, 8)
            head = QHBoxLayout()
            self.inlineArt = QLabel()
            self.inlineArt.setObjectName(
                f"{object_name}_inlineArt")
            art_px = int(spec.cover * 0.55)
            self.inlineArt.setFixedSize(art_px, art_px)
            self.inlineTitle = QLabel("")
            self.inlineTitle.setObjectName(
                f"{object_name}_inlineTitle")
            self.inlineTitle.setProperty("cls", "big")
            self.inlineArtist = QLabel("")
            self.inlineArtist.setObjectName(
                f"{object_name}_inlineArtist")
            self._style_inline_artist(spec)
            self.inlineSub = QLabel("")
            self.inlineSub.setObjectName(f"{object_name}_inlineSub")
            self.inlineSub.setProperty("cls", "dim")
            self._style_inline_sub(spec)
            hv = QVBoxLayout()
            hv.setSpacing(2)
            hv.addWidget(self.inlineTitle)
            hv.addWidget(self.inlineArtist)
            hv.addWidget(self.inlineSub)
            head.addWidget(self.inlineArt)
            head.addLayout(hv)
            head.addStretch(1)
            self.btnInlineClose = QPushButton("×")
            self.btnInlineClose.setObjectName(
                f"{object_name}_inlineClose")
            self.btnInlineClose.setToolTip("Close track list")
            btn_sz = max(26, int(spec.font * 2.1))
            self.btnInlineClose.setFixedSize(btn_sz, btn_sz)
            self._style_inline_close(spec)
            head.addWidget(
                self.btnInlineClose, 0,
                Qt.AlignmentFlag.AlignTop
                | Qt.AlignmentFlag.AlignRight)
            self.btnInlineClose.clicked.connect(self.close_inline)
            il.addLayout(head)
            self.tracks = TrackTable(
                db=self.db, settings=settings, font_px=spec.font,
                width_key="track_col_widths_albums")
            self.tracks.setObjectName(f"{object_name}_tracks")
            # round 34: identical zebra to Artists/Playlist — same
            # delegate mechanism, not QSS alternate-background (the
            # QSS item rules would kill the BackgroundRole fills,
            # round 20 measurement)
            self.tracks.set_alternate(True)
            il.addWidget(self.tracks, 1)
            self.split.addWidget(self.inline)
            self.split.setStretchFactor(1, 2)
        else:
            self.inline = None
            self.tracks = None
            self.btnInlineClose = None
        self.split.setStretchFactor(0, 3)
        lay.addWidget(self.split, 1)
        self._current_rows: list = []

    # ---------- hover play-mark (round 16) ----------
    def _heart_hit(self, idx, viewport_pos) -> bool:
        """True when viewport_pos is over the card's painted favorite heart
        (exact painted bounds + 4 px comfort margin, symmetric on all sides)."""
        if not idx.isValid():
            return False
        d = self.model.data(idx, Qt.ItemDataRole.UserRole + 1)
        if not (isinstance(d, dict) and not _is_all(d)
                and int(d.get("id", -1)) >= 0):
            return False
        hx, hy, hs = JacketDelegate.heart_geo(
            self.grid.visualRect(idx), self._cur_spec())
        m = 4
        return (hx - m <= viewport_pos.x() <= hx + hs + m
                and hy - m <= viewport_pos.y() <= hy + hs + m)

    def eventFilter(self, obj, ev):  # noqa: N802
        from PySide6.QtCore import QEvent, QModelIndex
        from PySide6.QtGui import QCursor
        if obj is self.grid.viewport():
            if ev.type() in (QEvent.Type.MouseMove,
                             QEvent.Type.HoverMove,
                             QEvent.Type.MouseButtonPress):
                self._last_mouse = ev.position().toPoint()
                # pointing hand whenever hovering the exact painted heart
                # or play-mark hit area
                hot = False
                hp = getattr(self, "_last_mouse", None)
                hi = self.grid.indexAt(hp) if hp is not None \
                    else QModelIndex()
                if hi.isValid():
                    hot = (self._heart_hit(hi, hp)
                           or self._play_hit(hi, hp))
                if hot != getattr(self, "_fav_hot", False):
                    self._fav_hot = hot
                    if hot:
                        self.grid.viewport().setCursor(
                            QCursor(Qt.CursorShape.PointingHandCursor))
                    else:
                        self.grid.viewport().unsetCursor()
            elif ev.type() in (QEvent.Type.Leave, QEvent.Type.HoverLeave):
                if getattr(self, "_fav_hot", False):
                    self._fav_hot = False
                    self.grid.viewport().unsetCursor()
            # Real-user robustness (round 23): act on PRESS, inside the
            # event filter itself, and swallow the press. Waiting for
            # the clicked signal proved fragile against real-world
            # press→release cursor jitter and WM click-to-activate
            # behaviour (user report: Albums play mark "does nothing").
            if ev.type() == QEvent.Type.MouseButtonPress \
                    and ev.button() == Qt.MouseButton.LeftButton:
                pos = ev.position().toPoint()
                # round 60 (Phase 3): the favorite heart toggles and
                # consumes the click — never opens the inline panel,
                # never starts playback. Same geometry as painted.
                # round 63: an UNregistered heart only exists while
                # the cursor hovers this card, so the hit-box accepts
                # a press only when the heart is actually drawn
                # (favorite, or hover_row == this row). Otherwise the
                # press falls through to the normal card behaviour
                # (inline expand / play mark) — hit boxes never
                # collide.
                hit = self.grid.indexAt(pos)
                if hit.isValid() and self._heart_hit(hit, pos):
                    d = self.model.data(
                        hit, Qt.ItemDataRole.UserRole + 1)
                    if (isinstance(d, dict)
                            and not _is_all(d)
                            and int(d.get("id", -1)) >= 0):
                        shown = bool(d.get("favorite")) \
                            or self.hover_row == hit.row()
                        if shown:
                            self.favToggleRequested.emit(int(d["id"]))
                            ev.accept()
                            return True
                idx = self.grid.indexAt(pos)
                if idx.isValid():
                    d = self.model.data(
                        idx, Qt.ItemDataRole.UserRole + 1)
                    if d and self._play_hit(idx, pos):
                        self.show_album(d)
                        self.albumPlayRequested.emit(dict(d))
                        return True
                # Phase 5A: a left press on the blank area OUTSIDE
                # any jacket card closes the inline track panel.
                # Card / heart / play-mark presses are handled (and
                # returned) above, so they never reach this branch.
                if (self._card_at(pos) is None
                        and self.inline is not None
                        and self.inline.isVisible()):
                    self.close_inline()
            # hover: real cursor motion delivers HoverEnter/HoverMove
            # to the viewport as well as (sometimes instead of) plain
            # MouseMove — handle both so the mark always appears.
            if ev.type() in (QEvent.Type.MouseMove,
                             QEvent.Type.HoverMove,
                             QEvent.Type.HoverEnter,
                             QEvent.Type.HoverLeave,
                             QEvent.Type.Leave):
                row = -1
                if ev.type() in (QEvent.Type.MouseMove,
                                 QEvent.Type.HoverMove,
                                 QEvent.Type.HoverEnter):
                    idx = self.grid.indexAt(
                        ev.position().toPoint())
                    if idx.isValid():
                        d = self.model.data(
                            idx, Qt.ItemDataRole.UserRole + 1)
                        if d:
                            row = idx.row()
                if row != self.hover_row:
                    self._repaint_rows(self.hover_row, row)
                    self.hover_row = row
                    if row >= 0:
                        self._hoverTarget = row
                        self._hoverTimer.start()
                    else:
                        self._hoverTarget = -1
        return super().eventFilter(obj, ev)

    def _emit_hover(self) -> None:
        row = self._hoverTarget
        if row != self.hover_row:
            return
        if not 0 <= row < self.model.rowCount():
            return
        d = self.model.data(self.model.index(row, 0),
                            Qt.ItemDataRole.UserRole + 1)
        if d and not _is_all(d):
            self.albumHovered.emit(d)

    def _repaint_rows(self, *rows) -> None:
        vp = self.grid.viewport()
        for r in rows:
            if 0 <= r < self.model.rowCount():
                vp.update(self.grid.visualRect(
                    self.model.index(r, 0)))

    def set_playing_album(self, album_id) -> None:
        self.playing_id = album_id
        self.grid.viewport().update()

    def _cur_spec(self):
        """Single source of truth for hit-testing (v1.5.1a): read the
        EXACT spec held by the active JacketDelegate so painted heart /
        play-mark coordinates and hit-test regions can never drift apart."""
        dlg = self.grid.itemDelegate()
        sp = getattr(dlg, "spec", None)
        if sp is not None:
            return sp
        cur = self.spec
        try:
            v = int(self.coverSlider.value())
            if v and v != self.spec.cover:
                cur = _shrink(self.spec, v)
        except (AttributeError, RuntimeError):
            pass
        return cur

    def _play_hit(self, idx, viewport_pos) -> bool:
        """True when viewport_pos is inside the card's painted play mark."""
        if not idx.isValid():
            return False
        d = self.model.data(idx, Qt.ItemDataRole.UserRole + 1)
        if not d:
            return False
        cx, cy, diam = JacketDelegate.mark_geo(
            self.grid.visualRect(idx), self._cur_spec())
        dx = viewport_pos.x() - cx
        dy = viewport_pos.y() - cy
        # Exact painted circle (diam/2) plus 2px stroke/edge margin so every
        # pixel on the drawn play button responds reliably.
        r = diam / 2.0 + 2.0
        return dx * dx + dy * dy <= r * r

    def _on_grid_scroll(self, val: int) -> None:
        self._scroll_dir = 1 if val >= self._last_scroll_val else -1
        self._last_scroll_val = val
        if not self._prefetchTimer.isActive():
            self._prefetchTimer.start()

    def _prefetch_nearby(self) -> None:
        """Enqueue jackets around the current viewport (biased toward
        scroll direction) onto the background cold worker queue."""
        try:
            n = self.model.rowCount()
            if n <= 0:
                return
            vp = self.grid.viewport()
            vw, vh = max(1, vp.width()), max(1, vp.height())
            gs = self.grid.gridSize()
            cw = max(80, gs.width() or (self.spec.cover + 10))
            ch = max(80, gs.height() or (self.spec.cover + 80))
            cols = max(1, vw // cw)
            vis_rows = max(2, (vh + ch - 1) // ch + 1)
            per_page = cols * vis_rows
            top_idx = self.grid.indexAt(QPoint(12, 12))
            if top_idx.isValid():
                first = top_idx.row()
            else:
                scroll_y = self.grid.verticalScrollBar().value()
                first = max(0, (scroll_y // ch) * cols)
            direction = getattr(self, "_scroll_dir", 1)
            if direction >= 0:
                lo = max(0, first - per_page)
                hi = min(n, first + per_page * 4)
            else:
                lo = max(0, first - per_page * 3)
                hi = min(n, first + per_page * 2)
            # Prioritize immediately visible cards first, then ahead
            self.model.prefetch_range(first, min(n, first + per_page))
            self.model.prefetch_range(lo, hi)
        except RuntimeError:
            pass

    def _cover_size(self, v: int) -> None:
        self.grid.setViewMode(QListView.ViewMode.IconMode)
        self._delegate.spec = _shrink(self.spec, v)
        self._delegate._fonts = None
        self.grid.setGridSize(QSize(
            v + 10, v + _grid_text_h(self.spec) + 10))
        self.model.set_rows(self._current_rows, v)
        self.grid.viewport().update()
        self.coverSizeChanged.emit(v)
        QTimer.singleShot(0, self._prefetch_nearby)

    def load(self, rows, count_label: str = "",
             empty_text: str = "") -> None:
        px = self.coverSlider.value()
        self._current_rows = list(rows)
        self.model.set_rows(rows, px)
        self.grid.setGridSize(QSize(
            px + 10, px + _grid_text_h(self.spec) + 10))
        if self.inline is not None:
            self.inline.setVisible(False)
        if not count_label:
            n_al = sum(1 for r in rows if not _is_all(r))
            n_tr = sum(int(r["ntracks"] or 0)
                       for r in rows if not _is_all(r))
            count_label = f"{n_al} albums / {n_tr} tracks"
        self.lblCount.setText(count_label)
        self._empty_text = empty_text
        self._update_empty_hint()
        QTimer.singleShot(0, self._prefetch_nearby)

    def _update_empty_hint(self) -> None:
        if self.model.rowCount() or not self._empty_text:
            self.lblEmptyHint.hide()
            return
        self.lblEmptyHint.setText(self._empty_text)
        vp = self.grid.viewport()
        w = max(240, vp.width() - 80)
        self.lblEmptyHint.setFixedWidth(w)
        self.lblEmptyHint.adjustSize()
        h = min(self.lblEmptyHint.sizeHint().height(),
                vp.height() // 2)
        self.lblEmptyHint.setGeometry(
            (vp.width() - w) // 2,
            max(20, (vp.height() - h) // 2), w, h)
        self.lblEmptyHint.raise_()
        self.lblEmptyHint.show()

    def resizeEvent(self, ev) -> None:  # noqa: N802
        super().resizeEvent(ev)
        self._update_empty_hint()

    # ---------- jacket context menu (round 60, Phase 2) ----------
    def _card_at(self, pos: QPoint):
        """Album dict of the jacket card under viewport `pos`, or
        None when the point is not on a real card (blank area, the
        Artists pseudo-"ALL" tile).  Hit test is strict: the card's
        visualRect must contain pos, so right-clicks in the grid's
        empty margins never open a menu."""
        idx = self.grid.indexAt(pos)
        if not idx.isValid():
            return None
        if not self.grid.visualRect(idx).contains(pos):
            return None
        d = self.model.data(idx, Qt.ItemDataRole.UserRole + 1)
        if not isinstance(d, dict) or _is_all(d):
            return None
        try:
            if int(d.get("id", -1)) < 0:
                return None
        except (TypeError, ValueError):
            return None
        return d

    def _grid_menu(self, pos: QPoint) -> None:
        d = self._card_at(pos)
        if d is None:
            return  # blank right-click: no menu (completion test 2)
        if d.get("all"):
            return  # the Artists "ALL" pseudo-card is not an album
        menu = QMenu(self)
        act_queue = menu.addAction("Add to Play Queue")
        act_open = menu.addAction("Open Folder")
        act_queue.triggered.connect(
            lambda _c=False, d=d: self.queueAlbumRequested.emit(d))
        act_open.triggered.connect(
            lambda _c=False, d=d: self.openFolderRequested.emit(d))
        menu.exec(self.grid.mapToGlobal(pos))

    def _selected(self, idx) -> None:
        album = self.model.data(
            idx, Qt.ItemDataRole.UserRole + 1)
        if not album:
            return
        # play mark press → play the album (round 16) — the last
        # press position seen by the viewport (works in tests too).
        # Round 17: the visible track list switches to this album
        # as well (inline panel / artists banner+table).
        if self._play_hit(idx, self._last_mouse):
            self.show_album(album)
            self.albumPlayRequested.emit(dict(album))
            return
        self.show_album(album)

    def show_album(self, album: dict) -> None:
        if self.inline is not None:
            art_px = int(self.spec.cover * 0.55)
            pm = load_cover(album.get("cover_path") or "", art_px)
            self.inlineArt.setPixmap(pm)
            self.inlineTitle.setText(album.get("title", ""))
            self.inlineArtist.setText(album.get("artist", ""))
            fmt = str(album.get("fmt", "") or "")
            sub_parts = [p for p in (
                fmt, "CUE" if album.get("has_cue") else "") if p]
            fmt_str = " · ".join(sub_parts)
            rows = self.db.album_tracks(album["id"])
            n_tr = len(rows)
            total_sec = sum(float(r["duration"] or 0.0) for r in rows)
            tr_word = "track" if n_tr == 1 else "tracks"
            summary = f"{n_tr} {tr_word} / {_fmt_total(total_sec)} total time"
            self.inlineSub.setText(
                f"{fmt_str}    {summary}" if fmt_str else summary)
            from pure_player.core import library_db
            items = [library_db.row_to_ref(r).ref_json()
                     for r in rows]
            self.tracks.set_items(items)
            self.inline.setVisible(True)
        self.albumActivated.emit(album)

    def close_inline(self) -> None:
        if self.inline is not None:
            self.inline.setVisible(False)
        self.grid.clearSelection()

    def _style_inline_close(self, spec) -> None:
        btn = getattr(self, "btnInlineClose", None)
        if btn is None:
            return
        from pure_player.ui import styles as S
        btn_sz = max(26, int(spec.font * 2.1))
        fpx = max(15, int(spec.font * 1.25))
        btn.setFixedSize(btn_sz, btn_sz)
        bold = bool(getattr(spec, "bold_ui", False))
        w_btn = S.ui_weight_css(bold, 600)
        btn.setStyleSheet(
            "QPushButton {"
            "  background: #242830; color: #C5CBD6;"
            "  border: 1px solid #3A404D; border-radius: 5px;"
            f"  padding: 0px; margin: 0px; font-size: {fpx}px;"
            f"  font-weight: {w_btn};"
            "}"
            "QPushButton:hover {"
            "  background: #333946; color: #FFFFFF;"
            "  border: 1px solid #D4A359;"
            "}")

    def _style_inline_artist(self, spec) -> None:
        lbl = getattr(self, "inlineArtist", None)
        if lbl is None:
            return
        from pure_player.ui import styles as S
        # Slightly smaller than inlineTitle (1.45x) and using the exact
        # same amber accent color (S.ACCENT) as the jacket card artist.
        px = max(12, int(round(spec.font * 1.2)))
        w = S.ui_weight_css(bool(getattr(spec, "bold_ui", False)), 600,
                            emphasis=True)
        lbl.setStyleSheet(
            f"color: {S.ACCENT}; font-size: {px}px; "
            f"font-weight: {w}; background: transparent;")

    def _style_inline_sub(self, spec) -> None:
        lbl = getattr(self, "inlineSub", None)
        if lbl is None:
            return
        from pure_player.ui import styles as S
        # v1.6.2: 1.2x of the previous cls="dim" (font_sm) size
        px = max(12, int(round(spec.font_sm * 1.2)))
        w_css = (" font-weight: 700;"
                 if bool(getattr(spec, "bold_ui", False)) else "")
        lbl.setStyleSheet(
            f"color: {S.TEXT_DIM}; font-size: {px}px;{w_css} "
            "background: transparent;")

    def _style_bar_labels(self, spec) -> None:
        from pure_player.ui import styles as S
        px = max(12, int(round(spec.font * 1.1)))
        w = S.ui_weight_css(bool(getattr(spec, "bold_ui", False)), 500)
        css = (f"color: {S.TEXT_MED}; font-size: {px}px; "
               f"font-weight: {w}; background: transparent;")
        self.coverCap.setStyleSheet(css)
        self.lblCount.setStyleSheet(css)

    def apply_spec(self, spec) -> None:
        old_default = self.spec.cover
        self.spec = spec
        self._style_bar_labels(spec)
        self.coverSlider.setFixedWidth(int(160 * max(1, spec.factor)))
        px = self.coverSlider.value()
        # If the user hadn't customized Cover size, follow the new scale's
        # default cover size; otherwise preserve the custom slider value and
        # build the JacketDelegate with that exact px so painted marks and
        # hit-test coordinates never diverge (v1.5.1a fix).
        if px == old_default and spec.cover != old_default:
            self.coverSlider.blockSignals(True)
            self.coverSlider.setValue(spec.cover)
            self.coverSlider.blockSignals(False)
            px = spec.cover
        cur = _shrink(spec, px) if (px and px != spec.cover) else spec
        self._delegate.spec = cur
        self._delegate._fonts = None
        self.grid.setGridSize(QSize(
            px + 10, px + _grid_text_h(spec) + 10))
        if self._current_rows and px != self.model.px:
            self.model.set_rows(self._current_rows, px)
        else:
            self.grid.viewport().update()
        if self.inline is not None:
            art_px = int(spec.cover * 0.55)
            self.inlineArt.setFixedSize(art_px, art_px)
            self._style_inline_artist(spec)
            self._style_inline_sub(spec)
        if self.tracks is not None:
            self.tracks.apply_spec(spec)
        self._style_inline_close(spec)


def _shrink(spec, px: int):
    from dataclasses import replace
    return replace(spec, cover=px)


class ArtistsPage(QWidget):
    """Artist list + album jackets + track list (round 15):
    - all three panes on SURFACE (#1F2229),
    - a header-colored banner ("Albums" + bold amber album title)
      caps the jacket grid; the artist list starts at the SAME y as
      the first jacket row,
    - the banner/track-table boundary drags vertically; initial size
      shows the full first jacket row,
    - an "ALL" pseudo-card leads the grid: ALL = every album of the
      artist in jacket order in the track table,
    - no inline jacket panel under the grid (the banner shows it),
    - playing row highlighted green by the tables themselves."""

    def __init__(self, db, spec, settings=None, parent=None):
        super().__init__(parent)
        self.db = db
        self.spec = spec
        self.settings = settings
        self.setObjectName("artistsPage")
        from PySide6.QtWidgets import QListWidget
        from PySide6.QtWidgets import QSplitter as QS
        lay = QVBoxLayout(self)
        from pure_player.ui import styles as S
        lay.setContentsMargins(*S.page_margins(spec))
        self.banner_h = int(spec.font * 2.4)
        self.split = QS(Qt.Orientation.Horizontal)

        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        # v1.5.2: Artist header banner matching the right-side Albums banner
        # (same height, color, font size, alignment, and hsec frame).
        from PySide6.QtWidgets import QSizePolicy
        self.artistBanner = QFrame()
        self.artistBanner.setObjectName("artistLeftBanner")
        self.artistBanner.setProperty("cls", "hsec")
        self.artistBanner.setFixedHeight(self.banner_h)
        abh = QHBoxLayout(self.artistBanner)
        abh.setContentsMargins(10, 2, 10, 2)
        ahead = QLabel("Artist")
        ahead.setObjectName("artistLeftBannerHead")
        ahead.setProperty("cls", "dim")
        self.artistBannerTitle = QLabel("")
        self.artistBannerTitle.setObjectName("artistLeftBannerTitle")
        self.artistBannerTitle.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        abh.addWidget(ahead)
        abh.addSpacing(int(spec.font * 1.5))
        abh.addWidget(self.artistBannerTitle, 1)
        self.topPad = self.artistBanner
        ll.addWidget(self.artistBanner)
        self.artistList = QListWidget()
        self.artistList.setObjectName("artistList")
        ll.addWidget(self.artistList)
        self.split.addWidget(left)

        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        self.banner = QFrame()
        self.banner.setObjectName("artistBanner")
        self.banner.setProperty("cls", "hsec")
        self.banner.setFixedHeight(self.banner_h)
        bh = QHBoxLayout(self.banner)
        bh.setContentsMargins(10, 2, 10, 2)
        head = QLabel("Albums")
        head.setObjectName("artistBannerHead")
        head.setProperty("cls", "dim")
        self.bannerTitle = QLabel("")
        self.bannerTitle.setObjectName("artistBannerTitle")
        bh.addWidget(head)
        bh.addSpacing(int(spec.font * 1.5))
        bh.addWidget(self.bannerTitle)
        bh.addStretch(1)
        rl.addWidget(self.banner)

        self.vsplit = QS(Qt.Orientation.Vertical)
        self.gridPage = AlbumGridPage(db, spec, "artistGrid",
                                      settings=settings,
                                      show_bar=False,
                                      show_inline=False)
        self.vsplit.addWidget(self.gridPage)
        self.tracks = TrackTable(db=db, settings=settings,
                                 font_px=spec.font)
        self.tracks.setObjectName("artistTracks")
        self.tracks.set_alternate(True)
        self.vsplit.addWidget(self.tracks)
        self.vsplit.setStretchFactor(0, 2)
        self.vsplit.setStretchFactor(1, 3)
        self._sized = False
        rl.addWidget(self.vsplit, 1)
        # guidance when no artist is picked yet (round 21): quiet
        # text centered across the jacket-list / track-list area
        self.chooseHint = QLabel("Choose Artist", right)
        self.chooseHint.setObjectName("artistChooseHint")
        self.chooseHint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.chooseHint.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._right = right
        right.installEventFilter(self)
        self.chooseHint.hide()
        self.split.addWidget(right)
        self.split.setStretchFactor(0, 1)
        self.split.setStretchFactor(1, 4)
        lay.addWidget(self.split)

        self.artistList.currentTextChanged.connect(self._pick)
        self.gridPage.albumActivated.connect(self._on_album)
        self._albums_rows: list = []

    def eventFilter(self, obj, ev):  # noqa: N802
        from PySide6.QtCore import QEvent
        if obj is self._right and ev.type() in (
                QEvent.Type.Show, QEvent.Type.Resize):
            self._hint_geo()
        return super().eventFilter(obj, ev)

    def _hint_geo(self) -> None:
        r = self._right
        self.chooseHint.setGeometry(
            0, self.banner_h + 8,
            r.width(), max(0, r.height() - self.banner_h - 8))

    def showEvent(self, ev):  # noqa: N802
        super().showEvent(ev)
        if self.artistList.currentRow() < 0:
            self.chooseHint.show()
            self._hint_geo()
            self.chooseHint.raise_()

    def load(self) -> None:
        self.artistList.clear()
        self.artistBannerTitle.setText("")
        self.bannerTitle.setText("")
        self.tracks.set_items([])
        self.chooseHint.show()
        self.gridPage.load([], "")
        for a in self.db.artists():
            self.artistList.addItem(a["artist"])

    def select_artist(self, name: str) -> bool:
        """Select + reveal an artist by name (round 36: the player
        bar's artist line jumps here)."""
        want = (name or "").strip().lower()
        if not want:
            return False
        for i in range(self.artistList.count()):
            it = self.artistList.item(i)
            if it.text().strip().lower() == want:
                # currentTextChanged → _pick (grid + tracks load)
                self.artistList.setCurrentRow(i)
                self.artistList.scrollToItem(
                    it, QAI.ScrollHint.PositionAtCenter)
                return True
        return False

    def _pick(self, name: str) -> None:
        if not name:
            return
        self.chooseHint.hide()
        self._cur_artist = name
        self.artistBannerTitle.setText(name)
        albums = self.db.artist_albums(name)
        self.bannerTitle.setText("")
        rows = [{"id": -1, "all": True, "title": "",
                 "artist": "", "fmt": "", "year": "", "genre": "",
                 "cover_path": "", "has_cue": 0, "ntracks": 0}]
        rows.extend(dict(a) for a in albums)
        self._albums_rows = rows
        self.gridPage.load(rows, f"{len(albums)} albums")
        self._init_sizes()
        # default = ALL selected (round 15)
        self.gridPage.grid.setCurrentIndex(
            self.gridPage.model.index(0, 0))
        self._on_album(rows[0])

    def _init_sizes(self) -> None:
        if self._sized:
            return
        self._sized = True
        # initial: the first jacket row (bottom edge) fully visible
        # — Phase 2B: follows the widened jacket text band (the
        # grid cell height + the row's own small slack).
        row_h = int(self.spec.cover + _grid_text_h(self.spec) + 16)
        hh = max(200, self.vsplit.height() or 600)
        self.vsplit.setSizes([min(row_h, int(hh * 0.55)),
                              max(int(hh * 0.45), 200)])

    def _on_album(self, album: dict) -> None:
        from pure_player.core import library_db
        self.bannerTitle.setText("" if album.get("all")
                                 else album.get("title", ""))
        items: list = []
        if album.get("all"):
            # ONE query for every track of this artist (the old code
            # looped album_tracks() per album — N round-trips)
            for tr in self.db.artist_tracks(
                    getattr(self, "_cur_artist", "") or ""):
                items.append(library_db.row_to_ref(tr).ref_json())
        else:
            for tr in self.db.album_tracks(album["id"]):
                items.append(library_db.row_to_ref(tr).ref_json())
        self.tracks.set_items(items)

    def apply_spec(self, spec) -> None:
        self.spec = spec
        self.banner_h = int(spec.font * 2.4)
        self.topPad.setFixedHeight(self.banner_h)
        self.banner.setFixedHeight(self.banner_h)
        self.gridPage.apply_spec(spec)
        self.tracks.apply_spec(spec)
        self._hint_geo()


class PlaylistPage(QWidget):
    def __init__(self, db, spec, settings=None, parent=None):
        super().__init__(parent)
        self.db = db
        self.spec = spec
        lay = QVBoxLayout(self)
        from PySide6.QtWidgets import QSizePolicy, QSpacerItem

        from pure_player.ui import styles as S
        lay.setContentsMargins(*S.page_margins(spec))
        self.lblName = QLabel("Playlist")
        self.lblName.setObjectName("plName")
        self.lblName.setProperty("cls", "big")
        self.lblName.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom)
        row = QHBoxLayout()
        self.btnPlayAll = QPushButton("▶ Play All")
        self.btnPlayAll.setObjectName("plPlayAll")
        self.btnRemoveSel = QPushButton("Remove Selected")
        self.btnRemoveSel.setObjectName("plRemoveSel")
        self.btnRemoveSel.setProperty("cls", "danger")
        self.btnClear = QPushButton("Clear")
        self.btnClear.setObjectName("plClear")
        self.lblInfo = QLabel("")
        self.lblInfo.setObjectName("plInfo")
        self.lblInfo.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom)
        self._style_info(spec)
        self.btnExport = QPushButton("Export…")
        self.btnExport.setObjectName("btnPlExport")
        # Group title + track/time summary so their bottom edges stay
        # horizontally aligned with comfortable spacing between them.
        title_box = QWidget()
        title_box.setStyleSheet("background: transparent;")
        tlay = QHBoxLayout(title_box)
        tlay.setContentsMargins(0, 0, 0, 0)
        tlay.setSpacing(0)
        tlay.addWidget(self.lblName, 0, Qt.AlignmentFlag.AlignBottom)
        self._infoGap = QSpacerItem(
            max(20, int(round(spec.font * 1.6))), 0,
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Minimum)
        tlay.addItem(self._infoGap)
        tlay.addWidget(self.lblInfo, 0, Qt.AlignmentFlag.AlignBottom)
        row.addWidget(title_box, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addStretch(1)
        row.addWidget(self.btnPlayAll)
        # round 32: m3u8 export sits right of the name/count display
        row.addWidget(self.btnExport)
        row.addWidget(self.btnRemoveSel)
        row.addWidget(self.btnClear)
        lay.addLayout(row)
        self.tracks = TrackTable(db=db, settings=settings,
                                 font_px=spec.font)
        self.tracks.setObjectName("plTracks")
        self.tracks.setDragDropMode(
            QAI.DragDropMode.DragDrop)
        # round 32: identical zebra striping as the Artists view's
        # table (manual delegate painting — QSS item rules and the
        # built-in alternate mode cancel each other, round 20)
        self.tracks.set_alternate(True)
        lay.addWidget(self.tracks)
        self.pid: int | None = None
        self.order: list = []
        # batch-3 (real double-click emits exactly ONE play request):
        # TrackTable.doubleClicked → _dbl already starts playback at
        # the clicked row.  The page used to ALSO keep a viewport
        # event filter for MouseButtonDblClick — installed once per
        # load(), i.e. N times after N opens — and each copy emitted
        # its own playRequested, so one click started several
        # requests.  No page-level double-click filter at all.

    def _style_info(self, spec) -> None:
        from pure_player.ui import styles as S
        bold = bool(getattr(spec, "bold_ui", False))
        px = max(12, int(round(spec.font_sm * 1.3)))
        # Match visual baseline/bottom edge of lblName (font_lg bold)
        f_name = QFont()
        f_name.setPixelSize(int(spec.font_lg))
        S.apply_ui_weight(f_name, bold, emphasis=True)
        f_info = QFont()
        f_info.setPixelSize(px)
        S.apply_ui_weight(f_info, bold)
        pad_b = max(0, QFontMetrics(f_name).descent()
                    - QFontMetrics(f_info).descent())
        w_css = " font-weight: 700;" if bold else ""
        self.lblInfo.setStyleSheet(
            f"color: {S.TEXT_DIM}; font-size: {px}px;{w_css} "
            f"padding-bottom: {pad_b}px; background: transparent;")

    def load(self, pid: int) -> None:
        if pid is None:
            return
        self.pid = pid
        # round 30: the playlist table is the only view with the
        # split numbering (playback order + original track no.)
        self.tracks.set_playlist_mode(True)
        for p in self.db.list_playlists():
            if p["id"] == pid:
                self.lblName.setText(f"♪ {p['name']}")
        self.order = self.db.playlist_items(pid)
        self.tracks.set_items(self.order)
        n_tr = len(self.order)
        total_sec = sum(float(r.get("duration") or 0.0) for r in self.order)
        tr_word = "track" if n_tr == 1 else "tracks"
        time_part = (f" / {_fmt_total(total_sec)} total time"
                     if total_sec > 0.0 else "")
        self.lblInfo.setText(f"{n_tr} {tr_word}{time_part}")

    def apply_spec(self, spec) -> None:
        from PySide6.QtWidgets import QSizePolicy
        self.spec = spec
        self._style_info(spec)
        self._infoGap.changeSize(
            max(20, int(round(spec.font * 1.6))), 0,
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Minimum)
        self.tracks.apply_spec(spec)


