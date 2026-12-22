"""
Shared video color metadata parsing, NCLC mapping, and FFmpeg color/HDR filter builders.

Used across app/render_adapter.py, app/video_utils.py, and src/tt_video_editor/core.py
so web renders, previews, and CLI renders stay strictly consistent.
"""

from typing import Any, Dict, Optional, Tuple

UNKNOWN_COLOR_TAGS = {"", "unknown", "unspecified", "reserved"}

NCLC_PRIMARIES_MAP = {
    "bt709": 1,
    "bt470m": 4,
    "bt470bg": 5,
    "smpte170m": 6,
    "smpte240m": 7,
    "film": 8,
    "bt2020": 9,
    "smpte428": 10,
    "smpte431": 11,
    "smpte432": 12,
}

NCLC_TRANSFER_MAP = {
    "bt709": 1,
    "gamma22": 4,
    "bt470m": 4,
    "gamma28": 5,
    "bt470bg": 5,
    "smpte170m": 6,
    "smpte240m": 7,
    "linear": 8,
    "log100": 9,
    "log316": 10,
    "iec61966-2-4": 11,
    "bt1361e": 12,
    "iec61966-2-1": 13,
    "bt2020-10": 14,
    "bt2020-12": 15,
    "smpte2084": 16,
    "arib-std-b67": 18,
}

NCLC_MATRIX_MAP = {
    "gbr": 0,
    "bt709": 1,
    "fcc": 4,
    "bt470bg": 5,
    "smpte170m": 6,
    "smpte240m": 7,
    "ycgco": 8,
    "bt2020nc": 9,
    "bt2020c": 10,
}

SCALE_MATRIX_MAP = {
    "bt709": "bt709",
    "fcc": "fcc",
    "bt470bg": "bt470",
    "bt470": "bt470",
    "bt601": "bt601",
    "smpte170m": "smpte170m",
    "smpte240m": "smpte240m",
    "bt2020nc": "bt2020",
    "bt2020c": "bt2020",
    "bt2020": "bt2020",
}

HDR_TRANSFER_FUNCTIONS = {"arib-std-b67", "smpte2084"}

# Explicit whitelists empirically verified to work cleanly in both vf_setparams and vf_zscale
SETPARAMS_PRIMARIES_WHITELIST = {
    "bt709",
    "bt470m",
    "bt470bg",
    "smpte170m",
    "smpte240m",
    "bt2020",
    "smpte431",
    "smpte432",
}

SETPARAMS_TRANSFER_MAP = {
    "bt709": "bt709",
    "gamma22": "bt470m",
    "bt470m": "bt470m",
    "gamma28": "bt470bg",
    "bt470bg": "bt470bg",
    "smpte170m": "smpte170m",
    "smpte240m": "smpte240m",
    "linear": "linear",
    "iec61966-2-1": "iec61966-2-1",
    "bt2020-10": "bt2020-10",
    "bt2020-12": "bt2020-12",
    "smpte2084": "smpte2084",
    "arib-std-b67": "arib-std-b67",
}

SETPARAMS_MATRIX_WHITELIST = {
    "bt709",
    "fcc",
    "bt470bg",
    "smpte170m",
    "smpte240m",
    "bt2020nc",
    "bt2020c",
}


def normalize_color_tag(value: Optional[str]) -> Optional[str]:
    """Normalizes an ffprobe color metadata string, returning None for missing/unknown values."""
    if not value or not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    if cleaned in UNKNOWN_COLOR_TAGS:
        return None
    return cleaned


def parse_stream_color_metadata(stream: Dict[str, Any]) -> Dict[str, Any]:
    """
    Extracts normalized color metadata and HDR/wide-gamut status from an ffprobe video stream dict.

    Treats 'unknown', 'unspecified', 'reserved', and missing tags uniformly.
    Detects HDR / BT.2020 wide-gamut streams even when only a subset of tags is present.
    """
    cs = normalize_color_tag(stream.get("color_space"))
    ct = normalize_color_tag(stream.get("color_transfer"))
    cp = normalize_color_tag(stream.get("color_primaries"))

    color_space = cs or "bt709"
    color_trc = ct or "bt709"
    color_primaries = cp or "bt709"

    is_hdr = (
        color_trc in HDR_TRANSFER_FUNCTIONS
        or "bt2020" in color_space
        or "bt2020" in color_primaries
        or "bt2020" in color_trc
    )

    if is_hdr:
        # Fill missing space/primaries with BT.2020 defaults rather than bt709
        if cs is None:
            color_space = "bt2020nc"
        if cp is None:
            color_primaries = "bt2020"

    return {
        "color_space": color_space,
        "color_trc": color_trc,
        "color_primaries": color_primaries,
        "is_hdr": is_hdr,
    }


def get_nclc_codes(
    color_primaries: Optional[str],
    color_trc: Optional[str],
    color_space: Optional[str],
) -> Tuple[int, int, int]:
    """Maps string color metadata names to integer NCLC VUI codes (defaults to BT.709 = 1/1/1)."""
    cp_key = normalize_color_tag(color_primaries) or "bt709"
    ct_key = normalize_color_tag(color_trc) or "bt709"
    cs_key = normalize_color_tag(color_space) or "bt709"
    cp = NCLC_PRIMARIES_MAP.get(cp_key, 1)
    ct = NCLC_TRANSFER_MAP.get(ct_key, 1)
    cs = NCLC_MATRIX_MAP.get(cs_key, 1)
    return cp, ct, cs


def get_scale_color_matrix(color_space: Optional[str]) -> str:
    """Maps a color space string to a valid FFmpeg vf_scale out_color_matrix value."""
    cs_key = normalize_color_tag(color_space) or "bt709"
    return SCALE_MATRIX_MAP.get(cs_key, "bt709")


HDR_SDR_TARGET_PRIMARIES = "bt709"
HDR_SDR_TARGET_TRANSFER = "iec61966-2-1"  # sRGB (NCLC 13): avoids macOS 1-1-1 gamma 1.96 lift
HDR_SDR_TARGET_SPACE = "bt709"


def resolve_output_color_metadata(
    color_primaries: Optional[str],
    color_trc: Optional[str],
    color_space: Optional[str],
    is_hdr: bool = False,
) -> Tuple[str, str, str]:
    """
    Returns target output (color_primaries, color_trc, color_space).
    HDR and BT.2020 wide-gamut sources are normalized to BT.709 primaries/matrix with
    sRGB transfer (iec61966-2-1 / NCLC 1-13-1) so clips, scoreboard overlays, game cards,
    and previews avoid macOS ColorSync's 1-1-1 gamma 1.96 lift and match across platforms.
    """
    if is_hdr:
        return HDR_SDR_TARGET_PRIMARIES, HDR_SDR_TARGET_TRANSFER, HDR_SDR_TARGET_SPACE
    out_cp = normalize_color_tag(color_primaries) or "bt709"
    out_ct = normalize_color_tag(color_trc) or "bt709"
    out_cs = normalize_color_tag(color_space) or "bt709"
    return out_cp, out_ct, out_cs


def build_h264_color_bsf(
    color_primaries: Optional[str],
    color_trc: Optional[str],
    color_space: Optional[str],
    full_range: bool = False,
) -> str:
    """Constructs the h264_metadata bitstream filter string with NCLC codes and explicit range flag."""
    cp, ct, cs = get_nclc_codes(color_primaries, color_trc, color_space)
    range_flag = 1 if full_range else 0
    return (
        f"h264_metadata=colour_primaries={cp}"
        f":transfer_characteristics={ct}"
        f":matrix_coefficients={cs}"
        f":video_full_range_flag={range_flag}"
    )


def build_hdr_to_sdr_filter(
    width: Optional[Any],
    height: Optional[Any],
    source_color_primaries: Optional[str] = "bt2020",
    source_color_trc: Optional[str] = "arib-std-b67",
    source_color_space: Optional[str] = "bt2020nc",
) -> str:
    """
    Constructs an FFmpeg filter chain converting HDR (HLG / PQ) or BT.2020 wide-gamut
    footage cleanly to BT.709 / sRGB (iec61966-2-1) limited-range (TV) yuv420p with SAR 1:1.

    Only applies Hable HDR tone-mapping when source_color_trc is a true HDR transfer
    (arib-std-b67 / smpte2084). Non-HDR wide-gamut streams (e.g. BT.2020 SDR) are
    gamut-mapped directly to BT.709/sRGB without darkening SDR luminance via tonemap.
    """
    src_cp = normalize_color_tag(source_color_primaries)
    src_ct = normalize_color_tag(source_color_trc)
    src_cs = normalize_color_tag(source_color_space)

    has_hdr_transfer = src_ct in HDR_TRANSFER_FUNCTIONS

    sp_cp = src_cp if (src_cp in SETPARAMS_PRIMARIES_WHITELIST) else "bt2020"
    sp_ct = SETPARAMS_TRANSFER_MAP.get(src_ct or "", "bt709")
    sp_cs = src_cs if (src_cs in SETPARAMS_MATRIX_WHITELIST) else "bt2020nc"

    size_prefix = f"w={width}:h={height}:" if (width is not None and height is not None) else ""
    setparams = f"setparams=color_primaries={sp_cp}:color_trc={sp_ct}:colorspace={sp_cs}"

    if not has_hdr_transfer:
        return (
            f"{setparams},"
            f"zscale={size_prefix}p={HDR_SDR_TARGET_PRIMARIES}:t={HDR_SDR_TARGET_TRANSFER}:m={HDR_SDR_TARGET_SPACE}:r=tv,"
            f"format=yuv420p,setsar=1"
        )

    return (
        f"{setparams},"
        f"zscale={size_prefix}t=linear:npl=100,"
        f"format=gbrpf32le,"
        f"zscale=p={HDR_SDR_TARGET_PRIMARIES},"
        f"tonemap=tonemap=hable:desat=0,"
        f"zscale=t={HDR_SDR_TARGET_TRANSFER}:m={HDR_SDR_TARGET_SPACE}:r=tv,"
        f"format=yuv420p,setsar=1"
    )


def build_card_video_filter(width: int, height: int, output_color_space: Optional[str]) -> str:
    """Builds the video filter converting an sRGB full-range PNG card to TV-range yuv420p with SAR 1:1."""
    scale_matrix = get_scale_color_matrix(output_color_space)
    return f"scale={width}:{height}:in_range=pc:out_color_matrix={scale_matrix}:out_range=tv,format=yuv420p,setsar=1"


def build_sdr_clip_video_filter(width: int, height: int) -> str:
    """Builds the video filter for SDR video clips without overriding untagged YUV color matrix."""
    return f"scale={width}:{height}:out_range=tv,format=yuv420p,setsar=1"


def build_overlay_video_filter(output_color_space: Optional[str]) -> str:
    """Builds the video filter converting an RGBA full-range scoreboard PNG to TV-range yuva420p."""
    scale_matrix = get_scale_color_matrix(output_color_space)
    return f"scale=in_range=pc:out_color_matrix={scale_matrix}:out_range=tv,format=yuva420p"
