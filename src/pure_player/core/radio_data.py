"""Built-in hand-picked stations + stream grouping (round 42).

Every stream URL / codec / sample-rate / bitrate below was MEASURED on
2026-12-01 with curl (2xx/3xx) and ffprobe (codec_name, sample_rate,
channels, bit_rate) — see AGENTS.md round 42 log.  Stations whose
public stream could not be verified from this machine (FM OdaWARA,
FM Karuizawa, Chofu FM, Mother Earth Radio, Naim Radio) are left out;
users can add them through the "+ Add URL…" dialog.

A station carries one or more `RadioStream` quality variants (FLAC /
AAC / MP3 / HLS …); API search rows with the same normalized name or
homepage are merged into one station by `group_api_rows()`.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field

from pure_player.core.models import FormatInfo, TrackRef


@dataclass
class RadioStream:
    label: str                       # "FLAC" / "AAC 320k" / "HLS 320k"
    url: str
    codec: str = ""                  # FLAC / AAC / MP3 / HLS …
    bitrate_kbps: int = 0
    sample_rate: int = 0
    channels: int = 2
    bits: int = 0                    # lossless bit depth (measured)

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> RadioStream:
        return RadioStream(
            label=str(d.get("label", "")), url=str(d.get("url", "")),
            codec=str(d.get("codec", "")),
            bitrate_kbps=int(d.get("bitrate_kbps") or 0),
            sample_rate=int(d.get("sample_rate") or 0),
            channels=int(d.get("channels") or 2),
            bits=int(d.get("bits") or 0))


@dataclass
class Station:
    sid: str
    name: str
    country: str = ""
    cc: str = ""
    genres: str = ""                 # comma separated display tags
    description: str = ""
    logo_url: str = ""
    homepage: str = ""
    category: str = "world"          # hq | jp | world | custom
    api_uuid: str = ""
    streams: list = field(default_factory=list)
    state: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        d["streams"] = [
            s.to_dict() if isinstance(s, RadioStream) else s
            for s in self.streams]
        return d

    @staticmethod
    def from_dict(d: dict) -> Station:
        st = Station(
            sid=str(d.get("sid", "")), name=str(d.get("name", "")),
            country=str(d.get("country", "")), cc=str(d.get("cc", "")),
            state=str(d.get("state", "")),
            genres=str(d.get("genres", "")),
            description=str(d.get("description", "")),
            logo_url=str(d.get("logo_url", "")),
            homepage=str(d.get("homepage", "")),
            category=str(d.get("category", "custom")),
            api_uuid=str(d.get("api_uuid", "")))
        st.streams = [RadioStream.from_dict(s)
                      for s in d.get("streams", [])]
        return st

    # ---------- helpers ----------
    def best_stream(self) -> RadioStream:
        def rank(s: RadioStream) -> tuple:
            # batch4: OPUS is high-quality LOSSY — it must not be
            # ranked as lossless next to FLAC/ALAC/WAV.
            lossless = s.codec.upper() in ("FLAC", "ALAC", "WAV")
            return (lossless, s.bits, s.bitrate_kbps)
        return max(self.streams, key=rank) if self.streams \
            else RadioStream("", "")

    def has_flac(self) -> bool:
        return any(s.codec.upper() == "FLAC" for s in self.streams)

    def quality_badge(self) -> str:
        s = self.best_stream()
        if s.codec.upper() == "FLAC":
            return "FLAC"
        if s.codec.upper() == "HLS":
            return f"{s.bitrate_kbps}k" if s.bitrate_kbps else "HLS"
        return f"{s.bitrate_kbps}k" if s.bitrate_kbps \
            else (s.codec.upper() or "—")


def _stream(label, url, codec, bitrate=0, rate=0, bits=0):
    return RadioStream(label=label, url=url, codec=codec,
                       bitrate_kbps=bitrate, sample_rate=rate, bits=bits)


# measured 2026-12-01: curl 2xx + ffprobe (codec/rate/bitrate)
PRESET_STATIONS: list[Station] = [
    # ---------------- high-quality lossless ----------------
    Station("rp-main", "Radio Paradise", "USA", "US",
            "eclectic,rock,jazz,electronic",
            "Listener-supported non-commercial station from California "
            "with an eclectic mix; real FLAC lossless streams.",
            "https://radioparadise.com/apple-touch-icon.png",
            "https://radioparadise.com/", "hq", streams=[
                _stream("FLAC (lossless)",
                        "https://stream.radioparadise.com/flac",
                        "FLAC", 0, 44100, 16),
                _stream("FLAC + metadata",
                        "https://stream.radioparadise.com/flacm",
                        "FLAC", 0, 44100, 16),
                _stream("AAC 320k",
                        "https://stream.radioparadise.com/aac-320",
                        "AAC", 320, 44100)]),
    Station("rp-mellow", "Radio Paradise Mellow", "USA", "US",
            "mellow,acoustic,ambient",
            "The mellow channel of Radio Paradise — softer vocals and "
            "ambient textures, FLAC lossless.",
            "https://radioparadise.com/apple-touch-icon.png",
            "https://radioparadise.com/", "hq", streams=[
                _stream("FLAC (lossless)",
                        "https://stream.radioparadise.com/mellow-flac",
                        "FLAC", 0, 44100, 16)]),
    Station("rp-rock", "Radio Paradise Rock", "USA", "US",
            "rock,classic rock,indie",
            "Rock-focused channel of Radio Paradise, FLAC lossless.",
            "https://radioparadise.com/apple-touch-icon.png",
            "https://radioparadise.com/", "hq", streams=[
                _stream("FLAC (lossless)",
                        "https://stream.radioparadise.com/rock-flac",
                        "FLAC", 0, 44100, 16)]),
    Station("rp-global", "Radio Paradise Global", "USA", "US",
            "world,roots,international",
            "World / roots channel of Radio Paradise, FLAC lossless.",
            "https://radioparadise.com/apple-touch-icon.png",
            "https://radioparadise.com/", "hq", streams=[
                _stream("FLAC (lossless)",
                        "https://stream.radioparadise.com/global-flac",
                        "FLAC", 0, 44100, 16)]),
    Station("jb-radio-2", "JB Radio-2", "Canada", "CA",
            "jazz,rock,eclectic",
            "Audiophile internet station offering a true FLAC stream "
            "besides its high-bitrate AAC.",
            "", "https://www.jb-radio.net/", "hq", streams=[
                _stream("FLAC (lossless)",
                        "https://mediacp.jb-radio.net:8001/flac",
                        "FLAC", 0, 44100, 16),
                _stream("AAC 320k",
                        "https://mediacp.jb-radio.net:8001/aac",
                        "AAC", 320, 44100)]),
    Station("linn-classical", "Linn Classical", "UK", "GB",
            "classical",
            "Classical streaming from Linn Records; lossless FLAC "
            "mount alongside the MP3 stream.",
            "https://small.linncdn.com/website/responsive/images/"
            "icons/linn-icon-x120.png",
            "https://www.linn.co.uk/linn-radio", "hq", streams=[
                _stream("FLAC (lossless)",
                        "https://mscp3.live-streams.nl:8252/"
                        "class-flac.flac", "FLAC", 0, 44100, 16)]),
    Station("linn-jazz", "Linn Jazz", "UK", "GB",
            "jazz",
            "Jazz streaming from Linn Records with a high-bitrate "
            "AAC stream.",
            "https://small.linncdn.com/website/responsive/images/"
            "icons/linn-icon-x120.png",
            "https://www.linn.co.uk/linn-radio", "hq", streams=[
                _stream("AAC 320k",
                        "http://mscp3.live-streams.nl:8340/"
                        "jazz-high.aac", "AAC", 320, 44100)]),
    Station("superstereo", "SuperStereo", "Chile", "CL",
            "jazz,lounge,audiophile",
            "Audiophile showcase station (hi-res chain demo feed).",
            "https://superstereohires.com/images/108/16639522/"
            "ss-2024-vPKyuF6SxYedJh63k3CFYg.png",
            "https://superstereohires.com/", "hq", streams=[
                _stream("AAC (demo)",
                        "https://icecast.centaury.cl:7610/SSDEMO",
                        "AAC", 96, 44100)]),
    Station("rondo-klasu-pro", "Rondo Classic Klasu Pro", "Finland", "FI",
            "classical,audiophile,flac",
            "Finnish public classical music showcase streaming true "
            "lossless FLAC.",
            "https://static.mytuner.mobi/media/tvos_radios/UyZJwdEzqv.jpg",
            "https://rondo.fi/", "hq", streams=[
                _stream("FLAC (lossless)",
                        "https://iradio.fi/klasupro.flac",
                        "FLAC", 0, 44100, 16)]),
    Station("pure-lounge-flac", "Pure Lounge Radio", "Netherlands", "NL",
            "lounge,chill,ambient,flac",
            "Dedicated lounge and chillout station from the Netherlands "
            "with Ogg-FLAC 1411k lossless stream.",
            "https://www.pureloungeradio.com/images/"
            "Pureloungeradio-achtergrond.jpg",
            "https://www.pureloungeradio.com/", "hq", streams=[
                _stream("FLAC (lossless)",
                        "https://mscp4.live-streams.nl:8142/lounge.ogg",
                        "FLAC", 1411, 44100, 16)]),
    Station("frequence3-gold", "Frequence 3 Gold", "France", "FR",
            "pop,80s,90s,gold,flac",
            "French hits and gold classics channel in lossless FLAC.",
            "", "https://www.frequence3.fr/", "hq", streams=[
                _stream("FLAC (lossless)",
                        "https://frequence3.net-radio.fr/"
                        "frequence3gold.flac",
                        "FLAC", 0, 44100, 16)]),
    # ---------------- Japan local ----------------
    Station("shonan-beach-fm", "Shonan Beach FM 78.9", "Japan", "JP",
            "pop,jazz,beach",
            "Community FM from Shonan (Kanagawa) with a live internet "
            "simulcast.",
            "https://cdn-profiles.tunein.com/s8138/images/logog.png?t=157427",
            "https://sb696.com/", "jp", streams=[
                _stream("MP3 128k",
                        "http://shonanbeachfm.out.airtime.pro:8000/"
                        "shonanbeachfm_a", "MP3", 128, 44100)]),
    Station("booty-fm", "Booty FM", "Japan", "JP",
            "disco,club,r&b,dance,house,sapporo",
            "Sapporo underground disco, R&B, and club mix web radio.",
            "", "http://booty-disco.com/", "jp", state="Sapporo", streams=[
                _stream("MP3 128k",
                        "http://1.33.210.19:88/bootyfm",
                        "MP3", 128, 44100)]),
    Station("kamakura-fm", "Kamakura FM", "Japan", "JP",
            "community,pop,talk",
            "Community radio from Kamakura, streamed live.",
            "", "https://kamakurafm.co.jp/", "jp", streams=[
                _stream("MP3 128k",
                        "https://kamakura.stream.laut.fm/kamakura",
                        "MP3", 128, 44100)]),
    Station("ottava", "OTTAVA", "Japan", "JP",
            "classical,jazz",
            "Tokyo's internet classical / jazz broadcaster "
            "(Klassic Note OTTAVA).",
            "https://ottava.jp/img/common/touch_icon.png",
            "https://ottava.jp/", "jp", streams=[
                _stream("MP3 128k",
                        "http://ottava2.out.airtime.pro:8000/"
                        "ottava2_a", "MP3", 128, 44100)]),
    Station("nhk-world", "NHK WORLD RADIO", "Japan", "JP",
            "news,world,international",
            "NHK's international radio service (HLS live feed).",
            "https://www3.nhk.or.jp/nhkworld/common/assets/parts/"
            "images/logo_world.svg",
            "https://www3.nhk.or.jp/nhkworld/", "jp", streams=[
                _stream("HLS (AAC)",
                        "https://nhkworld-radio.nhkworld.jp/hls/live/"
                        "nhkworld-radio-media2/index.m3u8",
                        "HLS", 96, 48000)]),
    Station("jazz-sakura", "Jazz Sakura", "Japan", "JP",
            "jazz,japanese",
            "Japanese-artist jazz from Tokyo.",
            "", "", "jp", streams=[
                _stream("MP3 128k",
                        "http://kathy.torontocast.com:3330/stream/1/"
                        "?esPlayer&cb=82181.mp3", "MP3", 128,
                        44100)]),
    Station("sound-up-nfrs", "SOUND UP STATION NFRS", "Japan", "JP",
            "jpop,indie",
            "Nippon independent-label pop / rock stream.",
            "", "https://www.rcast.ne.jp/", "jp", streams=[
                _stream("MP3 96k", "https://stream2.rcast.net/70945",
                        "MP3", 96, 44100)]),
    Station("retro-ko", "Retro-Ko Radio", "Japan", "JP",
            "electronic,retrowave",
            "Tokyo-based electronic / retrowave internet station.",
            "https://radio.retroko.com/static/uploads/browser_icon/"
            "original.1794115059.png",
            "https://radio.retroko.com/", "jp", streams=[
                _stream("MP3 192k",
                        "https://radio.retroko.com/listen/retroko/"
                        "radio.mp3", "MP3", 192, 44100)]),
    Station("all-classical-piano", "All Classical Piano", "Japan", "JP",
            "classical,piano",
            "Piano-only classical stream programmed from Japan.",
            "https://cdn.radoxo.com/images/japan/all-classical-piano-"
            "chamber-works-and-concertos.webp", "", "jp", streams=[
                _stream("MP3 128k", "https://mpc1.mediacp.eu:8040/"
                        "stream", "MP3", 128, 44100)]),
    # ---------------- world genre classics ----------------
    Station("classic-fm", "Classic FM", "UK", "GB", "classical",
            "The world's most-played classical station (UK).",
            "", "https://www.classicfm.com/", "world", streams=[
                _stream("AAC (broadcast)",
                        "https://media-ssl.musicradio.com/ClassicFM",
                        "AAC", 48, 44100),
                _stream("MP3 128k",
                        "https://media-ice.musicradio.com/"
                        "ClassicFMMP3", "MP3", 128, 44100)]),
    Station("swiss-jazz", "Radio Swiss Jazz", "Switzerland", "CH",
            "jazz",
            "Pure jazz, no ads, no interruptions (public feed).",
            "https://www.radioswissjazz.ch/favicon.ico",
            "https://www.radioswissjazz.ch/", "world", streams=[
                _stream("AAC 96k",
                        "https://stream.srg-ssr.ch/m/rsj/aacp_96",
                        "AAC", 96, 44100),
                _stream("MP3 128k",
                        "https://stream.srg-ssr.ch/m/rsj/mp3_128",
                        "MP3", 128, 44100)]),
    Station("kexp", "KEXP 90.3 Seattle", "USA", "US",
            "rock,indie,electronic,jazz",
            "Legendary Seattle non-commercial station, live sessions.",
            "https://www.kexp.org/static/assets/img/logo-header.svg",
            "https://www.kexp.org/", "world", streams=[
                _stream("AAC 160k",
                        "https://kexp.streamguys1.com/kexp160.aac",
                        "AAC", 160, 44100),
                _stream("MP3 128k",
                        "http://live-mp3-128.kexp.org/kexp128.mp3",
                        "MP3", 128, 44100)]),
    Station("fip", "FIP (Radio France)", "France", "FR",
            "jazz,funk,soul,world,eclectic",
            "Radio France's eclectic 'chanson/fip' chain — one of the "
            "best programmed stations in the world.",
            "", "https://www.radiofrance.fr/fip", "world", streams=[
                _stream("MP3 128k",
                        "https://icecast.radiofrance.fr/"
                        "fip-midfi.mp3", "MP3", 128, 48000)]),
    Station("1fm-love-classics", "1.FM - Love Classics Radio",
            "Brazil", "BR",
            "romantic,love songs,ballads,adult contemporary,classic",
            "Romantic classics, soft rock, and timeless love ballads "
            "(1.FM Love Classics, São Paulo / International).",
            "https://cdn-profiles.tunein.com/s214681/images/logog.png?t=2",
            "https://www.1.fm/station/loveclassics", "world",
            state="São Paulo", streams=[
                _stream("MP3 256k",
                        "https://strmreg.1.fm/loveclassics_mobile_mp3",
                        "MP3", 256, 44100),
                _stream("MP3 256k (alt)",
                        "http://strm112.1.fm/loveclassics_mobile_mp3",
                        "MP3", 256, 44100)]),
    Station("somafm-groove-salad", "SomaFM Groove Salad", "USA", "US",
            "electronic,ambient,downtempo",
            "Ambient / downtempo electronic music, commercial free.",
            "https://somafm.com/img3/groovesalad-400.png",
            "https://somafm.com/", "world", streams=[
                _stream("FLAC (HLS lossless)",
                        "https://hls.somafm.com/hls/groovesalad/FLAC/"
                        "program.m3u8", "FLAC", 0, 44100, 16),
                _stream("HLS 320k",
                        "https://hls.somafm.com/hls/groovesalad/320k/"
                        "program.m3u8", "HLS", 320, 48000),
                _stream("MP3 256k",
                        "https://ice6.somafm.com/"
                        "groovesalad2-256-mp3", "MP3", 256, 44100),
                _stream("AAC 64k",
                        "https://ice1.somafm.com/groovesalad-64-aac",
                        "AAC", 64, 44100)]),
    Station("somafm-drone-zone", "SomaFM Drone Zone", "USA", "US",
            "ambient,drone,atmospheric",
            "Ambient space music — slow, atmospheric, beat-free.",
            "https://somafm.com/img3/dronezone-400.jpg",
            "https://somafm.com/", "world", streams=[
                _stream("MP3 128k",
                        "https://ice2.somafm.com/dronezone-128-mp3",
                        "MP3", 128, 44100),
                _stream("AAC 64k",
                        "https://ice2.somafm.com/dronezone-64-aac",
                        "AAC", 64, 44100)]),
]


def preset_stations() -> list[Station]:
    """Deep copy of the built-in presets."""
    return [Station.from_dict(s.to_dict()) for s in PRESET_STATIONS]


# ---------------- API row → Station, grouping ----------------
def _norm(s: str) -> str:
    s = re.sub(r"\(.*?\)", " ", (s or "").lower())
    s = re.sub(r"[^a-z0-9\u3000-\u9fff]+", " ", s)
    return " ".join(s.split())


def _norm_url(s: str) -> str:
    s = re.sub(r"^https?://(www\.)?", "", (s or "").lower())
    return s.rstrip("/")


def _normalize_bitrate(raw) -> int:
    """Normalize bitrate to kbps (some directories store bps e.g. 320000)."""
    try:
        br = int(raw or 0)
    except (TypeError, ValueError):
        return 0
    if br >= 10000:
        br //= 1000
    return max(0, br)


def _detect_flac(row: dict, url: str, codec: str, bitrate: int) -> bool:
    """True for true FLAC / Ogg-FLAC / HLS-FLAC streams (measured: Radio
    Browser often tags Ogg-FLAC as codec=OGG with 1411/1441/1536 kbps)."""
    if codec == "FLAC":
        return True
    low_u = (url or "").lower()
    if any(tok in low_u for tok in (".flac", "/flac", "-flac", "_flac")):
        return True
    if codec == "OGG" and 700 <= bitrate <= 3000:
        return True
    hay = f"{row.get('name') or ''} {row.get('tags') or ''}".lower()
    if ("flac" in hay or "lossless" in hay) and codec in (
            "", "OGG", "FLAC", "MP4", "UNKNOWN"):
        return True
    return False


def row_to_station(row: dict) -> Station:
    """One Radio Browser API row → single-stream station."""
    raw_codec = (row.get("codec") or "").upper()
    bitrate = _normalize_bitrate(row.get("bitrate"))
    url = row.get("url_resolved") or row.get("url") or ""
    hls = ".m3u8" in url.lower()
    is_flac = _detect_flac(row, url, raw_codec, bitrate)
    if is_flac:
        codec = "FLAC"
        label = "FLAC (lossless)"
    elif hls:
        codec = "HLS"
        label = "HLS" + (f" {bitrate}k" if bitrate else "")
    else:
        codec = raw_codec
        label = (codec or "STREAM") + (f" {bitrate}k" if bitrate else "")
    st = Station(
        sid=str(row.get("stationuuid") or
                hashlib.sha1(url.encode())
                .hexdigest()[:16]),
        name=(row.get("name") or "").strip(),
        country=row.get("country", "") or "",
        cc=row.get("countrycode", "") or "",
        state=row.get("state", "") or "",
        genres=row.get("tags", "") or "",
        description=row.get("name", "") or "",
        logo_url=row.get("favicon", "") or "",
        homepage=row.get("homepage", "") or "",
        category="world",
        api_uuid=str(row.get("stationuuid", "")),
        streams=[RadioStream(
            label=label,
            url=url,
            codec=codec,
            bitrate_kbps=bitrate,
            bits=16 if is_flac else 0)])
    return st


# ---------------- channel-aware merge (round 43) ----------------
# tokens that only describe stream quality / hosting noise — stripped
# when deriving the station "base" name
_QUALITY_WORDS = {
    "flac", "aac", "mp3", "ogg", "opus", "m4a", "wav", "hq", "hd",
    "hi", "lossless", "lossy", "high", "quality", "bitrate", "kbps",
    "metadata", "stream", "streams", "live", "online", "web",
    "webradio", "netradio", "official", "app", "mobile", "best",
    "128", "64", "96", "128k", "192k", "256k", "320k", "128kbps",
    "192kbps", "256kbps", "320kbps", "stereo",
}

# trailing tokens that mark a sibling channel of the same family
_CHANNEL_WORDS = {
    "main", "mellow", "rock", "global", "jazz", "classical", "pop",
    "ac", "acoustic", "metal", "blues", "funk", "soul", "news",
    "talk", "sports", "breaks", "chill", "chillout", "ambient",
    "lofi", "dance", "hits", "oldies", "80s", "90s", "247", "serenity",
    "one", "two", "1", "2", "3", "plus", "deep", "groove", "drone",
    "salad", "secret", "groovesalad", "dronezone", "defcon",
}


def _split_name(name: str) -> tuple[list, str]:
    """(base tokens, channel token) for grouping sibling channels.

    Only TRAILING words count as a channel, so names like
    'Jazz Sakura' are left alone.  Quality words (FLAC/320k/…) and
    parenthesised quality noise are dropped from the base."""
    raw = (name or "")
    parens = re.findall(r"\((.*?)\)", raw)
    txt = re.sub(r"\(.*?\)", " ", raw).lower()
    toks = [t for t in re.split(r"[^a-z0-9\u3000-\u9fff]+", txt)
            if t]
    while toks and (toks[-1] in _QUALITY_WORDS
                    or re.fullmatch(r"\d{2,3}", toks[-1])
                    and toks[-1] not in _CHANNEL_WORDS):
        toks.pop()
    chan = ""
    if len(toks) >= 2 and toks[-1] in _CHANNEL_WORDS:
        chan = toks.pop()
    while toks and toks[-1] in _QUALITY_WORDS:
        toks.pop()
    if not chan:
        for p in parens:
            pt = [t for t in re.split(
                r"[^a-z0-9\u3000-\u9fff]+", p.lower()) if t]
            pt = [t for t in pt if t not in _QUALITY_WORDS]
            if len(pt) == 1 and pt[0] in _CHANNEL_WORDS:
                chan = pt[0]
                break
    return toks, chan


def _name_penalty(name: str) -> tuple:
    raw = (name or "").lower()
    return (name.count("(") if name else 0,
            sum(1 for t in re.findall(r"[a-z0-9]+", raw)
                if t in _QUALITY_WORDS),
            len(raw))


def merge_stations(stations: list[Station]) -> list[Station]:
    """Group same-family stations and SPLIT sibling channels into
    separately-titled cards (round 43): 'Radio Paradise (Mellow)' /
    'Radio Paradise Mellow' variants merge per-channel and the
    display becomes 'Radio Paradise - Main' / '- Mellow' / '- Rock'.

    Grouping key = quality-stripped base name (same-station variants
    from several aggregators merge).  Streams are de-duplicated by
    URL; single-channel groups keep their original clean name."""
    groups: dict[str, list[Station]] = {}
    order: list[str] = []
    for st in stations:
        if not st.streams or not st.name:
            continue
        base, _chan = _split_name(st.name)
        key = ("b:" + " ".join(base) if base
               else "n:" + _norm(st.name))
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(st)
    out: list[Station] = []
    for key in order:
        members = groups[key]
        buckets: dict[str, list[Station]] = {}
        for st in members:
            _b, chan = _split_name(st.name)
            buckets.setdefault(chan, []).append(st)
        multi = len(buckets) > 1
        bases = [_split_name(st.name)[0] for st in members]
        base_tokens = bases[0]
        for b in bases[1:]:
            cut = 0
            for x, y in zip(base_tokens, b,
                             strict=False):
                if x != y:
                    break
                cut += 1
            base_tokens = base_tokens[:cut]
        for chan, bucket in buckets.items():
            rep = sorted(bucket,
                         key=lambda x: _name_penalty(x.name))[0]
            tgt = Station(
                sid=rep.sid, name=rep.name, country=rep.country,
                cc=rep.cc, state=rep.state, genres=rep.genres,
                description=rep.description, homepage=rep.homepage,
                logo_url=rep.logo_url,
                streams=list(rep.streams),
            )
            have = {s.url for s in tgt.streams}
            for other in bucket:
                if other is rep:
                    continue
                for s in other.streams:
                    if s.url and s.url not in have:
                        tgt.streams.append(s)
                        have.add(s.url)
                for f_ in ("description", "logo_url", "homepage",
                           "country", "cc", "state", "genres"):
                    if not getattr(tgt, f_) and getattr(other, f_):
                        setattr(tgt, f_, getattr(other, f_))
            if multi:
                disp = " ".join(
                    t if not t.isascii() or t in (
                        "fm", "tv") else t.title()
                    for t in base_tokens) or _titlecase(
                        rep.name)
                label = ("Main" if not chan
                         else _titlecase(chan))
                tgt.name = f"{disp} - {label}"
            out.append(tgt)
    for st in out:
        st.streams.sort(
            key=lambda s: (s.codec.upper() != "FLAC",
                           -s.bitrate_kbps))
    return out


def _titlecase(s: str) -> str:
    return " ".join(w if not w.isascii() else w.title()
                    for w in (s or "").split())


# ---------------- station → playable TrackRef ----------------
def stream_to_ref(st: Station, s: RadioStream) -> TrackRef:
    """Playable reference: the player routes kind=='radio' through the
    streaming engine (FFStream + ICY)."""
    tid = -(int(hashlib.sha1(s.url.encode()).hexdigest()[:15],
                 16) % (1 << 62))
    fmt = FormatInfo(kind="radio", codec_label=s.codec or "RADIO",
                     rate=s.sample_rate, channels=s.channels or 2,
                     bitrate_kbps=s.bitrate_kbps, bits=s.bits)
    return TrackRef(track_id=tid, album_id=0, number=0,
                    title=st.name, performer="",
                    album="Internet Radio",
                    file_path=s.url, fmt=fmt)
