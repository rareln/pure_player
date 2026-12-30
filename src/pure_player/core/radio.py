"""Radio Browser API client (FLAC-first search, favourites stored in DB).

Radio Browser endpoints rotate; measured approach = query the
directory server list then pick any reachable mirror.
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from pure_player import __version__
from pure_player.core.models import RadioStation

DIR_SERVERS = [
    "https://all.api.radio-browser.info",
    "https://de1.api.radio-browser.info",
    "https://fi1.api.radio-browser.info",
    "https://nl1.api.radio-browser.info",
]

TUNEIN_SEARCH_URL = "https://opml.radiotime.com/Search.ashx"


def _get(url: str, timeout: float = 8.0,
         max_bytes: int = 4 * 1024 * 1024) -> dict | list:
    if not str(url or "").lower().startswith(("http://", "https://")):
        raise ValueError(f"unsupported URL scheme: {url!r}")
    req = urllib.request.Request(
        url, headers={"User-Agent": f"pure-player/{__version__}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(max_bytes).decode("utf-8", "replace"))


def _get_text(url: str, timeout: float = 8.0,
              max_bytes: int = 524_288) -> str:
    """Single HTTP text entry point for secondary directory lookups
    (TuneIn OPML / stream playlist resolution). Stubbed in tests/conftest
    so the test suite stays 100% offline."""
    if not str(url or "").lower().startswith(("http://", "https://")):
        raise ValueError(f"unsupported URL scheme: {url!r}")
    req = urllib.request.Request(
        url, headers={"User-Agent": f"Mozilla/5.0 pure-player/{__version__}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(max_bytes).decode("utf-8", "replace")


# batch4: server() used to re-query (or fall back to DIR_SERVERS[0])
# on EVERY call — if the chosen mirror went down mid-session every
# search silently failed forever.  Cache the working base with a TTL
# and probe the other directory mirrors before giving up.
_server_cache = {"url": "", "ts": 0.0}
_SERVER_TTL = 900.0
# r-safety: server() runs from several worker threads at once
# (bootstrap + region/search workers) — the cache dict is only ever
# read/written under this lock.
_server_lock = threading.Lock()


def server_reset() -> None:
    with _server_lock:
        _server_cache["url"] = ""


def server(force: bool = False) -> str:
    now = time.monotonic()
    with _server_lock:
        cached = _server_cache["url"]
        if (not force and cached
                and now - _server_cache["ts"] < _SERVER_TTL):
            return cached
    try:
        for s in _get(DIR_SERVERS[0] + "/json/servers", 4.0):
            url = (s.get("url") or "").rstrip("/")
            if url.startswith("http"):
                with _server_lock:
                    _server_cache.update({"url": url, "ts": now})
                return url
    except Exception:
        pass
    for alt in DIR_SERVERS[1:]:
        try:
            js = _get(alt + "/json/statistics", 3.0)
            if isinstance(js, dict):
                with _server_lock:
                    _server_cache.update({"url": alt, "ts": now})
                return alt
        except Exception:
            continue
    # everything unreachable: return the primary (callers fail soft)
    return DIR_SERVERS[0]


def _api_get(path_qs: str, timeout: float = 12.0):
    """One API call with a single transparent mirror retry."""
    try:
        return _get(f"{server()}/json/stations/{path_qs}",
                    timeout=timeout)
    except Exception:
        return _get(f"{server(force=True)}/json/stations/"
                    f"{path_qs}", timeout=timeout)



def search(name: str = "", flac_only: bool = False,
           limit: int = 40, cc: str = "", codec: str = "",
           tag: str = "") -> list[RadioStation]:
    """Round 42: name optional; supports country-code / codec / tag
    filters for the region-genre browser.  Raw dict rows are kept in
    .tags-extended form via `search_rows` for grouping."""
    q = {"name": name, "limit": str(limit), "hidebroken": "true",
         "order": "clickcount", "reverse": "true"}
    if flac_only:
        q["codec"] = "FLAC"
    if cc:
        q["countrycode"] = cc.upper()
    if codec:
        q["codec"] = codec.upper()
    if tag:
        q["tag"] = tag
    qs = "&".join(f"{k}={urllib.parse.quote_plus(v)}"
                  for k, v in q.items())
    try:
        data = _api_get(f"search?{qs}", timeout=8.0)
    except Exception:
        return []
    if not isinstance(data, list):
        # batch4: an error object (rate limit / busy mirror) is a
        # dict — iterating it yields KEYS, and .get on a str crashed.
        return []
    out = []
    for st in data:
        if not isinstance(st, dict):
            continue
        url = st.get("url_resolved") or st.get("url") or ""
        if not url:
            continue
        out.append(RadioStation(
            name=st.get("name", "").strip(), url=url,
            codec=st.get("codec", "").upper(),
            bitrate=int(st.get("bitrate") or 0),
            station_id=str(st.get("stationuuid", "")),
            tags=st.get("tags", "")))
    return out


def search_rows(name: str = "", limit: int = 100, cc: str = "",
                codec: str = "", tag: str = "") -> list[dict]:
    """Raw API rows (favicon/homepage/country included) — the UI
    merges quality variants into stations via radio_data.merge (r42)."""
    q = {"name": name, "limit": str(limit), "hidebroken": "true",
         "order": "clickcount", "reverse": "true"}
    if cc:
        q["countrycode"] = cc.upper()
    if codec:
        q["codec"] = codec.upper()
    if tag:
        q["tag"] = tag
    qs = "&".join(f"{k}={urllib.parse.quote_plus(v)}"
                  for k, v in q.items() if v)
    try:
        data = _api_get(f"search?{qs}", timeout=8.0)
    except Exception:
        return []
    if not isinstance(data, list):
        # batch4: never iterate a dict error body (keys have no .get)
        return []
    return [r for r in data
            if isinstance(r, dict)
            and (r.get("url_resolved") or r.get("url"))]


_SEARCH_STOPWORDS = {
    "radio", "fm", "am", "station", "stream", "online", "live", "web",
    "net", "hd", "hq", "music", "channel",
    # country / city hints users often type alongside station names
    "japan", "brazil", "brasil", "usa", "uk", "france", "germany",
    "italy", "spain", "canada", "switzerland", "australia", "sapporo",
    "tokyo", "osaka", "london", "paris", "berlin", "sao", "paulo",
}


def _core_query(query: str) -> str:
    """Strip generic radio / location words when an exact search misses
    (e.g. 'Love Classics Radio Brazil' -> 'Love Classics')."""
    toks = [t for t in re.split(r"[\s\-_/]+", query.strip()) if t]
    core = [t for t in toks if t.lower() not in _SEARCH_STOPWORDS]
    if core and len(core) < len(toks):
        return " ".join(core)
    return ""


def upgrade_tunein_logo(url: str) -> str:
    """Upgrade TuneIn 145x145 'logoq' thumbnails to 600x600 'logog'."""
    if not url:
        return ""
    u = url.strip()
    if u.startswith("http://cdn-profiles.tunein.com/"):
        u = "https://" + u[len("http://"):]
    if "cdn-profiles.tunein.com/" in u and "/images/logoq." in u:
        u = u.replace("/images/logoq.", "/images/logog.")
    return u


def resolve_tunein_stream(tune_url: str, timeout: float = 4.0) -> str:
    """Resolve a TuneIn Tune.ashx URL (and .pls/.m3u playlists) to a
    direct playable http(s) stream URL."""
    if not tune_url or not tune_url.lower().startswith(("http://", "https://")):
        return ""
    try:
        body = _get_text(tune_url, timeout=timeout, max_bytes=32768)
    except Exception:
        return ""
    if not body:
        return ""
    candidates: list[str] = []
    for line in body.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.lower().startswith(("http://", "https://")):
            candidates.append(s)
    for u in candidates:
        low = u.lower().split("?")[0]
        if low.endswith((".pls", ".m3u", ".m3u8")) and not low.endswith(".m3u8"):
            try:
                pl = _get_text(u, timeout=timeout, max_bytes=32768)
                for pl_line in pl.splitlines():
                    ps = pl_line.strip()
                    if ps.lower().startswith("file") and "=" in ps:
                        ps = ps.split("=", 1)[1].strip()
                    if ps.lower().startswith(("http://", "https://")):
                        return ps
            except Exception:
                continue
        else:
            return u
    return candidates[0] if candidates else ""


def _parse_tunein_stations(xml_text: str) -> list[dict]:
    """Parse TuneIn OPML XML keeping ONLY real radio stations (guide_id
    starting with 's' or item='station'; podcasts 'p...' are excluded)."""
    if not xml_text or "<opml" not in xml_text.lower():
        return []
    try:
        root = ET.fromstring(xml_text)
    except Exception:
        return []
    out: list[dict] = []
    for o in root.findall(".//outline[@type='audio']"):
        item = (o.attrib.get("item") or "").lower()
        gid = (o.attrib.get("guide_id") or "").strip()
        if item and item != "station":
            continue
        if gid and not gid.lower().startswith("s"):
            continue
        text = (o.attrib.get("text") or "").strip()
        turl = (o.attrib.get("URL") or "").strip()
        if not text or not turl:
            continue
        img = upgrade_tunein_logo(o.attrib.get("image") or "")
        br_raw = o.attrib.get("bitrate") or "0"
        try:
            br = int(br_raw)
        except (TypeError, ValueError):
            br = 0
        if br >= 10000:
            br //= 1000
        fmts = (o.attrib.get("formats") or "").upper()
        codec = fmts.split(",")[0].strip() if fmts else "MP3"
        out.append({
            "guide_id": gid,
            "name": text,
            "subtext": (o.attrib.get("subtext") or "").strip(),
            "tune_url": turl,
            "logo": img,
            "bitrate": br,
            "codec": codec,
        })
    return out


def search_tunein_stations(query: str, limit: int = 8) -> list[dict]:
    """v1.5.2: secondary directory fallback via TuneIn public OPML
    (types=station) when Radio Browser yields scarce results. Returns
    rows in the exact _ROW_FIELDS shape."""
    q = (query or "").strip()
    if not q:
        return []
    url = (f"{TUNEIN_SEARCH_URL}?query={urllib.parse.quote_plus(q)}"
           "&types=station")
    try:
        xml_text = _get_text(url, timeout=6.0)
    except Exception:
        return []
    parsed = _parse_tunein_stations(xml_text)
    rows: list[dict] = []
    for st in parsed[:max(1, int(limit))]:
        resolved = resolve_tunein_stream(st["tune_url"], timeout=4.0)
        if not resolved:
            continue
        rows.append({
            "stationuuid": "tunein-" + (st["guide_id"] or st["name"]),
            "name": st["name"],
            "url": resolved,
            "url_resolved": resolved,
            "homepage": "",
            "favicon": st["logo"],
            "tags": st["subtext"],
            "country": "",
            "countrycode": "",
            "state": "",
            "codec": st["codec"],
            "bitrate": st["bitrate"],
            "clickcount": 0,
        })
    return rows


def _logo_name_tokens(name: str) -> list[str]:
    txt = re.sub(r"\(.*?\)", " ", (name or "").lower())
    return [t for t in re.split(r"[^a-z0-9\u3040-\u9fff]+", txt)
            if t and t not in ("radio", "fm", "am", "flac", "aac", "mp3",
                               "hd", "hq", "live", "stream", "online")]


def find_tunein_logo(station_name: str) -> str:
    """v1.5.2: look up a crisp 600x600 square official logo on TuneIn OPML
    for stations that have no/low-res favicon in Radio Browser."""
    q = (station_name or "").strip()
    if len(q) < 2:
        return ""
    want_toks = _logo_name_tokens(q)
    if not want_toks:
        return ""
    url = (f"{TUNEIN_SEARCH_URL}?query={urllib.parse.quote_plus(q)}"
           "&types=station")
    try:
        xml_text = _get_text(url, timeout=5.0)
    except Exception:
        return ""
    parsed = _parse_tunein_stations(xml_text)
    want_set = set(want_toks)
    best_score = 0.0
    best_logo = ""
    for st in parsed[:10]:
        logo = st.get("logo") or ""
        if not logo:
            continue
        cand_toks = _logo_name_tokens(st.get("name", ""))
        if not cand_toks:
            continue
        cand_set = set(cand_toks)
        inter = len(want_set & cand_set)
        if not inter:
            continue
        union = len(want_set | cand_set)
        score = inter / max(1, union)
        if want_toks == cand_toks:
            score = 1.0
        elif want_set <= cand_set or cand_set <= want_set:
            score = max(score, 0.8)
        if score > best_score:
            best_score = score
            best_logo = logo
    return best_logo if best_score >= 0.65 else ""


def search_stations_broad(query: str, limit: int = 100,
                          cc: str = "") -> list[dict]:
    """r5B-1 + v1.5.2: broad fallback search — exact name, symbol-
    normalized variant, tag probe, core-token & global fallback when
    results are very scarce, and TuneIn OPML fallback for stations
    missing from Radio Browser."""
    q = (query or "").strip()
    if not q:
        return []
    merged: list[dict] = []
    seen: set[str] = set()

    def _add(rows: list[dict]) -> None:
        for r in rows:
            key = (r.get("stationuuid") or r.get("url_resolved")
                   or r.get("url") or "")
            if key and key not in seen:
                seen.add(key)
                merged.append(r)

    _add(search_rows(name=q, limit=limit, cc=cc))
    if len(merged) < limit:
        alt = " ".join(re.sub(r"[-_/]+", " ", q).split())
        if alt != q:
            _add(search_rows(name=alt, limit=limit, cc=cc))
    if len(merged) < 15:
        toks = [t for t in q.split() if len(t) >= 2]
        if toks:
            try:
                _add(search_rows(tag=toks[0].lower(),
                                 limit=min(limit, 80), cc=cc))
            except Exception:
                pass
    # v1.5.2: if still scarce (< 5), strip generic/location noise words
    # (e.g. 'Love Classics Radio Brazil' -> 'Love Classics') and relax
    # country restriction so cross-registered stations (like 1.FM CH) hit.
    if len(merged) < 5:
        core = _core_query(q)
        if core and core.lower() != q.lower():
            _add(search_rows(name=core, limit=limit, cc=cc))
        if cc and len(merged) < 5:
            _add(search_rows(name=q, limit=min(limit, 60), cc=""))
            if core and len(merged) < 5:
                _add(search_rows(name=core, limit=min(limit, 60), cc=""))
        if len(merged) < 5:
            try:
                _add(search_tunein_stations(q, limit=8))
            except Exception:
                pass
    return trim_rows(merged)[:limit]


_ROW_FIELDS = ("stationuuid", "name", "url", "url_resolved",
               "homepage", "favicon", "tags", "country",
               "countrycode", "state", "codec", "bitrate", "clickcount")
_ROW_INT_FIELDS = ("bitrate", "clickcount")


def trim_rows(rows: list[dict]) -> list[dict]:
    """Keep only the fields the UI needs (keeps the DB cache small).

    r-safety: the API returns JSON nulls for name/tags/codec/... —
    a field PRESENT in the payload but null becomes "" (text) or 0
    (numeric), so downstream `.lower()` / `int(...)` never crash on
    None.  A field the payload never contained at all is left as
    None (the documented r43 cache-test contract)."""
    out = []
    for r in rows:
        # v1.1.0: a non-dict entry (defensive: a plain str made it
        # past search_rows' filter in one real API error shape)
        # used to crash on .get — skip it instead.
        if not isinstance(r, dict):
            continue
        if not (r.get("url_resolved") or r.get("url")):
            continue
        item = {}
        for k in _ROW_FIELDS:
            if k not in r:
                item[k] = None
            elif k in _ROW_INT_FIELDS:
                try:
                    item[k] = int(r[k] or 0)
                except (TypeError, ValueError):
                    item[k] = 0
            elif r[k] is None:
                item[k] = ""
            else:
                item[k] = r[k]
        out.append(item)
    return out


def _rows_get(path_qs: str) -> list[dict]:
    try:
        data = _api_get(path_qs, timeout=12.0)
    except Exception:
        return []
    return trim_rows(
        data if isinstance(data, list) else [])


def rows_top(limit: int = 220) -> list[dict]:
    """Most-listed stations worldwide (clickcount order)."""
    return _rows_get(
        f"search?order=clickcount&reverse=true&hidebroken=true"
        f"&limit={int(limit)}")


def rows_country(cc: str, limit: int = 150) -> list[dict]:
    """Exact country-code list (measured: bycountrycodeexact works;
    the search `cc` parameter is ignored by the API — r43)."""
    return _rows_get(
        f"bycountrycodeexact/{urllib.parse.quote(cc)}"
        f"?order=clickcount&reverse=true&hidebroken=true"
        f"&limit={int(limit)}")


def rows_tag(tag: str, limit: int = 150) -> list[dict]:
    """Exact tag list (measured endpoint, r43)."""
    return _rows_get(
        f"bytag/{urllib.parse.quote(tag.lower())}"
        f"?order=clickcount&reverse=true&hidebroken=true"
        f"&limit={int(limit)}")


def _is_lossless_candidate(r: dict) -> bool:
    """True when a Radio Browser row represents a genuine FLAC / Ogg-FLAC
    lossless stream (measured: most FLAC streams are tagged codec=OGG or
    HLS/MP4 with 'flac' in URL/name/tags or bitrate 700..3000 kbps)."""
    codec = (r.get("codec") or "").upper()
    if codec == "FLAC":
        return True
    url = (r.get("url_resolved") or r.get("url") or "").lower()
    if any(tok in url for tok in (".flac", "/flac", "-flac", "_flac")):
        return True
    name = (r.get("name") or "").lower()
    tags = (r.get("tags") or "").lower()
    br = int(r.get("bitrate") or 0)
    if br >= 10000:
        br //= 1000
    if codec == "OGG" and 700 <= br <= 3000:
        return True
    if ("flac" in name or "lossless" in name or "flac" in tags
            or "lossless" in tags):
        if codec in ("", "OGG", "FLAC", "MP4", "UNKNOWN"):
            return True
    return False


def rows_flac(limit: int = 250) -> list[dict]:
    """v1.5.2: aggregate genuine FLAC / Ogg-FLAC / HLS-FLAC stations.
    Measured: codec=FLAC alone returns only ~6 rows on Radio Browser,
    while name=flac / tag=flac / tag=lossless / bitrateMin=700 yield
    80-100+ verified lossless stations."""
    merged: list[dict] = []
    seen: set[str] = set()

    def _add(rows: list[dict], check_lossless: bool = False) -> None:
        for r in rows:
            if check_lossless and not _is_lossless_candidate(r):
                continue
            k = (r.get("stationuuid") or r.get("url_resolved")
                 or r.get("url") or "")
            if k and k not in seen:
                seen.add(k)
                merged.append(r)

    _add(_rows_get(
        "search?codec=FLAC&order=clickcount&reverse=true"
        f"&hidebroken=true&limit={int(limit)}"))
    _add(_rows_get(
        "search?name=flac&order=clickcount&reverse=true"
        f"&hidebroken=true&limit={int(limit)}"), check_lossless=True)
    _add(_rows_get(
        "bytag/flac?order=clickcount&reverse=true"
        f"&hidebroken=true&limit={min(int(limit), 150)}"),
        check_lossless=True)
    _add(_rows_get(
        "bytag/lossless?order=clickcount&reverse=true"
        f"&hidebroken=true&limit={min(int(limit), 150)}"),
        check_lossless=True)
    _add(_rows_get(
        "search?bitrateMin=700&order=clickcount&reverse=true"
        f"&hidebroken=true&limit={min(int(limit), 150)}"),
        check_lossless=True)
    return merged[:int(limit)]


def rows_high_bitrate(min_br: int = 256, limit: int = 250) -> list[dict]:
    """v1.5.2: high-bitrate streams (>=256k / 320k) via bitrateMin."""
    rows = _rows_get(
        f"search?bitrateMin={int(min_br)}&order=clickcount"
        f"&reverse=true&hidebroken=true&limit={int(limit)}")
    out: list[dict] = []
    for r in rows:
        br = int(r.get("bitrate") or 0)
        if br >= 10000:
            br //= 1000
        if br >= min_br or _is_lossless_candidate(r):
            out.append(r)
    return out


def rows_codec(codec: str, limit: int = 90) -> list[dict]:
    if (codec or "").upper() == "FLAC":
        return rows_flac(max(int(limit), 200))
    return _rows_get(
        f"search?codec={urllib.parse.quote(codec.upper())}"
        f"&order=clickcount&reverse=true&hidebroken=true"
        f"&limit={int(limit)}")


def click_counter(station_uuid: str) -> None:
    """Register a click (popularity) WITHOUT blocking the caller:
    batch4 — this ran on the UI thread inside _play_radio and a slow
    mirror froze playback start for up to 4 s."""
    if not station_uuid:
        return

    def _bg() -> None:
        try:
            _get(f"{server()}/json/url/"
                 f"{urllib.parse.quote(station_uuid)}", timeout=4.0)
        except Exception:
            try:
                _get(f"{server(force=True)}/json/url/"
                     f"{urllib.parse.quote(station_uuid)}",
                     timeout=4.0)
            except Exception:
                pass

    threading.Thread(target=_bg, daemon=True,
                     name="radio-click").start()

