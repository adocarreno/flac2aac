#!/usr/bin/env python3
"""
flac2m4a.py — Cross-platform FLAC to M4A/AAC converter with GPU acceleration support.
"""

# =============================================================================
# SECTION 1: Imports and constants
# =============================================================================

import os
import re
import sys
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

APP_NAME = "FLAC → M4A"
VERSION = "1.1.0"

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
]

INVALID_FILENAME_CHARS = r'<>:"/\|?*'


# =============================================================================
# SECTION 2: ffmpeg detection and capability check
# =============================================================================

class EncoderConfig:
    """Holds detected encoder and hardware acceleration state."""

    def __init__(self):
        self.ffmpeg_available: bool = False
        self.encoder: str = "aac"
        self.encoder_flags: list = []
        self.hwaccel_flags: list = []
        self.hwaccel_label: str = "none"
        self.status_label: str = "ffmpeg not found"


def _run_silent(cmd: list, timeout: int = 10) -> tuple:
    """Run a command silently, return (returncode, stdout, stderr)."""
    try:
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            **kwargs,
        )
        return (
            result.returncode,
            result.stdout.decode("utf-8", errors="replace"),
            result.stderr.decode("utf-8", errors="replace"),
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return -1, "", ""


def detect_ffmpeg_capabilities() -> EncoderConfig:
    cfg = EncoderConfig()

    if not shutil.which("ffmpeg"):
        cfg.ffmpeg_available = False
        cfg.status_label = "ffmpeg not found — install from https://ffmpeg.org/download.html"
        return cfg

    rc, _, _ = _run_silent(["ffmpeg", "-version"])
    if rc not in (0, 1):
        cfg.ffmpeg_available = False
        cfg.status_label = "ffmpeg not found — install from https://ffmpeg.org/download.html"
        return cfg

    cfg.ffmpeg_available = True

    # Get encoder list
    _, enc_out, enc_err = _run_silent(["ffmpeg", "-encoders"])
    encoders_output = enc_out + enc_err

    has_fdk = "libfdk_aac" in encoders_output
    has_aac_at = "aac_at" in encoders_output

    system = platform.system()

    # macOS: prefer aac_at (AudioToolbox, hardware-assisted)
    if system == "Darwin" and has_aac_at:
        cfg.encoder = "aac_at"
        cfg.encoder_flags = ["-c:a", "aac_at", "-q:a", "2", "-cutoff", "20000"]
        cfg.hwaccel_flags = []
        cfg.hwaccel_label = "AudioToolbox"
        cfg.status_label = "Encoder: aac_at (macOS AudioToolbox, hardware-assisted)"
        return cfg

    # Determine CPU audio encoder
    if has_fdk:
        cfg.encoder = "libfdk_aac"
        cfg.encoder_flags = [
            "-c:a", "libfdk_aac",
            "-vbr", "5",
            "-afterburner", "1",
            "-cutoff", "20000",
        ]
        base_label = "libfdk_aac"
    else:
        cfg.encoder = "aac"
        cfg.encoder_flags = ["-c:a", "aac", "-q:a", "2"]
        base_label = "aac (fallback, CPU only)"

    # GPU / hardware decode probes for Windows and Linux
    if system in ("Windows", "Linux"):
        cuda_cmd = [
            "ffmpeg", "-hwaccel", "cuda",
            "-f", "lavfi", "-i", "anullsrc=r=44100",
            "-t", "0.1", "-c:a", "aac", "-f", "null", "-",
        ]
        rc_cuda, _, _ = _run_silent(cuda_cmd, timeout=8)
        if rc_cuda == 0:
            cfg.hwaccel_flags = ["-hwaccel", "cuda"]
            cfg.hwaccel_label = "CUDA"
            gpu_label = "GPU decode: CUDA"
            if has_fdk:
                cfg.status_label = f"Encoder: libfdk_aac · {gpu_label}"
            else:
                cfg.status_label = f"Encoder: aac · {gpu_label}"
            return cfg

    if system == "Linux":
        vaapi_device = "/dev/dri/renderD128"
        if Path(vaapi_device).exists():
            vaapi_cmd = [
                "ffmpeg",
                "-vaapi_device", vaapi_device,
                "-hwaccel", "vaapi",
                "-f", "lavfi", "-i", "anullsrc",
                "-t", "0.1", "-c:a", "aac", "-f", "null", "-",
            ]
            rc_vaapi, _, _ = _run_silent(vaapi_cmd, timeout=8)
            if rc_vaapi == 0:
                cfg.hwaccel_flags = ["-vaapi_device", vaapi_device, "-hwaccel", "vaapi"]
                cfg.hwaccel_label = "VAAPI"
                gpu_label = "GPU decode: VAAPI"
                if has_fdk:
                    cfg.status_label = f"Encoder: libfdk_aac · {gpu_label}"
                else:
                    cfg.status_label = f"Encoder: aac · {gpu_label}"
                return cfg

    # No hardware acceleration available
    cfg.hwaccel_flags = []
    cfg.hwaccel_label = "none"
    if has_fdk:
        cfg.status_label = "Encoder: libfdk_aac (preferred)"
    else:
        cfg.status_label = (
            "Encoder: aac (fallback — install ffmpeg with fdk support for better quality)"
        )

    return cfg


# =============================================================================
# SECTION 3: CUE sheet parser
# =============================================================================

def parse_cue(cue_path: Path) -> list:
    """
    Parse a CUE sheet. Returns a list of track dicts:
      {track_num, title, performer, album, start_seconds, index_str}
    Returns empty list on parse failure.
    """
    try:
        raw = cue_path.read_bytes()
        text = None
        for enc in ("utf-8-sig", "utf-8", "latin-1"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            return []
    except OSError:
        return []

    tracks = []
    current_track = None
    album_title = ""
    album_performer = ""

    for line in text.splitlines():
        line = line.strip()

        m = re.match(r'^FILE\s+"?(.+?)"?\s+\w+\s*$', line, re.IGNORECASE)
        if m:
            album_title = Path(m.group(1)).stem
            continue

        m = re.match(r'^TITLE\s+"?(.+?)"?\s*$', line, re.IGNORECASE)
        if m and current_track is None:
            album_title = m.group(1).strip('"')
            continue

        m = re.match(r'^PERFORMER\s+"?(.+?)"?\s*$', line, re.IGNORECASE)
        if m and current_track is None:
            album_performer = m.group(1).strip('"')
            continue

        m = re.match(r'^TRACK\s+(\d+)\s+AUDIO\s*$', line, re.IGNORECASE)
        if m:
            if current_track is not None:
                tracks.append(current_track)
            current_track = {
                "track_num": int(m.group(1)),
                "title": "",
                "performer": album_performer,
                "album": album_title,
                "start_seconds": 0.0,
                "index_str": "",
            }
            continue

        if current_track is None:
            continue

        m = re.match(r'^TITLE\s+"?(.+?)"?\s*$', line, re.IGNORECASE)
        if m:
            current_track["title"] = m.group(1).strip('"')
            continue

        m = re.match(r'^PERFORMER\s+"?(.+?)"?\s*$', line, re.IGNORECASE)
        if m:
            current_track["performer"] = m.group(1).strip('"')
            continue

        m = re.match(r'^INDEX\s+01\s+(\d+):(\d+):(\d+)\s*$', line, re.IGNORECASE)
        if m:
            mm, ss, ff = int(m.group(1)), int(m.group(2)), int(m.group(3))
            current_track["start_seconds"] = mm * 60 + ss + ff / 75.0
            current_track["index_str"] = f"{mm}:{ss:02d}:{ff:02d}"
            continue

    if current_track is not None:
        tracks.append(current_track)

    return tracks


# =============================================================================
# SECTION 4: File discovery
# =============================================================================

def scan_folder(path: Path) -> list:
    """Recursively find all *.flac files under path."""
    return sorted(path.rglob("*.flac"))


def detect_cue_pairs(files: list) -> list:
    """
    For each FLAC path, return an annotated dict:
      {path, cue_path (or None), is_disc_image}
    """
    annotated = []
    for f in files:
        cue = f.with_suffix(".cue")
        if not cue.exists():
            cue = None
        annotated.append({
            "path": f,
            "cue_path": cue,
            "is_disc_image": cue is not None,
        })
    return annotated


# =============================================================================
# SECTION 5: Path mirroring logic
# =============================================================================

def _common_ancestor(paths: list) -> Optional[Path]:
    """Return the deepest common ancestor directory of a list of file paths."""
    if not paths:
        return None
    dirs = [p.parent for p in paths]
    try:
        parts_list = [list(d.parts) for d in dirs]
        common = []
        for group in zip(*parts_list):
            if len(set(group)) == 1:
                common.append(group[0])
            else:
                break
        if not common:
            return None
        return Path(*common)
    except (TypeError, ValueError):
        return None


def mirror_path(source_path: Path, source_roots: list, dest_root: Path) -> tuple:
    """
    Compute the output path mirroring the source structure.
    Returns (output_stem_path, flat_fallback_used).
    output_stem_path has no extension; caller appends .m4a.
    """
    ancestor = _common_ancestor(source_roots)
    if ancestor is None:
        return dest_root / source_path.stem, True
    try:
        relative = source_path.parent.relative_to(ancestor)
        return dest_root / relative / source_path.stem, False
    except ValueError:
        return dest_root / source_path.stem, True


# =============================================================================
# SECTION 6: Conversion functions
# =============================================================================

def probe_sample_rate(path: Path) -> Optional[int]:
    """Return the source audio sample rate in Hz, or None if probing fails."""
    if not shutil.which("ffprobe"):
        return None
    rc, out, _ = _run_silent(
        [
            "ffprobe", "-v", "error",
            "-select_streams", "a:0",
            "-show_entries", "stream=sample_rate",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        timeout=5,
    )
    if rc != 0:
        return None
    try:
        return int(out.strip())
    except ValueError:
        return None


def compute_target_rate(source_rate: Optional[int]) -> int:
    """Pick the output sample rate based on the source rate family.

    Multiples of 44100 stay in the 44.1 kHz family.
    Multiples of 48000 (that aren't also 44.1 multiples) move to 48 kHz.
    Anything else falls back to 44.1 kHz.
    """
    if source_rate:
        if source_rate % 44100 == 0:
            return 44100
        if source_rate % 48000 == 0:
            return 48000
    return 44100


def _sanitize_filename(name: str) -> str:
    """Replace characters invalid in filenames with underscores."""
    for ch in INVALID_FILENAME_CHARS:
        name = name.replace(ch, "_")
    name = name.strip(". ")
    return name or "_"


def build_ffmpeg_cmd(
    input_path: Path,
    output_path: Path,
    metadata: dict,
    encoder_cfg: EncoderConfig,
    sample_rate: int = 44100,
    start: Optional[float] = None,
    end: Optional[float] = None,
) -> list:
    """Build an ffmpeg command list for a single conversion."""
    cmd = ["ffmpeg", "-y"]

    # Hardware decode flags before -i
    cmd += encoder_cfg.hwaccel_flags

    # Input seeking (fast seek before -i for CUE splits)
    if start is not None and start > 0:
        cmd += ["-ss", f"{start:.6f}"]

    cmd += ["-i", str(input_path)]

    # End timestamp (relative to start when -ss is before -i)
    if end is not None:
        duration = end - (start if start else 0)
        cmd += ["-t", f"{duration:.6f}"]

    # Map audio and cover art
    cmd += ["-map", "0:a"]
    cmd += ["-map", "0:v?", "-c:v", "copy"]

    # Audio encoder flags + per-source target sample rate
    cmd += encoder_cfg.encoder_flags
    cmd += ["-ar", str(sample_rate)]

    # Preserve metadata
    cmd += ["-map_metadata", "0"]

    # Strip ReplayGain tags
    for tag in REPLAYGAIN_TAGS:
        cmd += ["-metadata", f"{tag}="]

    # Per-track metadata overrides
    for key, value in metadata.items():
        if value:
            cmd += ["-metadata", f"{key}={value}"]

    cmd += ["-f", "mp4", str(output_path)]
    return cmd


def convert_file(
    input_path: Path,
    output_path: Path,
    encoder_cfg: EncoderConfig,
) -> tuple:
    """Convert a single FLAC to M4A. Returns (success: bool, error_msg: str)."""
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return False, f"Cannot create output directory: {e}"

    if not input_path.exists():
        return False, f"Source file not found: {input_path}"

    cmd = build_ffmpeg_cmd(input_path, output_path, {}, encoder_cfg)

    kwargs = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **kwargs,
        )
    except FileNotFoundError:
        return False, "ffmpeg not found on PATH"
    except OSError as e:
        return False, str(e)

    if proc.returncode != 0:
        stderr_lines = [
            ln for ln in proc.stderr.decode("utf-8", errors="replace").splitlines()
            if ln.strip()
        ]
        last_err = stderr_lines[-1] if stderr_lines else "unknown error"
        return False, last_err

    return True, ""


def convert_cue_disc(
    flac_path: Path,
    cue_path: Path,
    output_dir: Path,
    encoder_cfg: EncoderConfig,
    cancel_event: threading.Event,
    current_proc_holder: list,
    sample_rate: int = 44100,
    progress_cb=None,
) -> list:
    """
    Split a disc-image FLAC using its CUE sheet.
    Returns list of (success: bool, error_msg: str, track_title: str).
    progress_cb(track_index, total_tracks) is called before each track when set.
    """
    tracks = parse_cue(cue_path)
    if not tracks:
        return [(False, "CUE parse failed", "")]

    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return [(False, f"Cannot create output directory: {e}", "")]

    kwargs = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    results = []
    total_tracks = len(tracks)
    for i, track in enumerate(tracks):
        if cancel_event.is_set():
            break

        if progress_cb is not None:
            progress_cb(i + 1, total_tracks)

        start = track["start_seconds"]
        end = tracks[i + 1]["start_seconds"] if i + 1 < len(tracks) else None

        title = track["title"] or f"Track {track['track_num']:02d}"
        safe_title = _sanitize_filename(title)
        out_name = f"{track['track_num']:02d} - {safe_title}.m4a"
        output_path = output_dir / out_name

        metadata = {
            "title": track["title"],
            "track": str(track["track_num"]),
            "artist": track["performer"],
            "album": track["album"],
        }

        cmd = build_ffmpeg_cmd(
            flac_path, output_path, metadata, encoder_cfg,
            sample_rate=sample_rate,
            start=start, end=end,
        )

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **kwargs,
            )
            current_proc_holder.clear()
            current_proc_holder.append(proc)
            _, stderr = proc.communicate()
            current_proc_holder.clear()
        except FileNotFoundError:
            results.append((False, "ffmpeg not found", title))
            continue
        except OSError as e:
            results.append((False, str(e), title))
            continue

        if cancel_event.is_set():
            break

        if proc.returncode != 0:
            stderr_lines = [
                ln for ln in stderr.decode("utf-8", errors="replace").splitlines()
                if ln.strip()
            ]
            last_err = stderr_lines[-1] if stderr_lines else "unknown error"
            results.append((False, last_err, title))
        else:
            results.append((True, "", title))

    return results


# =============================================================================
# SECTION 7: Conversion worker
# =============================================================================

def conversion_worker(
    items: list,
    source_roots: list,
    dest_root: Path,
    encoder_cfg: EncoderConfig,
    msg_queue: queue.Queue,
    cancel_event: threading.Event,
    current_proc_holder: list,
):
    """
    Runs in a background thread. Processes each item and posts messages
    to msg_queue for the GUI to consume.
    """
    # Expand CUE disc images to get accurate total item count
    expanded = []
    for item in items:
        if item["is_disc_image"] and item["cue_path"]:
            tracks = parse_cue(item["cue_path"])
            if tracks:
                for t in tracks:
                    expanded.append({
                        "source_item": item,
                        "track": t,
                        "is_track": True,
                        "cue_fallback": False,
                    })
            else:
                # CUE parse failed; fall back to plain conversion
                expanded.append({
                    "source_item": item,
                    "track": None,
                    "is_track": False,
                    "cue_fallback": True,
                })
        else:
            expanded.append({
                "source_item": item,
                "track": None,
                "is_track": False,
                "cue_fallback": False,
            })

    total = len(expanded)
    msg_queue.put({"type": "total", "total": total})

    completed = 0
    successes = 0
    failures = []
    flat_warned = False
    start_time = time.time()
    all_source_paths = [it["source_item"]["path"] for it in expanded]
    processed_disc_ids: set = set()
    rate_cache: dict = {}  # Path -> (source_rate, target_rate)

    def resolve_rate(flac_path: Path):
        if flac_path in rate_cache:
            return rate_cache[flac_path]
        src = probe_sample_rate(flac_path)
        target = compute_target_rate(src)
        rate_cache[flac_path] = (src, target)
        src_label = f"{src} Hz" if src else "unknown"
        msg_queue.put({
            "type": "log", "level": "INFO",
            "text": f"{flac_path.name}: source {src_label} → output {target} Hz",
        })
        return src, target

    i = 0
    while i < len(expanded):
        if cancel_event.is_set():
            break

        entry = expanded[i]
        item = entry["source_item"]
        flac_path: Path = item["path"]
        iid = item.get("iid")

        # --- CUE disc image processing ---
        if item["is_disc_image"] and item["cue_path"] and entry["is_track"]:
            disc_id = id(item)
            if disc_id in processed_disc_ids:
                i += 1
                continue
            processed_disc_ids.add(disc_id)

            disc_entries = [
                e for e in expanded
                if id(e["source_item"]) == disc_id and e["is_track"]
            ]

            base_out, flat = mirror_path(flac_path, all_source_paths, dest_root)
            if flat and not flat_warned:
                flat_warned = True
                msg_queue.put({
                    "type": "log", "level": "WARN",
                    "text": "Files from multiple unrelated roots — using flat output (filenames only)",
                })

            disc_out_dir = base_out.parent / flac_path.stem
            _, target_rate = resolve_rate(flac_path)

            msg_queue.put({
                "type": "log", "level": "INFO",
                "text": f"Splitting disc image: {flac_path.name} ({len(disc_entries)} tracks)",
            })
            if iid:
                msg_queue.put({"type": "item_status", "iid": iid, "status": "Converting…"})

            def _disc_progress(n, total_tracks, _iid=iid):
                if _iid:
                    msg_queue.put({
                        "type": "item_status", "iid": _iid,
                        "status": f"Converting ({n}/{total_tracks})",
                    })

            track_results = convert_cue_disc(
                flac_path, item["cue_path"], disc_out_dir,
                encoder_cfg, cancel_event, current_proc_holder,
                sample_rate=target_rate,
                progress_cb=_disc_progress,
            )

            disc_ok = 0
            disc_total = len(track_results)
            for ok, err_msg, track_title in track_results:
                display = f"{flac_path.name} → {track_title}"
                msg_queue.put({"type": "current", "text": display})
                completed += 1
                if ok:
                    successes += 1
                    disc_ok += 1
                    msg_queue.put({"type": "log", "level": "OK", "text": f"[OK] {track_title}"})
                else:
                    failures.append((display, err_msg))
                    msg_queue.put({
                        "type": "log", "level": "ERROR",
                        "text": f"[ERROR] {track_title}: {err_msg}",
                    })
                msg_queue.put({"type": "progress", "completed": completed, "total": total})

            if iid:
                if cancel_event.is_set():
                    final_status = "Cancelled"
                elif disc_ok == disc_total and disc_total > 0:
                    final_status = "Done"
                elif disc_ok == 0:
                    final_status = "Failed"
                else:
                    final_status = f"Done ({disc_ok}/{disc_total} OK)"
                msg_queue.put({"type": "item_status", "iid": iid, "status": final_status})

            i += len(disc_entries)
            continue

        # --- Regular FLAC or CUE fallback ---
        if entry["cue_fallback"]:
            msg_queue.put({
                "type": "log", "level": "WARN",
                "text": f"CUE parse failed for {flac_path.name} — converting as plain FLAC",
            })

        base_out, flat = mirror_path(flac_path, all_source_paths, dest_root)
        if flat and not flat_warned:
            flat_warned = True
            msg_queue.put({
                "type": "log", "level": "WARN",
                "text": "Files from multiple unrelated roots — using flat output",
            })

        output_path = base_out.parent / (flac_path.stem + ".m4a")
        display = str(flac_path)

        msg_queue.put({"type": "current", "text": display})
        msg_queue.put({"type": "log", "level": "INFO", "text": f"Converting: {flac_path.name}"})
        if iid:
            msg_queue.put({"type": "item_status", "iid": iid, "status": "Converting…"})

        # Ensure output dir exists
        try:
            output_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            completed += 1
            err = f"Cannot create output directory: {e}"
            failures.append((display, err))
            msg_queue.put({"type": "log", "level": "ERROR", "text": f"[ERROR] {flac_path.name}: {err}"})
            msg_queue.put({"type": "progress", "completed": completed, "total": total})
            if iid:
                msg_queue.put({"type": "item_status", "iid": iid, "status": "Failed"})
            i += 1
            continue

        if not flac_path.exists():
            completed += 1
            err = "Source file not found"
            failures.append((display, err))
            msg_queue.put({"type": "log", "level": "ERROR", "text": f"[ERROR] {flac_path.name}: {err}"})
            msg_queue.put({"type": "progress", "completed": completed, "total": total})
            if iid:
                msg_queue.put({"type": "item_status", "iid": iid, "status": "Failed"})
            i += 1
            continue

        _, target_rate = resolve_rate(flac_path)
        cmd = build_ffmpeg_cmd(flac_path, output_path, {}, encoder_cfg, sample_rate=target_rate)

        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **kwargs,
            )
            current_proc_holder.clear()
            current_proc_holder.append(proc)
            _, stderr = proc.communicate()
            current_proc_holder.clear()
        except FileNotFoundError:
            completed += 1
            err = "ffmpeg not found on PATH"
            failures.append((display, err))
            msg_queue.put({"type": "log", "level": "ERROR", "text": f"[ERROR] {flac_path.name}: {err}"})
            msg_queue.put({"type": "progress", "completed": completed, "total": total})
            if iid:
                msg_queue.put({"type": "item_status", "iid": iid, "status": "Failed"})
            i += 1
            continue
        except OSError as e:
            completed += 1
            failures.append((display, str(e)))
            msg_queue.put({"type": "log", "level": "ERROR", "text": f"[ERROR] {flac_path.name}: {e}"})
            msg_queue.put({"type": "progress", "completed": completed, "total": total})
            if iid:
                msg_queue.put({"type": "item_status", "iid": iid, "status": "Failed"})
            i += 1
            continue

        completed += 1
        if cancel_event.is_set():
            if iid:
                msg_queue.put({"type": "item_status", "iid": iid, "status": "Cancelled"})
        elif proc.returncode == 0:
            successes += 1
            msg_queue.put({"type": "log", "level": "OK", "text": f"[OK] {flac_path.name}"})
            if iid:
                msg_queue.put({"type": "item_status", "iid": iid, "status": "Done"})
        else:
            stderr_lines = [
                ln for ln in stderr.decode("utf-8", errors="replace").splitlines()
                if ln.strip()
            ]
            last_err = stderr_lines[-1] if stderr_lines else "unknown error"
            failures.append((display, last_err))
            msg_queue.put({
                "type": "log", "level": "ERROR",
                "text": f"[ERROR] {flac_path.name}: {last_err}",
            })
            if iid:
                msg_queue.put({"type": "item_status", "iid": iid, "status": "Failed"})

        msg_queue.put({"type": "progress", "completed": completed, "total": total})
        i += 1

    elapsed = time.time() - start_time
    msg_queue.put({
        "type": "done",
        "total": total,
        "successes": successes,
        "failures": failures,
        "elapsed": elapsed,
        "cancelled": cancel_event.is_set(),
        "hwaccel": encoder_cfg.hwaccel_label,
    })


# =============================================================================
# SECTION 8: GUI class
# =============================================================================

def _truncate_middle(text: str, max_len: int = 80) -> str:
    if len(text) <= max_len:
        return text
    half = (max_len - 3) // 2
    return text[:half] + "…" + text[-half:]


class FlacConverterApp(_TkBase):
    def __init__(self, encoder_cfg: EncoderConfig):
        super().__init__()

        self.encoder_cfg = encoder_cfg
        self.queued_files: list = []
        self.dest_root: Optional[Path] = None
        self._msg_queue: queue.Queue = queue.Queue()
        self._cancel_event = threading.Event()
        self._current_proc: list = []
        self._worker_thread: Optional[threading.Thread] = None
        self._converting = False
        self._total_items = 0
        self._iid_seq = 0

        self.title(APP_NAME)
        self.minsize(760, 720)
        self.configure(bg=BG_DARK)

        self._build_styles()
        self._build_ui()
        self._poll_queue()

        if _DND_AVAILABLE:
            self._register_drop_targets()

        if not encoder_cfg.ffmpeg_available:
            self.after(200, self._show_ffmpeg_error)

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
        style.configure("EncoderStatus.TLabel", background=BG_SURFACE, foreground=TEXT_SECONDARY,
                        font=("", 9))

        style.configure("TButton", background=BG_SURFACE, foreground=TEXT_PRIMARY,
                        borderwidth=1, relief="flat", padding=(8, 4))
        style.map("TButton",
                  background=[("active", "#333333"), ("pressed", "#2a2a2a")],
                  foreground=[("active", TEXT_PRIMARY)])

        style.configure("Accent.TButton", background=ACCENT, foreground="#ffffff",
                        borderwidth=0, relief="flat", padding=(14, 6), font=("", 10, "bold"))
        style.map("Accent.TButton",
                  background=[("active", "#c96a2a"), ("disabled", "#555555")],
                  foreground=[("disabled", "#999999")])

        style.configure("Cancel.TButton", background="#444444", foreground=TEXT_PRIMARY,
                        borderwidth=0, relief="flat", padding=(10, 6))
        style.map("Cancel.TButton",
                  background=[("active", "#555555"), ("disabled", "#333333")])

        style.configure("TProgressbar",
                        background=ACCENT,
                        troughcolor=BG_SURFACE,
                        borderwidth=0,
                        thickness=8)

        style.configure("TSeparator", background=BORDER)

        style.configure("Queue.Treeview",
                        background=BG_SURFACE,
                        foreground=TEXT_PRIMARY,
                        fieldbackground=BG_SURFACE,
                        borderwidth=0,
                        rowheight=22)
        style.configure("Queue.Treeview.Heading",
                        background="#2a2a2a",
                        foreground=TEXT_PRIMARY,
                        borderwidth=0,
                        relief="flat",
                        padding=(6, 4))
        style.map("Queue.Treeview",
                  background=[("selected", ACCENT)],
                  foreground=[("selected", "#ffffff")])
        style.map("Queue.Treeview.Heading",
                  background=[("active", "#333333")])

    # ------------------------------------------------------------------
    def _build_ui(self):
        self.columnconfigure(0, weight=1)

        # Row weights: queue and log split the extra vertical space
        for r in range(11):
            self.rowconfigure(r, weight=0)
        self._queue_row = 3
        self._log_row = 9
        self.rowconfigure(self._queue_row, weight=2)  # queue (larger)
        self.rowconfigure(self._log_row, weight=1)    # log

        row = 0

        # --- Header ---
        header = ttk.Frame(self, style="Surface.TFrame", padding=(14, 10))
        header.grid(row=row, column=0, sticky="ew")
        header.columnconfigure(1, weight=1)

        ttk.Label(header, text=APP_NAME, style="Header.TLabel").grid(
            row=0, column=0, sticky="w")

        self._encoder_label = ttk.Label(
            header, text=self.encoder_cfg.status_label, style="EncoderStatus.TLabel"
        )
        self._encoder_label.grid(row=0, column=2, sticky="e")

        if not self.encoder_cfg.ffmpeg_available:
            link_lbl = tk.Label(
                header,
                text="https://ffmpeg.org/download.html",
                fg="#4a9eff",
                bg=BG_SURFACE,
                cursor="hand2",
                font=("", 9, "underline"),
            )
            link_lbl.grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))
        row += 1

        ttk.Separator(self, orient="horizontal").grid(row=row, column=0, sticky="ew")
        row += 1

        # --- Input section ---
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

        # --- Queue Treeview ---
        queue_frame = ttk.Frame(self, padding=(14, 0))
        queue_frame.grid(row=row, column=0, sticky="nsew")
        queue_frame.rowconfigure(0, weight=1)
        queue_frame.columnconfigure(0, weight=1)

        self._queue_tree = ttk.Treeview(
            queue_frame,
            columns=("type", "status"),
            show="tree headings",
            selectmode="extended",
            style="Queue.Treeview",
            height=8,
        )
        self._queue_tree.heading("#0", text="File")
        self._queue_tree.heading("type", text="Type")
        self._queue_tree.heading("status", text="Status")
        self._queue_tree.column("#0", width=420, anchor="w", stretch=True)
        self._queue_tree.column("type", width=110, anchor="w", stretch=False)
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

        ttk.Separator(self, orient="horizontal").grid(row=row, column=0, sticky="ew", pady=(8, 0))
        row += 1

        # --- Output section ---
        out_frame = ttk.Frame(self, padding=(14, 6))
        out_frame.grid(row=row, column=0, sticky="ew")
        out_frame.columnconfigure(1, weight=1)

        ttk.Button(out_frame, text="Choose Output Folder",
                   command=self._choose_output).grid(row=0, column=0, sticky="w", padx=(0, 10))
        self._dest_label = ttk.Label(out_frame, text="(no folder selected)",
                                     foreground=TEXT_SECONDARY)
        self._dest_label.grid(row=0, column=1, sticky="w")
        row += 1

        # --- Control bar ---
        ctrl = ttk.Frame(self, padding=(14, 8))
        ctrl.grid(row=row, column=0, sticky="ew")

        self._convert_btn = ttk.Button(
            ctrl, text="Convert", style="Accent.TButton",
            command=self._start_conversion,
            state="disabled" if not self.encoder_cfg.ffmpeg_available else "normal",
        )
        self._convert_btn.pack(side="left", padx=(0, 8))

        self._cancel_btn = ttk.Button(
            ctrl, text="Cancel", style="Cancel.TButton",
            command=self._cancel_conversion,
            state="disabled",
        )
        self._cancel_btn.pack(side="left")
        row += 1

        # --- Progress section ---
        prog_frame = ttk.Frame(self, padding=(14, 6))
        prog_frame.grid(row=row, column=0, sticky="ew")
        prog_frame.columnconfigure(0, weight=1)

        self._current_label = ttk.Label(
            prog_frame, text="", foreground=TEXT_SECONDARY, font=("", 9)
        )
        self._current_label.grid(row=0, column=0, columnspan=2, sticky="w")

        self._progress_var = tk.DoubleVar(value=0)
        self._progress_bar = ttk.Progressbar(
            prog_frame, variable=self._progress_var, maximum=100
        )
        self._progress_bar.grid(row=1, column=0, sticky="ew", pady=(4, 0))

        self._pct_label = ttk.Label(
            prog_frame, text="0%", foreground=TEXT_SECONDARY, font=("", 9)
        )
        self._pct_label.grid(row=1, column=1, sticky="e", padx=(8, 0), pady=(4, 0))
        row += 1

        ttk.Separator(self, orient="horizontal").grid(row=row, column=0, sticky="ew")
        row += 1

        # --- Log section ---
        log_frame = ttk.Frame(self, padding=(14, 8))
        log_frame.grid(row=row, column=0, sticky="nsew")
        log_frame.rowconfigure(0, weight=1)
        log_frame.columnconfigure(0, weight=1)

        if sys.platform == "win32":
            mono_font = ("Courier New", 9)
        elif sys.platform == "darwin":
            mono_font = ("Menlo", 10)
        else:
            mono_font = ("Monospace", 9)

        self._log_text = tk.Text(
            log_frame,
            bg=BG_SURFACE,
            fg=TEXT_PRIMARY,
            font=mono_font,
            state="disabled",
            wrap="none",
            height=15,
            relief="flat",
            borderwidth=0,
            insertbackground=TEXT_PRIMARY,
            selectbackground="#3a3a5a",
        )
        self._log_text.grid(row=0, column=0, sticky="nsew")

        log_scroll_y = ttk.Scrollbar(log_frame, orient="vertical",
                                     command=self._log_text.yview)
        log_scroll_y.grid(row=0, column=1, sticky="ns")
        self._log_text.configure(yscrollcommand=log_scroll_y.set)

        log_scroll_x = ttk.Scrollbar(log_frame, orient="horizontal",
                                     command=self._log_text.xview)
        log_scroll_x.grid(row=1, column=0, sticky="ew")
        self._log_text.configure(xscrollcommand=log_scroll_x.set)

        # Log color tags
        self._log_text.tag_configure("OK", foreground=COLOR_OK)
        self._log_text.tag_configure("WARN", foreground=COLOR_WARN)
        self._log_text.tag_configure("ERROR", foreground=COLOR_ERROR)
        self._log_text.tag_configure("INFO", foreground=TEXT_PRIMARY)
        self._log_text.tag_configure(
            "SUMMARY_HDR", foreground=ACCENT,
            font=(mono_font[0], mono_font[1], "bold"),
        )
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

    # ------------------------------------------------------------------
    def _add_files(self):
        if self._converting:
            return
        if sys.platform == "darwin":
            filetypes = [("FLAC audio", "*.flac")]
        else:
            filetypes = [("FLAC files", "*.flac *.FLAC"), ("All files", "*.*")]

        paths = filedialog.askopenfilenames(
            title="Select FLAC files",
            filetypes=filetypes,
        )
        if not paths:
            return
        self._enqueue([Path(p) for p in paths])

    def _add_folders(self):
        if self._converting:
            return
        folder = filedialog.askdirectory(title="Select folder to scan for FLAC files")
        if not folder:
            return
        found = scan_folder(Path(folder))
        if not found:
            messagebox.showinfo("No FLAC Files", "No *.flac files found in the selected folder.")
            return
        self._enqueue(found)

    def _next_iid(self) -> str:
        self._iid_seq += 1
        return f"q{self._iid_seq}"

    def _enqueue(self, new_paths: list):
        existing = {item["path"] for item in self.queued_files}
        for p in new_paths:
            if p in existing:
                continue
            cue = p.with_suffix(".cue")
            is_disc = cue.exists()
            iid = self._next_iid()
            entry = {
                "iid": iid,
                "path": p,
                "cue_path": cue if is_disc else None,
                "is_disc_image": is_disc,
            }
            self.queued_files.append(entry)
            existing.add(p)
            self._queue_tree.insert(
                "", "end", iid=iid,
                text=p.name,
                values=("Disc image + CUE" if is_disc else "FLAC", "Queued"),
            )
        self._update_count()

    def _clear_queue(self):
        if self._converting:
            return
        self.queued_files.clear()
        for iid in self._queue_tree.get_children():
            self._queue_tree.delete(iid)
        self._update_count()

    def _remove_selected(self, event=None):
        if self._converting:
            return
        selected = self._queue_tree.selection()
        if not selected:
            return
        sel_set = set(selected)
        for iid in selected:
            if self._queue_tree.exists(iid):
                self._queue_tree.delete(iid)
        self.queued_files = [f for f in self.queued_files if f["iid"] not in sel_set]
        self._update_count()

    def _update_count(self):
        n = len(self.queued_files)
        disc = sum(1 for f in self.queued_files if f["is_disc_image"])
        if disc:
            label = (
                f"{n} file{'s' if n != 1 else ''} queued "
                f"({disc} disc image{'s' if disc != 1 else ''} with CUE)"
            )
        else:
            label = f"{n} file{'s' if n != 1 else ''} queued"
        self._count_label.configure(text=label)

    # ------------------------------------------------------------------
    def _set_inputs_enabled(self, enabled: bool):
        state = "normal" if enabled else "disabled"
        for btn in (self._add_files_btn, self._add_folders_btn,
                    self._remove_btn, self._clear_btn):
            btn.configure(state=state)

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
        if self._converting:
            return "break"
        paths = self._parse_drop_data(event.data)
        flac_paths: list = []
        for raw in paths:
            p = Path(raw)
            if p.is_dir():
                flac_paths.extend(scan_folder(p))
            elif p.is_file() and p.suffix.lower() == ".flac":
                flac_paths.append(p)
        if flac_paths:
            self._enqueue(flac_paths)
        return "break"

    @staticmethod
    def _parse_drop_data(data: str) -> list:
        """Parse the space-separated path list from a Tk DnD drop event.
        Paths containing spaces are wrapped in braces by tkdnd."""
        paths = []
        i = 0
        n = len(data)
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
    def _start_conversion(self):
        if not self.queued_files:
            messagebox.showwarning("No Files", "Add some FLAC files to the queue first.")
            return
        if self.dest_root is None:
            messagebox.showwarning("No Output Folder", "Please choose an output folder first.")
            return

        self._converting = True
        self._cancel_event.clear()
        self._current_proc.clear()
        self._convert_btn.configure(state="disabled")
        self._cancel_btn.configure(state="normal")
        self._set_inputs_enabled(False)
        self._progress_var.set(0)
        self._pct_label.configure(text="0%")
        self._current_label.configure(text="")

        # Reset queue row statuses for this run
        for f in self.queued_files:
            iid = f["iid"]
            if self._queue_tree.exists(iid):
                self._queue_tree.set(iid, "status", "Queued")
                self._queue_tree.item(iid, tags=())

        # Clear any old summary from log
        self._log_text.configure(state="normal")
        self._log_text.delete("1.0", "end")
        self._log_text.configure(state="disabled")

        source_roots = [item["path"] for item in self.queued_files]

        self._worker_thread = threading.Thread(
            target=conversion_worker,
            args=(
                list(self.queued_files),
                source_roots,
                self.dest_root,
                self.encoder_cfg,
                self._msg_queue,
                self._cancel_event,
                self._current_proc,
            ),
            daemon=True,
        )
        self._worker_thread.start()

    def _cancel_conversion(self):
        self._cancel_event.set()
        self._cancel_btn.configure(state="disabled")
        if self._current_proc:
            try:
                self._current_proc[0].terminate()
            except Exception:
                pass

    # ------------------------------------------------------------------
    def _poll_queue(self):
        try:
            while True:
                msg = self._msg_queue.get_nowait()
                self._handle_msg(msg)
        except queue.Empty:
            pass
        self.after(40, self._poll_queue)

    def _handle_msg(self, msg: dict):
        t = msg["type"]

        if t == "total":
            self._total_items = msg["total"]

        elif t == "current":
            self._current_label.configure(text=_truncate_middle(msg["text"], 90))

        elif t == "progress":
            total = msg["total"]
            done = msg["completed"]
            pct = (done / total * 100) if total > 0 else 0
            self._progress_var.set(pct)
            self._pct_label.configure(text=f"{pct:.0f}%")

        elif t == "log":
            self._log(msg["level"], msg["text"])

        elif t == "item_status":
            self._update_item_status(msg["iid"], msg["status"])

        elif t == "done":
            self._on_done(msg)

    def _update_item_status(self, iid: str, status: str):
        if not self._queue_tree.exists(iid):
            return
        self._queue_tree.set(iid, "status", status)
        if status == "Done":
            tag = "ok"
        elif status.startswith("Done ("):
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

    def _log(self, level: str, text: str):
        ts = datetime.now().strftime("%H:%M:%S")
        entry = f"[{ts}] {text}\n"
        tag = level if level in ("OK", "WARN", "ERROR") else "INFO"

        self._log_text.configure(state="normal")
        self._log_text.insert("end", entry, tag)
        self._log_text.see("end")
        self._log_text.configure(state="disabled")

    def _on_done(self, msg: dict):
        self._converting = False
        self._convert_btn.configure(state="normal")
        self._cancel_btn.configure(state="disabled")
        self._set_inputs_enabled(True)
        self._current_label.configure(text="Batch complete." if not msg["cancelled"] else "Cancelled.")

        if not msg["cancelled"]:
            self._progress_var.set(100)
            self._pct_label.configure(text="100%")

        self._write_summary(
            msg["total"],
            msg["successes"],
            msg["failures"],
            msg["elapsed"],
            msg["cancelled"],
            msg.get("hwaccel", "none"),
        )

    def _write_summary(self, total, successes, failures, elapsed, cancelled, hwaccel):
        mins, secs = divmod(int(elapsed), 60)
        status = "CANCELLED" if cancelled else "COMPLETE"

        self._log_text.configure(state="normal")

        self._log_text.insert("end", "\n", "SUMMARY_INFO")
        self._log_text.insert("end", "─" * 60 + "\n", "SUMMARY_HDR")
        self._log_text.insert("end", f"  BATCH {status}\n", "SUMMARY_HDR")
        self._log_text.insert("end", f"  Total processed : {total}\n", "SUMMARY_INFO")
        self._log_text.insert("end", f"  Succeeded       : {successes}\n", "SUMMARY_OK")

        fail_tag = "SUMMARY_FAIL" if failures else "SUMMARY_INFO"
        self._log_text.insert("end", f"  Failed          : {len(failures)}\n", fail_tag)
        self._log_text.insert("end", f"  Elapsed         : {mins}m {secs:02d}s\n", "SUMMARY_INFO")
        self._log_text.insert("end", f"  Hardware accel  : {hwaccel}\n", "SUMMARY_INFO")

        if failures:
            self._log_text.insert("end", "\n  Failed files:\n", "SUMMARY_FAIL")
            for path_str, reason in failures:
                self._log_text.insert("end", f"    • {path_str}\n", "SUMMARY_FAIL")
                self._log_text.insert("end", f"      ↳ {reason}\n", "SUMMARY_FAIL")

        self._log_text.insert("end", "─" * 60 + "\n", "SUMMARY_HDR")
        self._log_text.see("end")
        self._log_text.configure(state="disabled")


# =============================================================================
# SECTION 9: Entry point
# =============================================================================

def main():
    encoder_cfg = detect_ffmpeg_capabilities()
    app = FlacConverterApp(encoder_cfg)
    app.mainloop()


if __name__ == "__main__":
    main()
