"""Internet Radio browser (round 42) — Audirvāna-style station cards.

Grid of 1:1 logo cards (async logo download + local cache, painter
placeholder with initials + air-waves when no logo), heart favourite
toggle persisted in SQLite, quick-filter tabs (All / Favorites /
Japan Local / FLAC Lossless), Region/Country + Genre + Quality
combos, live search (also Radio Browser API, merged and grouped by
station), a "+ Add URL…" custom-station dialog, and an inline panel
below the grid: big logo, station description, live ICY "Now
Playing", and a zebra stream table (quality variants) whose playing
row is SUCCESS-green like every other table in the app.
"""
from __future__ import annotations

import hashlib
import html as html_mod
import locale
import os
import queue
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from collections import OrderedDict

from PySide6.QtCore import (
    QAbstractListModel,
    QCoreApplication,
    QEvent,
    QLocale,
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
    QCursor,
    QFont,
    QFontMetrics,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QPushButton,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from pure_player import __version__
from pure_player.core import radio as radio_api
from pure_player.core import radio_data
from pure_player.ui import inputs
from pure_player.ui import styles as S

# ---------------------------------------------------------------- logos
_LOGO_PIX: OrderedDict = OrderedDict()
_LOGO_PIX_CAP = 256


def logo_cache_dir() -> str:
    base = os.environ.get(
        "XDG_CACHE_HOME",
        os.path.join(os.path.expanduser("~"), ".cache"))
    d = os.path.join(base, "pure_player", "radio_logos")
    os.makedirs(d, exist_ok=True)
    return d


# standard browser UA so strict hosts answer + follow redirects (r43)
BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36 "
              f"pure-player/{__version__}")

# -------------------------------------------------------------------
# r-safety: logo fetching left the Qt network stack entirely — with
# hundreds of foreign station favicons in flight a native SIGSEGV
# surfaced inside libQt6Network / libqopensslbackend.  The
# replacement is stdlib urllib with hard caps: http(s) only, one
# 8 s timeout for connect+read, at most 1.5 MiB read per transfer
# (chunked read, abort+discard), no SVG, and every accepted raster
# downscaled to <=256 px and re-encoded as PNG into the cache.
# v1.1.0 (release audit): the old ThreadPoolExecutor kept
# NON-DAEMON threads — Python's atexit joined them, so a hung
# favicon host froze interpreter exit (radio scale audit was
# measured at 18.01 s).  The pool is replaced by the same pattern
# as library_view._CoverLoader: lazily started daemon threads
# pulling from one job queue; nothing is ever joined.
LOGO_TIMEOUT_S = 8.0
LOGO_MAX_BYTES = 1_572_864          # 1.5 MiB
LOGO_CHUNK = 65536
LOGO_MAX_SIDE = 512
# task: 1x1 tracking pixels and 16px generic tiles ARE placeholder
# junk — an image whose larger side is below MIN never reaches the
# cache and the next candidate runs instead (radio-browser rows are
# full of exactly those).
LOGO_MIN_SIDE = 32
LOGO_MAX_REDIRECTS = 4              # http<->https bouncing guard
# r5B-2 + v1.5.2: HQ-upgrade thresholds — a cached logo below LOGO_HQ_SIDE
# is treated as a low-res placeholder and the candidate chain keeps
# running for crisp 180-600px artwork; tiny sources are never upscaled
# beyond LOGO_MAX_UPSCALE.
LOGO_HQ_SIDE = 160
LOGO_MAX_UPSCALE = 1.5
# homepage icon probe: lighter + shorter timeout than a logo fetch
HOME_TIMEOUT_S = 5.0
HOME_HTML_MAX_BYTES = 262_144       # 256 KiB; icon tags live in head
MANIFEST_MAX_BYTES = 65_536         # 64 KiB for web app manifest JSON
HOME_ICON_MAX = 8


class _CappedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects (http -> https included) but cap the chain
    at LOGO_MAX_REDIRECTS — urllib's default is 10 and every
    bouncing host would burn a worker slot."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        n = getattr(req, "_pp_redirects", 0) + 1
        if n > LOGO_MAX_REDIRECTS:
            raise urllib.error.HTTPError(
                req.full_url, code, "too many redirects", headers, fp)
        new = super().redirect_request(req, fp, code, msg,
                                      headers, newurl)
        if new is not None:
            new._pp_redirects = n
        return new


_LOGO_OPENER = urllib.request.build_opener(
    _CappedRedirectHandler())


def _url_open(req, timeout: float):
    """Single network entry point for logo + homepage downloads —
    tests/conftest replaces this to keep the suite fully offline."""
    return _LOGO_OPENER.open(req, timeout=timeout)


def normalize_logo_url(u) -> str:
    """Radio-Browser favicon fields are full of leading/trailing
    blanks and protocol-relative '//host/x.png' URLs — both become
    fetchable here, so the station's official logo is never skipped
    (and the cache key always sees one canonical form)."""
    if not isinstance(u, str):
        return ""
    u = u.strip()
    if u.startswith("//"):
        u = "https:" + u
    return u


def _http_url_ok(url) -> bool:
    """Only http(s) may ever be fetched (file/ftp/javascript/...
    are skipped without touching the network)."""
    if not isinstance(url, str):
        return False
    return url.lower().startswith(("http://", "https://"))


def _svg_like(data) -> bool:
    """Standalone SVG files carry a <svg root (after <?xml or on
    their own) — vector logos are skipped (r-safety)."""
    return b"<svg" in bytes(data[:2048]).lower()
# -------------------------------------------------------------------


def _domain_of(url: str) -> str:
    from urllib.parse import urlparse
    try:
        net = urlparse(url).netloc
    except ValueError:
        return ""
    return net[4:] if net.startswith("www.") else net


def _home_url_for_row(row: dict) -> str:
    """Best homepage guess for the icon probe (r5B-2).

    The declared `homepage` wins when it is a valid http(s) URL;
    when it is empty the favicon / logo_url domain is used as
    `https://<domain>/` so stations without a homepage still get
    their own <head> icons probed."""
    hp = normalize_logo_url(row.get("homepage", ""))
    if _http_url_ok(hp):
        return hp
    for key in ("favicon", "logo_url"):
        dom = _domain_of(normalize_logo_url(row.get(key, "")))
        if dom:
            return f"https://{dom}/"
    return ""


def _upgrade_logo_url(u: str) -> str:
    """v1.5.2: upgrade known thumbnail proxy URLs to their crisp full-res
    originals (TuneIn logoq -> 600x600 logog, gstatic size=128 -> 256)."""
    if not u:
        return ""
    u = radio_api.upgrade_tunein_logo(u)
    if "gstatic.com/faviconV2" in u and "size=" in u:
        u = re.sub(r"([?&]size=)\d+", r"\g<1>256", u)
    return u


def _embedded_hq_url(u: str) -> str:
    """Extract embedded original full-res URL from resizing proxies like
    img.nrj.fr/.../80x80/https%3A%2F%2F...640x640...png."""
    if not u:
        return ""
    from urllib.parse import unquote
    m = re.search(r"/\d{2,3}x\d{2,3}/(https?%3A%2F%2F.+)", u, re.I)
    if m:
        inner = unquote(m.group(1)).strip()
        if _http_url_ok(inner) and not inner.lower().split("?")[0].endswith(".svg"):
            return inner
    return ""


def logo_candidates(row: dict,
                    include_external: bool = True) -> list[str]:
    """Ordered logo URLs (task: priority review).

    1. the station's OWN declared favicon / logo (radio-browser
       value first-hand), normalised so blank padding or a
       protocol-relative '//...' URL can never skip it;
    2. icon URLs discovered from the station's own homepage
       (manifest icons / apple-touch-icon / og:image / sized icons)
       and TuneIn 600x600 square official logo once probed;
    3. ONLY THEN the google s2 / duckduckgo domain-icon fallbacks —
       those render the DOMAIN's icon, which for a station page is
       often a generic globe or a completely different design, so
       they stay last-resort.

    `include_external=False` is used by the queue pump while the
    homepage probe for this station has not run yet — that keeps
    the station's own icons ahead of the domain fallbacks."""
    urls: list[str] = []

    def add(u) -> None:
        u = normalize_logo_url(u)
        if not u:
            return
        inner = _embedded_hq_url(u)
        if inner and inner not in urls:
            urls.append(inner)
        u2 = _upgrade_logo_url(u)
        if u2 and u2 not in urls:
            urls.append(u2)
        if u not in urls:
            urls.append(u)

    for u in (row.get("logo_resolved", ""),
              row.get("logo_url", ""), row.get("favicon", "")):
        add(u)
    for u in (row.get("logo_home_candidates") or []):
        add(u)
    if include_external:
        dom = _domain_of(row.get("homepage", "")
                         or row.get("favicon", ""))
        if dom:
            g = "https://www.google.com/s2/favicons?domain=" + dom \
                + "&sz=256"
            d = "https://icons.duckduckgo.com/ip3/" + dom + ".ico"
            if g not in urls:
                urls.append(g)
            if d not in urls:
                urls.append(d)
    return urls


# ------------- homepage <head> icon discovery (task item 3) ------
_ATTR_RE = re.compile(
    r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""")
_LINK_RE = re.compile(r"<link\b[^>]*?>", re.I | re.S)
_META_RE = re.compile(r"<meta\b[^>]*?>", re.I | re.S)


def _tag_attrs(tag: str) -> dict:
    out = {}
    for m in _ATTR_RE.finditer(tag):
        key = (m.group(1) or "").lower()
        val = m.group(2) or m.group(3) or m.group(4) or ""
        out[key] = html_mod.unescape(val).strip()
    return out


def _icon_size_side(sizes: str) -> int:
    """Largest px over a sizes attribute ('16x16 32x32'); 'any' is
    treated as large, no/unknown sizes returns -1 (many sites omit
    the attribute — their icon must NOT be pre-filtered)."""
    best = -1
    for tok in sizes.replace(",", " ").split():
        if tok.lower() == "any":
            return 9999
        m = re.fullmatch(r"(\d+)x(\d+)", tok.lower())
        if m:
            best = max(best, int(m.group(1)), int(m.group(2)))
    return best


def homepage_icon_links(html_text: str, base: str) -> list[str]:
    """Icon URLs a station's OWN homepage declares, best-first:
    apple-touch-icon, then sized <link rel=icon> (largest first),
    then og:image.  SVG / data: / declared tiles under
    LOGO_MIN_SIDE are skipped here; every returned URL still runs
    through the unchanged fetch guards (size cap, decode, 256px)."""
    from urllib.parse import urljoin
    found: list[tuple] = []        # (rank, -size, url)
    for tag in _LINK_RE.findall(html_text):
        a = _tag_attrs(tag)
        rel = (a.get("rel") or "").lower().split()
        href = a.get("href") or ""
        if not href or href.lower().startswith("data:"):
            continue
        apple = any(r.startswith("apple-touch-icon") for r in rel)
        plain = "icon" in rel
        if not apple and not plain:
            continue
        side = _icon_size_side(a.get("sizes", ""))
        if 0 <= side < LOGO_MIN_SIDE:
            continue              # declared tiny tile = placeholder
        t = (a.get("type") or "").lower()
        if "svg" in t or href.lower().split("?")[0].endswith(".svg"):
            continue
        url = urljoin(base, href)
        if not _http_url_ok(url):
            continue
        found.append((0 if apple else 1, -side, url))
    for tag in _META_RE.findall(html_text):
        a = _tag_attrs(tag)
        prop = (a.get("property") or a.get("name") or "").lower()
        href = a.get("content") or ""
        if not href or href.lower().startswith("data:"):
            continue
        url = urljoin(base, href)
        if prop in ("og:image", "og:image:url"):
            if _http_url_ok(url):
                found.append((2, 0, url))
        elif prop in ("twitter:image", "twitter:image:src",
                      "msapplication-tileimage"):
            # r5B-2 rank 3: same guards as the link loop — no
            # data: / .svg / non-http(s) payloads.
            if href.lower().split("?")[0].endswith(".svg"):
                continue
            if _http_url_ok(url):
                found.append((3, 0, url))
    out: list[str] = []
    for _r, _s, url in sorted(found, key=lambda x: (x[0], x[1])):
        if url not in out:
            out.append(url)
    return out[:HOME_ICON_MAX]


def homepage_manifest_url(html_text: str, base: str) -> str:
    """v1.5.2: locate <link rel="manifest" href="..."> in <head>."""
    from urllib.parse import urljoin
    for tag in _LINK_RE.findall(html_text or ""):
        a = _tag_attrs(tag)
        rel = (a.get("rel") or "").lower().split()
        href = a.get("href") or ""
        if "manifest" in rel and href and not href.lower().startswith("data:"):
            u = urljoin(base, href)
            if _http_url_ok(u):
                return u
    return ""


def manifest_icon_links(manifest_text: str, base: str) -> list[str]:
    """v1.5.2: extract high-resolution raster icons (512x512 / 192x192 PNG)
    from a Web App Manifest JSON, largest square first."""
    import json as _json
    from urllib.parse import urljoin
    try:
        data = _json.loads(manifest_text)
    except Exception:
        return []
    icons = data.get("icons") if isinstance(data, dict) else None
    if not isinstance(icons, list):
        return []
    found: list[tuple[int, str]] = []
    for it in icons:
        if not isinstance(it, dict):
            continue
        src = (it.get("src") or "").strip()
        if not src or src.lower().startswith("data:"):
            continue
        t = (it.get("type") or "").lower()
        if "svg" in t or src.lower().split("?")[0].endswith(".svg"):
            continue
        side = _icon_size_side(str(it.get("sizes") or ""))
        if 0 <= side < LOGO_MIN_SIDE:
            continue
        u = urljoin(base, src)
        if _http_url_ok(u):
            found.append((-side, u))
    out: list[str] = []
    for _s, u in sorted(found, key=lambda x: x[0]):
        if u not in out:
            out.append(u)
    return out[:4]


def valid_image(data: bytes) -> bool:
    """Reject empty / corrupt / SVG payloads before caching (r43;
    r-safety: the SVG exclusion runs through this same gate)."""
    if not data or len(data) < 64 or _svg_like(data):
        return False
    from PySide6.QtGui import QImage
    img = QImage()
    return bool(img.loadFromData(data)) and not img.isNull()


def _logo_file(url: str) -> str:
    """Cache path for one logo URL.  Accepted images are always
    re-encoded PNG, so the extension and the on-disk format always
    agree with logo_cached_path()/logo_pixmap() (r-safety)."""
    key = hashlib.sha1(url.encode("utf-8")).hexdigest()[:24]
    return os.path.join(logo_cache_dir(), key + ".png")


def logo_cached_path(url: str) -> str:
    """Local cache file when it already exists, else ''."""
    if not url:
        return ""
    f = _logo_file(url)
    return f if os.path.exists(f) else ""


def logo_cached_side(url: str) -> int:
    """Larger side (px) of the cached image for `url`, 0 when the
    cache holds nothing (r5B-2 HQ-upgrade decisions)."""
    f = logo_cached_path(url)
    if not f:
        return 0
    from PySide6.QtGui import QImage, QImageReader
    sz = QImageReader(f).size()
    if sz.isValid():
        return max(sz.width(), sz.height())
    img = QImage(f)
    if img.isNull():
        return 0
    return max(img.width(), img.height())


def _initials(name: str) -> str:
    parts = [p for p in re.split(r"[^A-Za-zÀ-ɏ0-9]+", name or "")
             if p]
    s = "".join(p[0] for p in parts[:2]) if parts else (name or "?")
    return (s or "?")[:2].upper()


def station_placeholder(name: str, px: int) -> QPixmap:
    """Dark card with station initials + an air-waves glyph — the
    honest 'no logo' state (never an empty box)."""
    pm = QPixmap(px, px)
    pm.fill(QColor("#181A1F"))
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    f = QFont()
    f.setPixelSize(max(14, int(px * 0.30)))
    f.setBold(True)
    p.setFont(f)
    p.setPen(QColor("#565E6E"))
    p.drawText(pm.rect().adjusted(0, -int(px * 0.10), 0, 0),
               Qt.AlignmentFlag.AlignCenter, _initials(name))
    # air-waves (transmitter) glyph bottom-center
    cx, cy = px / 2, px * 0.82
    p.setBrush(QColor("#565E6E"))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawEllipse(int(cx - 2), int(cy - 2), 4, 4)
    for r in (int(px * 0.07), int(px * 0.12)):
        pen = QPen(QColor("#565E6E"), max(2, px // 40))
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawArc(int(cx - r), int(cy - r), r * 2, r * 2,
                  35 * 16, 110 * 16)
    p.end()
    return pm


def logo_resolved_url(row: dict) -> str:
    """First candidate whose image is already in the local cache."""
    for u in logo_candidates(row):
        if logo_cached_path(u):
            return u
    return ""


def logo_pixmap(st_dict: dict, px: int) -> QPixmap | None:
    """Cached logo scaled+cropped to 1:1, or None (→placeholder).

    batch4: a bounded in-process LRU (256 entries) avoids re-decoding
    the same favicon file for every card repaint/resize."""
    f = logo_cached_path(st_dict.get("logo_resolved", ""))
    if not f:
        u = logo_resolved_url(st_dict)
        if not u:
            return None
        st_dict["logo_resolved"] = u
        f = logo_cached_path(u)
    if not f:
        return None
    ck = (f, int(px))
    pm = _LOGO_PIX.get(ck)
    if pm is not None:
        _LOGO_PIX.move_to_end(ck)
        return pm
    src = QPixmap(f)
    if src.isNull():
        return None
    # r5B-2 anti-blur + v1.5.2 just-fit:
    # - Tiny icons stay capped at LOGO_MAX_UPSCALE (sharp, never smeared).
    # - High-res near-square logos (aspect 0.78..1.28) fill the 1:1 card
    #   edge-to-edge (KeepAspectRatioByExpanding + center crop) just like
    #   album jackets.
    # - Wide/tall banners keep full aspect ratio so lettering never clips.
    sw, sh = src.width(), src.height()
    src_max = max(sw, sh)
    src_min = min(sw, sh)
    aspect = sw / max(1, sh)
    draw_px = min(px, max(1, int(round(src_max * LOGO_MAX_UPSCALE))))
    if (draw_px >= px and 0.78 <= aspect <= 1.28
            and src_min >= int(px * 0.65)):
        scaled = src.scaled(
            px, px,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation)
        out = scaled.copy(
            (scaled.width() - px) // 2,
            (scaled.height() - px) // 2, px, px)
    else:
        scaled = src.scaled(draw_px, draw_px,
                            Qt.AspectRatioMode.KeepAspectRatio,
                            Qt.TransformationMode.SmoothTransformation)
        out = QPixmap(px, px)
        out.fill(Qt.GlobalColor.transparent)
        p = QPainter(out)
        p.drawPixmap((px - scaled.width()) // 2,
                     (px - scaled.height()) // 2, scaled)
        p.end()
    _LOGO_PIX[ck] = out
    while len(_LOGO_PIX) > _LOGO_PIX_CAP:
        _LOGO_PIX.popitem(last=False)
    return out


def _norm_search_text(s: str) -> str:
    """Lowercase + drop everything except alphanumerics and Japanese
    (kana / kanji) — so 'j-wave', 'j wave' and 'jwave' (or
    'fm802' / 'fm 802') all match the same haystack (r5B-2)."""
    return "".join(ch for ch in s.lower()
                   if ch.isalnum()
                   or "\u3040" <= ch <= "\u30ff"      # kana
                   or "\u4e00" <= ch <= "\u9fff")     # kanji


# ---------------------------------------------------------------- model
class StationModel(QAbstractListModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows: list[dict] = []
        self._px = 200
        self._logos: dict[str, QPixmap] = {}

    def set_rows(self, rows: list[dict], px: int) -> None:
        self.beginResetModel()
        self._rows = rows
        self._px = px
        self._logos = {}
        self.endResetModel()

    def row_dict(self, row: int) -> dict:
        return self._rows[row]

    def set_logo(self, sid: str, pm: QPixmap) -> None:
        self._logos[sid] = pm
        for r, d in enumerate(self._rows):
            if d.get("sid") == sid:
                idx = self.index(r)
                self.dataChanged.emit(idx, idx,
                                      [Qt.ItemDataRole.DecorationRole])

    def rowCount(self, parent=None) -> int:  # noqa: N802
        return len(self._rows)

    def data(self, idx, role=Qt.ItemDataRole.DisplayRole):
        if not idx.isValid():
            return None
        d = self._rows[idx.row()]
        if role == Qt.ItemDataRole.UserRole + 1:
            return d
        if role == Qt.ItemDataRole.DecorationRole:
            return self._logos.get(d.get("sid", ""))
        return None


class StationCardDelegate(QStyledItemDelegate):
    """1:1 logo card + name / country • genre / quality badge,
    heart toggle top-right (hit-tested by the page)."""

    def __init__(self, spec, page, parent=None):
        super().__init__(parent)
        self.spec = spec
        self.page = page

    def paint(self, painter, option, index):  # noqa: A003
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        sp = self.spec
        r = index.data(Qt.ItemDataRole.UserRole + 1) or {}
        card = option.rect.adjusted(4, 4, -4, -4)
        painter.setPen(QColor("#2A2E37"))
        painter.setBrush(QColor("#1F2229"))
        painter.drawRoundedRect(card, 8, 8)
        px = sp.cover - 20
        ix, iy = option.rect.x() + 10, option.rect.y() + 10
        pm = index.data(Qt.ItemDataRole.DecorationRole)
        if pm and not pm.isNull():
            painter.drawPixmap(ix, iy, px, px, pm)
        else:
            name = r.get("name", "")
            sub = station_placeholder(name, px)
            painter.drawPixmap(ix, iy, sub)
        # quality badge (top-left of image)
        bold = bool(getattr(sp, "bold_ui", False))
        f3 = QFont(S.mono_family())
        f3.setPixelSize(sp.font_sm)
        S.apply_ui_weight(f3, bold)
        painter.setFont(f3)
        badge = r.get("badge", "")
        if badge:
            fm = QFontMetrics(f3)
            w = fm.horizontalAdvance(badge) + 10
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#121316"))
            painter.drawRoundedRect(ix + 4, iy + 4, w,
                                   sp.font_sm + 8, 4, 4)
            painter.setPen(QColor("#D4A359"))
            painter.drawText(ix + 9, iy + 9 + sp.font_sm + 1, badge)
        # heart (top-right of image) — matches Albums (JacketDelegate):
        #   - registered (favorite): ALWAYS visible in ACCENT amber
        #   - not registered: visible ONLY while the cursor hovers this card
        from pure_player.ui import icons
        page = self.page
        hover = (page is not None
                 and getattr(page, "hover_row", -1) == index.row())
        fav = (page is not None
               and r.get("sid", "") in getattr(page, "fav_sids", ()))
        if fav or hover:
            icons.draw_favorite_heart(
                painter, ix + px - sp.font * 1.6 - 6, iy + 6,
                sp.font * 1.6, "#D4A359" if fav else "#565E6E", fav)
        # play mark (bottom-right of image) — matches Albums:
        #   - playing station: ALWAYS visible in SUCCESS green
        #   - hovered card: visible in TEXT_DIM gray
        if page is not None:
            playing_url = getattr(page, "_playing_url", "") or ""
            playing = bool(
                playing_url
                and any((s.get("url") or "") == playing_url
                        for s in (r.get("streams") or []))
            )
            if playing or hover:
                cx, cy, d = self.mark_geo(option.rect, sp)
                self._draw_mark(painter, cx, cy, d,
                                S.SUCCESS if playing else S.TEXT_DIM)
        # footer text (2 single-line elided rows: name + country • genre)
        f = QFont()
        f.setPixelSize(sp.font)
        S.apply_ui_weight(f, bold, emphasis=True)
        painter.setFont(f)
        painter.setPen(QColor("#ECEEF2"))
        fm = QFontMetrics(f)
        ty = iy + px + 4
        t = fm.elidedText(r.get("name", ""),
                          Qt.TextElideMode.ElideRight, px)
        painter.drawText(ix, ty + sp.font, t)
        f2 = QFont()
        f2.setPixelSize(sp.font_sm)
        S.apply_ui_weight(f2, bold)
        painter.setFont(f2)
        painter.setPen(QColor(S.TEXT_DIM))
        sub = f"{r.get('country') or r.get('cc','')} • " \
              f"{(r.get('genres') or '').split(',')[0].strip() or 'radio'}"
        g = QFontMetrics(f2)
        painter.drawText(ix, ty + sp.font * 2 + 4,
                         g.elidedText(sub, Qt.TextElideMode
                                      .ElideRight, px))
        if option.state & QStyle.StateFlag.State_Selected:
            painter.setPen(QColor("#D4A359"))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(card, 8, 8)
        painter.restore()

    @staticmethod
    def heart_geo(rect, spec, ix_off=10):
        """Same geometry math as paint() — used for hit-testing."""
        px = spec.cover - 20
        ix = rect.x() + ix_off
        iy = rect.y() + 10
        s = spec.font * 1.6
        x = ix + px - s - 6
        return x, iy + 6, s

    @staticmethod
    def mark_geo(rect, spec):
        """(cx, cy, d) of the bottom-right play mark — identical to
        library_view.JacketDelegate.mark_geo."""
        px = spec.cover - 20
        x, y = rect.x(), rect.y()
        d = int(spec.btn_h * 1.25)
        inset = d // 2 + max(4, int(spec.font * 0.5))
        cx = x + 10 + px - inset
        cy = y + 10 + px - inset
        return cx, cy, d

    @staticmethod
    def _draw_mark(painter, cx, cy, d, color):
        """Circular play button painted over the bottom-right of the
        station logo — identical to library_view.JacketDelegate._draw_mark."""
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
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

    def sizeHint(self, _option, _index):
        px = self.spec.cover
        # v1.5.2: tighten bottom margin to match the 2-line elided footer
        # cleanly across 100%/150%/200% scales without clipping descenders.
        return QSize(px, px + int(self.spec.font * 2.3) + 12)


# ---------------------------------------------------------------- table
class StreamTable(QTableWidget):
    """Zebra quality-variant table; playing row = SUCCESS green
    (identical convention to every track table, round 20/32)."""

    HEADERS = ["#", "Stream Name / Quality", "Codec", "Sample Rate",
               "Bitrate", "Action"]
    # Minimum comfortable ratios (in font_px units) at 100% scale so every
    # header ("Stream Name / Quality", "Sample Rate", "Bitrate", ...) and
    # cell ("FLAC", "48kHz", "lossless", "▶ Play") renders without clipping.
    _COL_RATIOS = (3.4, 17.5, 6.2, 9.6, 7.6, 7.8)
    _MIN_COL_PX = 36

    def __init__(self, font_px: int, parent=None, settings=None,
                 scale_factor: float = 1.0):
        super().__init__(0, len(self.HEADERS), parent)
        self._f = font_px
        self._scale = max(0.5, float(scale_factor or 1.0))
        self._settings = settings
        self._applying_widths = False
        self._user_widths_base: list[int] | None = self._load_saved_widths()
        self._alt = True
        self._playing_url = ""
        self._sel_row = -1
        self._station: dict = {}
        # r43: no OS-blue selection band — the view palette maps
        # Selected to the app's dark SURFACE highlight + amber text
        # (same measured trick as the track tables, round 20), and
        # our own row painting agrees with those exact colors.
        from PySide6.QtGui import QPalette
        pal = self.palette()
        for grp in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
            pal.setColor(grp, QPalette.ColorRole.Highlight,
                         QColor(S.SURFACE))
            pal.setColor(grp, QPalette.ColorRole.HighlightedText,
                         QColor(S.ACCENT))
        self.setPalette(pal)
        self.itemSelectionChanged.connect(self._sel_changed)
        self.setHorizontalHeaderLabels(self.HEADERS)
        self.verticalHeader().setVisible(False)
        self.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setAlternatingRowColors(False)
        hdr = self.horizontalHeader()
        try:
            hdr.setSectionResizeMode(
                QHeaderView.ResizeMode.Interactive)
            hdr.setStretchLastSection(False)
            hdr.setHighlightSections(False)
            hdr.setMinimumSectionSize(self._MIN_COL_PX)
        except Exception:
            pass
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(150)
        self._save_timer.timeout.connect(self._flush_saved_widths)
        hdr.sectionResized.connect(self._on_section_resized)
        self._apply_column_widths()

    def _load_saved_widths(self) -> list[int] | None:
        if self._settings is None:
            return None
        try:
            raw = self._settings.get("radio_stream_col_widths", [])
        except Exception:
            return None
        if isinstance(raw, list) and len(raw) == len(self.HEADERS):
            vals = []
            for v in raw:
                try:
                    iv = int(round(float(v)))
                except (TypeError, ValueError):
                    return None
                if iv < self._MIN_COL_PX:
                    iv = self._MIN_COL_PX
                vals.append(iv)
            return vals
        return None

    def default_column_widths(self) -> list[int]:
        """Compute non-clipping default widths from actual header font
        metrics (QHeaderView::section uses font_px + 1, DemiBold, and
        horizontal padding int(f * 0.8) * 2) plus comfortable cell room."""
        from PySide6.QtGui import QFontMetrics
        hf = QFont(self.font())
        hf.setPixelSize(self._f + 1)
        hf.setWeight(
            QFont.Weight.ExtraBold if bool(getattr(self, "_bold", False))
            else QFont.Weight.DemiBold)
        fm = QFontMetrics(hf)
        pad = int(self._f * 1.6) + 14
        sample_cells = ("01", "Stream Name / Quality", "FLAC",
                        "192kHz", "lossless", "▶ Play")
        out: list[int] = []
        for idx, (hdr_txt, ratio, sample) in enumerate(
                zip(self.HEADERS, self._COL_RATIOS, sample_cells,
                    strict=True)):
            hdr_w = fm.horizontalAdvance(hdr_txt) + pad
            cell_w = fm.horizontalAdvance(sample) + pad
            base_w = int(round(self._f * ratio))
            w = max(self._MIN_COL_PX, base_w, hdr_w, cell_w)
            if idx == 5:
                w = max(w, int(self._f * 7.8))
            out.append(w)
        return out

    def _apply_column_widths(self) -> None:
        self._applying_widths = True
        try:
            if self._user_widths_base is not None:
                widths = [
                    max(self._MIN_COL_PX, int(round(w * self._scale)))
                    for w in self._user_widths_base
                ]
            else:
                widths = self.default_column_widths()
            for col, w in enumerate(widths):
                self.setColumnWidth(col, w)
        finally:
            self._applying_widths = False

    def apply_spec(self, spec) -> None:
        self._f = int(spec.font)
        self._bold = bool(getattr(spec, "bold_ui", False))
        self._scale = max(0.5, float(getattr(spec, "factor", 1.0) or 1.0))
        self._apply_column_widths()
        self._paint_all()

    def _on_section_resized(self, col: int, _old: int, new: int) -> None:
        if self._applying_widths or not (0 <= col < len(self.HEADERS)):
            return
        if new < self._MIN_COL_PX:
            return
        base_vals = [
            max(self._MIN_COL_PX,
                int(round(self.columnWidth(c) / self._scale)))
            for c in range(len(self.HEADERS))
        ]
        self._user_widths_base = base_vals
        if self._settings is not None:
            self._save_timer.start()

    def _flush_saved_widths(self) -> None:
        if self._settings is None or self._user_widths_base is None:
            return
        try:
            self._settings.set("radio_stream_col_widths",
                               list(self._user_widths_base))
        except Exception:
            pass

    def flush_column_widths(self) -> None:
        """Persist any pending debounced column width edit immediately."""
        if self._save_timer.isActive():
            self._save_timer.stop()
            self._flush_saved_widths()

    def set_station(self, st_dict: dict, play_cb) -> None:
        self._station = st_dict
        self._play_cb = play_cb
        self._sel_row = -1
        self.clearSelection()
        streams = st_dict.get("streams", [])
        self.setRowCount(len(streams))
        if not getattr(self, "_has_row_delegate", False):
            from pure_player.ui.library_view import RowBgDelegate
            self.setItemDelegate(RowBgDelegate(self))
            self._has_row_delegate = True
        base = QColor(S.ROW_EVEN)
        alt = QColor(S.ROW_ODD)
        for i, s in enumerate(streams):
            row_bg = base if i % 2 == 0 else alt
            cells = [
                f"{i + 1:02d}",
                s.get("label", "stream"),
                s.get("codec", "") or "—",
                (f"{int(s.get('sample_rate') or 0) / 1000:g}kHz"
                 if s.get("sample_rate") else "—"),
                (f"{int(s.get('bitrate_kbps') or 0)}k"
                 if s.get("bitrate_kbps") else "lossless"
                 if s.get("codec", "").upper() == "FLAC" else "—"),
            ]
            for c, txt in enumerate(cells):
                it = QTableWidgetItem(txt)
                it.setData(Qt.ItemDataRole.BackgroundRole, row_bg)
                it.setData(Qt.ItemDataRole.UserRole, s)
                self.setItem(i, c, it)
            btn = QPushButton("▶ Play")
            btn.setObjectName(f"btnStreamPlay_{i}")
            btn.setProperty("cls", "pill")
            btn.clicked.connect(
                lambda _=False, r=i: self._play_row(r, play_cb))
            self.setCellWidget(i, 5, btn)
        self.resizeRowsToContents()
        self._paint_all()

    def _play_row(self, row: int, play_cb) -> None:
        it = self.item(row, 1)
        if it is None or not self._station:
            return
        play_cb(self._station, it.data(Qt.ItemDataRole.UserRole))

    def set_playing(self, url: str) -> None:
        self._playing_url = url or ""
        self._paint_all()

    def _sel_changed(self) -> None:
        rows = {i.row() for i in self.selectedIndexes()}
        self._sel_row = next(iter(rows), -1)
        self._paint_all()

    def is_playing_row(self, row: int) -> bool:
        return bool(self._playing_url
                    and self._url_of_row(row) == self._playing_url)

    def _paint_all(self) -> None:
        base = QColor(S.ROW_EVEN)
        alt = QColor(S.ROW_ODD)
        surf = QColor(S.ROW_LIT)
        for r in range(self.rowCount()):
            playing = self.is_playing_row(r)
            sel = r == self._sel_row
            bg = surf if sel else (base if r % 2 == 0 else alt)
            for c in range(self.columnCount()):
                it = self.item(r, c)
                if it is None:
                    continue
                it.setData(Qt.ItemDataRole.BackgroundRole, bg)
                bold = bool(getattr(self, "_bold", False))
                if playing:
                    it.setForeground(QColor(S.SUCCESS))
                    f = it.font()
                    S.apply_ui_weight(f, bold, emphasis=True)
                    f.setPixelSize(self._f)
                    it.setFont(f)
                else:
                    it.setForeground(QColor(S.ACCENT) if sel
                                     else QColor(S.TEXT))
                    f = it.font()
                    if bold:
                        S.apply_ui_weight(f, True, emphasis=False)
                        it.setFont(f)
                    elif f.bold():
                        f.setBold(False)
                        it.setFont(f)
        self.viewport().update()

    def _url_of_row(self, row: int) -> str:
        it = self.item(row, 1)
        s = it.data(Qt.ItemDataRole.UserRole) if it else None
        return (s or {}).get("url", "") if s else ""

    def cell_double(self, row: int, _col: int) -> None:
        pass

    def keyPressEvent(self, ev) -> None:  # noqa: N802
        if ev.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._play_row(self.currentRow(), self._play_cb)
            return
        super().keyPressEvent(ev)


# ---------------------------------------------------------------- dialog
class AddStationDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("dlgAddStation")
        self.setWindowTitle("Add Radio Station URL")
        lay = QVBoxLayout(self)
        self.url = QLineEdit()
        self.url.setObjectName("dlgRadioUrl")
        self.url.setPlaceholderText(
            "Stream URL (mp3 / aac / flac / ogg / .m3u8) *")
        self.name = QLineEdit()
        self.name.setObjectName("dlgRadioName")
        self.name.setPlaceholderText("Station name *")
        self.genre = QLineEdit()
        self.genre.setObjectName("dlgRadioGenre")
        self.genre.setPlaceholderText("Genre (optional)")
        self.country = QLineEdit()
        self.country.setObjectName("dlgRadioCountry")
        self.country.setPlaceholderText("Country (optional, e.g. JP)")
        self.logo = QLineEdit()
        self.logo.setObjectName("dlgRadioLogo")
        self.logo.setPlaceholderText("Logo URL (optional)")
        for w in (self.url, self.name, self.genre, self.country,
                  self.logo):
            lay.addWidget(w)
        row = QHBoxLayout()
        self.btnOk = QPushButton("Save & Play")
        self.btnOk.setObjectName("btnAddStationOk")
        self.btnCancel = QPushButton("Cancel")
        self.btnCancel.setObjectName("btnAddStationCancel")
        self.btnOk.clicked.connect(self._ok)
        self.btnCancel.clicked.connect(self.reject)
        row.addStretch(1)
        row.addWidget(self.btnCancel)
        row.addWidget(self.btnOk)
        lay.addLayout(row)
        f = QFont()
        f.setPixelSize(15)
        for w in (self.url, self.name, self.genre, self.country,
                  self.logo):
            w.setFont(f)
        self.setMinimumWidth(560)

    def _ok(self) -> None:
        u = self.url.text().strip()
        if u and _http_url_ok(u) and self.name.text().strip():
            self.accept()


class _ApiSignals(QObject):
    done = Signal(list)   # [key, raw rows] / [txt-key, rows, gen]


class _UrlShim:
    def __init__(self, url: str):
        self._url = url

    def toString(self) -> str:  # noqa: N802
        return self._url


class _ReqShim:
    """Stand-in handed to an injected `_net.get(req)` test seam so
    the old stub contract (req.url().toString()) still holds — no
    Qt network object is involved (r-safety)."""

    def __init__(self, url: str):
        self._url = url

    def url(self) -> _UrlShim:
        return _UrlShim(self._url)


class _LogoSignals(QObject):
    result = Signal(str, str, object)  # sid, url, cached-ok (None=paused)


class _HomeSignals(QObject):
    # sid, icon URLs discovered from the station's own homepage (None=paused)
    done = Signal(str, object)


_TZ_COUNTRY_MAP = {
    "Asia/Tokyo": "JP",
    "Asia/Seoul": "KR",
    "Asia/Shanghai": "CN",
    "Asia/Taipei": "TW",
    "Asia/Hong_Kong": "HK",
    "Asia/Singapore": "SG",
    "Asia/Bangkok": "TH",
    "Asia/Jakarta": "ID",
    "Asia/Kolkata": "IN",
    "Europe/London": "GB",
    "Europe/Paris": "FR",
    "Europe/Berlin": "DE",
    "Europe/Rome": "IT",
    "Europe/Madrid": "ES",
    "Europe/Amsterdam": "NL",
    "Europe/Stockholm": "SE",
    "Europe/Oslo": "NO",
    "Europe/Helsinki": "FI",
    "Europe/Copenhagen": "DK",
    "Europe/Zurich": "CH",
    "Europe/Lisbon": "PT",
    "Europe/Warsaw": "PL",
    "Europe/Brussels": "BE",
    "Europe/Vienna": "AT",
    "Europe/Dublin": "IE",
    "Australia/": "AU",
    "Pacific/Auckland": "NZ",
    "America/Sao_Paulo": "BR",
    "America/Fortaleza": "BR",
    "America/Recife": "BR",
    "America/Manaus": "BR",
    "America/Santiago": "CL",
    "America/Argentina/": "AR",
    "America/Bogota": "CO",
    "America/Lima": "PE",
    "America/Mexico_City": "MX",
    "America/Toronto": "CA",
    "America/Vancouver": "CA",
    "America/Montreal": "CA",
    "Africa/Johannesburg": "ZA",
    "Africa/Cairo": "EG",
}


def _country_from_locale_str(val: str) -> str:
    """Parse a 2-letter ISO country code from macOS / POSIX locale strings,
    including macOS '@rg=jpzzzz' region override (e.g. 'en_US@rg=jpzzzz'
    when UI language is English but macOS Region is Japan)."""
    s = (val or "").strip()
    if not s:
        return ""
    m_rg = re.search(r"[;@]rg=([a-zA-Z]{2})", s)
    if m_rg:
        return m_rg.group(1).upper()
    core = s.split(".")[0].split("@")[0]
    m_sep = re.search(r"[_-]([a-zA-Z]{2})(?:$|[_-])", core)
    if m_sep:
        return m_sep.group(1).upper()
    return ""


def _country_from_timezone(tz_path: str) -> str:
    """Infer 2-letter ISO country code from a zoneinfo path such as
    '/var/db/timezone/zoneinfo/Asia/Tokyo' -> 'JP'."""
    p = (tz_path or "").replace("\\", "/")
    if not p:
        return ""
    if "zoneinfo/" in p:
        tz = p.split("zoneinfo/", 1)[1].lstrip("/")
    else:
        tz = p.lstrip("/")
    if tz in _TZ_COUNTRY_MAP:
        return _TZ_COUNTRY_MAP[tz]
    for prefix, cc in _TZ_COUNTRY_MAP.items():
        if prefix.endswith("/") and tz.startswith(prefix):
            return cc
    return ""


def _read_macos_apple_locale() -> str:
    """Read macOS system Region setting via `defaults read -g AppleLocale`."""
    try:
        out = subprocess.check_output(
            ["defaults", "read", "-g", "AppleLocale"],
            stderr=subprocess.DEVNULL,
            timeout=1.0,
        )
        return out.decode("utf-8", "replace").strip()
    except Exception:
        return ""


def detect_local_country() -> str:
    """v1.5.2: infer 2-letter ISO 3166-1 alpha-2 country code from the OS
    locale (macOS / Linux).

    On macOS, Qt's QLocale.system() often reports 'en_US' when launched
    from a .app bundle or with English UI language even if the user's
    Region is Japan ('en_US@rg=jpzzzz' / 'en_JP' / Asia/Tokyo). Check
    AppleLocale (honoring @rg= region override) and /etc/localtime first
    on darwin; keep QLocale/POSIX precedence on Linux."""
    if sys.platform == "darwin":
        apple_raw = _read_macos_apple_locale()
        apple_cc = _country_from_locale_str(apple_raw)
        if apple_cc and ("@rg=" in apple_raw or apple_cc != "US"):
            return apple_cc
        try:
            tz_cc = _country_from_timezone(os.path.realpath("/etc/localtime"))
            if tz_cc:
                return tz_cc
        except OSError:
            pass
        if apple_cc:
            return apple_cc
    try:
        loc = QLocale.system()
        if hasattr(QLocale, "territoryToCode"):
            code = QLocale.territoryToCode(loc.territory())
            if code and len(code) == 2 and code.isalpha():
                return code.upper()
        cc = _country_from_locale_str(loc.name() or "")
        if cc:
            return cc
    except Exception:
        pass
    for var in ("LC_ALL", "LC_CTYPE", "LANG"):
        cc = _country_from_locale_str(os.environ.get(var) or "")
        if cc:
            return cc
    try:
        cc = _country_from_locale_str(locale.getlocale()[0] or "")
        if cc:
            return cc
    except Exception:
        pass
    return "US"


class _HoverOnlyComboBox(QComboBox):
    """v1.5.2: QComboBox that shows the amber border ONLY while the mouse
    actually hovers over it, and sizes its popup view wide enough that the
    right edge of menu labels is never clipped on Linux or macOS."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents)
        v = self.view()
        if v is not None:
            v.setTextElideMode(Qt.TextElideMode.ElideNone)
            v.setHorizontalScrollBarPolicy(
                Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.activated.connect(self._after_select)

    def _fit_popup_width(self) -> int:
        v = self.view()
        if v is None:
            return self.width()
        v.setTextElideMode(Qt.TextElideMode.ElideNone)
        v.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        fm = v.fontMetrics()
        max_w = max(
            (fm.horizontalAdvance(self.itemText(i))
             for i in range(self.count())),
            default=0,
        )
        sb_w = (max(16, v.verticalScrollBar().sizeHint().width())
                if self.count() > self.maxVisibleItems() else 0)
        # Generous padding for macOS checkmark gutter + item padding + border
        needed = max(self.width(), max_w + sb_w + 56)
        v.setMinimumWidth(needed)
        return needed

    def showPopup(self) -> None:  # noqa: N802
        needed = self._fit_popup_width()
        super().showPopup()
        v = self.view()
        if v is not None:
            box = v.window()
            if box is not None and box is not self.window():
                if box.width() < needed:
                    box.setMinimumWidth(needed)
                    box.resize(needed, box.height())

    def _after_select(self, *_a) -> None:
        self.clearFocus()
        self._sync_hover_state()
        QTimer.singleShot(0, self._sync_hover_state)

    def hidePopup(self) -> None:  # noqa: N802
        super().hidePopup()
        self.clearFocus()
        self._sync_hover_state()
        QTimer.singleShot(0, self._sync_hover_state)

    def _sync_hover_state(self) -> None:
        try:
            pos = self.mapFromGlobal(QCursor.pos())
            if not self.rect().contains(pos):
                self.setAttribute(
                    Qt.WidgetAttribute.WA_UnderMouse, False)
                QCoreApplication.sendEvent(
                    self, QEvent(QEvent.Type.Leave))
            self.update()
        except RuntimeError:
            pass


# ---------------------------------------------------------------- page
# v1.5.2: no insertSeparator() items — on macOS QMacStyle renders combo
# separators as tall blank gaps between 'All Regions'/'Japan' and
# 'Africa'/'Japan' while Linux collapses them.
REGIONS = [
    ("All Regions", ""),
    ("Japan", "JP"),
    ("North America", "US,CA,MX"),
    ("Europe", "GB,DE,FR,IT,ES,NL,SE,NO,FI,DK,CH,PT,PL,BE,AT,IE"),
    ("UK", "GB"),
    ("Asia", "JP,KR,CN,TW,HK,SG,IN,ID,TH"),
    ("Oceania", "AU,NZ"),
    ("South America", "CL,BR,AR,PE,CO,UY"),
    ("Africa", "ZA,EG,KE,MA,NG,GH"),
    ("Japan", "cc:JP"),
    ("United States", "cc:US"),
    ("United Kingdom", "cc:GB"),
    ("Germany", "cc:DE"),
    ("France", "cc:FR"),
    ("Canada", "cc:CA"),
    ("Switzerland", "cc:CH"),
    ("Chile", "cc:CL"),
    ("Australia", "cc:AU"),
    # task: single-country entries for NO/SE/NL/BR/IT (they also
    # stay inside the Europe / South America groups above — the
    # cc: form filters them alone, API query included)
    ("Norway", "cc:NO"),
    ("Sweden", "cc:SE"),
    ("Netherlands", "cc:NL"),
    ("Brazil", "cc:BR"),
    ("Italy", "cc:IT"),
]
GENRES = ["All Genres", "Jazz", "Classical", "Rock", "Pop",
          "Electronic", "Ambient", "Blues", "World", "News", "Chill"]
QUALITIES = ["All", "FLAC Lossless", "High 256k+", "Standard"]


class RadioPage(QWidget):
    stationPlayRequested = Signal(dict, dict)
    stationNotice = Signal(str)

    def __init__(self, db, spec, parent=None, settings=None):
        super().__init__(parent)
        self.setObjectName("radioPage")
        self.db = db
        self.spec = spec
        self.settings = settings
        self.fav_sids: set[str] = set()
        self.custom_sids: set[str] = set()
        self.hover_row = -1
        self._pool: list[dict] = []
        self._api_raw: list[dict] = []      # trimmed API rows (r43)
        self._api_seen: set[str] = set()
        self._api_mem: dict[str, list] = {}
        self._requested: set[str] = set()
        self._boot = False
        self._logo_tried: dict[str, list] = {}
        self._logo_q: list[str] = []
        self._inflight = 0
        self._tab = "all"
        self._searching = False
        self._search_gen = 0
        self._gone = False
        self._logos_paused = False
        self._lk = threading.Lock()
        # r-safety: NO Qt network object here any more.  Logo
        # downloads run urllib through a bounded pool (max_workers
        # = 4, 8 s timeout, 1.5 MiB cap, SVG/scheme guards); _net is
        # kept ONLY as an injection seam for unit tests (None in
        # production).
        self._net = None
        # v1.1.0: job queue + lazily started DAEMON worker threads
        # (replaces ThreadPoolExecutor — its non-daemon atexit join
        # was the exit hang).  Bounded by MAX_INFLIGHT exactly as
        # before; nothing is ever joined, shutdown only sets the
        # stop flag and drains pending jobs.
        self._jobs: queue.Queue = queue.Queue()
        self._workers: list = []
        self._wlk = threading.Lock()   # worker-start bookkeeping
        self._logo_ready = _LogoSignals()
        self._logo_ready.setParent(self)
        self._logo_ready.result.connect(self._logo_result)
        # discovered homepage icon URLs, keyed by normalised
        # homepage URL — survives worker rebuilds without
        # re-fetching.  v1.1.0: every read/write runs under
        # self._lk (worker threads + UI thread share it).
        self._home_urls: dict[str, list] = {}
        self._home_ready = _HomeSignals()
        self._home_ready.setParent(self)
        self._home_ready.done.connect(self._home_result)
        self._playing_url = ""
        self._now_text = ""
        self._shown_sid = ""
        self._last_mouse = QPoint(-1, -1)
        self._local_cc = detect_local_country()

        lay = QVBoxLayout(self)
        # design-finish round 1: unified page margins
        lay.setContentsMargins(*S.page_margins(spec))
        lay.setSpacing(6)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        tabs = (("btnRTab_all", "All Stations", "all"),
                ("btnRTab_fav", "Favorites ♥", "fav"),
                ("btnRTab_jp", "Local", "jp"),
                ("btnRTab_flac", "FLAC Lossless", "flac"))
        self.tabs: dict[str, QPushButton] = {}
        from PySide6.QtWidgets import QButtonGroup
        grp = QButtonGroup(self)
        grp.setExclusive(True)
        for oname, label, key in tabs:
            b = QPushButton(label)
            b.setObjectName(oname)
            b.setProperty("cls", "pill")
            b.setCheckable(True)
            b.setChecked(key == "all")
            if key == "jp":
                b.setToolTip(f"Local stations ({self._local_cc})")
            grp.addButton(b)
            b.clicked.connect(lambda _=False, k=key: self._set_tab(k))
            bar.addWidget(b)
            self.tabs[key] = b
        self.comboRegion = _HoverOnlyComboBox()
        self.comboRegion.setObjectName("comboRadioRegion")
        for label, val in REGIONS:
            if val is not None:
                self.comboRegion.addItem(label, val)
        self.comboGenre = _HoverOnlyComboBox()
        self.comboGenre.setObjectName("comboRadioGenre")
        self.comboGenre.addItems(GENRES)
        self.comboQuality = _HoverOnlyComboBox()
        self.comboQuality.setObjectName("comboRadioQuality")
        self.comboQuality.addItems(QUALITIES)
        for c in (self.comboRegion, self.comboGenre,
                  self.comboQuality):
            c.currentIndexChanged.connect(
                lambda *_: self._reload_grid())
        for c in (self.comboRegion, self.comboGenre,
                  self.comboQuality):
            bar.addWidget(c)
        self.editSearch = QLineEdit()
        self.editSearch.setObjectName("editRadioSearch")
        self.editSearch.setPlaceholderText(
            "Search stations / countries / genres "
            "(also queries Radio Browser)…")
        self.editSearch.textChanged.connect(self._filter_debounced)
        bar.addWidget(self.editSearch, 1)
        self.btnAdd = QPushButton("+ Add URL…")
        self.btnAdd.setObjectName("btnRadioAdd")
        self.btnAdd.setProperty("cls", "pill")
        self.btnAdd.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btnAdd.setAutoDefault(False)
        self.btnAdd.clicked.connect(self._add_url)
        bar.addWidget(self.btnAdd)
        lay.addLayout(bar)

        row2 = QHBoxLayout()
        self.lblCount = QLabel("")
        self.lblCount.setObjectName("lblRadioCount")
        self.lblCount.setProperty("cls", "dim")
        row2.addWidget(self.lblCount)
        row2.addStretch(1)
        lay.addLayout(row2)

        self.split = QSplitter(Qt.Orientation.Vertical)
        self.grid = QListView()
        self.grid.setObjectName("radioGrid")
        self.grid.setViewMode(QListView.ViewMode.IconMode)
        self.model = StationModel(self)
        self.grid.setModel(self.model)
        self.delegate = StationCardDelegate(spec, self)
        self.grid.setItemDelegate(self.delegate)
        self.grid.setResizeMode(QListView.ResizeMode.Adjust)
        self.grid.setMovement(QListView.Movement.Static)
        self.grid.setSpacing(6)
        self.grid.setWrapping(True)
        self.grid.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection)
        self.grid.clicked.connect(self._selected)
        self.grid.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu)
        self.grid.customContextMenuRequested.connect(self._grid_menu)
        self.grid.setMouseTracking(True)
        self.grid.viewport().installEventFilter(self)
        self.split.addWidget(self.grid)

        # inline panel (same place/idea as the album inline)
        self.inline = QFrame()
        self.inline.setObjectName("radioInline")
        self.inline.setProperty("cls", "card")
        self.inline.setVisible(False)
        # batch7 (user layout rule): text-info half : stream-table
        # half = 1:1 FIXED. A QGridLayout with equal column stretch
        # splits EXACTLY down the middle (a QHBoxLayout would
        # distribute only the EXTRA space, not the total width —
        # the old 2:3 box also resized with the text sizeHint).
        # Column minimums still protect the table (min width =
        # column total) and only plain text wraps (measured: a
        # wordWrap QLabel's minimum = its longest WORD, ~30px).
        il = QGridLayout(self.inline)
        il.setContentsMargins(10, 8, 10, 8)
        il.setColumnStretch(0, 1)
        il.setColumnStretch(1, 1)
        left = QVBoxLayout()
        art_px = int(spec.cover * 0.62)
        self.inlineArt = QLabel()
        self.inlineArt.setObjectName("radioInlineArt")
        self.inlineArt.setFixedSize(art_px, art_px)
        self.inlineTitle = QLabel("")
        self.inlineTitle.setObjectName("radioInlineTitle")
        self.inlineTitle.setProperty("cls", "accent")
        self.inlineTitle.setWordWrap(True)
        f = QFont()
        f.setPixelSize(int(spec.font * 1.2))
        f.setBold(True)
        self.inlineTitle.setFont(f)
        self.inlineSub = QLabel("")
        self.inlineSub.setObjectName("radioInlineSub")
        self.inlineSub.setProperty("cls", "dim")
        self.inlineSub.setWordWrap(True)
        self.inlineDesc = QLabel("")
        self.inlineDesc.setObjectName("radioInlineDesc")
        self.inlineDesc.setWordWrap(True)
        self.inlineDesc.setProperty("cls", "dim")
        self.lblNowCap = QLabel("NOW PLAYING")
        self.lblNowCap.setObjectName("lblRadioNowCap")
        self.lblNowCap.setProperty("cls", "dim")
        self.lblNow = QLabel("—")
        self.lblNow.setObjectName("lblRadioNowPlaying")
        self.lblNow.setProperty("cls", "mono")
        self.lblNow.setWordWrap(True)
        self.lblNow.setStyleSheet(f"color:{S.SUCCESS};")
        left.addWidget(self.inlineArt, 0,
                      Qt.AlignmentFlag.AlignHCenter)
        for w in (self.inlineTitle, self.inlineSub,
                  self.inlineDesc, self.lblNowCap, self.lblNow):
            left.addWidget(w)
        left.addStretch(1)
        lw = QWidget()
        lw.setLayout(left)
        lw.setMinimumWidth(0)
        right = QVBoxLayout()
        rhead = QHBoxLayout()
        rhead.setContentsMargins(0, 0, 0, 0)
        cap = QLabel("STREAMS — quality variants")
        cap.setProperty("cls", "dim")
        rhead.addWidget(cap)
        rhead.addStretch(1)
        self.btnDeleteCustom = QPushButton("Delete Station")
        self.btnDeleteCustom.setObjectName("btnRadioDeleteCustom")
        self.btnDeleteCustom.setProperty("cls", "danger")
        self.btnDeleteCustom.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btnDeleteCustom.setToolTip("Delete this custom-added station")
        self.btnDeleteCustom.setVisible(False)
        self.btnDeleteCustom.clicked.connect(self._delete_shown_custom)
        rhead.addWidget(self.btnDeleteCustom)
        self.btnInlineClose = QPushButton("×")
        self.btnInlineClose.setObjectName("radioInlineClose")
        self.btnInlineClose.setToolTip("Close station details")
        self._style_inline_close(spec)
        self.btnInlineClose.clicked.connect(self.close_inline)
        rhead.addWidget(
            self.btnInlineClose, 0,
            Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignRight)
        right.addLayout(rhead)
        self.table = StreamTable(
            spec.font, settings=settings,
            scale_factor=getattr(spec, "factor", 1.0))
        self.table.setObjectName("radioStreamTable")
        # batch7 (user): the STREAM table must NEVER be squeezed —
        # keep the 1:1 inline card split intact while widening default
        # column widths cleanly (horizontal scroll + persisted user widths).
        self.table.setMinimumWidth(
            int(spec.font * (2.2 + 12 + 4.5 + 7.6 + 4.6 + 7.0))
            + 8)
        right.addWidget(self.table, 1)
        il.addWidget(lw, 0, 0)
        il.addLayout(right, 0, 1)
        self.split.addWidget(self.inline)
        self.split.setStretchFactor(0, 3)
        self.split.setStretchFactor(1, 2)
        lay.addWidget(self.split, 1)

        self.table.cellDoubleClicked.connect(self._table_dbl)
        self._api_ready = _ApiSignals()
        self._api_ready.done.connect(self._api_batch)
        self._api_ready.setParent(self)
        # r-safety: ONE shared single-shot debounce timer —
        # _filter_debounced() restarts it, it is never re-created.
        self._debounce_timer = QTimer(self)
        self._debounce_timer.setSingleShot(True)
        self._debounce_timer.timeout.connect(self._do_filter)
        # worker pool must never outlive the widget
        self.destroyed.connect(self._pool_teardown)

    # ---------- pool (r43: presets + custom + favs + API, merged) --
    def refresh(self) -> None:
        """Merged pool + async multi-hundred-station bootstrap."""
        self._rebuild_pool()
        self._reload_grid()
        self._bootstrap()

    def prewarm(self) -> None:
        """Background init (main window) — warm the API caches."""
        self._bootstrap()

    def set_logos_paused(self, paused: bool) -> None:
        """Pause/resume background logo & homepage scraping threads.
        Used by MainWindow to keep CPU at 0.0% whenever off the Radio
        page or during Pure Direct Silence playback."""
        p = bool(paused)
        if self._logos_paused == p:
            return
        self._logos_paused = p
        if not p and not self._gone and self._logo_q:
            self._pump_logos()

    def _pool_teardown(self, *_a) -> None:
        self.shutdown()

    def shutdown(self) -> None:
        """v1.1.0: called from MainWindow.closeEvent / destroyed —
        set the stop flag and DRAIN the pending logo/home jobs.
        Workers are daemon threads and are never joined: the window
        closes instantly even with a hung favicon host mid-urlopen.
        Every worker emit path additionally checks _gone and
        tolerates a deleted C++ side (RuntimeError)."""
        try:
            self.table.flush_column_widths()
        except Exception:
            pass
        self._gone = True
        self._logo_q = []
        while True:
            try:
                self._jobs.get_nowait()
            except queue.Empty:
                break

    # ---- v1.1.0: daemon job workers (same pattern as the
    # library_view._CoverLoader thread, MAX_INFLIGHT parallel) ----
    def _ensure_workers(self) -> None:
        """Lazily start up to MAX_INFLIGHT daemon threads. Daemon
        means interpreter exit never waits for them — exactly the
        join that caused the release-blocking hang."""
        with self._wlk:
            if self._gone:
                return
            while len(self._workers) < self.MAX_INFLIGHT:
                t = threading.Thread(
                    target=self._job_loop,
                    name=f"radio-logo-{len(self._workers)}",
                    daemon=True)
                self._workers.append(t)
                try:
                    t.start()
                except Exception:
                    self._workers.remove(t)
                    return

    def _submit_job(self, fn, *args) -> bool:
        """Queue one logo/home job. False when the page is gone —
        callers must undo their _inflight accounting."""
        if self._gone:
            return False
        self._ensure_workers()
        if self._gone:
            return False
        self._jobs.put((fn, args))
        return True

    def _job_loop(self) -> None:
        while True:
            fn, args = self._jobs.get()
            # shutdown() drains the queue first, so a post-flag
            # wake-up can only be a job taken before the drain:
            # drop it, never touch a torn-down page.
            if self._gone:
                return
            try:
                fn(*args)
            except Exception:
                pass

    def _rebuild_pool(self) -> None:
        sts = radio_data.preset_stations()
        customs = self.db.radio_customs()
        self.custom_sids = {str(d.get("sid") or "") for d in customs
                            if d.get("sid")}
        for d in customs:
            sts.append(radio_data.Station.from_dict(d))
        for d in self.db.radio_favs():
            sts.append(radio_data.Station.from_dict(d))
        for r in self._api_raw:
            sts.append(radio_data.row_to_station(r))
        # channel-aware grouping (r43 item 3): 'Radio Paradise' +
        # its (flac)/(Mellow)/… API twins merge per channel
        merged = radio_data.merge_stations(sts)
        self._pool = [s.to_dict() for s in merged]
        # row dicts are regenerated on every rebuild: re-attach the
        # already-discovered homepage icons / probe flags so no
        # station re-probes its homepage per rebuild
        # (v1.1.0: _home_urls is shared with the homepage workers —
        # snapshot under self._lk, then work off the copy)
        with self._lk:
            known = dict(self._home_urls)
        if known:
            for row in self._pool:
                hp = normalize_logo_url(row.get("homepage", ""))
                urls = known.get(hp) if hp else None
                if urls is not None:
                    row["_home_probed"] = True
                    if urls:
                        row["logo_home_candidates"] = list(urls)
        self.fav_sids = {d.get("sid", "")
                         for d in self.db.radio_favs()}

    def _bootstrap(self) -> None:
        if self._boot:
            return
        self._boot = True
        self._ensure_key("top", "top", "", 300)
        self._ensure_key("codec:FLAC", "codec", "FLAC", 250)
        self._ensure_key("br:256", "highbr", "256", 250)
        self._ensure_key(
            f"cc:{self._local_cc}", "cc", self._local_cc, 250)

    def _ensure_filters_api(self) -> None:
        """region / genre / tab changes query the API too (r43)."""
        if self._tab in ("jp", "local"):
            self._ensure_key(
                f"cc:{self._local_cc}", "cc", self._local_cc, 250)
        if self._tab == "flac" or \
                self.comboQuality.currentText() == "FLAC Lossless":
            self._ensure_key("codec:FLAC", "codec", "FLAC", 250)
        if self.comboQuality.currentText() == "High 256k+":
            self._ensure_key("br:256", "highbr", "256", 250)
        region = self.comboRegion.currentData() or ""
        if region.startswith("cc:"):
            cc = region[3:]
            self._ensure_key(f"cc:{cc}", "cc", cc, 200)
        elif region:
            for cc in region.split(",")[:6]:
                self._ensure_key(f"cc:{cc}", "cc", cc, 100)
        genre = self.comboGenre.currentText()
        if genre != "All Genres":
            self._ensure_key(f"tag:{genre.lower()}", "tag",
                             genre.lower(), 200)

    def _ensure_key(self, key: str, kind: str, arg: str,
                    limit: int) -> None:
        # r-safety: _requested/_api_mem are touched by the UI thread
        # AND by every API worker — always under self._lk.
        with self._lk:
            if key in self._requested:
                return
            self._requested.add(key)
            cached = self._api_mem.get(key)
        if cached is None:
            cached = self.db.radio_api_get(key)
            if cached:
                with self._lk:
                    self._api_mem[key] = cached
        if cached is not None:
            self._api_add_rows(cached)
            return

        def work():
            # batch4: a worker exception used to strand _searching=True
            # (live search dead forever) and the key stayed in
            # _requested (that filter never retried).  try/finally +
            # discard-on-empty fixes both; r-safety adds an explicit
            # _gone check before every worker emit.
            try:
                if kind == "top":
                    rows = radio_api.rows_top(limit)
                elif kind == "cc":
                    rows = radio_api.rows_country(arg, limit)
                elif kind == "tag":
                    rows = radio_api.rows_tag(arg, limit)
                elif kind == "highbr":
                    rows = radio_api.rows_high_bitrate(int(arg or 256), limit)
                else:
                    rows = radio_api.rows_codec(arg, limit)
            except Exception:
                rows = []
            if rows:
                with self._lk:
                    self._api_mem[key] = rows
                self._db_cache_set(key, rows)
            else:
                with self._lk:
                    self._requested.discard(key)
            if self._gone:
                return
            try:
                self._api_ready.done.emit([key, rows])
            except RuntimeError:
                pass
        threading.Thread(target=work, daemon=True).start()

    def _db_cache_set(self, key: str, rows: list) -> None:
        """Worker-thread safe: separate short-lived sqlite
        connection (the UI connection cannot cross threads)."""
        import json
        import sqlite3
        import time
        # v1.1.0: con.close() in finally — an execute/commit error
        # used to leak the connection (FD) on every failed cache
        # write.
        con = None
        try:
            con = sqlite3.connect(self.db.path, timeout=30)
            con.execute(
                "INSERT OR REPLACE INTO radio_api(k,ts,data) "
                "VALUES(?,?,?)",
                (key, time.time(),
                 json.dumps(rows, ensure_ascii=False,
                            separators=(",", ":"))))
            con.commit()
        except Exception:
            pass
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass

    def _api_batch(self, payload: list) -> None:
        if self._gone:
            return
        rows = payload[1] or []
        gen = payload[2] if len(payload) > 2 else None
        if gen is not None:
            # r-safety: text searches carry a generation id — a
            # stale (superseded) search must not overwrite the view,
            # and _searching is cleared ONLY by the newest arrival.
            if gen != self._search_gen:
                return
            self._searching = False
        else:
            # region / genre / bootstrap result: must NOT touch the
            # text-search state at all (the old code cleared
            # _searching here — the bug this round fixes).
            pass
        self._api_add_rows(rows)

    def _api_add_rows(self, rows: list) -> None:
        added = False
        for r in rows:
            if not isinstance(r, dict):
                continue
            k = r.get("stationuuid") or \
                (r.get("url_resolved") or r.get("url") or "")
            if not k or k in self._api_seen:
                continue
            self._api_seen.add(k)
            self._api_raw.append(dict(r))
            added = True
        if len(self._api_raw) > 4000:
            del self._api_raw[:len(self._api_raw) - 4000]
        if added:
            self._rebuild_pool()
            self._reload_grid()

    def _visible(self) -> list[dict]:
        tab = self._tab
        region = self.comboRegion.currentData() or ""
        genre = self.comboGenre.currentText()
        quality = self.comboQuality.currentText()
        text = self.editSearch.text().strip().lower()
        pool = list(self._pool)
        if tab == "fav":
            pool = [p for p in pool if p.get("sid") in self.fav_sids]
        elif tab in ("jp", "local"):
            lcc = (self._local_cc or "JP").upper()
            pool = [p for p in pool
                    if (p.get("cc") or "").upper() == lcc
                    or (lcc == "JP" and p.get("category") == "jp")]
        elif tab == "flac":
            pool = [p for p in pool
                    if any(s.get("codec", "").upper() == "FLAC"
                           for s in p.get("streams", []))]
        if region:
            if region.startswith("cc:"):
                cc = region[3:]
                pool = [p for p in pool if p.get("cc") == cc]
            else:
                ccset = set(region.split(","))
                pool = [p for p in pool if p.get("cc") in ccset]
        if genre != "All Genres":
            g = genre.lower()
            pool = [p for p in pool
                    if g in (p.get("genres", "") + " " +
                             p.get("description", "")).lower()
                    or g == "chill" and "chill" in p.get(
                        "genres", "").lower()]
        if quality == "FLAC Lossless":
            pool = [p for p in pool
                    if any(s.get("codec", "").upper() == "FLAC"
                           for s in p.get("streams", []))]
        elif quality == "High 256k+":
            def hi(p):
                for s in p.get("streams", []):
                    if (s.get("codec", "").upper() == "FLAC"
                            or int(s.get("bitrate_kbps") or 0) >= 256):
                        return True
                return False
            pool = [p for p in pool if hi(p)]
        elif quality == "Standard":
            def std(p):
                for s in p.get("streams", []):
                    if (s.get("codec", "").upper() != "FLAC"
                            and 0 < int(s.get("bitrate_kbps")
                                        or 0) < 256):
                        return True
                return False
            pool = [p for p in pool if std(p)]
        if text:
            def _match_terms(p, terms):
                hay = " ".join((p.get("name", ""),
                                p.get("country", ""), p.get("cc", ""),
                                p.get("state", ""),
                                p.get("genres", ""),
                                p.get("description", ""),
                                p.get("homepage", ""))).lower()
                hay_norm = _norm_search_text(hay)
                for t in terms:
                    if t in hay:
                        continue
                    tn = _norm_search_text(t)
                    if not tn or tn not in hay_norm:
                        return False
                return True

            terms = text.split()
            matched = [p for p in pool if _match_terms(p, terms)]
            if not matched:
                core = radio_api._core_query(text)
                if core:
                    matched = [p for p in pool
                               if _match_terms(p, core.lower().split())]
            pool = matched
        for p in pool:
            stt = radio_data.Station.from_dict(p)
            p["badge"] = stt.quality_badge()
        pool.sort(key=lambda p: (0 if p.get("sid")
                                 in self.fav_sids else 1,
                                 p.get("name", "")))
        return pool

    def _reload_grid(self) -> None:
        self._ensure_filters_api()
        rows = self._visible()
        self.model.set_rows(rows, self.spec.cover)
        self.lblCount.setText(
            f"{len(rows)} stations • "
            f"{sum(len(p.get('streams', [])) for p in rows)} streams")
        self._start_logos(rows)
        self._update_empty_hint(rows)

    # ---------- favorite-only view (round 62, Phase 3) ----------
    _fav_only = False
    _empty = None

    def show_favorites_only(self) -> None:
        """Favorite → Internet Radio: the full page, locked to the
        favorites tab (same cards, hearts, inline detail, playback).
        Leaving to SOURCES→radio calls show_all() instead."""
        self._fav_only = True
        # re-read the DB: favorites registered/removed through any
        # other path (library restart, another view) must be current
        # the moment this view opens (round 62, phase 3).
        self.fav_sids = {d.get("sid", "")
                         for d in self.db.radio_favs()}
        if not self._pool:
            self._rebuild_pool()
        self._set_tab("fav")

    def show_all(self) -> None:
        self._fav_only = False
        if self._tab == "fav":
            self._set_tab("all")

    def _update_empty_hint(self, rows: list) -> None:
        """0 favorites → a clear Japanese guide in the grid centre
        (mirrors the library views' empty state)."""
        want = (not rows and (self._fav_only or self._tab == "fav"))
        if not want:
            if self._empty is not None:
                self._empty.hide()
            return
        if self._empty is None:
            self._empty = QLabel(
                "No favorite stations yet. "
                "Click the heart icon on a station card to add one.",
                self.grid)
            self._empty.setObjectName("lblRadioEmpty")
            self._empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._empty.setWordWrap(True)
            self._empty.setStyleSheet(
                "background: transparent; border: none;")
        fnt = QFont()
        fnt.setPixelSize(max(10, self.spec.font_lg))
        self._empty.setFont(fnt)
        self._empty.setGeometry(QRect(24, self.grid.height() // 2 - 40,
                                     max(200, self.grid.width() - 48),
                                     80))
        self._empty.raise_()
        self._empty.show()

    def _set_tab(self, key: str) -> None:
        if key == "local":
            key = "jp"
        self._tab = key
        for k, b in self.tabs.items():
            b.setChecked(k == key)
        self._reload_grid()

    def _filter_debounced(self, _text: str) -> None:
        # r-safety: reuse the ONE timer built in __init__ — the old
        # code created a fresh QTimer per keystroke.
        self._debounce_timer.stop()
        self._debounce_timer.start(500)

    def _do_filter(self) -> None:
        self._reload_grid()
        text = self.editSearch.text().strip()
        if len(text) < 2:
            return
        # r-safety: an incrementing generation id — results of an
        # older search are dropped in _api_batch, never re-painted.
        gen = self._search_gen + 1
        self._search_gen = gen
        self._searching = True
        # r5B-2: honour the selected country when there is one, else
        # keep the JP tab scoped to JP; broad search trims rows.
        region = self.comboRegion.currentData() or ""
        if region.startswith("cc:"):
            cc = region[3:]
        elif self._tab in ("jp", "local"):
            cc = self._local_cc
        else:
            cc = ""

        def work():
            try:
                rows = radio_api.search_stations_broad(
                    text, limit=100, cc=cc)
            except Exception:
                rows = []
            if self._gone:
                return
            try:
                self._api_ready.done.emit(
                    ["txt:" + text, rows, gen])
            except RuntimeError:
                pass
        threading.Thread(target=work, daemon=True).start()

    # ---------- logos (async, candidates + fallback, r43) ----------
    # r-safety: urllib inside the pool (max_workers = 4) → the
    # in-flight cap matches the pool size exactly.
    MAX_INFLIGHT = 6

    def _visible_sids(self) -> list[str]:
        """sids of the rows currently inside the grid viewport —
        best effort (empty before the first layout / offscreen)."""
        out: list[str] = []
        try:
            vp = self.grid.viewport().rect()
            for i in range(self.model.rowCount()):
                idx = self.model.index(i, 0)
                if self.grid.visualRect(idx).intersects(vp):
                    sid = self.model.row_dict(i).get("sid", "")
                    if sid:
                        out.append(sid)
        except RuntimeError:
            pass
        return out

    def _hq_upgrade_possible(self, row: dict) -> bool:
        """True when this station still has something worth trying:
        untried station-declared / homepage candidate URLs left, or
        a homepage probe not run yet (r5B-2 low-res placeholder
        upgrade).  External domain fallbacks are deliberately NOT
        counted — an already-resolved station must never be pushed
        back into the google/duckduckgo chain."""
        tried = self._logo_tried.get(row.get("sid", ""), [])
        if any(u not in tried
               for u in logo_candidates(row, include_external=False)):
            return True
        return (bool(_home_url_for_row(row))
                or bool((row.get("name") or "").strip())) and not row.get(
                    "_home_probed")

    def _start_logos(self, rows: list[dict]) -> None:
        if self._gone:
            return
        # r5B-2: no 200-row cap — rows visible in the viewport go
        # first, then everything else in pool order.
        vis = set(self._visible_sids())
        ordered = sorted(rows,
                         key=lambda p: 0
                         if p.get("sid", "") in vis else 1)
        for p in ordered:
            sid = p.get("sid", "")
            if not sid:
                continue
            pm = logo_pixmap(p, self.spec.cover - 20)
            if pm:
                self.model.set_logo(sid, pm)
                # r5B-2: a cached 32..95 px icon is a placeholder —
                # keep the candidate chain running for an HQ
                # upgrade while something untried remains.
                if logo_cached_side(p.get("logo_resolved", "")) \
                        >= LOGO_HQ_SIDE:
                    continue
                if not self._hq_upgrade_possible(p):
                    continue
                if sid not in self._logo_q:
                    self._logo_q.append(sid)
                continue
            if not logo_candidates(p):
                continue
            if sid in self._logo_q:
                continue
            # r5B-2: a previously-tried station may still have
            # untried candidates (or an unprobed homepage) — only
            # block when there is genuinely nothing left to try.
            if sid in self._logo_tried \
                    and not self._hq_upgrade_possible(p):
                continue
            self._logo_q.append(sid)
        self._pump_logos()

    def _find_row(self, sid: str) -> dict | None:
        for p in self._pool:
            if p.get("sid") == sid:
                return p
        return None

    def _pump_logos(self) -> None:
        if self._gone or self._logos_paused:
            return
        while self._inflight < self.MAX_INFLIGHT \
                and self._logo_q:
            sid = self._logo_q.pop(0)
            row = self._find_row(sid)
            if row is None:
                continue
            tried = self._logo_tried.setdefault(sid, [])
            # station-declared icons + already-discovered homepage
            # icons only — the domain fallbacks wait for the probe
            cand = [u for u in logo_candidates(row,
                                              include_external=False)
                    if u not in tried]
            while cand and not _http_url_ok(cand[0]):
                tried.append(cand.pop(0))   # scheme guard: never get
            if not cand:
                if self._start_home_probe(sid, row):
                    continue     # probe result re-queues this station
                cand = [u for u in logo_candidates(row)
                        if u not in tried]
                while cand and not _http_url_ok(cand[0]):
                    tried.append(cand.pop(0))
                if not cand:
                    continue   # all candidates failed
            url = cand[0]
            tried.append(url)
            if self._net is not None:
                # unit-test seam: an injected fake transport, fully
                # synchronous (no pool, no network, no Qt).
                ok = False
                try:
                    ok = bool(self._net.get(_ReqShim(url)))
                except Exception:
                    ok = False
                self._logo_result(sid, url, ok)
                continue
            self._inflight += 1
            if not self._submit_job(self._worker, sid, url):
                self._inflight -= 1
                self._logo_q.append(sid)
                break

    def _start_home_probe(self, sid: str, row: dict) -> bool:
        """No station-declared HQ icon worked: parse the station's own
        homepage ONCE for manifest icons / apple-touch-icon / sized icons
        / og:image, and fall back to TuneIn 600x600 square official logo.
        Returns True when a probe was started (it re-queues the station);
        False means 'continue with the external fallbacks'."""
        if row.get("_home_probed"):
            return False
        hp = _home_url_for_row(row)
        name = (row.get("name") or "").strip()
        if not (hp and _http_url_ok(hp)) and not name:
            return False
        row["_home_probed"] = True
        cache_key = hp or f"name:{name.lower()}"
        with self._lk:
            cached = self._home_urls.get(cache_key)
        if cached is not None:
            if cached:
                row["logo_home_candidates"] = list(cached)
            return False        # fall through to external fallbacks
        self._inflight += 1
        if not self._submit_job(
                self._homepage_worker, sid, hp, name, cache_key):
            self._inflight -= 1
            return False
        return True

    def _fetch_manifest_icons(self, manifest_url: str) -> list[str]:
        if not _http_url_ok(manifest_url):
            return []
        req = urllib.request.Request(
            manifest_url,
            headers={"User-Agent": BROWSER_UA,
                     "Accept": "application/manifest+json,"
                               "application/json,*/*"})
        buf = bytearray()
        try:
            with _url_open(req, HOME_TIMEOUT_S) as r:
                while True:
                    chunk = r.read(LOGO_CHUNK)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if len(buf) > MANIFEST_MAX_BYTES:
                        break
        except Exception:
            return []
        if not buf:
            return []
        return manifest_icon_links(
            bytes(buf).decode("utf-8", "replace"), manifest_url)

    # ---- worker thread (never touches QPixmap/widgets) -----------
    def _fetch_home_html(self, url: str) -> str | None:
        """Light HTML peek for the homepage-icon fallback: http(s)
        only, HOME_TIMEOUT_S, hard 256 KiB cap, text/html only —
        non-HTML hosts (stream URLs posing as homepages) return
        before any body is read."""
        if not _http_url_ok(url):
            return None
        req = urllib.request.Request(
            url, headers={"User-Agent": BROWSER_UA,
                          "Accept": "text/html,"
                                    "application/xhtml+xml"})
        buf = bytearray()
        try:
            with _url_open(req, HOME_TIMEOUT_S) as r:
                ctype = (r.headers.get_content_type()
                         or "").lower()
                if ctype and "html" not in ctype \
                        and "text" not in ctype:
                    return None
                while True:
                    chunk = r.read(LOGO_CHUNK)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if len(buf) > HOME_HTML_MAX_BYTES:
                        break   # icon tags live in <head>
        except Exception:
            return None
        if not buf:
            return None
        enc = "utf-8"
        m = re.search(rb"charset=[\"']?([\w-]+)", bytes(buf[:2048]),
                      re.I)
        if m:
            enc = m.group(1).decode("ascii", "replace")
        try:
            text = bytes(buf).decode(enc, "replace")
        except LookupError:
            text = bytes(buf).decode("utf-8", "replace")
        cut = text.lower().find("</head>")
        if cut > 0:
            text = text[:cut]
        return text

    def _homepage_worker(self, sid: str, url: str,
                         station_name: str = "",
                         cache_key: str = "") -> None:
        if self._gone:
            return
        if self._logos_paused:
            try:
                self._home_ready.done.emit(sid, None)
            except RuntimeError:
                pass
            return
        urls: list = []
        try:
            if url and _http_url_ok(url):
                html_text = self._fetch_home_html(url)
                if self._gone:
                    return
                if self._logos_paused:
                    try:
                        self._home_ready.done.emit(sid, None)
                    except RuntimeError:
                        pass
                    return
                if html_text:
                    m_url = homepage_manifest_url(html_text, url)
                    if m_url:
                        for u in self._fetch_manifest_icons(m_url):
                            if u not in urls:
                                urls.append(u)
                    for u in homepage_icon_links(html_text, url):
                        if u not in urls:
                            urls.append(u)
            if self._gone:
                return
            if self._logos_paused:
                try:
                    self._home_ready.done.emit(sid, None)
                except RuntimeError:
                    pass
                return
            if station_name:
                ti_logo = radio_api.find_tunein_logo(station_name)
                if ti_logo and ti_logo not in urls:
                    # TuneIn 600x600 square official logo is crisp and
                    # fits the 1:1 card — place right after station-own
                    # manifest/apple-touch icons (or first if none found).
                    urls.append(ti_logo)
        except Exception:
            pass
        key = cache_key or url or f"name:{station_name.lower()}"
        with self._lk:
            self._home_urls[key] = urls
        if self._gone:
            return
        try:
            self._home_ready.done.emit(sid, urls)
        except RuntimeError:
            pass

    # ---- GUI thread: one homepage-probe result ------------------
    def _home_result(self, sid: str, urls) -> None:
        if self._gone:
            return
        self._inflight = max(0, self._inflight - 1)
        row = self._find_row(sid)
        if row is None:
            return
        if urls is None:
            row["_home_probed"] = False
            if sid not in self._logo_q:
                self._logo_q.insert(0, sid)
            self._pump_logos()
            return
        if urls:
            row["logo_home_candidates"] = list(urls)
        if sid not in self._logo_q:
            self._logo_q.append(sid)
        self._pump_logos()

    # ---- worker thread (never touches QPixmap/widgets) -----------
    def _fetch_logo_bytes(self, url: str) -> bytes | None:
        """http(s) scheme, 8 s timeout, ≤1.5 MiB chunked read, no
        SVG (Content-Type, .svg URL, or <svg bytes).  Every error
        (TLS / timeout / refused / OSError / HTTP status) → None."""
        if not _http_url_ok(url):
            return None
        if url.lower().split("?")[0].endswith(".svg"):
            return None
        req = urllib.request.Request(
            url, headers={"User-Agent": BROWSER_UA,
                          "Accept": "image/*"})
        try:
            with _url_open(req, LOGO_TIMEOUT_S) as r:
                ctype = (r.headers.get_content_type()
                         or "").lower()
                if "svg" in ctype:
                    return None
                buf = bytearray()
                while True:
                    chunk = r.read(LOGO_CHUNK)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if len(buf) > LOGO_MAX_BYTES:
                        # memory guard: abort + discard (audio
                        # stream URLs masquerading as favicons are
                        # the real-world cause)
                        return None
        except Exception:
            return None
        if not buf or _svg_like(buf):
            return None
        return bytes(buf)

    def _cache_logo_image(self, url: str, data: bytes) -> bool:
        """Validate as raster, downscale >256 px images, store as
        PNG via .tmp → os.replace.  Worker-safe: QImage only (a
        QPixmap may only be created on the GUI thread)."""
        if not valid_image(data):
            return False
        from PySide6.QtGui import QImage
        img = QImage()
        if not img.loadFromData(data) or img.isNull():
            return False
        if max(img.width(), img.height()) < LOGO_MIN_SIDE:
            # 1x1 trackers / 16px generic tiles: never cached, the
            # caller falls through to the next candidate (task:
            # quality gate before the cache)
            return False
        if max(img.width(), img.height()) > LOGO_MAX_SIDE:
            img = img.scaled(
                LOGO_MAX_SIDE, LOGO_MAX_SIDE,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation)
        f = _logo_file(url)
        tmp = f"{f}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            # runtime format tag must be a str (the .pyi stubs
            # claim bytes, but PySide6 rejects bytes at runtime)
            if not img.save(tmp, "PNG"):
                return False
            os.replace(tmp, f)
        except OSError:
            try:
                os.remove(tmp)
            except OSError:
                pass
            return False
        return True

    def _worker(self, sid: str, url: str) -> None:
        if self._gone:
            return
        if self._logos_paused:
            try:
                self._logo_ready.result.emit(sid, url, None)
            except RuntimeError:
                pass
            return
        ok = False
        try:
            data = self._fetch_logo_bytes(url)
            if data:
                ok = self._cache_logo_image(url, data)
        except Exception:
            ok = False
        if self._gone:
            return
        try:
            self._logo_ready.result.emit(sid, url, ok)
        except RuntimeError:
            pass

    # ---- GUI thread: apply one result / fall back to next ------
    def _logo_result(self, sid: str, url: str, ok) -> None:
        if self._gone:
            return
        self._inflight = max(0, self._inflight - 1)
        if ok is None:
            tried = self._logo_tried.get(sid)
            if tried and url in tried:
                tried.remove(url)
            if sid and sid not in self._logo_q:
                self._logo_q.insert(0, sid)
            self._pump_logos()
            return
        if ok:
            row = self._find_row(sid)
            if row is not None:
                # r5B-2: never downgrade — keep the existing HQ
                # logo when the new candidate is smaller.
                new_side = logo_cached_side(url)
                old_url = row.get("logo_resolved", "")
                old_side = logo_cached_side(old_url) if old_url else 0
                if not (old_side >= LOGO_HQ_SIDE
                        and new_side < old_side):
                    row["logo_resolved"] = url
                    pm = logo_pixmap(row, self.spec.cover - 20)
                    if pm:
                        self.model.set_logo(sid, pm)
                    if sid == self._shown_sid \
                            and self.inline.isVisible():
                        self.show_station(row)
                if self._net is None \
                        and 0 < new_side < LOGO_HQ_SIDE \
                        and self._hq_upgrade_possible(row) \
                        and sid not in self._logo_q:
                    # production async path: still a low-res
                    # placeholder — keep probing the REMAINING
                    # candidates for an HQ upgrade (never re-run
                    # the exhausted chain / external fallbacks for
                    # an already-resolved station; the _net test
                    # seam stays single-shot).
                    self._logo_q.append(sid)
        else:
            # next candidate for this station (r43 fallback chain)
            if sid:
                self._logo_q.append(sid)
        self._pump_logos()

    def _shown_dict(self):
        return self._find_row(self._shown_sid)

    # ---------- selection / inline ----------
    def _repaint_rows(self, *rows) -> None:
        vp = self.grid.viewport()
        for r in rows:
            if 0 <= r < self.model.rowCount():
                vp.update(self.grid.visualRect(self.model.index(r, 0)))

    def _play_hit(self, idx, vp_pos) -> bool:
        """True when vp_pos is inside the card's bottom-right play mark."""
        if not idx.isValid():
            return False
        sp = getattr(self.grid.itemDelegate(), "spec", None) or self.spec
        cx, cy, diam = StationCardDelegate.mark_geo(
            self.grid.visualRect(idx), sp)
        dx = vp_pos.x() - cx
        dy = vp_pos.y() - cy
        r = diam / 2.0 + 2.0
        return dx * dx + dy * dy <= r * r

    def _is_custom_station(self, st_dict: dict | None) -> bool:
        if not isinstance(st_dict, dict):
            return False
        sid = str(st_dict.get("sid") or "")
        return bool(
            sid in self.custom_sids
            or sid.startswith("custom-")
            or st_dict.get("category") == "custom"
        )

    def _grid_menu(self, pos: QPoint) -> None:
        idx = self.grid.indexAt(pos)
        if not idx.isValid() or not self.grid.visualRect(idx).contains(pos):
            return
        st = self.model.row_dict(idx.row())
        if not self._is_custom_station(st):
            return
        menu = QMenu(self)
        act_del = menu.addAction("Delete Custom Station")
        act_del.triggered.connect(
            lambda _=False, s=dict(st): self._delete_custom_station(s))
        menu.exec(self.grid.mapToGlobal(pos))

    def _delete_shown_custom(self) -> None:
        st = self._shown_dict()
        if st and self._is_custom_station(st):
            self._delete_custom_station(st)

    def _delete_custom_station(self, st_dict: dict) -> None:
        sid = str(st_dict.get("sid") or "")
        if not sid:
            return
        name = str(st_dict.get("name") or sid)
        self.db.remove_radio_custom(sid)
        self.custom_sids.discard(sid)
        if sid in self.fav_sids:
            self.db.remove_radio_fav(sid)
            self.fav_sids.discard(sid)
        if self._shown_sid == sid:
            self.close_inline()
        self._rebuild_pool()
        self._reload_grid()
        self.stationNotice.emit(f"Deleted custom station: {name}")

    def eventFilter(self, obj, ev):  # noqa: N802
        from PySide6.QtCore import QEvent
        from PySide6.QtGui import QCursor
        if obj is self.grid.viewport():
            if ev.type() in (QEvent.Type.MouseButtonPress,
                             QEvent.Type.MouseMove,
                             QEvent.Type.HoverMove,
                             QEvent.Type.HoverEnter):
                self._last_mouse = ev.position().toPoint()
                pos = self._last_mouse
                hi = self.grid.indexAt(pos)
                new_row = hi.row() if (
                    hi.isValid() and self.grid.visualRect(hi).contains(pos)
                ) else -1
                if new_row != self.hover_row:
                    old = self.hover_row
                    self.hover_row = new_row
                    self._repaint_rows(old, new_row)
                hot = False
                if hi.isValid():
                    st = self.model.row_dict(hi.row())
                    fav = st.get("sid", "") in self.fav_sids
                    heart_shown = fav or self.hover_row == hi.row()
                    hot = (
                        (heart_shown and self._heart_hit(hi, pos))
                        or self._play_hit(hi, pos)
                    )
                if hot != getattr(self, "_fav_hot", False):
                    self._fav_hot = hot
                    if hot:
                        self.grid.viewport().setCursor(
                            QCursor(Qt.CursorShape.PointingHandCursor))
                    else:
                        self.grid.viewport().unsetCursor()
            elif ev.type() in (QEvent.Type.Leave, QEvent.Type.HoverLeave):
                if self.hover_row != -1:
                    old = self.hover_row
                    self.hover_row = -1
                    self._repaint_rows(old)
                if getattr(self, "_fav_hot", False):
                    self._fav_hot = False
                    self.grid.viewport().unsetCursor()
            if ev.type() == QEvent.Type.MouseButtonPress \
                    and ev.button() == Qt.MouseButton.LeftButton:
                pos = ev.position().toPoint()
                idx = self.grid.indexAt(pos)
                if idx.isValid():
                    st = self.model.row_dict(idx.row())
                    fav = st.get("sid", "") in self.fav_sids
                    heart_shown = fav or self.hover_row == idx.row()
                    if heart_shown and self._heart_hit(idx, pos):
                        self._toggle_fav(st)
                        return True
                    if self._play_hit(idx, pos):
                        self.grid.setCurrentIndex(idx)
                        self.show_station(st)
                        streams = st.get("streams") or []
                        if streams:
                            self._play(st, streams[0])
                        return True
                # v1.5.2: clicking blank grid area outside any card closes
                # the inline station panel (matching Albums view behavior).
                on_card = (idx.isValid()
                           and self.grid.visualRect(idx).contains(pos))
                if not on_card and self.inline.isVisible():
                    self.close_inline()
        return super().eventFilter(obj, ev)

    def close_inline(self) -> None:
        """Close the inline station panel and clear grid selection."""
        self.inline.setVisible(False)
        self._shown_sid = ""
        self.grid.clearSelection()

    def _style_inline_close(self, spec) -> None:
        btn = getattr(self, "btnInlineClose", None)
        if btn is None:
            return
        btn_sz = max(26, int(spec.font * 2.1))
        fpx = max(15, int(spec.font * 1.25))
        btn.setFixedSize(btn_sz, btn_sz)
        btn.setStyleSheet(
            "QPushButton {"
            "  background: #242830; color: #C5CBD6;"
            "  border: 1px solid #3A404D; border-radius: 5px;"
            f"  padding: 0px; margin: 0px; font-size: {fpx}px;"
            "  font-weight: 600;"
            "}"
            "QPushButton:hover {"
            "  background: #333946; color: #FFFFFF;"
            "  border: 1px solid #D4A359;"
            "}")

    def _heart_hit(self, idx, vp_pos) -> bool:
        # visualRect and viewport mouse coords share one system; read the
        # active delegate's spec so painted heart and hit box stay 1:1.
        rect = self.grid.visualRect(idx)
        sp = getattr(self.grid.itemDelegate(), "spec", None) or self.spec
        rx, ry, rs = StationCardDelegate.heart_geo(rect, sp)
        m = 4.0
        return (rx - m <= vp_pos.x() <= rx + rs + m
                and ry - m <= vp_pos.y() <= ry + rs + m)

    def _toggle_fav(self, st_dict: dict) -> None:
        sid = st_dict.get("sid", "")
        if not sid:
            return
        if sid in self.fav_sids:
            self.db.remove_radio_fav(sid)
            self.fav_sids.discard(sid)
        else:
            self.db.add_radio_fav(sid, st_dict)
            self.fav_sids.add(sid)
        self._reload_grid()
        if self._shown_sid == sid:
            self.show_station(st_dict)

    def _selected(self, idx) -> None:
        if not idx.isValid():
            return
        self.show_station(self.model.row_dict(idx.row()))

    def show_station(self, st_dict: dict) -> None:
        self._shown_sid = st_dict.get("sid", "")
        px = self.inlineArt.width()
        pm = logo_pixmap(st_dict, px)
        if pm is None:
            pm = station_placeholder(st_dict.get("name", ""), px)
        self.inlineArt.setPixmap(pm)
        self.inlineTitle.setText(st_dict.get("name", ""))
        self.inlineSub.setText(
            f"{st_dict.get('country') or st_dict.get('cc', '')}"
            f"  •  {st_dict.get('genres', 'radio')}")
        self.inlineDesc.setText(st_dict.get("description", ""))
        urls = {str(s.get("url") or "") for s in st_dict.get("streams", [])}
        playing_here = bool(self._playing_url and self._playing_url in urls)
        self.lblNow.setText(
            self._now_text if (playing_here and self._now_text)
            else f"({st_dict.get('name', '')})")
        self.table.set_station(st_dict, self._play)
        self.table.set_playing(self._playing_url)
        self.btnDeleteCustom.setVisible(self._is_custom_station(st_dict))
        self.inline.setVisible(True)

    def _find_model_index(self, sid: str = "", url: str = ""):
        for r in range(self.model.rowCount()):
            d = self.model.row_dict(r)
            if sid and d.get("sid") == sid:
                return self.model.index(r, 0), d
            if url and any((s.get("url") or "") == url
                           for s in (d.get("streams") or [])):
                return self.model.index(r, 0), d
        return None, None

    def select_and_show_station(self, sid: str = "", url: str = "",
                                fallback: dict | None = None) -> bool:
        """Select the matching station card in the grid, scroll it into
        view, and open its inline detail panel (resetting active filters
        if the station is currently filtered out)."""
        if not self._pool:
            self._rebuild_pool()
            self._reload_grid()
        idx, row = self._find_model_index(sid, url)
        if idx is None:
            # Clear active tab/combos/search filters and retry
            changed = False
            if self._tab != "all":
                self._tab = "all"
                for k, b in self.tabs.items():
                    b.setChecked(k == "all")
                changed = True
            for cb in (self.comboRegion, self.comboGenre, self.comboQuality):
                if cb.currentIndex() != 0:
                    cb.blockSignals(True)
                    cb.setCurrentIndex(0)
                    cb.blockSignals(False)
                    changed = True
            if self.editSearch.text().strip():
                self.editSearch.blockSignals(True)
                self.editSearch.clear()
                self.editSearch.blockSignals(False)
                changed = True
            if changed:
                self._reload_grid()
                idx, row = self._find_model_index(sid, url)
        if idx is not None and row is not None:
            self.grid.setCurrentIndex(idx)
            self.grid.scrollTo(
                idx, QAbstractItemView.ScrollHint.PositionAtCenter)
            self.show_station(row)
            return True
        if fallback:
            self.show_station(dict(fallback))
            return True
        return False

    def _play(self, st_dict: dict, stream: dict) -> None:
        if not st_dict or not stream:
            return
        self.stationPlayRequested.emit(st_dict, stream)

    def _table_dbl(self, row: int, _col: int) -> None:
        it = self.table.item(row, 1)
        if it is None:
            return
        st = self._shown_dict()
        self._play(st or {}, it.data(Qt.ItemDataRole.UserRole)
                   or {})

    # ---------- playback status feed ----------
    def set_playing_stream(self, url: str) -> None:
        self._playing_url = url or ""
        self.table.set_playing(self._playing_url)
        self.grid.viewport().update()

    def set_now_playing(self, text: str) -> None:
        self._now_text = text or ""
        if self._shown_sid:
            shown = self._shown_dict()
            if shown and self._playing_url in [
                    s.get("url") for s in shown.get("streams", [])]:
                self.lblNow.setText(
                    self._now_text or f"({shown.get('name','')})")

    # ---------- add custom ----------
    def _add_url(self) -> None:
        dlg = AddStationDialog(self)
        try:
            accepted = dlg.exec() == QDialog.DialogCode.Accepted
        finally:
            inputs.reset_button_hover(self.btnAdd)
        if not accepted:
            return
        url = dlg.url.text().strip()
        name = dlg.name.text().strip()
        if not url or not name:
            return
        sid = "custom-" + hashlib.sha1(url.encode()).hexdigest()[:12]
        st = radio_data.Station(
            sid=sid, name=name,
            country=dlg.country.text().strip(),
            cc=dlg.country.text().strip()[:2].upper(),
            genres=dlg.genre.text().strip(),
            description="User-added station.",
            logo_url=dlg.logo.text().strip(),
            category="custom",
            streams=[radio_data.RadioStream(
                label="Stream", url=url,
                codec=("HLS" if ".m3u8" in url.lower() else ""))])
        self.db.add_radio_custom(sid, st.to_dict())
        # the new card must be immediately visible
        self.editSearch.clear()
        self.refresh()
        self._play(st.to_dict(),
                   st.streams[0].to_dict())

    # ---------- scale ----------
    def apply_spec(self, spec) -> None:
        self.spec = spec
        self.delegate = StationCardDelegate(spec, self)
        self.grid.setItemDelegate(self.delegate)
        art_px = int(spec.cover * 0.62)
        self.inlineArt.setFixedSize(art_px, art_px)
        self._style_inline_close(spec)
        self.table.apply_spec(spec)
        self.table.setMinimumWidth(
            int(spec.font * (2.2 + 12 + 4.5 + 7.6 + 4.6 + 7.0)) + 8)
        # v1.6.2: Never trigger lazy radio bootstrap at startup when
        # apply_scale(first=True) runs before the user opens Internet Radio.
        if getattr(self, "_boot", False) or getattr(self, "_pool", None):
            self.refresh()
        if self._empty is not None and self._empty.isVisible():
            self._empty.setGeometry(QRect(24, self.grid.height() // 2
                                         - 40,
                                         max(200, self.grid.width() - 48),
                                         80))
