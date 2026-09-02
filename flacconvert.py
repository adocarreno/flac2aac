#!/usr/bin/env python3
"""
flac2m4a.py — Cross-platform FLAC to M4A/AAC converter.

Converts FLAC files (and CUE-indexed disc images) to M4A/AAC, mirroring the
source directory structure, preserving metadata, and embedding cover art.
"""

# =============================================================================
# SECTION 1: Imports and constants
# =============================================================================

import os
import re
import sys
import json
import time
import queue
import shutil
import platform
import subprocess
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from pathlib import Path
from datetime import datetime
from typing import Optional

try:
    from tkinterdnd2 import TkinterDnD, DND_FILES
    _DND_AVAILABLE = True
    _TkBase = TkinterDnD.Tk
except ImportError:
    _DND_AVAILABLE = False
    _TkBase = tk.Tk

VERSION = "1.3.0"

BG_DARK = "#1a1a1a"
BG_SURFACE = "#242424"
TEXT_PRIMARY = "#f0f0f0"
TEXT_SECONDARY = "#888888"
ACCENT = "#e07b39"
COLOR_OK = "#6abf69"
COLOR_WARN = "#f0a830"
COLOR_ERROR = "#e05555"
BORDER = "#3a3a3a"

REPLAYGAIN_TAGS = [
    "REPLAYGAIN_TRACK_GAIN",
    "REPLAYGAIN_TRACK_PEAK",
    "REPLAYGAIN_ALBUM_GAIN",
    "REPLAYGAIN_ALBUM_PEAK",
    "REPLAYGAIN_REFERENCE_LOUDNESS",
    "R128_TRACK_GAIN",
    "R128_ALBUM_GAIN",
]

INVALID_FILENAME_CHARS = r'<>:"/\|?*'
# Windows refuses these stems regardless of extension.
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
MAX_FILENAME_CHARS = 120

SOURCE_EXTENSIONS = (".flac",)

# Cover art
COVER_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff")
# Codecs that MP4 can carry as an attached picture without re-encoding.
COVER_COPYABLE_CODECS = {"mjpeg", "png"}
# Stem names looked for in the source folder, in priority order.
COVER_BASENAMES = (
    "cover", "folder", "front", "albumart", "albumartsmall",
    "album", "art", "artwork", "thumb", "case", "frontcover",
)

COVER_MODE_LABELS = {
    "embedded_first": "Embedded, then folder image",
    "external_first": "Folder image, then embedded",
    "embedded_only": "Embedded only",
    "external_only": "Folder image only",
    "none": "No cover art",
}
COVER_MODE_ORDER = [
    "embedded_first", "external_first", "embedded_only", "external_only", "none",
]

# Hardware-accelerated *decode* (-hwaccel) applies to video only; it does
# nothing for a FLAC → AAC audio pipeline, and the probe used to detect it
# returns success even for a bogus accelerator name. The probe is therefore
# disabled: it cost several seconds of startup time and reported GPU
# acceleration that was never actually in effect. Set to True only to
# experiment; see AUDIT.md for the measurements behind this.
ENABLE_HWACCEL_PROBE = False

# GUI pacing. The queue is bounded so a fast worker pool cannot outrun the
# Tk main loop and grow an unbounded backlog of pending widget updates.
MSG_QUEUE_MAXSIZE = 4096
POLL_INTERVAL_MS = 50
POLL_BUDGET_SECONDS = 0.03   # max time per tick spent draining messages
LOG_MAX_LINES = 4000         # trimmed from the top beyond this


def default_worker_count() -> int:
    """Sensible default number of concurrent ffmpeg processes."""
    try:
        cpus = len(os.sched_getaffinity(0))  # type: ignore[attr-defined]
    except AttributeError:
        cpus = os.cpu_count() or 2
    return max(1, min(8, cpus - 1 if cpus > 2 else 1))


# =============================================================================
# SECTION 2: Subprocess helpers
# =============================================================================

def _no_window_kwargs() -> dict:
    """Keep console windows from flashing on Windows, and never inherit stdin.

    ffmpeg reads stdin for interactive commands; in a batch loop that can steal
    terminal input and stall the run. Every child gets a closed stdin.
    """
    kwargs = {"stdin": subprocess.DEVNULL}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kwargs


def _run_silent(cmd: list, timeout: int = 10) -> tuple:
    """Run a command silently, return (returncode, stdout, stderr)."""
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            **_no_window_kwargs(),
        )
        return (
            result.returncode,
            result.stdout.decode("utf-8", errors="replace"),
            result.stderr.decode("utf-8", errors="replace"),
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return -1, "", ""


# =============================================================================
# SECTION 3: ffmpeg detection and capability check
# =============================================================================

class OutputProfile:
    """Everything that differs between the M4A/AAC and MP3 front ends.

    The conversion engine, queue, CUE handling, cover-art discovery and GUI are
    shared; only these hooks change. One engine means a fix like the CUE
    decoding regression is fixed once, for both apps.
    """

    __slots__ = ("key", "app_name", "extension", "muxer", "container_flags",
                 "cover_metadata_flags", "detect_encoder", "target_rate",
                 "rate_note")

    def __init__(self, key, app_name, extension, muxer, container_flags,
                 detect_encoder, target_rate, rate_note,
                 cover_metadata_flags=()):
        self.key = key
        self.app_name = app_name
        self.extension = extension            # ".m4a" / ".mp3"
        self.muxer = muxer                    # ffmpeg -f value
        self.container_flags = list(container_flags)
        self.detect_encoder = detect_encoder  # (EncoderConfig, str) -> None
        self.target_rate = target_rate        # Optional[int] -> int
        self.rate_note = rate_note
        self.cover_metadata_flags = list(cover_metadata_flags)


class EncoderConfig:
    """Holds detected encoder state."""

    def __init__(self):
        self.ffmpeg_available: bool = False
        self.ffprobe_available: bool = False
        self.encoder: str = "aac"
        self.encoder_flags: list = []
        # PCM format handed to the encoder. "s16"/"s16p" pins the input to
        # 16 bits; None means the encoder accepts only float and cannot be
        # constrained (ffmpeg errors on -sample_fmt it does not support).
        self.sample_fmt: Optional[str] = None
        self.bit_depth_note: str = ""
        self.hwaccel_flags: list = []
        self.hwaccel_label: str = "none"
        self.status_label: str = "ffmpeg not found"


def detect_ffmpeg_capabilities(profile: "OutputProfile" = None) -> EncoderConfig:
    """Probe ffmpeg and pick the best encoder for the given output profile."""
    profile = profile or M4A_PROFILE
    cfg = EncoderConfig()

    if not shutil.which("ffmpeg"):
        cfg.status_label = "ffmpeg not found — install from https://ffmpeg.org/download.html"
        return cfg

    rc, _, _ = _run_silent(["ffmpeg", "-version"])
    if rc not in (0, 1):
        cfg.status_label = "ffmpeg not found — install from https://ffmpeg.org/download.html"
        return cfg

    cfg.ffmpeg_available = True
    cfg.ffprobe_available = shutil.which("ffprobe") is not None

    _, enc_out, enc_err = _run_silent(["ffmpeg", "-encoders"])
    profile.detect_encoder(cfg, enc_out + enc_err)
    return cfg


def _detect_aac_encoder(cfg: EncoderConfig, encoders_output: str):
    """AAC encoder preference: aac_at on macOS, then libfdk_aac, then native."""
    has_fdk = "libfdk_aac" in encoders_output
    has_aac_at = "aac_at" in encoders_output
    system = platform.system()

    if system == "Darwin" and has_aac_at:
        # NOTE: aac_at's -q:a scale runs 0..14 with *lower* meaning better
        # (libavcodec maps it to kAudioCodecPropertySoundQualityForVBR as
        # 127 - q*9). -q:a 2 lands around 150 kbps on dense material, which is
        # comparable to libfdk_aac -vbr 5. This is the historical setting and
        # is kept so existing libraries stay consistent.
        cfg.encoder = "aac_at"
        cfg.encoder_flags = ["-c:a", "aac_at", "-q:a", "2"]
        cfg.sample_fmt = "s16"
        cfg.bit_depth_note = "16-bit input (aac_at accepts s16/u8 only)"
        cfg.hwaccel_label = "AudioToolbox (hardware-assisted encode)"
        cfg.status_label = "Encoder: aac_at (macOS AudioToolbox, hardware-assisted)"
        return

    if has_fdk:
        cfg.encoder = "libfdk_aac"
        cfg.encoder_flags = [
            "-c:a", "libfdk_aac",
            "-vbr", "5",
            "-afterburner", "1",
            "-cutoff", "20000",
        ]
        cfg.sample_fmt = "s16"
        cfg.bit_depth_note = "16-bit input (libfdk_aac accepts s16 only)"
        cfg.status_label = "Encoder: libfdk_aac (preferred)"
    else:
        cfg.encoder = "aac"
        cfg.encoder_flags = ["-c:a", "aac", "-q:a", "2"]
        # The native encoder supports fltp and nothing else; asking for
        # -sample_fmt s16 makes ffmpeg abort, so input stays float here.
        cfg.sample_fmt = None
        cfg.bit_depth_note = ("float input — the native aac encoder supports "
                              "fltp only and cannot be pinned to 16-bit")
        cfg.status_label = (
            "Encoder: aac (fallback — install ffmpeg with fdk support for better quality)"
        )

    cfg.hwaccel_label = "CPU"

    if ENABLE_HWACCEL_PROBE and system in ("Windows", "Linux"):
        cfg.hwaccel_flags, cfg.hwaccel_label = _probe_hwaccel(system)


def _detect_mp3_encoder(cfg: EncoderConfig, encoders_output: str):
    """MP3 has one encoder worth using: LAME."""
    if "libmp3lame" not in encoders_output:
        cfg.ffmpeg_available = False
        cfg.status_label = ("ffmpeg has no libmp3lame encoder — install a build "
                            "configured with --enable-libmp3lame")
        return
    cfg.encoder = "libmp3lame"
    # LAME VBR quality 0 is the highest VBR preset (~245 kbps average), the
    # usual choice when the source is lossless.
    cfg.encoder_flags = ["-c:a", "libmp3lame", "-q:a", "0"]
    # Without this ffmpeg hands LAME s32p for a 24-bit source; measured.
    cfg.sample_fmt = "s16p"
    cfg.bit_depth_note = "16-bit input (enforced with -sample_fmt s16p)"
    cfg.hwaccel_label = "CPU"
    cfg.status_label = "Encoder: libmp3lame (LAME VBR V0, ~245 kbps)"


def _probe_hwaccel(system: str) -> tuple:
    """Legacy hardware-decode probe. Disabled by default — see ENABLE_HWACCEL_PROBE."""
    rc, _, _ = _run_silent(
        ["ffmpeg", "-hwaccel", "cuda", "-f", "lavfi", "-i", "anullsrc=r=44100",
         "-t", "0.1", "-c:a", "aac", "-f", "null", "-"],
        timeout=8,
    )
    if rc == 0:
        return ["-hwaccel", "cuda"], "CUDA"
    if system == "Linux" and Path("/dev/dri/renderD128").exists():
        rc, _, _ = _run_silent(
            ["ffmpeg", "-vaapi_device", "/dev/dri/renderD128", "-hwaccel", "vaapi",
             "-f", "lavfi", "-i", "anullsrc", "-t", "0.1", "-c:a", "aac", "-f", "null", "-"],
            timeout=8,
        )
        if rc == 0:
            return ["-vaapi_device", "/dev/dri/renderD128", "-hwaccel", "vaapi"], "VAAPI"
    return [], "CPU"


# =============================================================================
# SECTION 4: Source probing (one ffprobe call per source file, cached)
# =============================================================================

class SourceInfo:
    __slots__ = ("sample_rate", "has_embedded_cover", "cover_codec", "duration")

    def __init__(self, sample_rate=None, has_embedded_cover=False,
                 cover_codec=None, duration=None):
        self.sample_rate = sample_rate
        self.has_embedded_cover = has_embedded_cover
        self.cover_codec = cover_codec
        self.duration = duration


def probe_source(path: Path) -> SourceInfo:
    """Probe sample rate, duration and embedded cover art in a single ffprobe call."""
    if not shutil.which("ffprobe"):
        return SourceInfo()
    rc, out, _ = _run_silent(
        [
            "ffprobe", "-v", "error",
            "-show_entries",
            "stream=index,codec_type,codec_name,sample_rate:"
            "stream_disposition=attached_pic:"
            "format=duration",
            "-of", "json",
            str(path),
        ],
        timeout=20,
    )
    if rc != 0:
        return SourceInfo()
    try:
        data = json.loads(out)
    except (ValueError, TypeError):
        return SourceInfo()

    info = SourceInfo()
    for stream in data.get("streams", []):
        ctype = stream.get("codec_type")
        if ctype == "audio" and info.sample_rate is None:
            try:
                info.sample_rate = int(stream.get("sample_rate"))
            except (TypeError, ValueError):
                pass
        elif ctype == "video" and not info.has_embedded_cover:
            disp = stream.get("disposition") or {}
            if disp.get("attached_pic"):
                info.has_embedded_cover = True
                info.cover_codec = stream.get("codec_name")
    try:
        info.duration = float((data.get("format") or {}).get("duration"))
    except (TypeError, ValueError):
        pass
    return info


def probe_duration(path: Path) -> Optional[float]:
    """Cheap duration-only probe, used to verify a finished output."""
    if not shutil.which("ffprobe"):
        return None
    rc, out, _ = _run_silent(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        timeout=15,
    )
    if rc != 0:
        return None
    try:
        return float(out.strip())
    except ValueError:
        return None


class ProbeCache:
    """Thread-safe memo of SourceInfo keyed by resolved path."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cache: dict = {}

    def get(self, path: Path) -> SourceInfo:
        key = str(path)
        with self._lock:
            hit = self._cache.get(key)
        if hit is not None:
            return hit
        info = probe_source(path)
        with self._lock:
            # A concurrent probe of the same path is harmless; keep the first.
            return self._cache.setdefault(key, info)


def fixed_44100_rate(source_rate: Optional[int]) -> int:
    """MP3 profile: always 44.1 kHz, whatever the source is."""
    return 44100


def compute_target_rate(source_rate: Optional[int]) -> int:
    """Pick the output sample rate from the source rate.

        44 100 Hz                 -> 44 100
        48 000 Hz                 -> 48 000
        multiple of 44 100        -> 44 100   (88.2 / 176.4 / 352.8 fold down)
        multiple of 48 000        -> 48 000   (96 / 192 / 384 fold down)
        anything else, or unknown -> 44 100

    High-resolution material is folded down to its own family's base rate. AAC
    is lossy, its psychoacoustic model discards ultrasonic content anyway, and
    playback support above 48 kHz is patchy — aac_at cannot even initialise
    there. Rates outside both families are normalised to 44.1 kHz, which does
    mean an unusual low rate such as 32 kHz is resampled upward.
    """
    if not source_rate or source_rate <= 0:
        return 44100
    if source_rate % 44100 == 0:
        return 44100
    if source_rate % 48000 == 0:
        return 48000
    return 44100


# =============================================================================
# SECTION 5: CUE sheet parser
# =============================================================================

_CUE_FILE_RE = re.compile(r'^FILE\s+(?:"(.+?)"|(\S+))\s+\w+\s*$', re.IGNORECASE)
_CUE_TITLE_RE = re.compile(r'^TITLE\s+(?:"(.*?)"|(.+?))\s*$', re.IGNORECASE)
_CUE_PERFORMER_RE = re.compile(r'^PERFORMER\s+(?:"(.*?)"|(.+?))\s*$', re.IGNORECASE)
_CUE_TRACK_RE = re.compile(r'^TRACK\s+(\d+)\s+(\S+)\s*$', re.IGNORECASE)
_CUE_INDEX_RE = re.compile(r'^INDEX\s+(\d+)\s+(\d+):(\d+):(\d+)\s*$', re.IGNORECASE)
_CUE_REM_RE = re.compile(r'^REM\s+(\w+)\s+(?:"(.*?)"|(.+?))\s*$', re.IGNORECASE)


def _cue_value(match) -> str:
    """Return the quoted or bare capture from a CUE line match."""
    return (match.group(1) if match.group(1) is not None else match.group(2) or "").strip()


# Keywords every real CUE sheet contains, used to tell a correct decoding from
# one that merely did not raise.
_CUE_KEYWORDS = (b"TRACK", b"INDEX", b"FILE", b"TITLE", b"PERFORMER")


def _score_decoding(text: str) -> int:
    """How much does this decoded text look like an actual CUE sheet?"""
    if "\x00" in text:
        return -1          # almost certainly a UTF-16 file read as 8-bit
    upper = text.upper()
    return sum(upper.count(kw.decode()) for kw in _CUE_KEYWORDS)


def decode_cue_bytes(raw: bytes) -> tuple:
    """Decode CUE bytes to text. Returns (text, encoding_name) or (None, "").

    Picking the first encoding that does not raise is not good enough:

      * UTF-16LE without a BOM is mostly NUL bytes, and NUL is valid UTF-8, so
        "utf-8" succeeds and yields text full of NULs that matches no rule.
        The sheet then looks empty rather than mis-decoded.
      * Conversely, 8-bit text of even length can decode as UTF-16 into CJK
        nonsense without raising.

    So: honour an explicit BOM, then fall back to scoring each candidate on
    whether the result actually contains CUE keywords.
    """
    import codecs
    # UTF-32 BOMs must be tested before UTF-16 — they share their first two bytes.
    for bom, enc in ((codecs.BOM_UTF8, "utf-8-sig"),
                     (codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
                     (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16")):
        if raw.startswith(bom):
            try:
                return raw.decode(enc), enc
            except (UnicodeDecodeError, LookupError):
                break

    candidates = ["utf-8", "cp1252", "latin-1"]
    # A BOM-less UTF-16 file is dominated by NUL bytes; try those orderings too.
    if raw.count(b"\x00") > len(raw) // 4:
        candidates = ["utf-16-le", "utf-16-be"] + candidates

    best, best_score, best_enc = None, 0, ""
    fallback, fallback_enc = None, ""
    for enc in candidates:
        try:
            text = raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
        if fallback is None:
            fallback, fallback_enc = text, enc
        score = _score_decoding(text)
        if score > best_score:
            best, best_score, best_enc = text, score, enc
        if best_score and enc == "utf-8":
            break            # valid UTF-8 that looks like a cue: done
    if best is not None:
        return best, best_enc
    # Nothing looked like a CUE sheet. Still hand back a readable decoding so
    # the caller can report "this is not a cue" rather than "cannot decode".
    return (fallback, fallback_enc) if fallback is not None else (None, "")


def parse_cue(cue_path: Path) -> list:
    """Parse a CUE sheet, returning a list of track dicts (empty on failure).

    See parse_cue_detailed for the reason a sheet was rejected.
    """
    return parse_cue_detailed(cue_path)[0]


def parse_cue_detailed(cue_path: Path) -> tuple:
    """
    Parse a CUE sheet. Returns (tracks, reason).

    Each track is {track_num, title, performer, album, album_artist, date,
    genre, start_seconds, file_name, track_total}. On failure the list is empty
    and `reason` says what was wrong, so the log can be specific instead of
    just calling the sheet "unusable".
    """
    try:
        raw = cue_path.read_bytes()
    except OSError as e:
        return [], f"cannot be read ({e.strerror or e})"

    if not raw.strip():
        return [], "file is empty"

    text, encoding = decode_cue_bytes(raw)
    if text is None:
        return [], "text could not be decoded in any supported encoding"

    tracks = []
    current = None
    album_title = ""
    album_performer = ""
    album_date = ""
    album_genre = ""
    current_file = ""

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue

        m = _CUE_REM_RE.match(line)
        if m:
            key = m.group(1).upper()
            value = (m.group(2) if m.group(2) is not None else m.group(3) or "").strip()
            if key == "DATE":
                album_date = value
            elif key == "GENRE":
                album_genre = value
            continue

        m = _CUE_FILE_RE.match(line)
        if m:
            # Record which audio file the following tracks belong to. This must
            # NOT touch the album title: in a standard CUE sheet the disc TITLE
            # appears above FILE, and overwriting it here replaced every track's
            # album tag with the source filename.
            current_file = (m.group(1) or m.group(2) or "").strip()
            continue

        m = _CUE_TRACK_RE.match(line)
        if m:
            if current is not None:
                tracks.append(current)
            current = {
                "track_num": int(m.group(1)),
                "title": "",
                "performer": album_performer,
                "album": album_title,
                "album_artist": album_performer,
                "date": album_date,
                "genre": album_genre,
                "start_seconds": None,
                "file_name": current_file,
                "is_audio": m.group(2).upper() == "AUDIO",
            }
            continue

        m = _CUE_TITLE_RE.match(line)
        if m:
            value = _cue_value(m)
            if current is None:
                album_title = value
            else:
                current["title"] = value
            continue

        m = _CUE_PERFORMER_RE.match(line)
        if m:
            value = _cue_value(m)
            if current is None:
                album_performer = value
            else:
                current["performer"] = value
            continue

        m = _CUE_INDEX_RE.match(line)
        if m and current is not None:
            # Accept "INDEX 1" as well as "INDEX 01". INDEX 00 is the pregap and
            # is only used when no INDEX 01 follows.
            idx = int(m.group(1))
            mm, ss, ff = int(m.group(2)), int(m.group(3)), int(m.group(4))
            seconds = mm * 60 + ss + ff / 75.0
            if idx == 1 or current["start_seconds"] is None:
                current["start_seconds"] = seconds
            continue

    if current is not None:
        tracks.append(current)

    # Backfill album-level tags that were only discovered after the first TRACK,
    # and drop anything that never got a usable start time.
    cleaned = []
    for t in tracks:
        if not t.pop("is_audio", True):
            continue
        if t["start_seconds"] is None:
            continue
        t["album"] = t["album"] or album_title
        t["album_artist"] = t["album_artist"] or album_performer
        t["performer"] = t["performer"] or album_performer
        t["date"] = t["date"] or album_date
        t["genre"] = t["genre"] or album_genre
        cleaned.append(t)

    if not cleaned:
        if not tracks:
            return [], (f"no TRACK entries found (decoded as {encoding or 'unknown'}) "
                        f"— is this really a CUE sheet?")
        return [], (f"{len(tracks)} TRACK entries but none had a usable "
                    f"INDEX timestamp")

    # A CUE that indexes several different FILEs is a per-track cue, not a disc
    # image; splitting one monolithic FLAC by those offsets would be wrong.
    distinct_files = {t["file_name"] for t in cleaned if t["file_name"]}
    if len(distinct_files) > 1:
        return [], (f"indexes {len(distinct_files)} separate audio files, so it is a "
                    f"per-track cue rather than a single disc image")

    # Offsets must increase; a malformed sheet that goes backwards would yield a
    # negative duration, which ffmpeg rejects after writing a 0-byte file.
    cleaned.sort(key=lambda t: (t["start_seconds"], t["track_num"]))
    for a, b in zip(cleaned, cleaned[1:]):
        if b["start_seconds"] <= a["start_seconds"]:
            return [], (f"tracks {a['track_num']:02d} and {b['track_num']:02d} both start "
                        f"at {b['start_seconds']:.2f}s — offsets must increase")

    total = len(cleaned)
    for t in cleaned:
        t["track_total"] = total
    return cleaned, ""


# =============================================================================
# SECTION 6: File and cover-art discovery
# =============================================================================

def scan_folder(path: Path, cancel_event: Optional[threading.Event] = None,
                progress_cb=None) -> list:
    """Recursively find audio source files under path.

    Uses os.walk rather than Path.rglob so that the extension match is
    case-insensitive on every platform (rglob("*.flac") silently misses
    "TRACK.FLAC" on Linux), and so the walk can be cancelled and can report
    progress instead of blocking the caller with no feedback.
    """
    found = []
    exts = tuple(e.lower() for e in SOURCE_EXTENSIONS)
    for dirpath, dirnames, filenames in os.walk(path, onerror=lambda e: None):
        if cancel_event is not None and cancel_event.is_set():
            break
        dirnames.sort()
        for name in sorted(filenames):
            if name.lower().endswith(exts):
                found.append(Path(dirpath) / name)
        if progress_cb is not None:
            progress_cb(len(found), dirpath)
    found.sort()
    return found


_CUE_DIR_CACHE: dict = {}
_CUE_DIR_LOCK = threading.Lock()


def _cue_files_in(folder: Path) -> dict:
    """Map lowercased name -> path for every *.cue in folder, cached.

    Enqueueing a folder asks about every file in it; without the cache that is
    one directory listing per file, which is painful on a network share.
    """
    key = str(folder)
    with _CUE_DIR_LOCK:
        hit = _CUE_DIR_CACHE.get(key)
    if hit is not None:
        return hit
    found = {}
    try:
        for entry in os.scandir(folder):
            try:
                if entry.is_file() and entry.name.lower().endswith(".cue"):
                    found[entry.name.lower()] = Path(entry.path)
            except OSError:
                continue
    except OSError:
        pass
    with _CUE_DIR_LOCK:
        return _CUE_DIR_CACHE.setdefault(key, found)


def forget_cue_cache():
    """Drop the cached directory listings (call when the queue is rebuilt)."""
    with _CUE_DIR_LOCK:
        _CUE_DIR_CACHE.clear()


def find_cue_for(flac_path: Path) -> Optional[Path]:
    """Locate the CUE sheet belonging to a FLAC, case-insensitively.

    Accepts both "album.cue" and "album.flac.cue".
    """
    available = _cue_files_in(flac_path.parent)
    if not available:
        return None
    for name in ((flac_path.stem + ".cue").lower(), (flac_path.name + ".cue").lower()):
        if name in available:
            return available[name]
    return None


class CoverFinder:
    """Finds an external cover image for a source file, caching per directory."""

    def __init__(self):
        self._lock = threading.Lock()
        self._dir_cache: dict = {}

    def _images_in(self, folder: Path) -> list:
        key = str(folder)
        with self._lock:
            if key in self._dir_cache:
                return self._dir_cache[key]
        images = []
        try:
            for entry in os.scandir(folder):
                try:
                    if not entry.is_file():
                        continue
                except OSError:
                    continue
                if entry.name.startswith("."):
                    continue
                if Path(entry.name).suffix.lower() in COVER_IMAGE_EXTENSIONS:
                    images.append(Path(entry.path))
        except OSError:
            images = []
        images.sort()
        with self._lock:
            self._dir_cache[key] = images
        return images

    def find(self, source_path: Path) -> Optional[Path]:
        """Return the best external cover image for source_path, or None.

        Search order, in the file's own folder and then one level up:
          1. an image named after the source file  (album.flac → album.jpg)
          2. a conventional cover name             (cover / folder / front / …)
          3. the only image in the folder, if there is exactly one
        """
        folder = source_path.parent
        stem = source_path.stem.lower()

        for level, directory in enumerate((folder, folder.parent)):
            if level == 1 and directory == folder:
                break
            images = self._images_in(directory)
            if not images:
                continue
            by_stem = {}
            for img in images:
                by_stem.setdefault(img.stem.lower(), img)

            if level == 0 and stem in by_stem:
                return by_stem[stem]
            for name in COVER_BASENAMES:
                if name in by_stem:
                    return by_stem[name]
            # Fuzzy: "Album Name - front.jpg" and friends.
            for img in images:
                low = img.stem.lower()
                if any(low.startswith(n) or low.endswith(n) for n in COVER_BASENAMES):
                    return img
            if level == 0 and len(images) == 1:
                return images[0]
        return None


def resolve_cover(source_path: Path, mode: str, info: SourceInfo,
                  finder: CoverFinder) -> tuple:
    """Decide where this file's cover art comes from.

    Returns (kind, path) where kind is "embedded", "external" or None.
    """
    if mode == "none":
        return None, None

    external = None
    if mode in ("external_first", "external_only", "embedded_first"):
        # Only pay for the directory listing when an external cover could win.
        if mode != "embedded_first" or not info.has_embedded_cover:
            external = finder.find(source_path)

    if mode == "embedded_only":
        return ("embedded", None) if info.has_embedded_cover else (None, None)
    if mode == "external_only":
        return ("external", external) if external else (None, None)
    if mode == "external_first":
        if external:
            return "external", external
        return ("embedded", None) if info.has_embedded_cover else (None, None)
    # embedded_first
    if info.has_embedded_cover:
        return "embedded", None
    return ("external", external) if external else (None, None)


# =============================================================================
# SECTION 7: Output path planning
# =============================================================================

def _common_ancestor(paths: list) -> Optional[Path]:
    """Return the deepest common ancestor directory of a list of file paths."""
    if not paths:
        return None
    it = iter(paths)
    try:
        common = list(next(it).parent.parts)
    except StopIteration:
        return None
    for p in it:
        parts = p.parent.parts
        limit = min(len(common), len(parts))
        n = 0
        while n < limit and common[n] == parts[n]:
            n += 1
        common = common[:n]
        if not common:
            return None
    if not common:
        return None
    return Path(*common)


def mirror_path(source_path: Path, ancestor: Optional[Path], dest_root: Path) -> tuple:
    """Compute the output directory mirroring the source structure.

    Takes a pre-computed ancestor rather than the whole file list: recomputing
    the common ancestor once per file made the planning step quadratic in the
    size of the queue.

    Returns (output_dir, flat_fallback_used).
    """
    if ancestor is None:
        return dest_root, True
    try:
        relative = source_path.parent.relative_to(ancestor)
    except ValueError:
        return dest_root, True
    return dest_root / relative, False


def _sanitize_filename(name: str) -> str:
    """Make a string safe to use as a filename on every supported platform."""
    name = "".join("_" if (ch in INVALID_FILENAME_CHARS or ord(ch) < 32) else ch
                   for ch in name)
    name = name.strip(". ")
    if not name:
        return "_"
    if len(name) > MAX_FILENAME_CHARS:
        name = name[:MAX_FILENAME_CHARS].rstrip(". ") or "_"
    if name.upper() in WINDOWS_RESERVED_NAMES:
        name = "_" + name
    return name


def _dedupe_output(path: Path, taken: set) -> Path:
    """Return a path not already claimed by another job in this batch."""
    if path not in taken:
        taken.add(path)
        return path
    stem, suffix, parent = path.stem, path.suffix, path.parent
    n = 2
    while True:
        candidate = parent / f"{stem} ({n}){suffix}"
        if candidate not in taken:
            taken.add(candidate)
            return candidate
        n += 1


# =============================================================================
# SECTION 8: Job model and planning
# =============================================================================

MIN_OUTPUT_BYTES = 512  # anything smaller is an empty container, not audio


class Job:
    """One ffmpeg invocation: a whole file, or one track of a disc image."""

    __slots__ = ("source", "output", "start", "end", "metadata", "iid",
                 "label", "is_track")

    def __init__(self, source: Path, output: Path, iid: Optional[str], label: str,
                 metadata: Optional[dict] = None, start: Optional[float] = None,
                 end: Optional[float] = None, is_track: bool = False):
        self.source = source
        self.output = output
        self.iid = iid
        self.label = label
        self.metadata = metadata or {}
        self.start = start
        self.end = end
        self.is_track = is_track


class ConvertOptions:
    __slots__ = ("cover_mode", "workers", "skip_existing", "profile")

    def __init__(self, cover_mode="embedded_first", workers=None,
                 skip_existing=False, profile=None):
        self.cover_mode = cover_mode
        self.workers = workers or default_worker_count()
        self.skip_existing = skip_existing
        self.profile = profile or M4A_PROFILE


def plan_jobs(items: list, dest_root: Path,
              profile: "OutputProfile" = None) -> tuple:
    """Expand queue items into a flat list of Jobs.

    Returns (jobs, group_sizes, warnings) where group_sizes maps a queue row id
    to the number of jobs produced for it.

    This runs once per batch and is linear in the number of jobs; the previous
    implementation recomputed the common ancestor and rescanned the expanded
    list for every single item, which made a 1000-item queue quadratic.
    """
    profile = profile or M4A_PROFILE
    ext = profile.extension
    warnings = []
    source_paths = [item["path"] for item in items]
    ancestor = _common_ancestor(source_paths)
    if ancestor is None and len(source_paths) > 1:
        warnings.append(
            "Files come from unrelated roots — output will be flat (filenames only)."
        )

    jobs = []
    group_sizes = {}
    taken: set = set()

    for item in items:
        src: Path = item["path"]
        iid = item.get("iid")
        out_dir, flat = mirror_path(src, ancestor, dest_root)

        tracks = []
        if item.get("is_disc_image") and item.get("cue_path"):
            tracks, reason = parse_cue_detailed(item["cue_path"])
            if not tracks:
                warnings.append(
                    f"{item['cue_path'].name}: {reason} — "
                    f"converting {src.name} as a single file instead."
                )

        if tracks:
            # Tracks land directly in the mirrored album folder. They used to go
            # into a subfolder named after the disc image, which buried them one
            # level deeper than every other file in the library.
            disc_dir = out_dir
            for i, track in enumerate(tracks):
                title = track["title"] or f"Track {track['track_num']:02d}"
                out_name = _sanitize_filename(
                    f"{track['track_num']:02d} - {title}"
                ) + ext
                output = _dedupe_output(disc_dir / out_name, taken)
                metadata = {
                    "title": track["title"],
                    "track": f"{track['track_num']}/{track['track_total']}",
                    "artist": track["performer"],
                    "album_artist": track["album_artist"],
                    "album": track["album"],
                    "date": track["date"],
                    "genre": track["genre"],
                }
                jobs.append(Job(
                    source=src,
                    output=output,
                    iid=iid,
                    label=f"{src.name} → {title}",
                    metadata=metadata,
                    start=track["start_seconds"],
                    end=(tracks[i + 1]["start_seconds"] if i + 1 < len(tracks) else None),
                    is_track=True,
                ))
            group_sizes[iid] = len(tracks)
        else:
            output = _dedupe_output(out_dir / (_sanitize_filename(src.stem) + ext), taken)
            jobs.append(Job(source=src, output=output, iid=iid, label=str(src)))
            group_sizes[iid] = 1

    return jobs, group_sizes, warnings


# =============================================================================
# SECTION 9: ffmpeg command construction and execution
# =============================================================================

def build_ffmpeg_cmd(
    input_path: Path,
    output_path: Path,
    metadata: dict,
    encoder_cfg: EncoderConfig,
    sample_rate: int = 44100,
    start: Optional[float] = None,
    end: Optional[float] = None,
    cover_kind: Optional[str] = None,
    cover_path: Optional[Path] = None,
    cover_codec: Optional[str] = None,
    profile: "OutputProfile" = None,
) -> list:
    """Build the ffmpeg command for a single conversion.

    Cover art comes from one of two places:
      * "embedded"  — the attached picture already inside the source file
      * "external"  — a separate image file, added as a second input
    Either way the output stream is explicitly flagged `attached_pic`, which is
    what players use to tell an album cover from a video track.
    """
    profile = profile or M4A_PROFILE
    cmd = ["ffmpeg", "-nostdin", "-y", "-loglevel", "error"]
    cmd += encoder_cfg.hwaccel_flags

    # Fast seek before -i. This only binds to the input that follows, so a
    # cover image added as input 1 is never affected by the track offset.
    if start is not None and start > 0:
        cmd += ["-ss", f"{start:.6f}"]
    cmd += ["-i", str(input_path)]

    use_external = cover_kind == "external" and cover_path is not None
    if use_external:
        cmd += ["-i", str(cover_path)]

    if end is not None:
        duration = end - (start or 0.0)
        if duration <= 0:
            raise ValueError(
                f"non-positive track duration ({duration:.3f}s) for {input_path.name}"
            )
        cmd += ["-t", f"{duration:.6f}"]

    cmd += ["-map", "0:a:0"]

    if use_external:
        cmd += ["-map", "1:v:0"]
        suffix = cover_path.suffix.lower()
        if suffix in (".jpg", ".jpeg", ".png"):
            cmd += ["-c:v", "copy"]
        else:
            # MP4 only carries JPEG/PNG as cover art; anything else is re-encoded.
            cmd += ["-c:v", "mjpeg", "-q:v", "2", "-pix_fmt", "yuvj420p"]
        cmd += ["-disposition:v:0", "attached_pic"]
        cmd += profile.cover_metadata_flags
    elif cover_kind == "embedded":
        cmd += ["-map", "0:v:0?"]
        if (cover_codec or "").lower() in COVER_COPYABLE_CODECS:
            cmd += ["-c:v", "copy"]
        else:
            cmd += ["-c:v", "mjpeg", "-q:v", "2", "-pix_fmt", "yuvj420p"]
        cmd += ["-disposition:v:0", "attached_pic"]
        cmd += profile.cover_metadata_flags
    else:
        cmd += ["-vn"]

    cmd += encoder_cfg.encoder_flags
    cmd += ["-ar", str(sample_rate)]
    if encoder_cfg.sample_fmt:
        cmd += ["-sample_fmt", encoder_cfg.sample_fmt]

    # Preserve source metadata, then strip loudness tags and apply overrides.
    cmd += ["-map_metadata", "0"]
    for tag in REPLAYGAIN_TAGS:
        cmd += ["-metadata", f"{tag}="]
    for key, value in metadata.items():
        if value:
            cmd += ["-metadata", f"{key}={value}"]

    cmd += profile.container_flags
    cmd += ["-f", profile.muxer, str(output_path)]
    return cmd


_ERROR_HINTS = (
    "no such file", "invalid", "error", "unable", "could not", "cannot",
    "out of range", "not found", "permission denied", "unsupported",
)


def _best_error_line(stderr_bytes: bytes) -> str:
    """Pick the most explanatory line out of ffmpeg's stderr.

    ffmpeg's final line is usually the generic "Conversion failed!" or
    "Nothing was written into output file"; the real cause is above it.
    """
    lines = [ln.strip() for ln in stderr_bytes.decode("utf-8", errors="replace").splitlines()]
    lines = [ln for ln in lines if ln]
    if not lines:
        return "unknown error"
    for line in lines:
        low = line.lower()
        if any(h in low for h in _ERROR_HINTS) and "conversion failed" not in low:
            return line[:300]
    return lines[-1][:300]


class ProcessRegistry:
    """Thread-safe set of running ffmpeg processes, so Cancel can stop them all."""

    def __init__(self):
        self._lock = threading.Lock()
        self._procs: set = set()
        self._closed = False

    def add(self, proc) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._procs.add(proc)
            return True

    def discard(self, proc):
        with self._lock:
            self._procs.discard(proc)

    def terminate_all(self):
        with self._lock:
            self._closed = True
            procs = list(self._procs)
        for proc in procs:
            try:
                proc.terminate()
            except Exception:
                pass

    def reset(self):
        with self._lock:
            self._closed = False
            self._procs.clear()


def _remove_quietly(path: Path):
    try:
        path.unlink()
    except OSError:
        pass


def run_job(job: Job, encoder_cfg: EncoderConfig, opts: ConvertOptions,
            probes: ProbeCache, covers: CoverFinder,
            cancel_event: threading.Event, registry: ProcessRegistry) -> tuple:
    """Execute one Job. Returns (status, message) where status is
    "ok", "skipped", "cancelled" or "failed"."""
    if cancel_event.is_set():
        return "cancelled", ""

    if not job.source.exists():
        return "failed", "source file not found"

    if opts.skip_existing:
        try:
            if job.output.stat().st_size >= MIN_OUTPUT_BYTES:
                return "skipped", "output already exists"
        except OSError:
            pass

    try:
        job.output.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return "failed", f"cannot create output directory: {e}"

    info = probes.get(job.source)
    target_rate = opts.profile.target_rate(info.sample_rate)
    cover_kind, cover_path = resolve_cover(job.source, opts.cover_mode, info, covers)

    # A CUE sheet paired with the wrong audio file puts every offset past the
    # end of the source. ffmpeg happily exits 0 and writes a header-only file,
    # so catch it here rather than shipping silent tracks.
    if job.start and info.duration and job.start >= info.duration - 0.05:
        return "failed", (f"track starts at {job.start:.1f}s but the source is only "
                          f"{info.duration:.1f}s long — CUE sheet does not match this file")

    expected_duration = None
    if job.end is not None and job.start is not None:
        expected_duration = job.end - job.start
    elif info.duration:
        expected_duration = info.duration - (job.start or 0.0)

    try:
        cmd = build_ffmpeg_cmd(
            job.source, job.output, job.metadata, encoder_cfg,
            sample_rate=target_rate,
            start=job.start, end=job.end,
            cover_kind=cover_kind, cover_path=cover_path,
            cover_codec=info.cover_codec,
            profile=opts.profile,
        )
    except ValueError as e:
        return "failed", str(e)

    if cancel_event.is_set():
        return "cancelled", ""

    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            **_no_window_kwargs(),
        )
    except FileNotFoundError:
        return "failed", "ffmpeg not found on PATH"
    except OSError as e:
        return "failed", str(e)

    if not registry.add(proc):
        try:
            proc.terminate()
        except Exception:
            pass
        proc.wait()
        _remove_quietly(job.output)
        return "cancelled", ""

    try:
        _, stderr = proc.communicate()
    finally:
        registry.discard(proc)

    if cancel_event.is_set():
        _remove_quietly(job.output)
        return "cancelled", ""

    if proc.returncode != 0:
        _remove_quietly(job.output)
        return "failed", _best_error_line(stderr)

    # ffmpeg exits 0 in a few situations that still produce nothing usable —
    # notably a start offset past the end of the source, which used to be
    # reported as success while leaving a silent 257-byte file behind.
    try:
        size = job.output.stat().st_size
    except OSError:
        return "failed", "ffmpeg reported success but wrote no output file"
    if size < MIN_OUTPUT_BYTES:
        _remove_quietly(job.output)
        return "failed", f"ffmpeg produced an empty file ({size} bytes)"

    # Verify the output actually contains the audio we asked for. A size check
    # alone is not enough: a header-only MP4 is still ~800 bytes.
    if expected_duration and expected_duration > 1.0:
        actual = probe_duration(job.output)
        if actual is not None and actual < min(expected_duration * 0.5,
                                               expected_duration - 1.0):
            _remove_quietly(job.output)
            return "failed", (f"output is {actual:.1f}s but {expected_duration:.1f}s "
                              f"were expected — source or CUE offsets look wrong")

    note = ""
    if cover_kind == "external" and cover_path is not None:
        note = f"cover: {cover_path.name}"
    elif cover_kind == "embedded":
        note = "cover: embedded"
    return "ok", note


# =============================================================================
# SECTION 10: Conversion worker (parallel)
# =============================================================================

from concurrent.futures import ThreadPoolExecutor  # noqa: E402

_STATUS_THROTTLE_S = 0.20


def _post(msg_queue: queue.Queue, msg: dict, essential: bool = False):
    """Put a message on the GUI queue without ever blocking forever.

    The queue is bounded so a fast worker pool applies backpressure instead of
    building an unbounded backlog of pending widget updates. Cosmetic messages
    are dropped if the GUI cannot keep up; essential ones wait.
    """
    if essential:
        while True:
            try:
                msg_queue.put(msg, timeout=0.5)
                return
            except queue.Full:
                continue
    try:
        msg_queue.put(msg, timeout=0.25)
    except queue.Full:
        pass


def conversion_worker(
    items: list,
    dest_root: Path,
    encoder_cfg: EncoderConfig,
    opts: ConvertOptions,
    msg_queue: queue.Queue,
    cancel_event: threading.Event,
    registry: ProcessRegistry,
):
    """Runs in a background thread; drives a pool of ffmpeg processes."""
    start_time = time.time()
    probes = ProbeCache()
    covers = CoverFinder()

    try:
        jobs, group_sizes, warnings = plan_jobs(items, dest_root, opts.profile)
    except Exception as e:  # planning must never take the app down
        _post(msg_queue, {"type": "log", "level": "ERROR",
                          "text": f"Could not plan the batch: {e}"}, essential=True)
        _post(msg_queue, {"type": "done", "total": 0, "successes": 0, "skipped": 0,
                          "failures": [], "elapsed": 0.0, "cancelled": False,
                          "hwaccel": encoder_cfg.hwaccel_label}, essential=True)
        return

    for warn in warnings:
        _post(msg_queue, {"type": "log", "level": "WARN", "text": warn}, essential=True)

    total = len(jobs)
    _post(msg_queue, {"type": "total", "total": total}, essential=True)
    _post(msg_queue, {"type": "log", "level": "INFO",
                      "text": f"{total} output file(s) planned · "
                              f"{opts.workers} parallel encoder(s) · "
                              f"cover art: {COVER_MODE_LABELS[opts.cover_mode]}"},
          essential=True)

    state_lock = threading.Lock()
    completed = 0
    successes = 0
    skipped = 0
    failures = []
    group_progress = {iid: [0, 0] for iid in group_sizes}   # iid -> [done, ok]
    group_last_post = {iid: 0.0 for iid in group_sizes}
    last_progress_post = [0.0]

    def on_result(job: Job, status: str, message: str):
        nonlocal completed, successes, skipped
        now = time.time()
        with state_lock:
            completed += 1
            if status == "ok":
                successes += 1
            elif status == "skipped":
                skipped += 1
            elif status == "failed":
                failures.append((job.label, message))

            done_now = completed
            iid = job.iid
            group_status = None
            if iid in group_progress:
                grp = group_progress[iid]
                grp[0] += 1
                if status in ("ok", "skipped"):
                    grp[1] += 1
                size = group_sizes[iid]
                finished = grp[0] >= size
                if finished:
                    if cancel_event.is_set() and grp[1] < size:
                        group_status = "Cancelled"
                    elif grp[1] == size:
                        group_status = "Done"
                    elif grp[1] == 0:
                        group_status = "Failed"
                    else:
                        group_status = f"Done ({grp[1]}/{size} OK)"
                elif size > 1 and now - group_last_post[iid] >= _STATUS_THROTTLE_S:
                    group_last_post[iid] = now
                    group_status = f"Converting ({grp[0]}/{size})"

            post_progress = (now - last_progress_post[0] >= 0.1) or done_now == total
            if post_progress:
                last_progress_post[0] = now

        if status == "ok":
            text = f"[OK] {job.label}" + (f"  ({message})" if message else "")
            _post(msg_queue, {"type": "log", "level": "OK", "text": text})
        elif status == "skipped":
            _post(msg_queue, {"type": "log", "level": "WARN",
                              "text": f"[SKIP] {job.label}: {message}"})
        elif status == "failed":
            _post(msg_queue, {"type": "log", "level": "ERROR",
                              "text": f"[ERROR] {job.label}: {message}"}, essential=True)

        if group_status:
            # Interim "Converting (n/m)" ticks are cosmetic and may be dropped;
            # the terminal status for a row must always land.
            _post(msg_queue, {"type": "item_status", "iid": job.iid,
                              "status": group_status},
                  essential=not group_status.startswith("Converting"))
        if post_progress:
            _post(msg_queue, {"type": "progress", "completed": done_now, "total": total})
            _post(msg_queue, {"type": "current", "text": job.label})

    started_groups = set()

    def worker(job: Job):
        if cancel_event.is_set():
            return job, "cancelled", ""
        if job.iid is not None:
            with state_lock:
                first = job.iid not in started_groups
                if first:
                    started_groups.add(job.iid)
            if first:
                _post(msg_queue, {"type": "item_status", "iid": job.iid,
                                  "status": "Converting…"})
        try:
            return (job, *run_job(job, encoder_cfg, opts, probes, covers,
                                  cancel_event, registry))
        except Exception as e:   # one bad file must not kill the batch
            return job, "failed", f"internal error: {e!r}"

    if total:
        with ThreadPoolExecutor(max_workers=opts.workers,
                                thread_name_prefix="flac2m4a") as pool:
            for job, status, message in pool.map(worker, jobs):
                on_result(job, status, message)

    _post(msg_queue, {
        "type": "done",
        "total": total,
        "successes": successes,
        "skipped": skipped,
        "failures": failures,
        "elapsed": time.time() - start_time,
        "cancelled": cancel_event.is_set(),
        "hwaccel": encoder_cfg.hwaccel_label,
    }, essential=True)


# =============================================================================
# SECTION 11: GUI
# =============================================================================

from collections import deque  # noqa: E402


def _truncate_middle(text: str, max_len: int = 80) -> str:
    if max_len < 5:
        return text[:max_len]
    if len(text) <= max_len:
        return text
    half = (max_len - 1) // 2
    return text[:half] + "…" + text[-(max_len - 1 - half):]


class FlacConverterApp(_TkBase):
    def __init__(self, encoder_cfg: EncoderConfig, profile: "OutputProfile" = None):
        super().__init__()

        self.profile = profile or M4A_PROFILE
        self.encoder_cfg = encoder_cfg
        self.queued_files: list = []
        self._queued_keys: set = set()
        self.dest_root: Optional[Path] = None
        self._msg_queue: queue.Queue = queue.Queue(maxsize=MSG_QUEUE_MAXSIZE)
        self._cancel_event = threading.Event()
        self._scan_cancel = threading.Event()
        self._registry = ProcessRegistry()
        self._worker_thread: Optional[threading.Thread] = None
        self._converting = False
        self._scanning = False
        self._total_items = 0
        self._iid_seq = 0
        self._log_history = deque(maxlen=200_000)
        self._log_line_count = 0
        self._closing = False
        self._poll_after_id = None

        self.title(f"{self.profile.app_name} {VERSION}")
        self.minsize(820, 760)
        self.configure(bg=BG_DARK)

        self._cover_mode = tk.StringVar(value=COVER_MODE_LABELS["embedded_first"])
        self._workers_var = tk.IntVar(value=default_worker_count())
        self._skip_existing = tk.BooleanVar(value=False)

        self._build_styles()
        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_queue()

        if _DND_AVAILABLE:
            self._register_drop_targets()

        if not encoder_cfg.ffmpeg_available:
            self.after(200, self._show_ffmpeg_error)
        elif not encoder_cfg.ffprobe_available:
            self.after(200, lambda: self._log(
                "WARN",
                "ffprobe not found — sample-rate detection and embedded cover "
                "detection are disabled; output will default to 44.1 kHz."))
        if encoder_cfg.ffmpeg_available:
            self.after(300, lambda: self._log("INFO", self.profile.rate_note))
            if encoder_cfg.bit_depth_note:
                level = "WARN" if encoder_cfg.sample_fmt is None else "INFO"
                self.after(310, lambda: self._log(
                    level, f"Encoder input: {encoder_cfg.bit_depth_note}"))

    # ------------------------------------------------------------------
    def _build_styles(self):
        style = ttk.Style(self)
        style.theme_use("clam")

        style.configure(".", background=BG_DARK, foreground=TEXT_PRIMARY,
                        fieldbackground=BG_SURFACE, borderwidth=0)
        style.configure("TFrame", background=BG_DARK)
        style.configure("Surface.TFrame", background=BG_SURFACE)
        style.configure("TLabel", background=BG_DARK, foreground=TEXT_PRIMARY)
        style.configure("Secondary.TLabel", background=BG_DARK, foreground=TEXT_SECONDARY)
        style.configure("Header.TLabel", background=BG_SURFACE, foreground=TEXT_PRIMARY,
                        font=("", 14, "bold"))
        style.configure("EncoderStatus.TLabel", background=BG_SURFACE,
                        foreground=TEXT_SECONDARY, font=("", 9))

        style.configure("TButton", background=BG_SURFACE, foreground=TEXT_PRIMARY,
                        borderwidth=1, relief="flat", padding=(8, 4))
        style.map("TButton",
                  background=[("active", "#333333"), ("pressed", "#2a2a2a")],
                  foreground=[("active", TEXT_PRIMARY), ("disabled", "#666666")])

        style.configure("Accent.TButton", background=ACCENT, foreground="#ffffff",
                        borderwidth=0, relief="flat", padding=(14, 6), font=("", 10, "bold"))
        style.map("Accent.TButton",
                  background=[("active", "#c96a2a"), ("disabled", "#555555")],
                  foreground=[("disabled", "#999999")])

        style.configure("Cancel.TButton", background="#444444", foreground=TEXT_PRIMARY,
                        borderwidth=0, relief="flat", padding=(10, 6))
        style.map("Cancel.TButton",
                  background=[("active", "#555555"), ("disabled", "#333333")])

        style.configure("TProgressbar", background=ACCENT, troughcolor=BG_SURFACE,
                        borderwidth=0, thickness=8)
        style.configure("TSeparator", background=BORDER)
        style.configure("TCheckbutton", background=BG_DARK, foreground=TEXT_PRIMARY)
        style.map("TCheckbutton", background=[("active", BG_DARK)])
        style.configure("TCombobox", fieldbackground=BG_SURFACE, background=BG_SURFACE,
                        foreground=TEXT_PRIMARY, arrowcolor=TEXT_PRIMARY)
        style.configure("TSpinbox", fieldbackground=BG_SURFACE, background=BG_SURFACE,
                        foreground=TEXT_PRIMARY, arrowcolor=TEXT_PRIMARY)

        style.configure("Queue.Treeview", background=BG_SURFACE, foreground=TEXT_PRIMARY,
                        fieldbackground=BG_SURFACE, borderwidth=0, rowheight=22)
        style.configure("Queue.Treeview.Heading", background="#2a2a2a",
                        foreground=TEXT_PRIMARY, borderwidth=0, relief="flat",
                        padding=(6, 4))
        style.map("Queue.Treeview",
                  background=[("selected", ACCENT)], foreground=[("selected", "#ffffff")])
        style.map("Queue.Treeview.Heading", background=[("active", "#333333")])

    # ------------------------------------------------------------------
    def _build_ui(self):
        self.columnconfigure(0, weight=1)
        for r in range(12):
            self.rowconfigure(r, weight=0)
        self.rowconfigure(4, weight=2)   # queue
        self.rowconfigure(11, weight=1)  # log

        row = 0
        header = ttk.Frame(self, style="Surface.TFrame", padding=(14, 10))
        header.grid(row=row, column=0, sticky="ew")
        header.columnconfigure(1, weight=1)
        ttk.Label(header, text=self.profile.app_name,
                  style="Header.TLabel").grid(row=0, column=0, sticky="w")
        self._encoder_label = ttk.Label(header, text=self.encoder_cfg.status_label,
                                        style="EncoderStatus.TLabel")
        self._encoder_label.grid(row=0, column=2, sticky="e")
        if not self.encoder_cfg.ffmpeg_available:
            tk.Label(header, text="https://ffmpeg.org/download.html", fg="#4a9eff",
                     bg=BG_SURFACE, cursor="hand2", font=("", 9, "underline")).grid(
                row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))
        row += 1

        ttk.Separator(self, orient="horizontal").grid(row=row, column=0, sticky="ew")
        row += 1

        # --- Input buttons ---
        inp = ttk.Frame(self, padding=(14, 10))
        inp.grid(row=row, column=0, sticky="ew")
        self._add_files_btn = ttk.Button(inp, text="Add Files", command=self._add_files)
        self._add_files_btn.pack(side="left", padx=(0, 6))
        self._add_folders_btn = ttk.Button(inp, text="Add Folders", command=self._add_folders)
        self._add_folders_btn.pack(side="left", padx=(0, 6))
        self._remove_btn = ttk.Button(inp, text="Remove Selected", command=self._remove_selected)
        self._remove_btn.pack(side="left", padx=(0, 6))
        self._clear_btn = ttk.Button(inp, text="Clear", command=self._clear_queue)
        self._clear_btn.pack(side="left", padx=(0, 14))
        self._count_label = ttk.Label(inp, text="0 files queued", foreground=TEXT_SECONDARY)
        self._count_label.pack(side="left")
        if _DND_AVAILABLE:
            ttk.Label(inp, text="·  drop files or folders here",
                      foreground=TEXT_SECONDARY).pack(side="right")
        row += 1

        # --- Options ---
        opt = ttk.Frame(self, padding=(14, 0))
        opt.grid(row=row, column=0, sticky="ew")
        ttk.Label(opt, text="Cover art:", foreground=TEXT_SECONDARY).pack(side="left")
        self._cover_combo = ttk.Combobox(
            opt, textvariable=self._cover_mode, state="readonly", width=26,
            values=[COVER_MODE_LABELS[k] for k in COVER_MODE_ORDER],
        )
        self._cover_combo.pack(side="left", padx=(6, 16))
        ttk.Label(opt, text="Parallel encoders:", foreground=TEXT_SECONDARY).pack(side="left")
        self._workers_spin = ttk.Spinbox(opt, from_=1, to=32, width=4,
                                         textvariable=self._workers_var)
        self._workers_spin.pack(side="left", padx=(6, 16))
        self._skip_check = ttk.Checkbutton(opt, text="Skip files already converted",
                                           variable=self._skip_existing)
        self._skip_check.pack(side="left")
        row += 1

        # --- Queue ---
        queue_frame = ttk.Frame(self, padding=(14, 8))
        queue_frame.grid(row=row, column=0, sticky="nsew")
        queue_frame.rowconfigure(0, weight=1)
        queue_frame.columnconfigure(0, weight=1)
        self._queue_tree = ttk.Treeview(
            queue_frame, columns=("type", "status"), show="tree headings",
            selectmode="extended", style="Queue.Treeview", height=8)
        self._queue_tree.heading("#0", text="File")
        self._queue_tree.heading("type", text="Type")
        self._queue_tree.heading("status", text="Status")
        self._queue_tree.column("#0", width=420, anchor="w", stretch=True)
        self._queue_tree.column("type", width=130, anchor="w", stretch=False)
        self._queue_tree.column("status", width=170, anchor="w", stretch=False)
        self._queue_tree.grid(row=0, column=0, sticky="nsew")
        q_scroll_y = ttk.Scrollbar(queue_frame, orient="vertical",
                                   command=self._queue_tree.yview)
        q_scroll_y.grid(row=0, column=1, sticky="ns")
        self._queue_tree.configure(yscrollcommand=q_scroll_y.set)
        self._queue_tree.tag_configure("ok", foreground=COLOR_OK)
        self._queue_tree.tag_configure("error", foreground=COLOR_ERROR)
        self._queue_tree.tag_configure("converting", foreground=ACCENT)
        self._queue_tree.tag_configure("cancelled", foreground=COLOR_WARN)
        self._queue_tree.bind("<Delete>", self._remove_selected)
        self._queue_tree.bind("<BackSpace>", self._remove_selected)
        row += 1

        ttk.Separator(self, orient="horizontal").grid(row=row, column=0, sticky="ew")
        row += 1

        # --- Output folder ---
        out_frame = ttk.Frame(self, padding=(14, 6))
        out_frame.grid(row=row, column=0, sticky="ew")
        out_frame.columnconfigure(1, weight=1)
        ttk.Button(out_frame, text="Choose Output Folder",
                   command=self._choose_output).grid(row=0, column=0, sticky="w", padx=(0, 10))
        self._dest_label = ttk.Label(out_frame, text="(no folder selected)",
                                     foreground=TEXT_SECONDARY)
        self._dest_label.grid(row=0, column=1, sticky="w")
        row += 1

        # --- Controls ---
        ctrl = ttk.Frame(self, padding=(14, 8))
        ctrl.grid(row=row, column=0, sticky="ew")
        self._convert_btn = ttk.Button(
            ctrl, text="Convert", style="Accent.TButton", command=self._start_conversion,
            state="disabled" if not self.encoder_cfg.ffmpeg_available else "normal")
        self._convert_btn.pack(side="left", padx=(0, 8))
        self._cancel_btn = ttk.Button(ctrl, text="Cancel", style="Cancel.TButton",
                                      command=self._cancel_conversion, state="disabled")
        self._cancel_btn.pack(side="left", padx=(0, 8))
        self._save_log_btn = ttk.Button(ctrl, text="Save Log…", command=self._save_log)
        self._save_log_btn.pack(side="left")
        row += 1

        # --- Progress ---
        prog_frame = ttk.Frame(self, padding=(14, 6))
        prog_frame.grid(row=row, column=0, sticky="ew")
        prog_frame.columnconfigure(0, weight=1)
        self._current_label = ttk.Label(prog_frame, text="", foreground=TEXT_SECONDARY,
                                        font=("", 9))
        self._current_label.grid(row=0, column=0, columnspan=2, sticky="w")
        self._progress_var = tk.DoubleVar(value=0)
        self._progress_bar = ttk.Progressbar(prog_frame, variable=self._progress_var,
                                             maximum=100)
        self._progress_bar.grid(row=1, column=0, sticky="ew", pady=(4, 0))
        self._pct_label = ttk.Label(prog_frame, text="0%", foreground=TEXT_SECONDARY,
                                    font=("", 9))
        self._pct_label.grid(row=1, column=1, sticky="e", padx=(8, 0), pady=(4, 0))
        row += 1

        ttk.Separator(self, orient="horizontal").grid(row=row, column=0, sticky="ew")
        row += 1
        row += 1  # keep the log on the weighted row

        # --- Log ---
        log_frame = ttk.Frame(self, padding=(14, 8))
        log_frame.grid(row=row, column=0, sticky="nsew")
        log_frame.rowconfigure(0, weight=1)
        log_frame.columnconfigure(0, weight=1)
        if sys.platform == "win32":
            mono_font = ("Consolas", 9)
        elif sys.platform == "darwin":
            mono_font = ("Menlo", 10)
        else:
            mono_font = ("Monospace", 9)
        self._log_text = tk.Text(
            log_frame, bg=BG_SURFACE, fg=TEXT_PRIMARY, font=mono_font, state="disabled",
            wrap="none", height=14, relief="flat", borderwidth=0,
            insertbackground=TEXT_PRIMARY, selectbackground="#3a3a5a")
        self._log_text.grid(row=0, column=0, sticky="nsew")
        log_scroll_y = ttk.Scrollbar(log_frame, orient="vertical",
                                     command=self._log_text.yview)
        log_scroll_y.grid(row=0, column=1, sticky="ns")
        self._log_text.configure(yscrollcommand=log_scroll_y.set)
        log_scroll_x = ttk.Scrollbar(log_frame, orient="horizontal",
                                     command=self._log_text.xview)
        log_scroll_x.grid(row=1, column=0, sticky="ew")
        self._log_text.configure(xscrollcommand=log_scroll_x.set)

        self._log_text.tag_configure("OK", foreground=COLOR_OK)
        self._log_text.tag_configure("WARN", foreground=COLOR_WARN)
        self._log_text.tag_configure("ERROR", foreground=COLOR_ERROR)
        self._log_text.tag_configure("INFO", foreground=TEXT_PRIMARY)
        self._log_text.tag_configure("SUMMARY_HDR", foreground=ACCENT,
                                     font=(mono_font[0], mono_font[1], "bold"))
        self._log_text.tag_configure("SUMMARY_OK", foreground=COLOR_OK)
        self._log_text.tag_configure("SUMMARY_FAIL", foreground=COLOR_ERROR)
        self._log_text.tag_configure("SUMMARY_INFO", foreground=TEXT_PRIMARY)

    # ------------------------------------------------------------------
    def _show_ffmpeg_error(self):
        messagebox.showerror(
            "ffmpeg Not Found",
            "ffmpeg could not be found on your PATH.\n\n"
            "Please install ffmpeg and ensure it is accessible from the command line.\n\n"
            "Download: https://ffmpeg.org/download.html",
        )

    def _cover_mode_key(self) -> str:
        label = self._cover_mode.get()
        for key, value in COVER_MODE_LABELS.items():
            if value == label:
                return key
        return "embedded_first"

    # ------------------------------------------------------------------
    # Queue management
    # ------------------------------------------------------------------
    def _add_files(self):
        if self._busy():
            return
        if sys.platform == "darwin":
            filetypes = [("FLAC audio", "*.flac")]
        else:
            filetypes = [("FLAC files", "*.flac *.FLAC"), ("All files", "*.*")]
        paths = filedialog.askopenfilenames(title="Select FLAC files", filetypes=filetypes)
        if not paths:
            return
        self._enqueue([Path(p) for p in paths])

    def _add_folders(self):
        if self._busy():
            return
        folder = filedialog.askdirectory(title="Select folder to scan for FLAC files")
        if not folder:
            return
        self._start_scan([Path(folder)])

    def _start_scan(self, folders: list):
        """Walk folders on a background thread.

        Scanning a large library on the Tk thread froze the window for as long
        as the walk took, with no feedback and no way out.
        """
        self._scanning = True
        self._scan_cancel.clear()
        self._set_inputs_enabled(False)
        self._convert_btn.configure(state="disabled")
        self._cancel_btn.configure(state="normal")
        self._current_label.configure(text="Scanning…")

        def run():
            found = []
            for folder in folders:
                if self._scan_cancel.is_set():
                    break
                found.extend(scan_folder(
                    folder, self._scan_cancel,
                    progress_cb=lambda n, d: _post(self._msg_queue, {
                        "type": "scan_progress", "count": len(found) + n, "dir": d}),
                ))
            _post(self._msg_queue,
                  {"type": "scan_done", "paths": found,
                   "cancelled": self._scan_cancel.is_set()},
                  essential=True)

        threading.Thread(target=run, daemon=True, name="flac2m4a-scan").start()

    def _busy(self) -> bool:
        return self._converting or self._scanning

    def _next_iid(self) -> str:
        self._iid_seq += 1
        return f"q{self._iid_seq}"

    @staticmethod
    def _dedupe_key(path: Path) -> str:
        try:
            resolved = str(path.resolve())
        except OSError:
            resolved = str(path)
        return resolved.lower() if sys.platform in ("win32", "darwin") else resolved

    def _enqueue(self, new_paths: list):
        """Add files to the queue. Batched so a 10 000-file drop stays responsive."""
        added = 0
        rows = []
        for p in new_paths:
            key = self._dedupe_key(p)
            if key in self._queued_keys:
                continue
            cue = find_cue_for(p)
            iid = self._next_iid()
            self.queued_files.append({
                "iid": iid, "path": p, "cue_path": cue, "is_disc_image": cue is not None,
            })
            self._queued_keys.add(key)
            rows.append((iid, p.name, "Disc image + CUE" if cue else "FLAC"))
            added += 1

        for iid, name, kind in rows:
            self._queue_tree.insert("", "end", iid=iid, text=name,
                                    values=(kind, "Queued"))
        self._update_count()
        if added:
            self._log("INFO", f"Added {added} file(s) to the queue.")

    def _clear_queue(self):
        if self._busy():
            return
        self.queued_files.clear()
        self._queued_keys.clear()
        self._queue_tree.delete(*self._queue_tree.get_children())
        self._update_count()

    def _remove_selected(self, event=None):
        if self._busy():
            return
        selected = self._queue_tree.selection()
        if not selected:
            return
        sel_set = set(selected)
        self._queue_tree.delete(*[i for i in selected if self._queue_tree.exists(i)])
        kept = []
        for f in self.queued_files:
            if f["iid"] in sel_set:
                self._queued_keys.discard(self._dedupe_key(f["path"]))
            else:
                kept.append(f)
        self.queued_files = kept
        self._update_count()

    def _update_count(self):
        n = len(self.queued_files)
        disc = sum(1 for f in self.queued_files if f["is_disc_image"])
        label = f"{n} file{'s' if n != 1 else ''} queued"
        if disc:
            label += f" ({disc} disc image{'s' if disc != 1 else ''} with CUE)"
        self._count_label.configure(text=label)

    def _set_inputs_enabled(self, enabled: bool):
        state = "normal" if enabled else "disabled"
        for widget in (self._add_files_btn, self._add_folders_btn, self._remove_btn,
                       self._clear_btn, self._workers_spin, self._skip_check):
            widget.configure(state=state)
        self._cover_combo.configure(state="readonly" if enabled else "disabled")

    # ------------------------------------------------------------------
    # Drag and drop
    # ------------------------------------------------------------------
    def _register_drop_targets(self):
        try:
            self.drop_target_register(DND_FILES)
            self.dnd_bind("<<Drop>>", self._on_drop)
            self._queue_tree.drop_target_register(DND_FILES)
            self._queue_tree.dnd_bind("<<Drop>>", self._on_drop)
        except Exception:
            pass

    def _on_drop(self, event):
        if self._busy():
            return "break"
        raw_paths = self._parse_drop_data(event.data)
        folders, files = [], []
        for raw in raw_paths:
            p = Path(raw)
            if p.is_dir():
                folders.append(p)
            elif p.is_file() and p.suffix.lower() in SOURCE_EXTENSIONS:
                files.append(p)
        if files:
            self._enqueue(files)
        if folders:
            self._start_scan(folders)
        return "break"

    @staticmethod
    def _parse_drop_data(data: str) -> list:
        """Parse the space-separated path list from a Tk DnD drop event.
        Paths containing spaces are wrapped in braces by tkdnd."""
        paths = []
        i, n = 0, len(data)
        while i < n:
            while i < n and data[i].isspace():
                i += 1
            if i >= n:
                break
            if data[i] == "{":
                j = data.find("}", i + 1)
                if j == -1:
                    paths.append(data[i + 1:])
                    break
                paths.append(data[i + 1:j])
                i = j + 1
            else:
                j = i
                while j < n and not data[j].isspace():
                    j += 1
                paths.append(data[i:j])
                i = j
        return paths

    def _choose_output(self):
        folder = filedialog.askdirectory(title="Choose output folder")
        if folder:
            self.dest_root = Path(folder)
            self._dest_label.configure(text=str(self.dest_root), foreground=TEXT_PRIMARY)

    # ------------------------------------------------------------------
    # Conversion lifecycle
    # ------------------------------------------------------------------
    def _start_conversion(self):
        if self._busy():
            return
        if not self.queued_files:
            messagebox.showwarning("No Files", "Add some FLAC files to the queue first.")
            return
        if self.dest_root is None:
            messagebox.showwarning("No Output Folder", "Please choose an output folder first.")
            return

        try:
            workers = max(1, min(32, int(self._workers_var.get())))
        except (tk.TclError, ValueError):
            workers = default_worker_count()
        self._workers_var.set(workers)

        opts = ConvertOptions(
            cover_mode=self._cover_mode_key(),
            workers=workers,
            skip_existing=bool(self._skip_existing.get()),
            profile=self.profile,
        )

        self._converting = True
        self._cancel_event.clear()
        self._registry.reset()
        self._convert_btn.configure(state="disabled")
        self._cancel_btn.configure(state="normal")
        self._set_inputs_enabled(False)
        self._progress_var.set(0)
        self._pct_label.configure(text="0%")
        self._current_label.configure(text="Planning…")

        for f in self.queued_files:
            iid = f["iid"]
            if self._queue_tree.exists(iid):
                self._queue_tree.set(iid, "status", "Queued")
                self._queue_tree.item(iid, tags=())

        self._clear_log()
        forget_cue_cache()

        self._worker_thread = threading.Thread(
            target=conversion_worker,
            args=(list(self.queued_files), self.dest_root, self.encoder_cfg, opts,
                  self._msg_queue, self._cancel_event, self._registry),
            daemon=True, name="flac2m4a-worker",
        )
        self._worker_thread.start()

    def _cancel_conversion(self):
        if self._scanning:
            self._scan_cancel.set()
            self._current_label.configure(text="Stopping scan…")
            return
        self._cancel_event.set()
        self._cancel_btn.configure(state="disabled")
        self._current_label.configure(text="Cancelling — stopping encoders…")
        self._registry.terminate_all()

    def _on_close(self):
        if self._busy():
            if not messagebox.askokcancel(
                    "Quit", "A batch is still running. Stop it and quit?"):
                return
        self._closing = True
        # Cancel the queued poll, or it fires after destroy() and Tk prints
        # 'invalid command name ..._poll_queue' to stderr on quit.
        if self._poll_after_id is not None:
            try:
                self.after_cancel(self._poll_after_id)
            except tk.TclError:
                pass
            self._poll_after_id = None
        self._scan_cancel.set()
        self._cancel_event.set()
        self._registry.terminate_all()
        # Give the pool a moment to reap its children so no ffmpeg is orphaned.
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=3.0)
        self.destroy()

    # ------------------------------------------------------------------
    # Message pump
    # ------------------------------------------------------------------
    def _poll_queue(self):
        """Drain the worker queue under a time budget.

        Draining without a bound let a fast pool keep the Tk main loop inside
        this callback indefinitely, which is what a frozen window looks like.
        Log lines are batched into one widget write per tick instead of one
        write (plus a scroll) per line.
        """
        deadline = time.monotonic() + POLL_BUDGET_SECONDS
        pending_log = []
        try:
            while time.monotonic() < deadline:
                msg = self._msg_queue.get_nowait()
                if msg["type"] == "log":
                    pending_log.append((msg["level"], msg["text"]))
                else:
                    if pending_log:
                        self._log_batch(pending_log)
                        pending_log = []
                    self._handle_msg(msg)
        except queue.Empty:
            pass
        if pending_log:
            self._log_batch(pending_log)
        if not self._closing:
            self._poll_after_id = self.after(POLL_INTERVAL_MS, self._poll_queue)

    def _handle_msg(self, msg: dict):
        t = msg["type"]
        if t == "total":
            self._total_items = msg["total"]
        elif t == "current":
            self._current_label.configure(text=_truncate_middle(msg["text"], 100))
        elif t == "progress":
            total, done = msg["total"], msg["completed"]
            pct = (done / total * 100) if total > 0 else 0
            self._progress_var.set(pct)
            self._pct_label.configure(text=f"{pct:.0f}%  ({done}/{total})")
        elif t == "item_status":
            self._update_item_status(msg["iid"], msg["status"])
        elif t == "scan_progress":
            self._current_label.configure(
                text=_truncate_middle(f"Scanning… {msg['count']} found  ·  {msg['dir']}", 100))
        elif t == "scan_done":
            self._on_scan_done(msg)
        elif t == "done":
            self._on_done(msg)

    def _on_scan_done(self, msg: dict):
        self._scanning = False
        self._set_inputs_enabled(True)
        self._cancel_btn.configure(state="disabled")
        if self.encoder_cfg.ffmpeg_available:
            self._convert_btn.configure(state="normal")
        paths = msg["paths"]
        self._current_label.configure(text="")
        if msg.get("cancelled"):
            self._log("WARN", f"Scan cancelled — {len(paths)} file(s) found so far.")
        if not paths:
            if not msg.get("cancelled"):
                messagebox.showinfo("No FLAC Files",
                                    "No *.flac files found in the selected folder.")
            return
        self._enqueue(paths)

    def _update_item_status(self, iid: str, status: str):
        if iid is None or not self._queue_tree.exists(iid):
            return
        self._queue_tree.set(iid, "status", status)
        if status.startswith("Done"):
            tag = "ok"
        elif status == "Failed":
            tag = "error"
        elif status == "Cancelled":
            tag = "cancelled"
        elif status.startswith("Converting"):
            tag = "converting"
        else:
            tag = ""
        self._queue_tree.item(iid, tags=(tag,) if tag else ())

    # ------------------------------------------------------------------
    # Log
    # ------------------------------------------------------------------
    def _clear_log(self):
        self._log_history.clear()
        self._log_line_count = 0
        self._log_text.configure(state="normal")
        self._log_text.delete("1.0", "end")
        self._log_text.configure(state="disabled")

    def _log(self, level: str, text: str):
        self._log_batch([(level, text)])

    def _log_batch(self, entries: list):
        ts = datetime.now().strftime("%H:%M:%S")
        self._log_text.configure(state="normal")
        for level, text in entries:
            line = f"[{ts}] {text}\n"
            self._log_history.append(line)
            tag = level if level in ("OK", "WARN", "ERROR") else "INFO"
            self._log_text.insert("end", line, tag)
        self._log_line_count += len(entries)

        # Keep the widget bounded; the full run stays in _log_history for export.
        if self._log_line_count > LOG_MAX_LINES:
            excess = self._log_line_count - LOG_MAX_LINES
            self._log_text.delete("1.0", f"{excess + 1}.0")
            self._log_line_count = LOG_MAX_LINES

        self._log_text.see("end")
        self._log_text.configure(state="disabled")

    def _save_log(self):
        path = filedialog.asksaveasfilename(
            title="Save log", defaultextension=".txt",
            initialfile=f"flac2m4a-{datetime.now():%Y%m%d-%H%M%S}.log",
            filetypes=[("Log file", "*.log *.txt"), ("All files", "*.*")])
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.writelines(self._log_history)
        except OSError as e:
            messagebox.showerror("Could not save log", str(e))
            return
        self._log("INFO", f"Log written to {path}")

    # ------------------------------------------------------------------
    def _on_done(self, msg: dict):
        self._converting = False
        self._convert_btn.configure(state="normal")
        self._cancel_btn.configure(state="disabled")
        self._set_inputs_enabled(True)
        self._current_label.configure(
            text="Cancelled." if msg["cancelled"] else "Batch complete.")
        if not msg["cancelled"]:
            self._progress_var.set(100)
            self._pct_label.configure(text="100%")
        self._write_summary(msg)

    def _write_summary(self, msg: dict):
        total = msg["total"]
        successes = msg["successes"]
        skipped = msg.get("skipped", 0)
        failures = msg["failures"]
        mins, secs = divmod(int(msg["elapsed"]), 60)
        status = "CANCELLED" if msg["cancelled"] else "COMPLETE"

        parts = [
            "\n",
            "─" * 62 + "\n",
            f"  BATCH {status}\n",
        ]
        self._log_text.configure(state="normal")
        self._log_text.insert("end", parts[0], "SUMMARY_INFO")
        self._log_text.insert("end", parts[1], "SUMMARY_HDR")
        self._log_text.insert("end", parts[2], "SUMMARY_HDR")
        self._log_text.insert("end", f"  Total planned   : {total}\n", "SUMMARY_INFO")
        self._log_text.insert("end", f"  Succeeded       : {successes}\n", "SUMMARY_OK")
        if skipped:
            self._log_text.insert("end", f"  Skipped         : {skipped}\n", "SUMMARY_INFO")
        self._log_text.insert("end", f"  Failed          : {len(failures)}\n",
                              "SUMMARY_FAIL" if failures else "SUMMARY_INFO")
        self._log_text.insert("end", f"  Elapsed         : {mins}m {secs:02d}s\n",
                              "SUMMARY_INFO")
        self._log_text.insert("end", f"  Encoder         : {msg.get('hwaccel', 'CPU')}\n",
                              "SUMMARY_INFO")

        if failures:
            shown = failures[:200]
            self._log_text.insert("end", "\n  Failed files:\n", "SUMMARY_FAIL")
            for label, reason in shown:
                self._log_text.insert("end", f"    • {label}\n", "SUMMARY_FAIL")
                self._log_text.insert("end", f"      ↳ {reason}\n", "SUMMARY_FAIL")
            if len(failures) > len(shown):
                self._log_text.insert(
                    "end",
                    f"    … and {len(failures) - len(shown)} more "
                    f"(use “Save Log…” for the full list)\n", "SUMMARY_FAIL")
        self._log_text.insert("end", "─" * 62 + "\n", "SUMMARY_HDR")
        self._log_text.see("end")
        self._log_text.configure(state="disabled")

        # Mirror the summary into the exportable history.
        self._log_history.append(f"\nBATCH {status}\n")
        self._log_history.append(
            f"  planned={total} ok={successes} skipped={skipped} "
            f"failed={len(failures)} elapsed={mins}m{secs:02d}s\n")
        for label, reason in failures:
            self._log_history.append(f"  FAILED  {label}\n          {reason}\n")


# =============================================================================
# SECTION 12: Entry point
# =============================================================================

M4A_PROFILE = OutputProfile(
    key="m4a",
    app_name="FLAC → M4A",
    extension=".m4a",
    muxer="mp4",
    container_flags=["-movflags", "+faststart"],
    detect_encoder=_detect_aac_encoder,
    target_rate=compute_target_rate,
    rate_note=("Output rate follows the source family: 44.1k and its multiples "
               "→ 44.1 kHz, 48k and its multiples → 48 kHz, anything else → 44.1 kHz."),
)

MP3_PROFILE = OutputProfile(
    key="mp3",
    app_name="FLAC → MP3",
    extension=".mp3",
    muxer="mp3",
    # ID3v2.3 is the most widely readable tag version; v1 is a cheap extra for
    # very old players. MP3 has no faststart equivalent.
    container_flags=["-id3v2_version", "3", "-write_id3v1", "1"],
    # An MP3 cover is an ID3 APIC frame, and players expect it to be labelled.
    cover_metadata_flags=["-metadata:s:v", "title=Album cover",
                          "-metadata:s:v", "comment=Cover (front)"],
    detect_encoder=_detect_mp3_encoder,
    target_rate=fixed_44100_rate,
    rate_note="Output is fixed at 16-bit/44.1 kHz for every source.",
)

PROFILES = {p.key: p for p in (M4A_PROFILE, MP3_PROFILE)}


def main(profile: OutputProfile = None):
    profile = profile or M4A_PROFILE
    encoder_cfg = detect_ffmpeg_capabilities(profile)
    app = FlacConverterApp(encoder_cfg, profile)
    app.mainloop()


if __name__ == "__main__":
    main(PROFILES.get((sys.argv[1] if len(sys.argv) > 1 else "m4a"), M4A_PROFILE))
