"""
H.264 Annex-B GOP → fragmented MP4 (ISO BMFF) for Media Source Extensions.

Lance stores each camera GOP as one Annex-B blob. Instead of remuxing a whole
episode into an MP4 before the page can open, each GOP becomes one
self-contained `moof+mdat` media segment that the browser appends on demand.

Frame-exact contract: every sample has the same integer duration and a segment
starts at `first_frame * sample_duration`, so video frame K is displayed at
exactly `K * sample_duration / timescale` no matter which GOPs were appended
or in what order. No ffmpeg, no timestamps derived from the bitstream.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

_NAL_SLICE = 1
_NAL_IDR = 5
_NAL_SPS = 7
_NAL_PPS = 8
_NAL_AUD = 9

# Sample flags (ISO/IEC 14496-12 §8.8.3.1).
_FLAGS_SYNC = 0x02000000  # sample_depends_on = 2 (I picture)
_FLAGS_NON_SYNC = 0x01010000  # sample_depends_on = 1, sample_is_non_sync_sample

# Profiles whose avcC carries chroma format / bit depth (ISO/IEC 14496-15 §5.3.3.1.2).
_HIGH_PROFILES = frozenset({100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134})


@dataclass(frozen=True)
class AccessUnit:
    """One coded picture: its NAL units (no start codes) in bitstream order."""

    nals: tuple[bytes, ...]
    is_idr: bool


@dataclass(frozen=True)
class SpsInfo:
    width: int
    height: int
    profile_idc: int
    chroma_format_idc: int
    bit_depth_luma: int
    bit_depth_chroma: int


def iter_nals(data: bytes):
    """Yield the NAL units of an Annex-B byte stream, without start codes."""
    start = data.find(b"\x00\x00\x01")
    while start >= 0:
        start += 3
        nxt = data.find(b"\x00\x00\x01", start)
        # Zero bytes before the next start code are padding (or the first byte of
        # a 4-byte start code); a NAL never ends in 0x00 because of the RBSP stop bit.
        nal = (data[start:] if nxt < 0 else data[start:nxt]).rstrip(b"\x00")
        if nal:
            yield nal
        start = nxt


def split_access_units(data: bytes) -> list[AccessUnit]:
    """Group an Annex-B stream into access units (one per coded frame)."""
    units: list[AccessUnit] = []
    current: list[bytes] = []
    has_vcl = False
    is_idr = False

    def flush() -> None:
        nonlocal current, has_vcl, is_idr
        if has_vcl:
            units.append(AccessUnit(tuple(current), is_idr))
            current = []
        # NALs seen before any slice (e.g. a trailing AUD) stay with the next AU.
        has_vcl = False
        is_idr = False

    for nal in iter_nals(data):
        nal_type = nal[0] & 0x1F
        is_vcl = nal_type in (_NAL_SLICE, _NAL_IDR)
        if has_vcl:
            # A new picture starts at the first non-slice NAL after a slice, or at
            # a slice whose first_mb_in_slice is 0 (ue(v) "1" → top bit set).
            first_slice_of_picture = is_vcl and len(nal) > 1 and bool(nal[1] & 0x80)
            if not is_vcl or first_slice_of_picture:
                flush()
        current.append(nal)
        if is_vcl:
            has_vcl = True
            is_idr = is_idr or nal_type == _NAL_IDR
    flush()
    return units


def has_b_slices(data: bytes) -> bool:
    """True if an Annex-B stream contains B slices.

    Media segments carry samples in decode order without composition offsets,
    which shows frames in display order only when there are no B-frames.
    """
    for nal in iter_nals(data):
        if nal[0] & 0x1F == _NAL_SLICE:
            r = _BitReader(nal[1:16].replace(b"\x00\x00\x03", b"\x00\x00"))
            r.ue()  # first_mb_in_slice
            if r.ue() % 5 == 1:  # slice_type: P=0, B=1, I=2, SP=3, SI=4 (+5 = same type for all slices)
                return True
    return False


def find_parameter_sets(data: bytes) -> tuple[bytes, bytes]:
    """Return the first (SPS, PPS) found in an Annex-B stream."""
    sps = pps = None
    for nal in iter_nals(data):
        nal_type = nal[0] & 0x1F
        if nal_type == _NAL_SPS and sps is None:
            sps = nal
        elif nal_type == _NAL_PPS and pps is None:
            pps = nal
        if sps is not None and pps is not None:
            return sps, pps
        if nal_type in (_NAL_SLICE, _NAL_IDR):
            break
    raise ValueError("H.264 stream has no SPS/PPS before its first slice")


class _BitReader:
    def __init__(self, data: bytes):
        self._data = data
        self._pos = 0

    def bit(self) -> int:
        byte = self._data[self._pos >> 3]
        value = (byte >> (7 - (self._pos & 7))) & 1
        self._pos += 1
        return value

    def bits(self, n: int) -> int:
        value = 0
        for _ in range(n):
            value = (value << 1) | self.bit()
        return value

    def ue(self) -> int:
        zeros = 0
        while self.bit() == 0:
            zeros += 1
        return (1 << zeros) - 1 + self.bits(zeros)

    def se(self) -> int:
        value = self.ue()
        return (value + 1) // 2 if value & 1 else -(value // 2)


def parse_sps(sps: bytes) -> SpsInfo:
    """Decode picture size and chroma/bit-depth info from an SPS NAL unit."""
    rbsp = sps[1:].replace(b"\x00\x00\x03", b"\x00\x00")  # drop emulation prevention
    r = _BitReader(rbsp)
    profile_idc = r.bits(8)
    r.bits(16)  # constraint flags + level_idc
    r.ue()  # seq_parameter_set_id
    chroma_format_idc = 1
    bit_depth_luma = bit_depth_chroma = 8
    if profile_idc in _HIGH_PROFILES:
        chroma_format_idc = r.ue()
        if chroma_format_idc == 3:
            r.bit()  # separate_colour_plane_flag
        bit_depth_luma = r.ue() + 8
        bit_depth_chroma = r.ue() + 8
        r.bit()  # qpprime_y_zero_transform_bypass_flag
        if r.bit():  # seq_scaling_matrix_present_flag
            for i in range(8 if chroma_format_idc != 3 else 12):
                if r.bit():
                    last = nxt = 8
                    for _ in range(16 if i < 6 else 64):
                        if nxt:
                            nxt = (last + r.se()) % 256
                        last = nxt or last
    r.ue()  # log2_max_frame_num_minus4
    pic_order_cnt_type = r.ue()
    if pic_order_cnt_type == 0:
        r.ue()
    elif pic_order_cnt_type == 1:
        r.bit()
        r.se()
        r.se()
        for _ in range(r.ue()):
            r.se()
    r.ue()  # max_num_ref_frames
    r.bit()  # gaps_in_frame_num_value_allowed_flag
    width_mbs = r.ue() + 1
    height_map_units = r.ue() + 1
    frame_mbs_only = r.bit()
    if not frame_mbs_only:
        r.bit()  # mb_adaptive_frame_field_flag
    r.bit()  # direct_8x8_inference_flag
    crop_l = crop_r = crop_t = crop_b = 0
    if r.bit():  # frame_cropping_flag
        crop_l, crop_r, crop_t, crop_b = r.ue(), r.ue(), r.ue(), r.ue()
    sub_w = 1 if chroma_format_idc in (0, 3) else 2
    sub_h = 2 if chroma_format_idc == 1 else 1
    crop_unit_x = sub_w
    crop_unit_y = sub_h * (2 - frame_mbs_only)
    return SpsInfo(
        width=width_mbs * 16 - crop_unit_x * (crop_l + crop_r),
        height=height_map_units * 16 * (2 - frame_mbs_only) - crop_unit_y * (crop_t + crop_b),
        profile_idc=profile_idc,
        chroma_format_idc=chroma_format_idc,
        bit_depth_luma=bit_depth_luma,
        bit_depth_chroma=bit_depth_chroma,
    )


def codec_string(sps: bytes) -> str:
    """RFC 6381 codec id for `MediaSource.addSourceBuffer`, e.g. ``avc1.42c01f``."""
    return f"avc1.{sps[1]:02x}{sps[2]:02x}{sps[3]:02x}"


# ---------------------------------------------------------------------------
# Box writers
# ---------------------------------------------------------------------------

_MATRIX = struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)


def _box(box_type: bytes, *payload: bytes) -> bytes:
    body = b"".join(payload)
    return struct.pack(">I4s", 8 + len(body), box_type) + body


def _full_box(box_type: bytes, version: int, flags: int, *payload: bytes) -> bytes:
    return _box(box_type, struct.pack(">I", (version << 24) | flags), *payload)


def _avcc(sps: bytes, pps: bytes, info: SpsInfo) -> bytes:
    body = bytes([1, sps[1], sps[2], sps[3], 0xFF, 0xE1])  # 4-byte NAL lengths, 1 SPS
    body += struct.pack(">H", len(sps)) + sps + b"\x01" + struct.pack(">H", len(pps)) + pps
    if info.profile_idc in _HIGH_PROFILES:
        body += bytes(
            [0xFC | info.chroma_format_idc, 0xF8 | (info.bit_depth_luma - 8), 0xF8 | (info.bit_depth_chroma - 8), 0]
        )
    return _box(b"avcC", body)


def init_segment(sps: bytes, pps: bytes, timescale: int) -> bytes:
    """Build the `ftyp+moov` initialization segment for one video track."""
    info = parse_sps(sps)
    avc1 = _box(
        b"avc1",
        bytes(6),
        struct.pack(">H", 1),  # data_reference_index
        bytes(16),
        struct.pack(">HH", info.width, info.height),
        struct.pack(">II", 0x00480000, 0x00480000),  # 72 dpi
        bytes(4),
        struct.pack(">H", 1),  # frame_count
        bytes(32),  # compressorname
        struct.pack(">Hh", 0x0018, -1),
        _avcc(sps, pps, info),
    )
    stbl = _box(
        b"stbl",
        _full_box(b"stsd", 0, 0, struct.pack(">I", 1), avc1),
        _full_box(b"stts", 0, 0, bytes(4)),
        _full_box(b"stsc", 0, 0, bytes(4)),
        _full_box(b"stsz", 0, 0, bytes(8)),
        _full_box(b"stco", 0, 0, bytes(4)),
    )
    minf = _box(
        b"minf",
        _full_box(b"vmhd", 0, 1, bytes(8)),
        _box(b"dinf", _full_box(b"dref", 0, 0, struct.pack(">I", 1), _full_box(b"url ", 0, 1))),
        stbl,
    )
    mdia = _box(
        b"mdia",
        _full_box(b"mdhd", 0, 0, struct.pack(">IIIIHH", 0, 0, timescale, 0, 0x55C4, 0)),
        _full_box(b"hdlr", 0, 0, bytes(4), b"vide", bytes(12), b"VideoHandler\x00"),
        minf,
    )
    tkhd = _full_box(
        b"tkhd",
        0,
        3,  # track_enabled | track_in_movie
        struct.pack(">IIIII", 0, 0, 1, 0, 0),  # creation, modification, track_ID, reserved, duration
        bytes(8),
        struct.pack(">hhhH", 0, 0, 0, 0),
        _MATRIX,
        struct.pack(">II", info.width << 16, info.height << 16),
    )
    mvhd = _full_box(
        b"mvhd",
        0,
        0,
        struct.pack(">IIII", 0, 0, timescale, 0),
        struct.pack(">IH", 0x00010000, 0x0100),
        bytes(10),
        _MATRIX,
        bytes(24),
        struct.pack(">I", 2),  # next_track_ID
    )
    mvex = _box(b"mvex", _full_box(b"trex", 0, 0, struct.pack(">IIIII", 1, 1, 0, 0, 0)))
    ftyp = _box(b"ftyp", b"isom", struct.pack(">I", 0x200), b"isomiso6avc1mp41")
    return ftyp + _box(b"moov", mvhd, _box(b"trak", tkhd, mdia), mvex)


def media_segment(units: list[AccessUnit], sequence: int, first_frame: int, sample_duration: int) -> bytes:
    """Build one `moof+mdat` segment whose first sample is video frame `first_frame`."""
    samples = [b"".join(struct.pack(">I", len(nal)) + nal for nal in unit.nals) for unit in units]

    def moof(data_offset: int) -> bytes:
        trun = _full_box(
            b"trun",
            0,
            0x000001 | 0x000200 | 0x000400,  # data-offset, sample-size, sample-flags
            struct.pack(">Ii", len(samples), data_offset),
            *(
                struct.pack(">II", len(sample), _FLAGS_SYNC if unit.is_idr else _FLAGS_NON_SYNC)
                for sample, unit in zip(samples, units, strict=True)
            ),
        )
        traf = _box(
            b"traf",
            # default-base-is-moof | default-sample-duration
            _full_box(b"tfhd", 0, 0x020000 | 0x000008, struct.pack(">II", 1, sample_duration)),
            _full_box(b"tfdt", 1, 0, struct.pack(">Q", first_frame * sample_duration)),
            trun,
        )
        return _box(b"moof", _full_box(b"mfhd", 0, 0, struct.pack(">I", sequence)), traf)

    # trun's data_offset points from the start of moof to the first sample byte.
    header = moof(len(moof(0)) + 8)
    return header + _box(b"mdat", *samples)
