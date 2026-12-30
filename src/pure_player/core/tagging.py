"""Pure-Python audio tag & embedded cover lookup (zero external dependencies).

Supports reading tags and embedded artwork without GPL/mutagen dependencies:
- WAV: ID3v2 (``id3 `` / ``ID3 `` RIFF chunk) + RIFF ``LIST/INFO``
- MP3: ID3v2.2 / v2.3 / v2.4 (head) + ID3v1 (tail fallback)
- AIFF / AIFC: ``ID3 `` chunk
- DSF (DSD): trailing ID3v2 via header metadata pointer
- FLAC: ``VORBIS_COMMENT`` (type 4) + ``PICTURE`` (type 6)
- Ogg (Vorbis / Opus / Ogg-FLAC): Vorbis comment + ``METADATA_BLOCK_PICTURE``
- MP4 / M4A / ALAC: ISO BMFF ``moov/udta/meta/ilst`` atoms + ``covr``

All tag keys normalize to the standard ID3 frame names used across the
codebase (``TIT2``, ``TPE1``, ``TALB``, ``TPE2``, ``TRCK``, ``TPOS``,
``TDRC``, ``TCON``).
"""
from __future__ import annotations

import base64
import os
import struct

COVER_NAMES = (
    "cover.jpg", "cover.jpeg", "cover.png", "cover.webp",
    "folder.jpg", "folder.jpeg", "folder.png", "folder.webp",
    "front cover.jpg", "front cover.jpeg", "front cover.png",
    "front.jpg", "front.jpeg", "front.png", "front.webp",
    "album.jpg", "album.jpeg", "album.png",
)

_MAX_META_BYTES = 32 << 20   # 32 MiB safety cap per metadata chunk

_ID3_WANT = frozenset({
    "TIT2", "TPE1", "TALB", "TPE2", "TRCK", "TPOS", "TDRC", "TYER", "TCON",
})
_ID3V22_MAP = {
    "TT2": "TIT2", "TP1": "TPE1", "TAL": "TALB", "TP2": "TPE2",
    "TRK": "TRCK", "TPA": "TPOS", "TYE": "TDRC", "TCO": "TCON",
}
_VORBIS_KEYS = {
    "title": "TIT2", "artist": "TPE1", "album": "TALB",
    "albumartist": "TPE2", "album_artist": "TPE2",
    "tracknumber": "TRCK", "discnumber": "TPOS",
    "date": "TDRC", "year": "TDRC", "genre": "TCON",
}
_MP4_KEYS = {
    b"\xa9nam": "TIT2", b"\xa9ART": "TPE1",
    b"\xa9alb": "TALB", b"aART": "TPE2",
    b"trkn": "TRCK", b"disk": "TPOS",
    b"\xa9day": "TDRC", b"\xa9gen": "TCON",
}


def decode_id3_text(raw: bytes) -> str:
    """Decode tag text: UTF-16 ONLY when an explicit BOM is present,
    otherwise utf-8 -> cp932 -> latin-1 (never fails)."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            return raw.decode("utf-16").strip("\x00").strip()
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8", "cp932"):
        try:
            return raw.decode(enc).strip("\x00").strip()
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1").strip("\x00").strip()


def _synchsafe32(b: bytes) -> int:
    return ((b[0] & 0x7F) << 21) | ((b[1] & 0x7F) << 14) | (
        (b[2] & 0x7F) << 7) | (b[3] & 0x7F)


def _deunsync(data: bytes) -> bytes:
    return data.replace(b"\xff\x00", b"\xff")


def _decode_id3_encoded(enc: int, payload: bytes) -> str:
    if not payload:
        return ""
    if enc == 1:
        # UTF-16 with BOM (fallback to utf-16-le if BOM missing)
        try:
            if payload[:2] in (b"\xff\xfe", b"\xfe\xff"):
                return payload.decode("utf-16").split("\x00", 1)[0].strip()
            return payload.decode("utf-16-le").split("\x00", 1)[0].strip()
        except UnicodeDecodeError:
            pass
    elif enc == 2:
        try:
            return payload.decode("utf-16-be").split("\x00", 1)[0].strip()
        except UnicodeDecodeError:
            pass
    elif enc == 3:
        raw = payload.split(b"\x00", 1)[0]
        try:
            return raw.decode("utf-8").strip()
        except UnicodeDecodeError:
            return decode_id3_text(raw)
    # enc == 0 (ISO-8859-1; real Japanese files often store CP932/UTF-8 here)
    return decode_id3_text(payload.split(b"\x00", 1)[0])


def _split_nul_encoded(enc: int, data: bytes) -> tuple[bytes, bytes]:
    """Split ``data`` at the first NUL terminator matching ID3 encoding."""
    if enc in (1, 2):
        # 2-byte aligned UTF-16 NUL
        for i in range(0, len(data) - 1, 2):
            if data[i] == 0 and data[i + 1] == 0:
                return data[:i], data[i + 2:]
        return data, b""
    idx = data.find(b"\x00")
    if idx < 0:
        return data, b""
    return data[:idx], data[idx + 1:]


def _parse_apic(payload: bytes, *, v22: bool = False) -> tuple[int, bytes] | None:
    if len(payload) < 4:
        return None
    enc = payload[0]
    rest = payload[1:]
    if v22:
        if len(rest) < 4:
            return None
        # 3-byte image format (e.g. b"JPG" / b"PNG"), then 1-byte pic type
        pic_type = rest[3]
        _desc, img = _split_nul_encoded(enc, rest[4:])
    else:
        nul = rest.find(b"\x00")
        if nul < 0 or nul + 1 >= len(rest):
            return None
        pic_type = rest[nul + 1]
        _desc, img = _split_nul_encoded(enc, rest[nul + 2:])
    return (pic_type, img) if img else None


def _parse_id3v2(data: bytes) -> tuple[dict[str, str], list[tuple[int, bytes]]]:
    """Parse an ID3v2.2 / v2.3 / v2.4 byte blob -> (tags, [(pic_type, img)])."""
    tags: dict[str, str] = {}
    pics: list[tuple[int, bytes]] = []
    if len(data) < 10 or data[:3] != b"ID3":
        return tags, pics
    ver = data[3]
    flags = data[5]
    tag_size = _synchsafe32(data[6:10])
    body = data[10:10 + tag_size]
    global_unsync = bool(flags & 0x80)
    if global_unsync and ver < 4:
        body = _deunsync(body)
    pos = 0
    if flags & 0x40 and len(body) >= 4:
        # Extended header
        ext_sz = _synchsafe32(body[:4]) if ver >= 4 else struct.unpack(">I", body[:4])[0]
        pos = ext_sz if ver >= 4 else (4 + ext_sz)

    if ver == 2:
        while pos + 6 <= len(body):
            fid = body[pos:pos + 3].decode("latin-1", "ignore")
            if not fid.strip("\x00"):
                break
            fsz = int.from_bytes(body[pos + 3:pos + 6], "big")
            pos += 6
            if fsz <= 0 or pos + fsz > len(body):
                break
            payload = body[pos:pos + fsz]
            pos += fsz
            if fid == "PIC":
                pic = _parse_apic(payload, v22=True)
                if pic is not None:
                    pics.append(pic)
            elif fid in _ID3V22_MAP and payload:
                val = _decode_id3_encoded(payload[0], payload[1:])
                if val and _ID3V22_MAP[fid] not in tags:
                    tags[_ID3V22_MAP[fid]] = val
        return tags, pics

    # ID3v2.3 / v2.4
    while pos + 10 <= len(body):
        raw_id = body[pos:pos + 4]
        if raw_id == b"\x00\x00\x00\x00" or raw_id[0] == 0:
            break
        fid = raw_id.decode("latin-1", "ignore")
        sz_bytes = body[pos + 4:pos + 8]
        if ver >= 4 and not any(b & 0x80 for b in sz_bytes):
            fsz = _synchsafe32(sz_bytes)
        else:
            fsz = struct.unpack(">I", sz_bytes)[0]
        fflags = struct.unpack(">H", body[pos + 8:pos + 10])[0]
        pos += 10
        if fsz <= 0 or pos + fsz > len(body):
            break
        payload = body[pos:pos + fsz]
        pos += fsz
        if ver >= 4:
            if global_unsync or (fflags & 0x0002):
                payload = _deunsync(payload)
            if fflags & 0x0001 and len(payload) >= 4:
                payload = payload[4:]  # data length indicator
        if fid == "APIC":
            pic = _parse_apic(payload, v22=False)
            if pic is not None:
                pics.append(pic)
        elif fid in _ID3_WANT and payload:
            dst = "TDRC" if fid == "TYER" else fid
            val = _decode_id3_encoded(payload[0], payload[1:])
            if val and dst not in tags:
                tags[dst] = val
    return tags, pics


def _parse_id3v1_tail(fh) -> dict[str, str]:
    tags: dict[str, str] = {}
    try:
        fh.seek(0, os.SEEK_END)
        if fh.tell() < 128:
            return tags
        fh.seek(-128, os.SEEK_END)
        blk = fh.read(128)
        if len(blk) != 128 or blk[:3] != b"TAG":
            return tags
        for key, sl in (
            ("TIT2", slice(3, 33)),
            ("TPE1", slice(33, 63)),
            ("TALB", slice(63, 93)),
            ("TDRC", slice(93, 97)),
        ):
            val = decode_id3_text(blk[sl])
            if val:
                tags[key] = val
        # ID3v1.1 track number
        if blk[125] == 0 and blk[126] != 0:
            tags["TRCK"] = str(blk[126])
    except OSError:
        pass
    return tags


def _parse_vorbis_comment_block(
    data: bytes,
) -> tuple[dict[str, str], list[tuple[int, bytes]]]:
    tags: dict[str, str] = {}
    pics: list[tuple[int, bytes]] = []
    if len(data) < 8:
        return tags, pics
    try:
        vlen = struct.unpack_from("<I", data, 0)[0]
        pos = 4 + vlen
        if pos + 4 > len(data):
            return tags, pics
        count = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        for _ in range(min(count, 4096)):
            if pos + 4 > len(data):
                break
            clen = struct.unpack_from("<I", data, pos)[0]
            pos += 4
            if pos + clen > len(data):
                break
            item = data[pos:pos + clen]
            pos += clen
            eq = item.find(b"=")
            if eq <= 0:
                continue
            k = item[:eq].decode("ascii", "ignore").strip().lower()
            v_bytes = item[eq + 1:]
            if k == "metadata_block_picture":
                try:
                    raw_pic = base64.b64decode(v_bytes)
                    pic = _parse_flac_picture(raw_pic)
                    if pic is not None:
                        pics.append(pic)
                except Exception:
                    pass
                continue
            dst = _VORBIS_KEYS.get(k)
            if dst and dst not in tags:
                val = v_bytes.decode("utf-8", "replace").strip()
                if val:
                    tags[dst] = val
    except struct.error:
        pass
    return tags, pics


def _parse_flac_picture(data: bytes) -> tuple[int, bytes] | None:
    try:
        if len(data) < 32:
            return None
        pos = 0
        pic_type = struct.unpack_from(">I", data, pos)[0]
        pos += 4
        mime_len = struct.unpack_from(">I", data, pos)[0]
        pos += 4 + mime_len
        if pos + 4 > len(data):
            return None
        desc_len = struct.unpack_from(">I", data, pos)[0]
        pos += 4 + desc_len + 16   # skip width/height/depth/colors
        if pos + 4 > len(data):
            return None
        img_len = struct.unpack_from(">I", data, pos)[0]
        pos += 4
        if img_len <= 0 or pos + img_len > len(data):
            return None
        return pic_type, data[pos:pos + img_len]
    except struct.error:
        return None


def _parse_flac_file(fh) -> tuple[dict[str, str], list[tuple[int, bytes]]]:
    tags: dict[str, str] = {}
    pics: list[tuple[int, bytes]] = []
    fh.seek(0)
    if fh.read(4) != b"fLaC":
        return tags, pics
    while True:
        hdr = fh.read(4)
        if len(hdr) < 4:
            break
        last = bool(hdr[0] & 0x80)
        btype = hdr[0] & 0x7F
        blen = int.from_bytes(hdr[1:4], "big")
        if blen > _MAX_META_BYTES:
            break
        if btype == 4:
            vt, vp = _parse_vorbis_comment_block(fh.read(blen))
            for k, v in vt.items():
                tags.setdefault(k, v)
            pics.extend(vp)
        elif btype == 6:
            pic = _parse_flac_picture(fh.read(blen))
            if pic is not None:
                pics.append(pic)
        else:
            fh.seek(blen, os.SEEK_CUR)
        if last:
            break
    return tags, pics


def _parse_ogg_file(fh) -> tuple[dict[str, str], list[tuple[int, bytes]]]:
    tags: dict[str, str] = {}
    pics: list[tuple[int, bytes]] = []
    fh.seek(0)
    buf = fh.read(512 << 10)
    if not buf.startswith(b"OggS"):
        return tags, pics
    pos = 0
    pkt = bytearray()
    while pos + 27 <= len(buf) and buf[pos:pos + 4] == b"OggS":
        nseg = buf[pos + 26]
        if pos + 27 + nseg > len(buf):
            break
        segs = buf[pos + 27:pos + 27 + nseg]
        body_start = pos + 27 + nseg
        body_len = sum(segs)
        if body_start + body_len > len(buf):
            break
        body = buf[body_start:body_start + body_len]
        pos = body_start + body_len
        off = 0
        for s in segs:
            if len(pkt) + s <= _MAX_META_BYTES:
                pkt.extend(body[off:off + s])
            off += s
            if s < 255:
                b = bytes(pkt)
                pkt.clear()
                vc_payload = None
                if b.startswith(b"\x03vorbis"):
                    vc_payload = b[7:]
                elif b.startswith(b"OpusTags"):
                    vc_payload = b[8:]
                elif len(b) > 4 and not b.startswith(b"\x7fFLAC") and (b[0] & 0x7F) == 4:
                    vc_payload = b[4:]
                if vc_payload is not None:
                    return _parse_vorbis_comment_block(vc_payload)
    return tags, pics


def _iter_mp4_boxes(fh, start: int, end: int):
    pos = start
    while pos + 8 <= end:
        fh.seek(pos)
        hdr = fh.read(8)
        if len(hdr) < 8:
            break
        sz, btype = struct.unpack(">I4s", hdr)
        hdr_len = 8
        if sz == 1:
            ext = fh.read(8)
            if len(ext) < 8:
                break
            sz = struct.unpack(">Q", ext)[0]
            hdr_len = 16
        elif sz == 0:
            sz = end - pos
        if sz < hdr_len or pos + sz > end:
            break
        yield btype, pos + hdr_len, pos + sz
        pos += sz


def _parse_mp4_ilst(
    fh, start: int, end: int
) -> tuple[dict[str, str], list[tuple[int, bytes]]]:
    tags: dict[str, str] = {}
    pics: list[tuple[int, bytes]] = []
    for atom, a_start, a_end in _iter_mp4_boxes(fh, start, end):
        for child, c_start, c_end in _iter_mp4_boxes(fh, a_start, a_end):
            if child != b"data" or c_end - c_start < 8:
                continue
            pay_len = c_end - c_start - 8
            if pay_len <= 0 or pay_len > _MAX_META_BYTES:
                continue
            fh.seek(c_start)
            type_flag = struct.unpack(">I", fh.read(4))[0] & 0xFFFFFF
            fh.seek(c_start + 8)
            payload = fh.read(pay_len)
            if atom == b"covr":
                pics.append((3, payload))
                break
            dst = _MP4_KEYS.get(atom)
            if not dst or dst in tags:
                continue
            if atom in (b"trkn", b"disk") and len(payload) >= 4:
                num = struct.unpack_from(">H", payload, 2)[0]
                total = (struct.unpack_from(">H", payload, 4)[0]
                         if len(payload) >= 6 else 0)
                if num > 0:
                    tags[dst] = f"{num}/{total}" if total > 0 else str(num)
            elif type_flag in (1, 2) or atom.startswith(b"\xa9") or atom == b"aART":
                val = payload.decode("utf-8", "replace").strip("\x00").strip()
                if val:
                    tags[dst] = val
    return tags, pics


def _parse_mp4_file(fh) -> tuple[dict[str, str], list[tuple[int, bytes]]]:
    fh.seek(0, os.SEEK_END)
    fsize = fh.tell()
    for btype, s, e in _iter_mp4_boxes(fh, 0, fsize):
        if btype != b"moov":
            continue
        for c1, s1, e1 in _iter_mp4_boxes(fh, s, e):
            if c1 != b"udta":
                continue
            for c2, s2, e2 in _iter_mp4_boxes(fh, s1, e1):
                if c2 != b"meta" or e2 - s2 < 4:
                    continue
                # ISO BMFF meta box starts with 4-byte version/flags
                for c3, s3, e3 in _iter_mp4_boxes(fh, s2 + 4, e2):
                    if c3 == b"ilst":
                        return _parse_mp4_ilst(fh, s3, e3)
    return {}, []


def _parse_wav_id3(fh) -> tuple[dict[str, str], list[tuple[int, bytes]]]:
    fh.seek(0, os.SEEK_END)
    fsize = fh.tell()
    fh.seek(12)
    while fh.tell() + 8 <= fsize:
        hdr = fh.read(8)
        if len(hdr) < 8:
            break
        cid = hdr[:4]
        size = struct.unpack("<I", hdr[4:])[0]
        if cid in (b"id3 ", b"ID3 "):
            if 0 < size <= _MAX_META_BYTES:
                return _parse_id3v2(fh.read(size))
            return {}, []
        skip = size + (size & 1)
        if skip < 0 or fh.tell() + skip > fsize:
            break
        fh.seek(skip, os.SEEK_CUR)
    return {}, []


def _parse_aiff_id3(fh) -> tuple[dict[str, str], list[tuple[int, bytes]]]:
    fh.seek(0, os.SEEK_END)
    fsize = fh.tell()
    fh.seek(12)
    while fh.tell() + 8 <= fsize:
        hdr = fh.read(8)
        if len(hdr) < 8:
            break
        cid = hdr[:4]
        size = struct.unpack(">I", hdr[4:])[0]
        if cid in (b"ID3 ", b"id3 "):
            if 0 < size <= _MAX_META_BYTES:
                return _parse_id3v2(fh.read(size))
            return {}, []
        skip = size + (size & 1)
        if skip < 0 or fh.tell() + skip > fsize:
            break
        fh.seek(skip, os.SEEK_CUR)
    return {}, []


def _parse_dsf_id3(fh) -> tuple[dict[str, str], list[tuple[int, bytes]]]:
    fh.seek(0)
    hdr = fh.read(28)
    if len(hdr) < 28 or hdr[:4] != b"DSD ":
        return {}, []
    meta_off = struct.unpack_from("<Q", hdr, 20)[0]
    if meta_off <= 0:
        return {}, []
    fh.seek(meta_off)
    head = fh.read(10)
    if len(head) < 10 or head[:3] != b"ID3":
        return {}, []
    sz = _synchsafe32(head[6:10])
    if sz > _MAX_META_BYTES:
        return {}, []
    return _parse_id3v2(head + fh.read(sz))


def _parse_audio_file(path: str) -> tuple[dict[str, str], list[tuple[int, bytes]]]:
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
            if len(head) < 4:
                return {}, []
            if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
                return _parse_wav_id3(fh)
            if head[:4] == b"fLaC":
                return _parse_flac_file(fh)
            if head[:4] == b"OggS":
                return _parse_ogg_file(fh)
            if head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
                return _parse_aiff_id3(fh)
            if head[:4] == b"DSD ":
                return _parse_dsf_id3(fh)
            if len(head) >= 8 and head[4:8] == b"ftyp":
                return _parse_mp4_file(fh)
            if head[:3] == b"ID3" and len(head) >= 10:
                sz = _synchsafe32(head[6:10])
                if sz <= _MAX_META_BYTES:
                    fh.seek(0)
                    tags, pics = _parse_id3v2(fh.read(10 + sz))
                    if not tags:
                        tags = _parse_id3v1_tail(fh)
                    return tags, pics
            # MP3 without ID3v2 header: check ID3v1 tail
            if path.lower().endswith(".mp3"):
                return _parse_id3v1_tail(fh), []
    except (OSError, struct.error, ValueError):
        return {}, []
    return {}, []


def embedded_cover(path: str) -> bytes:
    """Return embedded front-cover artwork bytes (or b"" when absent)."""
    try:
        _tags, pics = _parse_audio_file(path)
        if not pics:
            return b""
        for ptype, data in pics:
            if ptype == 3 and data:
                return data
        return pics[0][1]
    except Exception:
        return b""


def riff_info(path: str) -> dict:
    """RIFF INFO (LIST-INFO) tags — common in archival WAV files."""
    out: dict[str, str] = {}
    try:
        with open(path, "rb") as fh:
            head = fh.read(12)
            if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
                return out
            while True:
                hdr = fh.read(8)
                if len(hdr) < 8:
                    break
                cid = hdr[:4]
                size = struct.unpack("<I", hdr[4:])[0]
                if cid == b"LIST":
                    ltype = fh.read(4)
                    rest = max(0, size - 4)
                    if ltype == b"INFO":
                        while rest >= 8:
                            sid = fh.read(4)
                            if len(sid) < 4:
                                break
                            ln_raw = fh.read(4)
                            if len(ln_raw) < 4:
                                break
                            ln = struct.unpack("<I", ln_raw)[0]
                            if ln > rest - 8 or ln > 1_048_576:
                                break
                            val = fh.read(ln)
                            pad = ln & 1
                            if pad:
                                fh.read(pad)
                            rest -= 8 + ln + pad
                            out[sid.decode("latin-1")] = decode_id3_text(val)
                        break
                    if rest:
                        fh.seek(rest + (size & 1), 1)
                    continue
                fh.seek(size + (size & 1), 1)
    except (OSError, struct.error, ValueError):
        return out
    return out


def _first_text(val) -> str:
    """Normalize single/list/MP4-tuple tag values to a printable string."""
    if isinstance(val, (list, tuple)):
        val = val[0] if val else None
    if val is None:
        return ""
    if isinstance(val, tuple) and len(val) >= 1 and isinstance(val[0], int):
        num = int(val[0])
        if num <= 0:
            return ""
        if len(val) >= 2 and isinstance(val[1], int) and val[1] > 0:
            return f"{num}/{val[1]}"
        return str(num)
    if isinstance(val, (bytes, bytearray, list, tuple)):
        return ""
    try:
        return str(val).strip()
    except Exception:
        return ""


def read_tags(path: str) -> dict:
    """Read normalized TIT2/TPE1/TALB/TPE2/TRCK/TPOS/TDRC/TCON tags.

    Prefers container metadata (ID3v2, FLAC VorbisComment, Ogg, MP4 atoms),
    falling back to WAV RIFF LIST-INFO.
    """
    tags, _pics = _parse_audio_file(path)
    if not tags:
        info = riff_info(path)
        conv = {
            "INAM": "TIT2", "IART": "TPE1", "IPRD": "TALB",
            "IGNR": "TCON", "ICRD": "TDRC", "ITRK": "TRCK",
            "IPRT": "TPOS",
        }
        for sid, key in conv.items():
            if sid in info:
                tags[key] = info[sid]
    return tags


def find_cover(directory: str) -> str:
    """Measured order: cover.jpg -> folder.jpg (case-insensitive) -> others."""
    try:
        entries = os.listdir(directory)
    except OSError:
        return ""
    low = {e.lower(): e for e in entries}
    for want in COVER_NAMES:
        hit = low.get(want)
        if hit and not hit.lower().endswith(".ini"):
            return os.path.join(directory, hit)
    for e in entries:
        if e.lower().startswith("albumart_") and e.lower().endswith(
                "_large.jpg"):
            return os.path.join(directory, e)
    return ""
