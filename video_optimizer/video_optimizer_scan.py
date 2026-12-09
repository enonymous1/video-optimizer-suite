#!/usr/bin/env python3
"""
video_optimizer_scan.py
=======================
Recursively scan a directory for video files, extract metadata with ffprobe,
and emit a CSV + JSON report flagging files that are prime candidates for
storage optimization (e.g. H.264 -> HEVC/H.265 transcodes).

Engine
------
* ffprobe via :mod:`subprocess`, JSON output for reliable parsing.
* :class:`concurrent.futures.ThreadPoolExecutor` for parallel probing.
* Results are aggregated in the main thread (as_completed) and written once
  at the end, so no thread-safe file appending is needed at all.

Resilience
----------
* Every subprocess call and every file open uses encoding="utf-8"
  (with errors="replace" on subprocess reads) to avoid cp1252
  UnicodeDecodeError crashes on Windows.
* Missing metadata fields are tolerated: the probe is marked with an
  ``Error`` column and the scan continues.
* Per-file timeouts + graceful handling of corrupt/empty files.

Usage
-----
    video-scan --dir "D:\\Media\\Movies" --threads 8
    video-scan --dir /mnt/nas/videos --out-dir reports --min-size-mb 50
    video-scan --file "Movie.mkv" --out-dir reports
    video-scan --file "A.mkv" --file "B.mkv" --out-dir reports
    video-scan --file "F:\\Movies\\Warhammer*.mkv" --out-dir reports
    video-scan --files-from batch.txt --out-dir reports
    video-scan --file "Stargate (1994).mkv" --padding-check --out-dir reports

Dependencies: none (stdlib only). Optional: tqdm for a progress bar.
ffprobe (part of ffmpeg) must be installed and on PATH.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

# Shared console logger (see common.py): the same helper the converter
# and swap script use, so log formatting cannot drift between tools.
# The scanner runs from its own folder, where common.py sits next to
# it; keep a plain-print fallback so a lone copied scanner still runs.
try:
    from .common import log_msg as _log
except ImportError:  # pragma: no cover - lone scanner copy, no common.py
    _print_lock = threading.Lock()

    def _log(msg: str) -> None:
        with _print_lock:
            print(msg, flush=True)

# ---------------------------------------------------------------------------
# Optional progress bar
# ---------------------------------------------------------------------------
try:  # tqdm is a nice-to-have, not a hard dependency
    from tqdm import tqdm

    _HAS_TQDM = True
except ImportError:  # pragma: no cover
    tqdm = None  # type: ignore
    _HAS_TQDM = False

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------
VIDEO_EXTENSIONS = {
    ".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".flv", ".webm",
    ".ts", ".m2ts", ".mts", ".mpg", ".mpeg", ".vob", ".3gp", ".ogv",
    ".asf", ".rmvb",
}

# Heuristic "efficient H.264 bitrate ceiling" per vertical resolution (Mbps).
# A file whose H.264 bitrate sits well above these is spending bits that a
# modern codec (HEVC/AV1) would not need -- a prime transcode candidate.
BITRATE_TARGETS_MBPS = {
    2160: 15.0,   # 4K UHD
    1440: 8.0,    # 1440p
    1080: 4.5,    # 1080p
    720: 3.0,     # 720p
    480: 1.5,     # 480p
    360: 1.0,     # 360p / SD
}

FFPROBE_TIMEOUT_S = 120  # per-file ceiling; stuck probes don't stall the scan

# Estimated efficient HEVC bitrates (Mbps) per vertical resolution, used for
# the dry-run savings estimate. CONSERVATIVE targets, patched 2026-10-25:
# roughly two-thirds of the H.264 targets (~33% saving), not half.
# The old ~50% targets (e.g. 1080p at 2.25 Mbps) overpromised savings and
# risked smearing fine detail (miniatures, texture, grain) if anyone
# treated the estimate as an encode bitrate. These targets are an
# estimate only -- the converter encodes at constant quality (CRF/CQ),
# never at a fixed bitrate, so actual output bitrate varies with content.
HEVC_TARGETS_MBPS = {
    2160: 10.0,   # 4K UHD (was 8.0)
    1440: 5.5,    # 1440p (was 4.0)
    1080: 3.0,    # 1080p (was 2.25)
    720: 2.0,     # 720p (was 1.5)
    480: 1.0,     # 480p (was 0.75)
    360: 0.7,     # 360p / SD (was 0.5)
}

# Codecs where an HEVC transcode is the expected win. Modern codecs still get
# an estimate (a bloated encode is bloated regardless of codec), but expect
# diminishing returns and a generation-loss tradeoff there.
LEGACY_VIDEO_CODECS = {"H.264", "MPEG-4", "MPEG-2", "MPEG-1", "WMV", "VC-1"}

CSV_COLUMNS = [
    "Path", "Parent_Directory", "Filename",
    "Size_MB", "Size_GB",
    "Duration", "Duration_Seconds",
    "Container_Format",
    "Video_Codec", "Resolution", "Width", "Height", "Aspect_Ratio",
    "FPS", "Pixel_Format", "Bit_Depth", "Video_Bitrate_Mbps",
    "Audio_Codecs", "Audio_Channels", "Audio_Bitrate_Mbps",
    "Audio_Stream_Count", "Audio_Languages",
    "Subtitle_Stream_Count", "Subtitle_Codecs", "Subtitle_Languages",
    "NonEnglish_Audio_Tracks", "NonEnglish_Audio_Savings_MB",
    "Subtitle_Est_MB", "NonEnglish_Subtitle_Savings_MB",
    "Overall_Bitrate_Mbps",
    "Optimization_Candidate", "Candidate_Reason",
    "Bloat_Flags",
    "Cropdetect_Crop", "Crop_Bars",
    "Crop_Top_Px", "Crop_Bottom_Px", "Crop_Left_Px", "Crop_Right_Px",
    "Crop_Confidence_Pct",
    "Trailing_Black_Seconds", "Trailing_Silence_Seconds",
    "Trailing_Black_Silence_Seconds",
    "Longest_Black_Seconds", "Longest_Black_Start_Seconds",
    "Longest_Silence_Seconds", "Longest_Silence_Start_Seconds",
    "Last_Content_Seconds",
    "Estimated_HEVC_Bitrate_Mbps", "Estimated_New_Size_GB",
    "Estimated_Savings_GB", "Estimated_Savings_Pct",
    # Checklist columns, filled by hevc_convert.py and preserved across re-scans
    "Conversion_Status", "Converted_At_UTC", "Output_Path", "Actual_Savings_GB",
    "Error",
]

# Rows hevc_convert.py marks as done; the scanner preserves these per path.
CONVERTED_STATES = {"converted", "converted_no_subs"}

# ---------------------------------------------------------------------------
# ffprobe plumbing
# ---------------------------------------------------------------------------
def probe_file(path: Path) -> dict:
    """Run ffprobe on *path* and return the parsed JSON dict.

    Raises RuntimeError with a human-readable message on any failure so the
    caller can record the error in the report instead of crashing.
    """
    cmd = [
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",   # NEVER rely on locale default (cp1252 on Windows)
            errors="replace",   # replace undecodable bytes instead of raising
            timeout=FFPROBE_TIMEOUT_S,
        )
    except FileNotFoundError:
        raise RuntimeError("ffprobe not found on PATH (install ffmpeg)")
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"ffprobe timed out after {FFPROBE_TIMEOUT_S}s")
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip()[:200]
        raise RuntimeError(f"ffprobe failed (rc={proc.returncode}) {detail}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ffprobe emitted invalid JSON: {exc}")


# ---------------------------------------------------------------------------
# Metadata helpers
# ---------------------------------------------------------------------------
def _parse_fps(value: object) -> float | None:
    """Parse ffprobe's avg_frame_rate ('30000/1001', '25/1', '0/0') to float."""
    if not value or not isinstance(value, str):
        return None
    try:
        if "/" in value:
            num, den = value.split("/", 1)
            num, den = float(num), float(den)
            return num / den if den else None
        return float(value)
    except (ValueError, ZeroDivisionError):
        return None


def _aspect_ratio(stream: dict, width: int | None, height: int | None) -> str | None:
    """Prefer the container's display_aspect_ratio; fall back to reduced WxH."""
    dar = stream.get("display_aspect_ratio")
    if dar and dar not in ("0:0", "N/A"):
        return str(dar)
    if width and height:
        g = math.gcd(width, height)
        return f"{width // g}:{height // g}"
    return None


def _bit_depth(pix_fmt: str | None) -> int | None:
    """Infer bit depth from pixel format name ('yuv420p10le' -> 10).

    Suffixes first, never substrings: the old substring checks
    reported NV12 (an 8-bit format — the "12" is its 4:2:0 bits-per-
    pixel average, not its depth) as 12-bit, and would have done
    the same for any future format containing "12" or "10" in its
    name. Only explicit p10/p12/p16 suffixes claim those depths.
    """
    if not pix_fmt:
        return None
    low = pix_fmt.lower()
    for suffix, depth in (("p16le", 16), ("p16be", 16),
                          ("p12le", 12), ("p12be", 12),
                          ("p10le", 10), ("p10be", 10)):
        if low.endswith(suffix):
            return depth
    if low in ("nv12", "nv21") or low.startswith("nv"):
        return 8
    if "p" in low:  # yuv420p, yuv444p, ... -> 8-bit planar family
        return 8
    return None


def _codec_label(codec_name: str | None) -> str | None:
    """Normalize codec names to the labels the heuristic understands."""
    if not codec_name:
        return None
    c = codec_name.strip().lower()
    return {
        "h264": "H.264", "avc": "H.264", "avc1": "H.264",
        "hevc": "HEVC", "h265": "HEVC", "hev1": "HEVC", "hvc1": "HEVC",
        "av1": "AV1", "av01": "AV1",
        "vp9": "VP9",
        "mpeg4": "MPEG-4", "mpeg2video": "MPEG-2", "mpeg1video": "MPEG-1",
        "wmv3": "WMV", "vc1": "VC-1",
        "aac": "AAC", "ac3": "AC3", "eac3": "E-AC3",
        "truehd": "TrueHD", "dts": "DTS", "dca": "DTS",
        "mp3": "MP3", "flac": "FLAC", "pcm_s16le": "PCM", "opus": "Opus",
        "subrip": "SubRip", "srt": "SubRip",
        "ass": "ASS", "ssa": "SSA",
        "mov_text": "mov_text", "tx3g": "mov_text",
        "hdmv_pgs_subtitle": "PGS", "dvd_subtitle": "DVD",
        "webvtt": "WebVTT", "dvb_subtitle": "DVB",
    }.get(c, codec_name.upper())


def _stream_language(stream: dict) -> str:
    """ISO language tag from stream tags, or '?' when untagged.

    ffprobe reports e.g. 'eng', 'und' (undetermined). '?' is used
    instead of guessing when the container carries no tag at all --
    which is common for AAC tracks in MKV, as in the 2026-10-25
    Warhammer report where every audio track showed 'bitrate?' and
    no language.
    """
    tags = stream.get("tags") or {}
    return str(tags.get("language") or "?").strip() or "?"


_ENGLISH_LANGS = {"eng", "en", "english"}


def _packet_stream_sizes(path: Path) -> dict[int, int]:
    """Per-stream byte totals from packet headers (demux only,
    no decode). Fallback when neither NUMBER_OF_BYTES nor
    bit_rate is reported -- common for AAC/text subs in MKV.
    Reads the whole file, so callers use it only when a
    savings figure would otherwise be unknown."""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "packet=stream_index,size", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, timeout=900, check=False)
    sizes: dict[int, int] = {}
    if proc.returncode != 0:
        return sizes
    for line in proc.stdout.splitlines():
        parts = line.strip().split(",")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            idx = int(parts[0])
            sizes[idx] = sizes.get(idx, 0) + int(parts[1])
    return sizes


def _stream_est_mb(stream: dict, duration_s: float | None,
                   packet_sizes: dict[int, int] | None = None
                   ) -> float | None:
    """Estimated stream size in MB, or None when unknowable.

    Prefers the muxer's NUMBER_OF_BYTES tag (Matroska writes
    it per stream); falls back to bit_rate x duration. Text
    subtitles often have neither -- that stays unknown, not
    a guessed zero.
    """
    tags = stream.get("tags") or {}
    for key in ("NUMBER_OF_BYTES", "number_of_bytes"):
        try:
            return round(int(tags[key]) / 1e6, 2)
        except (KeyError, TypeError, ValueError):
            pass
    if packet_sizes and stream.get("index") in packet_sizes:
        return round(packet_sizes[stream["index"]] / 1e6, 2)
    try:
        bit_rate = float(stream.get("bit_rate") or 0)
    except (TypeError, ValueError):
        bit_rate = 0
    if bit_rate > 0 and duration_s:
        return round(bit_rate * duration_s / 8 / 1e6, 2)
    return None


def track_savings(streams: list[dict],
                  duration_s: float | None,
                  packet_sizes: dict[int, int] | None = None) -> dict:
    """What keeping only English tracks would save, in MB.

    Only tracks with a known non-English language count --
    untagged/undetermined tracks might be the English one,
    so they are never counted as removable. A savings figure
    is None (unknown) when a removable track's size cannot
    be estimated; 0.0 means checked, nothing removable.
    Subtitle_Est_MB is all embedded subtitles (the sidecar
    question: what removing even English would save).
    """
    def total(selected: list[dict]) -> float | None:
        if not selected:
            return 0.0
        sizes = [_stream_est_mb(s, duration_s, packet_sizes)
                 for s in selected]
        if any(s is None for s in sizes):
            return None
        return round(sum(sizes), 2)

    def non_english(kind: str) -> list[dict]:
        return [s for s in streams if s.get("codec_type") == kind
                and _stream_language(s).lower() not in _ENGLISH_LANGS
                and _stream_language(s) not in ("?", "und", "")]
    audio = non_english("audio")
    subs_all = [s for s in streams if s.get("codec_type") == "subtitle"]
    return {
        "NonEnglish_Audio_Tracks": len(audio),
        "NonEnglish_Audio_Savings_MB": total(audio),
        "Subtitle_Est_MB": total(subs_all),
        "NonEnglish_Subtitle_Savings_MB": total(non_english("subtitle")),
    }


def _stream_title(stream: dict) -> str | None:
    tags = stream.get("tags") or {}
    title = tags.get("title")
    return str(title).strip() if title and str(title).strip() else None


def _disposition_flags(stream: dict) -> list[str]:
    """Disposition flags that matter for replacement decisions.

    'default' = player picks this track by default; 'forced' = forced
    subtitles (e.g. alien dialogue only); 'hearing_impaired' /
    'visual_impaired' = accessibility tracks. Only flags set to 1
    are listed, in a stable order.
    """
    disp = stream.get("disposition") or {}
    order = ["default", "forced", "hearing_impaired", "visual_impaired",
             "comment", "original", "dub"]
    return [f for f in order if disp.get(f) == 1]


def _kbps_to_mbps(value: object) -> float | None:
    try:
        bps = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return round(bps / 1_000_000, 3) if bps > 0 else None


LOSSLESS_AUDIO_CODECS = {"flac", "alac", "truehd", "ape", "wavpack"}


def _is_lossless_audio(stream: dict) -> bool:
    """True for uncompressed/lossless audio: PCM, FLAC, ALAC, TrueHD,
    DTS-HD (profile carries the HD marker; plain DTS is lossy)."""
    raw = (stream.get("codec_name") or "").strip().lower()
    if raw.startswith("pcm") or raw in LOSSLESS_AUDIO_CODECS:
        return True
    if raw in ("dts", "dca"):
        profile = (stream.get("profile") or "").upper()
        return "HD" in profile  # DTS-HD MA / DTS-HD HRA
    return False


def _fmt_run_seconds(seconds: float) -> str:
    """Compact run length for a flag token: 45s, 12m30s, 1h01m01s."""
    total = round(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m{s:02d}s"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def compute_bloat_flags(row: dict, audio_streams: list[dict],
                        padding_flag_seconds: float = 30.0) -> list[str]:
    """Bloat flags for one row, from ffprobe stream data (never guessed).

    Values are "none" in the report when no flag applies; rows from
    older reports (no Bloat_Flags column at all) are unknown, not none.
    Baked-in black bars ARE flagged here, but only when cropdetect
    ran (opt-in --cropdetect): without it, Crop_Bars is None and no
    token is added. Trailing padding / long black & silence runs are
    likewise flagged only when the padding check ran (opt-in
    --padding-check): without it the Trailing_* / Longest_* columns
    are None and no token is added. Deliberately NOT flagged, because
    this scan cannot establish it: CBR vs VBR (ffprobe reports no
    reliable bitrate mode for most containers).
    A flag is a candidate for review, not an instruction to delete:
    a 7.1 track or a second language may be exactly what the owner
    wants, and the converter still copies audio unchanged -- these
    flags do not change any encoding, only the report.
    """
    flags: list[str] = []

    # ---- video: bitrate far above the target ---------------------------
    # Deliberately NOT a legacy-codec flag: every H.264 file would
    # then be "flagged", drowning the audio/bitrate signal, and the
    # candidate column already covers legacy codecs. Bloat flags are
    # for the extra waste on top of the codec choice.
    codec = (row.get("Video_Codec") or "").upper()
    vbr = row.get("Video_Bitrate_Mbps")
    height = row.get("Height")
    target = _target_for_height(height if isinstance(height, int) else None)
    if codec in LEGACY_VIDEO_CODECS:
        if vbr and target and vbr >= 1.5 * target:
            flags.append(f"high-video-bitrate:{vbr:.1f}Mbps-vs-{target:.1f}Mbps-target")
    elif codec in ("HEVC", "VP9", "AV1"):
        if vbr and target and vbr >= 2.0 * target:
            flags.append(f"high-video-bitrate:{vbr:.1f}Mbps-vs-{target:.1f}Mbps-target")

    # ---- audio: per-track ------------------------------------------------
    for a in audio_streams:
        label = _codec_label(a.get("codec_name")) or "?"
        lossless = _is_lossless_audio(a)
        if lossless:
            flags.append(f"lossless-audio:{label}")
        try:
            sr = int(a.get("sample_rate") or 0)
        except (TypeError, ValueError):
            sr = 0
        if sr > 48000:
            flags.append(f"high-sample-rate:{sr}Hz")
        ch = a.get("channels")
        if isinstance(ch, int) and ch >= 8:  # 7.1 and up
            flags.append(f"surround-{ch}ch")
        # High lossy bitrate only: lossless tracks are already flagged
        # above, and their bitrate is inherent, not a separate surprise.
        br = _kbps_to_mbps(a.get("bit_rate"))
        if br and br > 1.0 and not lossless:
            flags.append(f"high-audio-bitrate:{br:.2f}Mbps")

    # ---- baked-in black bars (only when cropdetect ran) ----------------
    if row.get("Crop_Bars") in ("letterbox", "pillarbox", "both"):
        flags.append(f"baked-in-bars:{row.get('Cropdetect_Crop') or row['Crop_Bars']}")

    # ---- trailing padding / long runs (only when padding check ran) -----
    # Overlap (black AND silent to EOF) is the strong signal and takes
    # precedence: end credits are mostly black but carry music/text,
    # so black alone is weaker evidence. A longest run that IS the
    # trailing run is not flagged twice.
    trailing_overlap = row.get("Trailing_Black_Silence_Seconds")
    trailing_black = row.get("Trailing_Black_Seconds")
    trailing_silence = row.get("Trailing_Silence_Seconds")
    if trailing_overlap is not None and trailing_overlap >= padding_flag_seconds:
        flags.append(f"trailing-padding:{_fmt_run_seconds(trailing_overlap)}")
    elif trailing_black is not None and trailing_black >= padding_flag_seconds:
        flags.append(f"trailing-black:{_fmt_run_seconds(trailing_black)}")
    elif trailing_silence is not None and trailing_silence >= padding_flag_seconds:
        flags.append(f"trailing-silence:{_fmt_run_seconds(trailing_silence)}")
    duration = row.get("Duration_Seconds")
    for kind, longest, start, trailing in (
            ("black", row.get("Longest_Black_Seconds"),
             row.get("Longest_Black_Start_Seconds"), trailing_black),
            ("silence", row.get("Longest_Silence_Seconds"),
             row.get("Longest_Silence_Start_Seconds"), trailing_silence)):
        if longest is None or longest < padding_flag_seconds or start is None:
            continue
        is_trailing = (trailing is not None and duration
                       and abs((duration - trailing) - start) < 2.0
                       and longest <= trailing + 2.0)
        if not is_trailing:
            flags.append(f"long-{kind}-run:{_fmt_run_seconds(longest)}"
                         f"@{_fmt_run_seconds(start)}")

    # ---- audio: whole-file ------------------------------------------------
    if len(audio_streams) >= 3:
        flags.append(f"multi-audio:{len(audio_streams)}-tracks")
    langs = sorted({_stream_language(a) for a in audio_streams
                    if _stream_language(a) not in ("?", "und", "")})
    if len(langs) >= 2:
        flags.append(f"multi-language:{'/'.join(langs)}")

    # Stable order, no duplicates (two PCM tracks -> one flag each is
    # fine, but two identical sample-rate flags are noise).
    seen: set[str] = set()
    out: list[str] = []
    for f in flags:
        if f not in seen:
            seen.add(f)
            out.append(f)
    return out


def _fmt_duration(seconds: float | None) -> str | None:
    if seconds is None or seconds <= 0:
        return None
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}"


# ---------------------------------------------------------------------------
# Cropdetect (baked-in black bars) -- opt-in, sampled, never whole-file
# ---------------------------------------------------------------------------
_CROP_RE = re.compile(r"crop=(\d+):(\d+):(\d+):(\d+)")


def sample_cropdetect(path: Path, duration: float, samples: int,
                      limit: int, frames_per_sample: int = 5) -> list[tuple[int, int, int, int]]:
    """Run ffmpeg cropdetect at *samples* evenly spaced timestamps.

    Fast seek (-ss BEFORE -i) on purpose: bars are geometry, not a
    moment, so a keyframe offset of a few seconds is irrelevant, and
    accurate seek would decode from the start for every sample.
    cropdetect emits nothing for the first frame it sees, hence
    frames_per_sample > 1. Returns every (w, h, x, y) line seen,
    across all samples, in order.
    """
    crops: list[tuple[int, int, int, int]] = []
    for i in range(samples):
        t = duration * (i + 0.5) / samples  # midpoints, like stills --count
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "info", "-y",
               "-ss", str(round(t, 3)), "-i", str(path),
               "-vf", f"cropdetect=limit={limit}:round=2:reset=0",
               "-frames:v", str(frames_per_sample), "-f", "null", "-"]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace",
                                  timeout=120)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
        for m in _CROP_RE.finditer(proc.stderr or ""):
            crops.append(tuple(int(g) for g in m.groups()))  # type: ignore[arg-type]
    return crops


def aggregate_cropdetect(crops: list[tuple[int, int, int, int]],
                         width: int, height: int) -> dict:
    """Aggregate sampled crop rectangles into one verdict.

    Rules, all chosen from the 2026-10-25 synthetic tests:
    - Discard crops covering <10% of the frame: a fade, a black
      frame, or a single bright dot is not a bar measurement.
      (First version used <50% here, which wrongly discarded a
      legitimate 800px-wide pillarbox -- 42% of a 1920x1080 frame.)
    - Take the LARGEST-area surviving crop as the content rectangle.
      A single frame can under-report (dark content at the edges
      shrank a letterboxed testsrc to 1680px wide at one timestamp),
      but the true rectangle is the union over time, not the
      intersection -- bright frames eventually fill the edges.
    - Require >=3 valid crops and the largest crop reached (within
      2% of its area) by >=2 of them; otherwise "inconsistent".
      That keeps a one-off dark scene from being reported as bars.
    - Flag bars only when the missing dimension is >=8% of the
      stored dimension, so a few pixels of rounding don't flag.
    Returns Crop_* values (Cropdetect_Crop is None when inconsistent).
    """
    full_area = width * height
    valid = [(w, h, x, y) for (w, h, x, y) in crops
             if 0 < w <= width and 0 < h <= height and x + w <= width
             and y + h <= height and w * h >= 0.10 * full_area]
    out: dict = {"Cropdetect_Crop": None, "Crop_Bars": "inconsistent",
                 "Crop_Top_Px": None, "Crop_Bottom_Px": None,
                 "Crop_Left_Px": None, "Crop_Right_Px": None,
                 "Crop_Confidence_Pct": None}
    if not valid:
        return out
    largest = max(valid, key=lambda c: c[0] * c[1])
    largest_area = largest[0] * largest[1]
    agreeing = sum(1 for c in valid if c[0] * c[1] >= 0.98 * largest_area)
    out["Crop_Confidence_Pct"] = round(100 * agreeing / len(valid))
    if len(valid) < 3 or agreeing < 2:
        return out
    w, h, x, y = largest
    top, bottom = y, height - (y + h)
    left, right = x, width - (x + w)
    out.update({"Cropdetect_Crop": f"{w}x{h}+{x}+{y}",
                "Crop_Top_Px": top, "Crop_Bottom_Px": bottom,
                "Crop_Left_Px": left, "Crop_Right_Px": right})
    letterbox = (top + bottom) >= 0.08 * height
    pillarbox = (left + right) >= 0.08 * width
    out["Crop_Bars"] = ("both" if letterbox and pillarbox else
                        "letterbox" if letterbox else
                        "pillarbox" if pillarbox else "none")
    return out


# ---------------------------------------------------------------------------
# Padding check (long black / silence runs) -- opt-in, whole-file decode
# ---------------------------------------------------------------------------
# Unlike cropdetect (sampled), finding a run that reaches EOF needs
# the end of the file, and finding the longest run anywhere needs
# all of it -- so this decodes the whole file once, downscaled to
# 320px wide, with blackdetect and silencedetect in the same pass
# (proven on a synthetic padded file 2026-12-06: 5s content + 10s
# black/silent reported black 5.0-14.97 and silence 5-15.0).
# Off by default for the same reason cropdetect is: the plain scan
# is ffprobe-only and fast; this is a decode per file.
PADDING_DETECT_SECONDS = 5.0   # shortest run blackdetect/silencedetect reports
PADDING_FLAG_SECONDS = 30.0    # trailing/long run at/above this gets a flag
SILENCE_DB = -50.0             # silencedetect noise floor
_TRAILING_TOLERANCE_S = 2.0    # run ending this close to EOF counts as trailing

_BLACK_RE = re.compile(
    r"black_start:([0-9.]+) black_end:([0-9.]+) black_duration:([0-9.]+)")
_SILENCE_RE = re.compile(r"silence_(start|end): ([0-9.]+)")


def parse_padding_runs(stderr_text: str,
                       duration: float) -> tuple[list[tuple[float, float]],
                                                  list[tuple[float, float]]]:
    """Parse blackdetect + silencedetect stderr into (black, silence) runs.

    Each run is (start, end) in seconds, ends clamped to *duration*
    (silencedetect can report an end a hair past EOF; blackdetect
    reports the last frame's timestamp, a hair before it). A silence
    still open at EOF gets end == duration, whether or not ffmpeg
    emitted a closing silence_end for it.
    """
    black: list[tuple[float, float]] = []
    for m in _BLACK_RE.finditer(stderr_text or ""):
        start, end = float(m.group(1)), float(m.group(2))
        end = min(end, duration)
        if end > start:
            black.append((start, end))
    silence: list[tuple[float, float]] = []
    open_start: float | None = None
    for m in _SILENCE_RE.finditer(stderr_text or ""):
        kind, t = m.group(1), float(m.group(2))
        if kind == "start":
            open_start = t
        elif open_start is not None:
            end = min(t, duration)
            if end > open_start:
                silence.append((open_start, end))
            open_start = None
    if open_start is not None and duration > open_start:
        silence.append((open_start, duration))
    return black, silence


def aggregate_padding(black_runs: list[tuple[float, float]],
                      silence_runs: list[tuple[float, float]],
                      duration: float, has_video: bool = True,
                      has_audio: bool = True) -> dict:
    """Trailing/longest verdicts from parsed runs.

    Trailing = a run ending within tolerance of EOF; its length is
    measured to EOF (duration - start), not to the run's reported
    end. Overlap is black AND silent together to EOF -- both
    intervals end at EOF, so it is the shorter of the two trailing
    lengths. Columns for a stream the file does not have stay None
    (unknown), never 0; a checked stream with no runs is 0.0.
    Last_Content_Seconds is where trailing padding begins (the
    earlier of the black/silence trailing starts), or the full
    duration when there is no trailing run.
    """
    def trailing(runs: list[tuple[float, float]]) -> float:
        starts = [s for s, e in runs if e >= duration - _TRAILING_TOLERANCE_S]
        return round(duration - min(starts), 1) if starts else 0.0

    def longest(runs: list[tuple[float, float]]) -> tuple[float, float | None]:
        if not runs:
            return 0.0, None
        start, end = max(runs, key=lambda r: r[1] - r[0])
        return round(end - start, 1), round(start, 1)

    trailing_black = trailing(black_runs) if has_video else None
    trailing_silence = trailing(silence_runs) if has_audio else None
    longest_black, longest_black_start = (
        longest(black_runs) if has_video else (None, None))
    longest_silence, longest_silence_start = (
        longest(silence_runs) if has_audio else (None, None))
    overlap = (round(min(trailing_black, trailing_silence), 1)
               if trailing_black is not None and trailing_silence is not None
               else None)
    trailing_lengths = [t for t in (trailing_black, trailing_silence)
                        if t is not None]
    last_content = (round(duration - max(trailing_lengths), 1)
                    if trailing_lengths and max(trailing_lengths) > 0
                    else round(duration, 1))
    return {
        "Trailing_Black_Seconds": trailing_black,
        "Trailing_Silence_Seconds": trailing_silence,
        "Trailing_Black_Silence_Seconds": overlap,
        "Longest_Black_Seconds": longest_black,
        "Longest_Black_Start_Seconds": longest_black_start,
        "Longest_Silence_Seconds": longest_silence,
        "Longest_Silence_Start_Seconds": longest_silence_start,
        "Last_Content_Seconds": last_content,
    }


_STATS_TIME_RE = re.compile(
    r"time=([0-9]+):([0-9][0-9]):([0-9][0-9](?:[.][0-9]+)?)")


def parse_ffmpeg_stats_time(line: str) -> float | None:
    """Seconds from an ffmpeg stats line's time= field, or None."""
    match = _STATS_TIME_RE.search(line)
    if not match:
        return None
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def detect_padding(path: Path, duration: float, has_video: bool,
                   has_audio: bool,
                   detect_seconds: float = PADDING_DETECT_SECONDS,
                   silence_db: float = SILENCE_DB,
                   progress=None) -> dict | None:
    """One downscaled decode pass: blackdetect + silencedetect.

    Only the first video and first audio stream are checked (a
    commentary track staying silent says nothing about padding).
    Returns the aggregate_padding dict, or None when ffmpeg is
    missing, times out, or exits non-zero -- an incomplete decode
    cannot establish a trailing verdict, so the columns stay
    unknown rather than reporting a partial run as fact.

    ``progress`` is an optional callable taking a fraction in
    [0, 1]; it is called as ffmpeg's stats lines advance.  A
    feature film decode takes minutes, so callers that run this
    in a terminal should pass one -- silence reads as a hang.
    """
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "info", "-nostdin",
           "-i", str(path)]
    if has_video:
        cmd += ["-map", "0:v:0"]
    if has_audio:
        cmd += ["-map", "0:a:0"]
    if has_video:
        vf = (f"scale=320:-2,blackdetect=d={detect_seconds}"
              ":pic_th=0.98:pix_th=0.10")
        cmd += ["-vf", vf]
    if has_audio:
        cmd += ["-af", f"silencedetect=noise={silence_db}dB:d={detect_seconds}"]
    cmd += ["-f", "null", "-"]
    # Downscaled decode is normally far faster than realtime, but a
    # 4K HEVC file on a slow box may not be; allow 1.5x duration.
    timeout = int(max(900, duration * 1.5))
    if progress is None:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace",
                                  timeout=timeout, check=False)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0:
            return None
        stderr_text = proc.stderr or ""
    else:
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return None
        timed_out = threading.Event()

        def _kill() -> None:
            timed_out.set()
            proc.kill()

        timer = threading.Timer(timeout, _kill)
        timer.start()
        lines: list[str] = []
        last_fraction = -1.0
        try:
            assert proc.stderr is not None
            for line in proc.stderr:
                lines.append(line)
                stats_time = parse_ffmpeg_stats_time(line)
                if stats_time is not None and duration > 0:
                    fraction = min(1.0, stats_time / duration)
                    if fraction - last_fraction >= 0.001:
                        last_fraction = fraction
                        progress(fraction)
            proc.wait()
        finally:
            timer.cancel()
        if timed_out.is_set() or proc.returncode != 0:
            return None
        stderr_text = "".join(lines)
    black_runs, silence_runs = parse_padding_runs(stderr_text, duration)
    return aggregate_padding(black_runs, silence_runs, duration,
                             has_video=has_video, has_audio=has_audio)


# ---------------------------------------------------------------------------
# Row extraction
# ---------------------------------------------------------------------------
def extract_row(path: Path, crop_opts: dict | None = None,
                padding_opts: dict | None = None) -> dict:
    """Build one report row for *path*; errors become an Error column value."""
    row: dict = {col: None for col in CSV_COLUMNS}
    row["Path"] = str(path.resolve())
    row["Parent_Directory"] = str(path.parent.resolve())
    row["Filename"] = path.name

    try:
        size_bytes = path.stat().st_size
    except OSError as exc:
        row["Error"] = f"Cannot stat file: {exc}"
        return row
    row["Size_MB"] = round(size_bytes / (1024 ** 2), 2)
    row["Size_GB"] = round(size_bytes / (1024 ** 3), 3)

    try:
        info = probe_file(path)
    except RuntimeError as exc:
        row["Error"] = str(exc)
        return row

    fmt = info.get("format", {}) or {}
    streams = info.get("streams", []) or []

    # ---- container / duration -------------------------------------------
    container = fmt.get("format_name", "")
    row["Container_Format"] = container.split(",")[0].upper() if container else None
    try:
        dur = float(fmt["duration"]) if fmt.get("duration") not in (None, "N/A") else None
    except (TypeError, ValueError):
        dur = None
    row["Duration_Seconds"] = round(dur, 1) if dur else None
    row["Duration"] = _fmt_duration(dur)
    row["Overall_Bitrate_Mbps"] = _kbps_to_mbps(fmt.get("bit_rate"))

    # ---- video stream (first/main video stream) --------------------------
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    v = video_streams[0] if video_streams else None
    if v:
        row["Video_Codec"] = _codec_label(v.get("codec_name"))
        w = v.get("width")
        h = v.get("height")
        row["Width"] = w if isinstance(w, int) else None
        row["Height"] = h if isinstance(h, int) else None
        if isinstance(w, int) and isinstance(h, int):
            row["Resolution"] = f"{w}x{h}"
        row["Aspect_Ratio"] = _aspect_ratio(
            v, row["Width"], row["Height"]
        )
        fps = _parse_fps(v.get("avg_frame_rate")) or _parse_fps(v.get("r_frame_rate"))
        row["FPS"] = round(fps, 3) if fps else None
        row["Pixel_Format"] = v.get("pix_fmt")
        row["Bit_Depth"] = _bit_depth(v.get("pix_fmt"))

        # Video bitrate: prefer the stream value; else derive from the
        # container total minus the audio streams (common when the muxer
        # only writes a global bit_rate).
        vbr = _kbps_to_mbps(v.get("bit_rate"))
        if vbr is None and row["Overall_Bitrate_Mbps"]:
            audio_total = sum(
                float(a.get("bit_rate") or 0)
                for a in streams
                if a.get("codec_type") == "audio" and a.get("bit_rate")
            ) / 1_000_000
            vbr = round(row["Overall_Bitrate_Mbps"] - audio_total, 3)
        row["Video_Bitrate_Mbps"] = vbr if (vbr and vbr > 0) else None

    # ---- audio streams ----------------------------------------------------
    # Full per-stream detail, not just codec names: language, sample
    # rate and title are what tell you whether a file has e.g. a
    # commentary track, a second language, or just one stereo track.
    # Bitrate is often absent for AAC in MKV (ffprobe reports no
    # stream bit_rate) -- that stays 'bitrate?' rather than a guess.
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    row["Audio_Stream_Count"] = len(audio_streams)
    if audio_streams:
        descs = []
        total_mbps = 0.0
        channels_seen: list[int] = []
        for a in audio_streams:
            codec = _codec_label(a.get("codec_name")) or "?"
            ch = a.get("channels")
            br = _kbps_to_mbps(a.get("bit_rate"))
            if br:
                total_mbps += br
            if isinstance(ch, int):
                channels_seen.append(ch)
            ch_txt = f"{ch}ch" if isinstance(ch, int) else "?"
            sr = a.get("sample_rate")
            sr_txt = f"{sr} Hz" if sr else "?"
            lang = _stream_language(a)
            br_txt = f"{br:.2f} Mbps" if br else "bitrate?"
            title = _stream_title(a)
            title_txt = f", '{title}'" if title else ""
            descs.append(f"{codec} ({ch_txt}, {sr_txt}, {lang}, "
                         f"{br_txt}{title_txt})")
        row["Audio_Codecs"] = " | ".join(descs)
        row["Audio_Channels"] = max(channels_seen) if channels_seen else None
        row["Audio_Bitrate_Mbps"] = round(total_mbps, 3) if total_mbps > 0 else None
        row["Audio_Languages"] = " | ".join(
            _stream_language(a) for a in audio_streams)
    else:
        row["Audio_Languages"] = None

    # ---- subtitle streams -------------------------------------------------
    # Previously invisible in the report -- yet subtitles are the
    # stream most likely to be lost in a conversion (a container that
    # cannot hold PGS subs forces the converter's -sn fallback, logged
    # as converted_no_subs). Report codec + language + disposition
    # per track so a replace decision can see exactly what is at stake.
    subtitle_streams = [s for s in streams if s.get("codec_type") == "subtitle"]
    row["Subtitle_Stream_Count"] = len(subtitle_streams)
    if subtitle_streams:
        sub_descs = []
        for s in subtitle_streams:
            codec = _codec_label(s.get("codec_name")) or "?"
            lang = _stream_language(s)
            flags = _disposition_flags(s)
            flags_txt = f", {', '.join(flags)}" if flags else ""
            title = _stream_title(s)
            title_txt = f", '{title}'" if title else ""
            sub_descs.append(f"{codec} ({lang}{flags_txt}{title_txt})")
        row["Subtitle_Codecs"] = " | ".join(sub_descs)
        row["Subtitle_Languages"] = " | ".join(
            _stream_language(s) for s in subtitle_streams)
    else:
        row["Subtitle_Codecs"] = None
        row["Subtitle_Languages"] = None
    savings = track_savings(streams, dur)
    if (savings["NonEnglish_Audio_Savings_MB"] is None
            or savings["NonEnglish_Subtitle_Savings_MB"] is None
            or (savings["Subtitle_Est_MB"] is None
                and subtitle_streams)):
        # A removable track is unmeasurable from tags/bitrate;
        # sum packet sizes (demux only) rather than report
        # unknown for the column that matters.
        try:
            savings = track_savings(streams, dur,
                                    _packet_stream_sizes(path))
        except Exception:  # noqa: BLE001 - keep unknown verdict
            pass
    row.update(savings)

    # ---- cropdetect (opt-in only) --------------------------------------
    # Off by default: this decodes frames, unlike the ffprobe-only
    # scan. When enabled, columns are filled; when disabled, or when
    # duration/resolution is unknown, they stay None (unknown).
    # Computed BEFORE the bloat flags so a flagged crop can add a
    # baked-in-bars token there.
    if crop_opts and v and row["Width"] and row["Height"] and dur:
        try:
            crops = sample_cropdetect(path, dur, crop_opts["samples"],
                                      crop_opts["limit"])
            row.update(aggregate_cropdetect(crops, row["Width"], row["Height"]))
        except Exception:  # noqa: BLE001 - a failed crop run must not kill the row
            row["Crop_Bars"] = "inconsistent"

    # ---- padding check (opt-in only) ---------------------------------------
    # Off by default: this decodes the whole file, unlike the
    # ffprobe-only scan. When enabled, Trailing_*/Longest_* columns
    # are filled (0.0 = checked, no run); when disabled, or when the
    # decode fails, they stay None (unknown, not none).
    if padding_opts and dur and (v or audio_streams):
        try:
            pad = detect_padding(
                path, dur, has_video=bool(v),
                has_audio=bool(audio_streams),
                detect_seconds=padding_opts["detect_seconds"],
                silence_db=padding_opts["silence_db"])
        except Exception:  # noqa: BLE001 - a failed decode must not kill the row
            pad = None
        if pad:
            row.update(pad)

    # ---- heuristic ---------------------------------------------------------
    candidate, reason = classify_candidate(row)
    row["Optimization_Candidate"] = candidate
    row["Candidate_Reason"] = reason or None

    # ---- bloat flags -------------------------------------------------------
    # "none" = scanned and nothing flagged. Error rows return before
    # this point, so their Bloat_Flags stays None (unknown), and rows
    # from older reports have no column at all (also unknown, not none).
    bloat = compute_bloat_flags(
        row, audio_streams,
        padding_flag_seconds=(padding_opts["flag_seconds"]
                              if padding_opts else PADDING_FLAG_SECONDS))
    row["Bloat_Flags"] = " | ".join(bloat) if bloat else "none"

    # ---- dry-run savings estimate -----------------------------------------
    row.update(estimate_hevc_savings(row))
    return row


def estimate_hevc_savings(row: dict) -> dict:
    """Dry-run estimate: space saved by re-encoding video to efficient HEVC.

    Nothing is transcoded. The estimate assumes a CRF-based HEVC re-encode at
    equivalent perceptual quality at the conservative HEVC_TARGETS_MBPS
    rate for the resolution (~two-thirds of the H.264 target, ~33%
    saving; see HEVC_TARGETS_MBPS). Audio is left untouched, so savings
    come from the video stream only.

    Returns the four Estimated_* columns; all None when the estimate can't be
    made (missing bitrate or duration). Never negative -- an already-efficient
    file simply estimates ~0 savings.
    """
    out = {
        "Estimated_HEVC_Bitrate_Mbps": None,
        "Estimated_New_Size_GB": None,
        "Estimated_Savings_GB": None,
        "Estimated_Savings_Pct": None,
    }
    vbr = row.get("Video_Bitrate_Mbps")      # Mbps
    dur = row.get("Duration_Seconds")        # seconds
    size_gb = row.get("Size_GB") or 0.0
    if not vbr or not dur or not size_gb:
        return out

    height = row.get("Height")
    target = _target_for_height(
        height if isinstance(height, int) else None,
        table=HEVC_TARGETS_MBPS, default=3.0,  # unknown res -> 1080p target
    )
    out["Estimated_HEVC_Bitrate_Mbps"] = target

    video_bytes = vbr * 1_000_000 * dur / 8
    new_video_bytes = target * 1_000_000 * dur / 8
    savings_bytes = max(0.0, video_bytes - new_video_bytes)

    size_bytes = size_gb * 1024 ** 3
    # Sanity clamp: you can't save more than the non-audio portion of the
    # file. This guards against inconsistent container metadata (e.g. a wrong
    # header bitrate on a VBR file) producing >100% "savings".
    audio_bytes = (row.get("Audio_Bitrate_Mbps") or 0.0) * 1_000_000 * dur / 8
    savings_bytes = min(savings_bytes, max(0.0, size_bytes - audio_bytes))

    out["Estimated_New_Size_GB"] = round(max(0.0, size_gb - savings_bytes / 1024 ** 3), 3)
    out["Estimated_Savings_GB"] = round(savings_bytes / 1024 ** 3, 3)
    out["Estimated_Savings_Pct"] = round(100 * savings_bytes / size_bytes, 1)
    return out


# ---------------------------------------------------------------------------
# Optimization heuristic
# ---------------------------------------------------------------------------
def _target_for_height(height: int | None,
                       table: dict[int, float] = BITRATE_TARGETS_MBPS,
                       default: float = 4.5) -> float:
    """Efficient-bitrate target (Mbps) for a given frame height and table."""
    if not height:
        return default  # unknown resolution -> treat as 1080p target
    for res, target in sorted(table.items()):
        if height <= res:
            return target
    return table[max(table)]


def classify_candidate(row: dict) -> tuple[str, str]:
    """Return (priority, reason) for the Optimization_Candidate column.

    Priorities: "High Priority" | "Medium" | "Low".
    Files with no usable video metadata are "Low" with an explanatory reason.
    """
    if row.get("Error"):
        return "Low", f"Probe error: {row['Error']}"

    codec = (row.get("Video_Codec") or "").upper()
    vbr = row.get("Video_Bitrate_Mbps")  # Mbps
    dur_s = row.get("Duration_Seconds")  # seconds
    size_gb = row.get("Size_GB") or 0.0
    height = row.get("Height")
    target = _target_for_height(height if isinstance(height, int) else None)

    if not codec or vbr is None:
        return "Low", "Insufficient metadata to evaluate"

    reasons: list[str] = []
    priority = "Low"

    def _bump(level: str, reason: str) -> None:
        nonlocal priority
        order = {"Low": 0, "Medium": 1, "High Priority": 2}
        if order[level] > order[priority]:
            priority = level
        reasons.append(reason)

    # 1) Legacy codec at an inefficient bitrate -> the classic HEVC win.
    if codec in ("H.264", "MPEG-4", "MPEG-2", "WMV", "VC-1"):
        ratio = vbr / target if target else 0
        if ratio >= 1.5:
            _bump("High Priority",
                  f"{codec} at {vbr:.1f} Mbps is "
                  f"{ratio:.1f}x the ~{target:.1f} Mbps efficiency target "
                  f"for {height or '?'}p")
        elif ratio >= 1.0:
            _bump("Medium",
                  f"{codec} at {vbr:.1f} Mbps meets/exceeds the "
                  f"~{target:.1f} Mbps efficiency target for {height or '?'}p")

    # 2) Modern codec but still bloated -> may be worth a re-encode pass.
    elif codec in ("HEVC", "VP9", "AV1"):
        if vbr >= 2.0 * target:
            _bump("Medium",
                  f"{codec} at {vbr:.1f} Mbps is unusually high "
                  f"(2x+ the ~{target:.1f} Mbps target for {height or '?'}p)")

    # 3) Size relative to runtime: GB-per-hour exposes bloated encodes
    #    regardless of codec label. The ceiling is derived from the same
    #    efficiency target above: target_mbps * 3600s / 8bits / 1024 ~= Mbps*0.45.
    if dur_s and dur_s > 60:  # ignore clips under a minute
        gb_per_hour = size_gb / (dur_s / 3600)
        ceiling = target * 0.45
        if gb_per_hour >= 1.75 * ceiling:
            _bump("High Priority",
                  f"{gb_per_hour:.1f} GB/hr is far above the ~{ceiling:.1f} GB/hr "
                  f"norm for {codec or 'this codec'}")
        elif gb_per_hour >= ceiling:
            _bump("Medium",
                  f"{gb_per_hour:.1f} GB/hr exceeds the ~{ceiling:.1f} GB/hr "
                  f"norm for {codec or 'this codec'}")

    if not reasons:
        reasons.append(
            f"Efficient encode ({codec}"
            f"{f', {vbr:.1f} Mbps' if vbr else ''}"
            f"{f', {height}p' if height else ''})"
        )
    return priority, "; ".join(reasons)


# ---------------------------------------------------------------------------
# Scan orchestration
# ---------------------------------------------------------------------------
def find_video_files(root: Path, min_size_mb: float) -> list[Path]:
    """Recursively collect video files under *root*, smallest-first skipped."""
    min_bytes = min_size_mb * 1024 * 1024
    found: list[Path] = []
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        if p.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        try:
            if p.stat().st_size < min_bytes:
                continue
        except OSError:
            continue  # unreadable file: skip quietly, don't abort the scan
        found.append(p)
    return sorted(found)


def _probe_paths(
    files: list[Path], workers: int,
    crop_opts: dict | None = None,
    padding_opts: dict | None = None,
) -> tuple[list[dict], list[str]]:
    """Probe an already-chosen list of paths in parallel.

    Shared by the directory scan and the explicit-file scan so the
    two paths cannot drift: same extract_row, same progress, same
    last-resort guard. Returns (rows, errors).
    """
    if not files:
        return [], []
    rows: list[dict] = []
    errors: list[str] = []
    done = 0

    progress = None
    if _HAS_TQDM:
        progress = tqdm(total=len(files), desc="Probing", unit="file")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        future_to_path = {pool.submit(extract_row, p, crop_opts, padding_opts): p
                          for p in files}
        for fut in as_completed(future_to_path):
            p = future_to_path[fut]
            try:
                rows.append(fut.result())
            except Exception as exc:  # last-resort guard; loop must not die
                _log(f"[ERROR] Unexpected failure on {p}: {exc}")
                errors.append(f"{p}: {exc}")
            done += 1
            if progress is not None:
                progress.update(1)
            elif done % 25 == 0 or done == len(files):
                _log(f"  ... {done}/{len(files)} probed")
    if progress is not None:
        progress.close()
    return rows, errors


def _dedupe_paths(paths: list[Path]) -> list[Path]:
    """Dedupe paths by resolved location, preserving first-seen order.

    Missing paths cannot resolve, so they dedupe on their absolute
    spelling instead — a typo listed twice still produces one
    Error row, not two.
    """
    seen: set[str] = set()
    out: list[Path] = []
    for p in paths:
        try:
            key = str(p.expanduser().resolve())
        except OSError:
            key = str(Path(p).expanduser().absolute())
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def scan_directory(
    root: Path, workers: int, min_size_mb: float,
    crop_opts: dict | None = None,
    padding_opts: dict | None = None,
) -> tuple[list[dict], list[str]]:
    """Probe all video files under *root* in parallel. Returns (rows, errors)."""
    files = find_video_files(root, min_size_mb)
    return _probe_paths(files, workers, crop_opts, padding_opts)


def scan_files(
    files: list[Path], workers: int,
    crop_opts: dict | None = None,
    padding_opts: dict | None = None,
) -> tuple[list[dict], list[str]]:
    """Probe exactly the files named — one file, or a batch.

    This is the subset path: unlike scan_directory it does NOT walk
    a directory, does NOT filter by extension, and does NOT apply
    --min-size-mb. A file the user names explicitly is probed even
    if it is small or oddly suffixed; a non-video or missing file
    does not abort the run — extract_row records it in the Error
    column and the scan continues, so the report shows what failed.
    Directories passed as --file are probed too and land as Error
    rows (ffprobe cannot probe a directory), rather than being
    silently skipped or recursively walked.
    """
    return _probe_paths(_dedupe_paths(files), workers, crop_opts, padding_opts)


def _expand_file_arg(entry: Path) -> list[Path]:
    """Expand one --file / --files-from entry.

    A plain path comes back unchanged. A path whose filename part
    contains glob characters (* ? [) is expanded against its parent
    directory (or the cwd when there is no parent part), sorted, and
    restricted to files — so `--file "F:\\Movies\\Warhammer*.mkv"`
    scans only the matches, not the whole directory. An unmatched
    glob is returned unchanged so it becomes a visible Error row
    instead of silently scanning nothing.
    """
    text = str(entry)
    name = entry.name
    if not any(c in name for c in "*?["):
        return [entry]
    parent = entry.parent if str(entry.parent) not in ("", ".") else Path(".")
    matches = sorted(p for p in parent.glob(name) if p.is_file())
    if matches:
        return matches
    _log(f"[WARN] No files matched: {text}")
    return [entry]


def read_files_list(list_path: Path) -> tuple[list[Path], str | None]:
    """Read a --files-from batch list.

    One path per line; blank lines and lines starting with '#'
    are ignored, surrounding quotes are stripped (drag-and-drop),
    and '~' is expanded. Returns (paths, error) — error is None
    on success, otherwise a human-readable message for main() to
    print and exit 2 with, without creating an empty report.
    """
    try:
        text = list_path.read_text(encoding="utf-8")
    except OSError as exc:
        return [], f"Cannot read files list {list_path}: {exc}"
    paths: list[Path] = []
    for raw in text.splitlines():
        line = raw.strip().strip("\"'")
        if not line or line.startswith("#"):
            continue
        paths.append(Path(line).expanduser())
    return paths, None


def collect_explicit_files(
    cli_files: list[Path] | None,
    files_from: Path | None,
) -> tuple[list[Path], str | None]:
    """Collect --file entries plus --files-from entries, glob-expanded.

    Returns (paths, error). A --files-from read failure is the
    error; glob misses and missing named files are NOT errors
    here — they become Error rows in the report via scan_files.
    """
    entries: list[Path] = list(cli_files or [])
    if files_from is not None:
        listed, err = read_files_list(files_from)
        if err is not None:
            return [], err
        entries.extend(listed)
    expanded: list[Path] = []
    for entry in entries:
        expanded.extend(_expand_file_arg(entry))
    return _dedupe_paths(expanded), None


def explicit_scan_label(files: list[Path]) -> str:
    """Summary-report label for an explicit-file scan (no --dir)."""
    if len(files) == 1:
        return str(files[0])
    try:
        import os
        common = os.path.commonpath([str(p) for p in files])
    except ValueError:
        common = ""
    if common:
        return f"{common} ({len(files)} explicit files)"
    return f"{len(files)} explicit files"


# ---------------------------------------------------------------------------
# Report writers
# ---------------------------------------------------------------------------
def _jsonable(row: dict) -> dict:
    return {k: (v if v is not None else "") for k, v in row.items()}


def _load_prior_conversions(json_path: Path) -> dict[str, dict]:
    """Read Conversion_* checklist state from a previous report, keyed by Path."""
    if not json_path.is_file():
        return {}
    try:
        with open(json_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    cols = ["Conversion_Status", "Converted_At_UTC", "Output_Path",
            "Actual_Savings_GB"]
    out: dict[str, dict] = {}
    for r in data:
        if not isinstance(r, dict) or not r.get("Path"):
            continue
        kept = {c: r[c] for c in cols if r.get(c) not in (None, "")}
        if kept:
            out[r["Path"]] = kept
    return out


def write_reports(rows: list[dict], out_dir: Path, stem: str) -> tuple[Path, Path]:
    """Write CSV (utf-8-sig for Excel) and JSON (utf-8) reports. Returns paths."""
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / f"{stem}.csv"
    json_path = out_dir / f"{stem}.json"

    # Preserve the conversion checklist from a previous report so re-scans
    # don't wipe hevc_convert.py's progress (matched by absolute path).
    prior = _load_prior_conversions(json_path)
    if prior:
        for r in rows:
            conv = prior.get(r.get("Path") or "")
            if conv:
                r.update(conv)

    ordered = sorted(
        rows,
        key=lambda r: (r.get("Optimization_Candidate") != "High Priority",
                       -(r.get("Size_GB") or 0)),
    )

    with open(csv_path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for r in ordered:
            writer.writerow({c: ("" if r.get(c) is None else r.get(c))
                             for c in CSV_COLUMNS})

    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump([_jsonable(r) for r in ordered], fh,
                  indent=2, ensure_ascii=False)

    return csv_path, json_path


def _res_bucket(height: object) -> str:
    if not isinstance(height, int):
        return "Unknown"
    if height >= 2000:
        return "4K UHD"
    if height >= 1000:
        return "1080p"
    if height >= 600:
        return "720p"
    return "SD"


def write_summary_report(rows: list[dict], out_dir: Path, stem: str,
                         scan_root: Path | str) -> Path:
    """Write a human-readable Markdown summary of the scan. Returns the path."""
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{stem}_summary.md"

    def md_table(headers: list[str], data: list[tuple]) -> str:
        lines = ["| " + " | ".join(headers) + " |",
                 "|" + "|".join(["---"] * len(headers)) + "|"]
        lines += ["| " + " | ".join(str(c) for c in row) + " |" for row in data]
        return "\n".join(lines)

    ok = [r for r in rows if not r.get("Error")]
    errs = [r for r in rows if r.get("Error")]
    tot_gb = sum(r.get("Size_GB") or 0 for r in ok)
    tot_sav = sum(r.get("Estimated_Savings_GB") or 0 for r in ok)

    L: list[str] = []
    L.append("# Video Optimization Report — Summary\n")
    L.append(f"- Generated: {datetime.now().astimezone().strftime('%Y-%m-%d %H:%M %Z')}")
    L.append(f"- Scan root: `{scan_root}`")
    L.append(f"- Files scanned: {len(rows)} ({len(errs)} probe errors)")
    L.append(f"- Total size: {tot_gb:.1f} GB")
    if tot_gb:
        L.append(f"- Estimated HEVC savings: {tot_sav:.1f} GB "
                 f"({100 * tot_sav / tot_gb:.0f}% of scanned)")

    L.append("\n## By candidate flag\n")
    flag_rows = []
    for flag in ("High Priority", "Medium", "Low"):
        grp = [r for r in ok if r.get("Optimization_Candidate") == flag]
        if grp:
            flag_rows.append((
                flag, len(grp),
                f"{sum(r.get('Size_GB') or 0 for r in grp):.1f} GB",
                f"{sum(r.get('Estimated_Savings_GB') or 0 for r in grp):.1f} GB",
            ))
    L.append(md_table(["Flag", "Files", "Size", "Est. savings"], flag_rows))

    L.append("\n## By video codec (top 10 by size)\n")
    by_codec: dict[str, list[dict]] = {}
    for r in ok:
        by_codec.setdefault(r.get("Video_Codec") or "Unknown", []).append(r)
    codec_rows = sorted(
        ((c, len(g), f"{sum(x.get('Size_GB') or 0 for x in g):.1f} GB",
          f"{sum(x.get('Estimated_Savings_GB') or 0 for x in g):.1f} GB")
         for c, g in by_codec.items()),
        key=lambda t: float(t[2].split()[0]), reverse=True)[:10]
    L.append(md_table(["Codec", "Files", "Size", "Est. savings"], codec_rows))

    L.append("\n## By resolution\n")
    by_res: dict[str, list[dict]] = {}
    for r in ok:
        by_res.setdefault(_res_bucket(r.get("Height")), []).append(r)
    res_rows = [
        (b, len(by_res[b]),
         f"{sum(x.get('Size_GB') or 0 for x in by_res[b]):.1f} GB",
         f"{sum(x.get('Estimated_Savings_GB') or 0 for x in by_res[b]):.1f} GB")
        for b in ("4K UHD", "1080p", "720p", "SD", "Unknown") if b in by_res
    ]
    L.append(md_table(["Resolution", "Files", "Size", "Est. savings"], res_rows))

    # Audio / subtitle makeup: the streams most likely to be lost or
    # changed by a conversion, summarised so the report alone shows
    # what a file is made of. Old reports (pre-2026-10-25) have no
    # Subtitle_* columns; those rows count as 'unknown', not 'none'.
    L.append("\n## Audio / subtitle makeup\n")
    with_subs = [r for r in ok if (r.get("Subtitle_Stream_Count") or 0) > 0]
    no_subs = [r for r in ok if r.get("Subtitle_Stream_Count") == 0]
    unknown_subs = [r for r in ok if r.get("Subtitle_Stream_Count") is None]
    L.append(f"- With subtitles: {len(with_subs)} files; "
             f"without: {len(no_subs)}; unknown (old report): {len(unknown_subs)}")
    # Subtitle codecs that cannot be copied into every container
    # (notably PGS into MP4) are the ones that force a -sn fallback.
    sub_codec_counts: dict[str, int] = {}
    for r in with_subs:
        for part in str(r.get("Subtitle_Codecs") or "").split(" | "):
            codec = part.split(" (")[0].strip()
            if codec:
                sub_codec_counts[codec] = sub_codec_counts.get(codec, 0) + 1
    if sub_codec_counts:
        L.append("- Subtitle codecs (tracks, not files): " +
                 ", ".join(f"{c} x{n}" for c, n in
                           sorted(sub_codec_counts.items(),
                                  key=lambda kv: -kv[1])))
    audio_lang_counts: dict[str, int] = {}
    for r in ok:
        for lang in str(r.get("Audio_Languages") or "").split(" | "):
            lang = lang.strip()
            if lang:
                audio_lang_counts[lang] = audio_lang_counts.get(lang, 0) + 1
    if audio_lang_counts:
        L.append("- Audio languages (tracks, not files): " +
                 ", ".join(f"{c} x{n}" for c, n in
                           sorted(audio_lang_counts.items(),
                                  key=lambda kv: -kv[1])))
    multi_audio = [r for r in ok if (r.get("Audio_Stream_Count") or 0) > 1]
    L.append(f"- Files with 2+ audio tracks: {len(multi_audio)}")
    for label, col in (
            ("Keeping only English audio saves (est.)",
             "NonEnglish_Audio_Savings_MB"),
            ("Keeping only English subtitles saves (est.)",
             "NonEnglish_Subtitle_Savings_MB"),
            ("All embedded subtitles total (est.)", "Subtitle_Est_MB")):
        known = [r[col] for r in ok if r.get(col) is not None]
        unknown = len(ok) - len(known)
        if known:
            L.append(f"- {label}: {sum(known):.1f} MB across "
                     f"{len(known)} file(s)"
                     + (f"; unknown for {unknown} file(s) "
                        "(no stream size/bitrate reported)"
                        if unknown else ""))

    # Bloat flags: counted by base flag (before the ":" parameter, so
    # e.g. high-sample-rate:96000Hz and :192000Hz count together).
    # "none" = scanned, nothing flagged; None / missing column = an
    # older report, unknown, not none. Flags change nothing about
    # encoding -- the converter still copies audio -- they only say
    # "look here first".
    L.append("\n## Bloat flags\n")
    flagged = [r for r in ok
               if r.get("Bloat_Flags") and r.get("Bloat_Flags") != "none"]
    unknown_bloat = [r for r in ok if r.get("Bloat_Flags") is None]
    L.append(f"- Files with at least one bloat flag: {len(flagged)} "
             f"({sum(r.get('Size_GB') or 0 for r in flagged):.1f} GB); "
             f"no flags: {len(ok) - len(flagged) - len(unknown_bloat)}; "
             f"unknown (old report): {len(unknown_bloat)}")
    flag_counts: dict[str, int] = {}
    for r in flagged:
        for token in str(r.get("Bloat_Flags") or "").split(" | "):
            base = token.split(":", 1)[0].strip()
            if base:
                flag_counts[base] = flag_counts.get(base, 0) + 1
    if flag_counts:
        L.append("- Flags (files, not tracks): " +
                 ", ".join(f"{c} x{n}" for c, n in
                           sorted(flag_counts.items(), key=lambda kv: -kv[1])))
    L.append("- Not flagged by this scan: CBR vs VBR (ffprobe reports no "
             "reliable bitrate mode). Baked-in black bars are flagged "
             "only when the scan ran with --cropdetect; otherwise "
             "Crop_Bars is unknown, not none. Trailing padding / long "
             "black & silence runs are flagged only with "
             "--padding-check; otherwise Trailing_* is unknown.")

    # Cropdetect: only meaningful when the scan ran with --cropdetect.
    # Unknown = no crop run (flag off, or unprobable file), not "no bars".
    L.append("\n## Baked-in black bars (cropdetect)\n")
    crop_known = [r for r in ok if r.get("Crop_Bars") is not None]
    if crop_known:
        for bars in ("letterbox", "pillarbox", "both", "none", "inconsistent"):
            grp = [r for r in crop_known if r.get("Crop_Bars") == bars]
            if grp:
                L.append(f"- {bars}: {len(grp)} files "
                         f"({sum(r.get('Size_GB') or 0 for r in grp):.1f} GB)")
        L.append("- A crop flag says the bars are baked in; it does not "
                 "promise a saving from cropping them (flat black is "
                 "already cheap at CRF), and cropping is not done by "
                 "the converter -- it is a separate, destructive step "
                 "that can cut subtitles positioned in the bars.")
    else:
        L.append("- Not run: re-scan with --cropdetect to populate "
                 "Crop_* columns (Crop_Bars is unknown, not none).")

    # Padding check: only meaningful when the scan ran with
    # --padding-check. Unknown = no padding run (flag off, decode
    # failed, or unprobable file), not "no padding".
    L.append("\n## Trailing padding / long black & silence runs\n")
    pad_known = [r for r in ok
                 if r.get("Trailing_Black_Seconds") is not None
                 or r.get("Trailing_Silence_Seconds") is not None]
    if pad_known:
        pad_tokens = ("trailing-padding", "trailing-black",
                      "trailing-silence", "long-black-run",
                      "long-silence-run")
        pad_flagged = [
            r for r in pad_known
            if any(str(r.get("Bloat_Flags") or "").startswith(t)
                   or f" | {t}" in str(r.get("Bloat_Flags") or "")
                   for t in pad_tokens)]
        L.append(f"- Checked: {len(pad_known)} files; flagged: "
                 f"{len(pad_flagged)}")
        if pad_flagged:
            def _trailing_max(r: dict) -> float:
                return max(r.get("Trailing_Black_Silence_Seconds") or 0,
                           r.get("Trailing_Black_Seconds") or 0,
                           r.get("Trailing_Silence_Seconds") or 0)
            pad_rows = [
                (r.get("Filename") or "?",
                 _fmt_duration(r.get("Duration_Seconds")) or "?",
                 _fmt_run_seconds(_trailing_max(r)),
                 _fmt_duration(r.get("Last_Content_Seconds")) or "?",
                 r.get("Bloat_Flags") or "")
                for r in sorted(pad_flagged, key=_trailing_max,
                                reverse=True)[:15]]
            L.append(md_table(
                ["File", "Duration", "Trailing run", "Last content",
                 "Flags"], pad_rows))
        L.append("- A padding flag is a review candidate, not a trim "
                 "instruction: black AND silent to EOF is the strong "
                 "signal (credits carry music/text, so black alone is "
                 "weaker). Nothing is trimmed by this scan; "
                 "Last_Content_Seconds is where the trailing run "
                 "begins, if you decide to cut it yourself.")
    else:
        L.append("- Not run: re-scan with --padding-check to populate "
                 "Trailing_* / Longest_* columns (unknown, not none).")

    done = [r for r in ok
            if (r.get("Conversion_Status") or "") in CONVERTED_STATES]
    if done:
        L.append("\n## Conversion progress\n")
        L.append(f"- Converted: {len(done)} files, "
                 f"{sum(r.get('Actual_Savings_GB') or 0 for r in done):.1f} GB "
                 f"actually saved")

    L.append("\n## Top 15 by estimated savings\n")
    top_sav = sorted(ok, key=lambda r: -(r.get("Estimated_Savings_GB") or 0))[:15]
    L.append(md_table(
        ["#", "Est. save", "Size", "Codec", "Res", "File"],
        [(i + 1, f"{r.get('Estimated_Savings_GB') or 0:.2f} GB",
          f"{r.get('Size_GB') or 0:.2f} GB",
          r.get("Video_Codec") or "?", r.get("Resolution") or "?",
          r.get("Filename") or "")
         for i, r in enumerate(top_sav)]))

    L.append("\n## Top 15 by size\n")
    top_size = sorted(ok, key=lambda r: -(r.get("Size_GB") or 0))[:15]
    L.append(md_table(
        ["#", "Size", "Codec", "Res", "Candidate", "File"],
        [(i + 1, f"{r.get('Size_GB') or 0:.2f} GB",
          r.get("Video_Codec") or "?", r.get("Resolution") or "?",
          r.get("Optimization_Candidate") or "?",
          r.get("Filename") or "")
         for i, r in enumerate(top_size)]))

    if errs:
        L.append("\n## Probe errors (first 20)\n")
        L.append(md_table(
            ["File", "Error"],
            [(r.get("Filename") or "?", str(r.get("Error"))[:100])
             for r in errs[:20]]))

    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(L) + "\n")
    return path


def print_summary(rows: list[dict]) -> None:
    total = len(rows)
    high = sum(1 for r in rows if r.get("Optimization_Candidate") == "High Priority")
    med = sum(1 for r in rows if r.get("Optimization_Candidate") == "Medium")
    errs = sum(1 for r in rows if r.get("Error"))
    gb_total = sum(r.get("Size_GB") or 0 for r in rows)
    gb_high = sum(r.get("Size_GB") or 0 for r in rows
                  if r.get("Optimization_Candidate") == "High Priority")
    sav_total = sum(r.get("Estimated_Savings_GB") or 0 for r in rows)
    sav_high = sum(r.get("Estimated_Savings_GB") or 0 for r in rows
                   if r.get("Optimization_Candidate") == "High Priority")
    done_conv = [r for r in rows
                 if (r.get("Conversion_Status") or "") in CONVERTED_STATES]
    sav_actual = sum(r.get("Actual_Savings_GB") or 0 for r in done_conv)
    print("\n==== Scan summary ====")
    print(f"Files scanned:            {total}")
    print(f"Total size:               {gb_total:.1f} GB")
    print(f"High Priority candidates: {high}  ({gb_high:.1f} GB)")
    print(f"Medium candidates:        {med}")
    flagged_n = sum(1 for r in rows
                    if r.get("Bloat_Flags") and r.get("Bloat_Flags") != "none")
    if flagged_n:
        print(f"Files with bloat flags:   {flagged_n}")
    barred = [r for r in rows if r.get("Crop_Bars") in ("letterbox", "pillarbox", "both")]
    if barred:
        print(f"Files with baked-in bars: {len(barred)}")
    padded = [r for r in rows
              if any(t in str(r.get("Bloat_Flags") or "")
                     for t in ("trailing-padding", "trailing-black",
                               "trailing-silence", "long-black-run",
                               "long-silence-run"))]
    if padded:
        print(f"Files with padding flags: {len(padded)}")
    print(f"Probe errors:             {errs}")
    if gb_total:
        print(f"Est. HEVC savings total:  {sav_total:.1f} GB "
              f"({sav_total / gb_total * 100:.0f}% of scanned)")
    print(f"Est. savings (High Pri.): {sav_high:.1f} GB")
    if done_conv:
        print(f"Already converted:        {len(done_conv)} files, "
              f"{sav_actual:.1f} GB actually saved")
    if high:
        print("\nTop High Priority files:")
        top = sorted(
            (r for r in rows if r.get("Optimization_Candidate") == "High Priority"),
            key=lambda r: -(r.get("Size_GB") or 0),
        )[:10]
        for r in top:
            print(f"  {r['Size_GB']:>8.2f} GB  {r['Video_Codec'] or '?':<6} "
                  f"{r['Resolution'] or '?':<10} {r['Filename']}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Scan videos with ffprobe and flag transcode candidates."
    )
    # Made optional so the script can prompt the user if omitted
    ap.add_argument("--dir", dest="directory", type=Path, default=None,
                    help="Root directory to scan recursively (prompts if omitted)")
    ap.add_argument("--file", dest="files", type=Path, default=None,
                    action="append",
                    help="One video file to scan; repeatable. Scans ONLY "
                         "the named file(s), not a whole directory — the "
                         "batch/subset path. A filename with * ? [ is a "
                         "glob against its parent directory. Explicit "
                         "files bypass the extension filter and "
                         "--min-size-mb; a missing/non-video entry lands "
                         "as an Error row instead of aborting the run.")
    ap.add_argument("--files-from", type=Path, default=None,
                    help="Text file with one video path per line (blank "
                         "lines and '#' comments ignored) — a batch list, "
                         "for when --file repeated gets unwieldy. "
                         "Combines with --file; --dir, if also given, "
                         "is scanned too and duplicates are probed once.")
    ap.add_argument("--threads", type=int, default=8,
                    help="Parallel probe workers (default: 8)")
    ap.add_argument("--out-dir", type=Path, default=None,
                    help="Where to write the CSV/JSON (prompts if omitted)")
    ap.add_argument("--stem", default="video_optimization_report",
                    help="Report filename stem (default: video_optimization_report)")
    ap.add_argument("--min-size-mb", type=float, default=0,
                    help="Skip files smaller than this many MB (default: 0)")
    ap.add_argument("--cropdetect", action="store_true",
                    help="Also run sampled ffmpeg cropdetect per file to "
                         "detect baked-in black bars (decodes frames, so "
                         "slower than the ffprobe-only scan; off by default)")
    ap.add_argument("--crop-samples", type=int, default=8,
                    help="Cropdetect sample timestamps per file (default: 8)")
    ap.add_argument("--crop-limit", type=int, default=24,
                    help="Cropdetect black threshold 0-255 (default: 24)")
    ap.add_argument("--padding-check", action="store_true",
                    help="Also decode each file (downscaled) with ffmpeg "
                         "blackdetect + silencedetect to find long black / "
                         "silent runs, especially trailing padding after "
                         "the credits (whole-file decode, so slower than "
                         "the ffprobe-only scan; off by default). Check "
                         "only: nothing is trimmed.")
    ap.add_argument("--padding-min-seconds", type=float, default=None,
                    help="Trailing/long run at or above this many seconds "
                         "gets a Bloat_Flags token (default: 30; "
                         "needs --padding-check)")
    ap.add_argument("--padding-detect-seconds", type=float, default=None,
                    help="Shortest black/silence run to detect at all "
                         "(default: 5; needs --padding-check)")
    ap.add_argument("--silence-db", type=float, default=None,
                    help="Silence noise floor in dB (default: -50; "
                         "needs --padding-check)")

    args = ap.parse_args(argv)

    # Explicit files need no directory: --file / --files-from alone
    # is a complete scan target, so never prompt for --dir then.
    # (A --files-from that cannot be read is main()'s exit-2, not
    # a reason to fall back to prompting for a directory.)
    has_explicit = bool(args.files) or args.files_from is not None

    # 1. Interactive prompt for Input Directory
    while not has_explicit and (not args.directory or not args.directory.is_dir()):
        if args.directory is not None:
            print(f"[WARN] Directory not found: {args.directory}")
        user_in = input(r"Enter the input directory to scan (e.g., G:\data\media\tv): ").strip()

        # Strip quotes in case of terminal drag-and-drop, expand '~' for Unix paths
        clean_path = user_in.strip("\"'")
        if clean_path:
            args.directory = Path(clean_path).expanduser().resolve()

    # 2. Interactive prompt for Output Directory
    if not args.out_dir:
        user_out = input(r"Enter the output directory for reports [default: reports]: ").strip()
        clean_out = user_out.strip("\"'")
        if clean_out:
            args.out_dir = Path(clean_out).expanduser().resolve()
        else:
            args.out_dir = Path("reports").resolve()

    return args


def main(argv: list[str] | None = None) -> int:
    if not shutil.which("ffprobe"):
        print("ERROR: ffprobe not found on PATH.", file=sys.stderr)
        print("  If ffmpeg is installed but off PATH (the WinGet "
              "portable-package trap), run:  video-doctor --fix-path",
              file=sys.stderr)
        print("  then reopen the terminal. If it is not installed:",
              file=sys.stderr)
        print("  Windows:  winget install --id BtbN.FFmpeg.GPL -e",
              file=sys.stderr)
        print("  macOS:    brew install ffmpeg", file=sys.stderr)
        print("  Linux:    sudo apt install ffmpeg", file=sys.stderr)
        return 2

    # Parse args (will prompt here if directories weren't passed via CLI)
    args = parse_args(argv)

    crop_opts = None
    if args.cropdetect:
        if not shutil.which("ffmpeg"):
            print("ERROR: --cropdetect needs ffmpeg on PATH.", file=sys.stderr)
            return 2
        if args.crop_samples < 1 or not 0 <= args.crop_limit <= 255:
            print("ERROR: --crop-samples must be >= 1 and --crop-limit "
                  "in 0-255.", file=sys.stderr)
            return 2
        crop_opts = {"samples": args.crop_samples, "limit": args.crop_limit}

    padding_opts = None
    padding_knobs = (args.padding_min_seconds, args.padding_detect_seconds,
                     args.silence_db)
    if any(k is not None for k in padding_knobs) and not args.padding_check:
        print("ERROR: --padding-min-seconds / --padding-detect-seconds / "
              "--silence-db need --padding-check.", file=sys.stderr)
        return 2
    if args.padding_check:
        if not shutil.which("ffmpeg"):
            print("ERROR: --padding-check needs ffmpeg on PATH.",
                  file=sys.stderr)
            return 2
        flag_seconds = (args.padding_min_seconds
                        if args.padding_min_seconds is not None
                        else PADDING_FLAG_SECONDS)
        detect_seconds = (args.padding_detect_seconds
                          if args.padding_detect_seconds is not None
                          else PADDING_DETECT_SECONDS)
        silence_db = (args.silence_db if args.silence_db is not None
                      else SILENCE_DB)
        if (flag_seconds <= 0 or detect_seconds <= 0
                or detect_seconds > flag_seconds
                or not -100 <= silence_db <= 0):
            print("ERROR: --padding-min-seconds and "
                  "--padding-detect-seconds must be > 0 with detect "
                  "<= min, and --silence-db in -100..0.",
                  file=sys.stderr)
            return 2
        padding_opts = {"flag_seconds": flag_seconds,
                        "detect_seconds": detect_seconds,
                        "silence_db": silence_db}
        print("Padding check on: each file is decoded in full "
              "(downscaled) for black + silence runs -- a feature "
              "film takes minutes per file.", flush=True)

    # Explicit files first: a --files-from read failure is a clean
    # exit 2 with no report, the same shape as a missing ffprobe.
    explicit, list_err = collect_explicit_files(args.files, args.files_from)
    if list_err is not None:
        print(f"ERROR: {list_err}", file=sys.stderr)
        return 2

    if args.directory is not None and not args.directory.is_dir():
        print(f"ERROR: Directory not found: {args.directory}", file=sys.stderr)
        return 2
    if args.directory is None and not explicit:
        # parse_args prompts for a directory in interactive use, so
        # this is only reachable when stdin is closed / piped empty.
        print("ERROR: Nothing to scan: pass --dir, --file, or --files-from.",
              file=sys.stderr)
        return 2

    # One probe pass over the union: directory files (extension and
    # min-size filtered, as before) plus explicit files (unfiltered —
    # the user named them). Deduped, so a --file inside --dir is
    # probed once, and a file listed twice is reported once.
    targets: list[Path] = []
    if args.directory is not None:
        targets.extend(find_video_files(args.directory, args.min_size_mb))
    targets.extend(explicit)
    targets = _dedupe_paths(targets)

    if args.directory is not None and explicit:
        label = f"{args.directory} + {len(explicit)} explicit file(s)"
    elif args.directory is not None:
        label = str(args.directory)
    else:
        label = explicit_scan_label(explicit)
    _log(f"\nScanning {label} with {args.threads} workers "
         f"({len(targets)} file(s)) ...")
    rows, fatal_errors = _probe_paths(targets, args.threads, crop_opts,
                                      padding_opts)
    if fatal_errors:
        _log(f"[WARN] {len(fatal_errors)} files failed unexpectedly "
             "(see console output).")

    if not rows:
        _log("No video files found. Nothing to report.")
        return 0

    csv_path, json_path = write_reports(rows, args.out_dir, args.stem)
    summary_path = write_summary_report(rows, args.out_dir, args.stem,
                                        label)
    _log(f"\nCSV report:  {csv_path}")
    _log(f"JSON report: {json_path}")
    _log(f"Summary:     {summary_path}")
    print_summary(rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())