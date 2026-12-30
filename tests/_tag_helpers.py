"""Pure-Python audio tag fixture writers for tests (zero GPL/mutagen deps)."""
from __future__ import annotations

import struct


def _synchsafe(n: int) -> bytes:
    return bytes([
        (n >> 21) & 0x7F,
        (n >> 14) & 0x7F,
        (n >> 7) & 0x7F,
        n & 0x7F,
    ])


def build_id3v23(
    tags: dict[str, str] | None = None,
    *,
    apic: bytes | None = None,
    apic_mime: str = "image/jpeg",
    apic_type: int = 3,
    apic_desc: str = "",
) -> bytes:
    """Build a valid ID3v2.3 tag blob with UTF-8 text frames and optional APIC."""
    frames = bytearray()
    for fid, val in (tags or {}).items():
        if not val:
            continue
        # ID3v2.3 uses encoding=1 (UTF-16 with BOM) for full Unicode; also
        # support UTF-8 encoding=3 (widely written by mutagen/ffmpeg).
        payload = b"\x03" + str(val).encode("utf-8")
        frames += fid.encode("ascii")[:4].ljust(4, b" ")
        frames += struct.pack(">I", len(payload)) + b"\x00\x00" + payload
    if apic is not None:
        payload = (
            b"\x00"
            + apic_mime.encode("latin-1")
            + b"\x00"
            + bytes([apic_type & 0xFF])
            + apic_desc.encode("latin-1")
            + b"\x00"
            + apic
        )
        frames += b"APIC" + struct.pack(">I", len(payload)) + b"\x00\x00" + payload
    return b"ID3\x03\x00\x00" + _synchsafe(len(frames)) + bytes(frames)


def write_wav_id3(
    path: str,
    *,
    tags: dict[str, str] | None = None,
    apic: bytes | None = None,
    apic_mime: str = "image/jpeg",
    apic_type: int = 3,
) -> None:
    """Append an ``id3 `` RIFF chunk to an existing WAV file."""
    with open(path, "rb") as fh:
        raw = bytearray(fh.read())
    assert raw[:4] == b"RIFF" and raw[8:12] == b"WAVE"
    if len(raw) & 1:
        raw.append(0)
    blob = build_id3v23(tags, apic=apic, apic_mime=apic_mime, apic_type=apic_type)
    raw += b"id3 " + struct.pack("<I", len(blob)) + blob
    if len(blob) & 1:
        raw.append(0)
    struct.pack_into("<I", raw, 4, len(raw) - 8)
    with open(path, "wb") as fh:
        fh.write(raw)


def write_mp3_id3(
    path: str,
    *,
    tags: dict[str, str] | None = None,
    apic: bytes | None = None,
) -> None:
    """Prepend (replacing any existing) ID3v2.3 header on an MP3 file."""
    with open(path, "rb") as fh:
        raw = fh.read()
    off = 0
    if raw[:3] == b"ID3" and len(raw) >= 10:
        sz = (
            ((raw[6] & 0x7F) << 21)
            | ((raw[7] & 0x7F) << 14)
            | ((raw[8] & 0x7F) << 7)
            | (raw[9] & 0x7F)
        )
        off = 10 + sz
    blob = build_id3v23(tags, apic=apic)
    with open(path, "wb") as fh:
        fh.write(blob + raw[off:])


def write_flac_metadata(
    path: str,
    *,
    tags: dict[str, str] | None = None,
    picture: bytes | None = None,
    picture_mime: str = "image/jpeg",
    picture_type: int = 3,
) -> None:
    """Inject VORBIS_COMMENT (type 4) and optional PICTURE (type 6) into FLAC."""
    with open(path, "rb") as fh:
        raw = fh.read()
    assert raw[:4] == b"fLaC"
    pos = 4
    kept: list[tuple[int, bytes]] = []
    while pos + 4 <= len(raw):
        hdr = raw[pos]
        last = bool(hdr & 0x80)
        btype = hdr & 0x7F
        blen = int.from_bytes(raw[pos + 1:pos + 4], "big")
        body = raw[pos + 4:pos + 4 + blen]
        pos += 4 + blen
        if btype not in (4, 6):
            kept.append((btype, body))
        if last:
            break
    audio_frames = raw[pos:]
    if tags:
        vendor = b"pure-player-test"
        vc = bytearray(struct.pack("<I", len(vendor)) + vendor)
        entries = [f"{k}={v}".encode() for k, v in tags.items() if v]
        vc += struct.pack("<I", len(entries))
        for e in entries:
            vc += struct.pack("<I", len(e)) + e
        kept.append((4, bytes(vc)))
    if picture is not None:
        mime_b = picture_mime.encode("ascii")
        pic = (
            struct.pack(">I", picture_type)
            + struct.pack(">I", len(mime_b))
            + mime_b
            + struct.pack(">I", 0)
            + struct.pack(">IIII", 0, 0, 0, 0)
            + struct.pack(">I", len(picture))
            + picture
        )
        kept.append((6, pic))
    out = bytearray(b"fLaC")
    for idx, (btype, body) in enumerate(kept):
        flag = (0x80 if idx == len(kept) - 1 else 0x00) | (btype & 0x7F)
        out.append(flag)
        out += len(body).to_bytes(3, "big")
        out += body
    out += audio_frames
    with open(path, "wb") as fh:
        fh.write(out)


def _mp4_box(btype: bytes, body: bytes) -> bytes:
    return struct.pack(">I", 8 + len(body)) + btype + body


def write_m4a_metadata(
    path: str,
    *,
    tags: dict[bytes, str | tuple[int, int]] | None = None,
    cover: bytes | None = None,
) -> None:
    """Append/replace udta/meta/ilst inside a trailing moov box of an M4A."""
    with open(path, "rb") as fh:
        raw = fh.read()
    pos = 0
    boxes: list[tuple[bytes, bytes]] = []
    while pos + 8 <= len(raw):
        sz = struct.unpack(">I", raw[pos:pos + 4])[0]
        bt = raw[pos + 4:pos + 8]
        if sz < 8:
            break
        boxes.append((bt, raw[pos + 8:pos + sz]))
        pos += sz
    items = bytearray()
    for atom, val in (tags or {}).items():
        if isinstance(val, tuple):
            num, total = val
            payload = struct.pack(">HHHH", 0, num, total, 0)
            data_box = _mp4_box(b"data", struct.pack(">II", 0, 0) + payload)
        else:
            payload = str(val).encode("utf-8")
            data_box = _mp4_box(b"data", struct.pack(">II", 1, 0) + payload)
        items += _mp4_box(atom, data_box)
    if cover is not None:
        flag = 14 if cover[:8] == b"\x89PNG\r\n\x1a\n" else 13
        items += _mp4_box(
            b"covr", _mp4_box(b"data", struct.pack(">II", flag, 0) + cover)
        )
    ilst = _mp4_box(b"ilst", bytes(items))
    hdlr = _mp4_box(
        b"hdlr",
        b"\x00" * 8 + b"mdirappl" + b"\x00" * 9,
    )
    meta = _mp4_box(b"meta", b"\x00\x00\x00\x00" + hdlr + ilst)
    udta = _mp4_box(b"udta", meta)

    out = bytearray()
    for bt, body in boxes:
        if bt == b"moov":
            # Strip any existing udta child inside moov then append fresh udta
            cpos = 0
            new_moov = bytearray()
            while cpos + 8 <= len(body):
                csz = struct.unpack(">I", body[cpos:cpos + 4])[0]
                cbt = body[cpos + 4:cpos + 8]
                if csz < 8:
                    break
                if cbt != b"udta":
                    new_moov += body[cpos:cpos + csz]
                cpos += csz
            new_moov += udta
            out += _mp4_box(b"moov", bytes(new_moov))
        else:
            out += _mp4_box(bt, body)
    with open(path, "wb") as fh:
        fh.write(out)
