# flac2m4a

A cross-platform desktop GUI application that converts FLAC audio files to M4A/AAC format, with CUE sheet splitting, a live conversion queue, drag-and-drop input, sample-rate–aware output, and GPU-accelerated decode support.

---

## Requirements

### Python

Python **3.10 or later** is required. Tkinter must be available (it ships with the standard CPython distribution on all platforms; on some Linux distros you may need to install it separately).

```bash
# Debian / Ubuntu
sudo apt install python3-tk

# Fedora / RHEL
sudo dnf install python3-tkinter
```

### ffmpeg

ffmpeg must be installed and available on your `PATH`. The application will detect it on startup and display an error if it is missing.

#### macOS

```bash
# Homebrew (recommended)
brew install ffmpeg

# With libfdk_aac support
brew tap homebrew-ffmpeg/ffmpeg
brew install homebrew-ffmpeg/ffmpeg/ffmpeg --with-fdk-aac
```

#### Linux (Debian / Ubuntu)

```bash
# System package (no libfdk_aac — fallback encoder used)
sudo apt install ffmpeg

# Full build with libfdk_aac (recommended for best quality)
# Follow the official FFmpeg compilation guide:
# https://trac.ffmpeg.org/wiki/CompileFLAC
```

#### Windows

1. Download a pre-built binary from <https://ffmpeg.org/download.html> (choose a "full" or "essentials" build from gyan.dev or BtbN).
2. Extract the archive and add the `bin\` folder to your system `PATH`.
3. Verify with: `ffmpeg -version` in a new Command Prompt window.

---

## Installation

The script runs with the standard library alone. Drag-and-drop support is provided by the optional **`tkinterdnd2`** package; if it is not installed the rest of the app still works and you can use the **Add Files** / **Add Folders** buttons instead.

```bash
# Clone or download the script, then run:
python flac2m4a.py

# Optional — enable drag-and-drop of files and folders onto the window:
pip install tkinterdnd2
```

---

## Usage

1. **Add Files** — opens a multi-select dialog filtered to `*.flac` files.
2. **Add Folders** — opens a directory chooser; the app recursively scans for all `.flac` files inside.
3. **Drag and drop** *(requires `tkinterdnd2`)* — drop FLAC files or whole folders onto the window or onto the queue list. Folders are scanned recursively for `.flac` files.
4. **Conversion queue** — every queued file appears as a row showing its name, type (`FLAC` or `Disc image + CUE`), and live status (`Queued` → `Converting…` → `Done` / `Failed` / `Cancelled`). Disc images show per-track progress, e.g. `Converting (3/12)`.
5. **Remove Selected** / **Delete** key — drops the selected rows from the queue. **Clear** wipes the entire queue. Both are disabled while a batch is running.
6. **Choose Output Folder** — select where converted files will be written. The app mirrors the source directory structure under this root.
7. **Convert** — starts the conversion queue. A progress bar and live log show status; the queue rows update in place.
8. **Cancel** — terminates the current ffmpeg process and stops the queue. Files already converted are kept.

### Output folder structure

The app preserves relative paths. Given files from `/Music/Rock/Album/track.flac` and output root `/Output`, the result is `/Output/Rock/Album/track.m4a`.

If files come from multiple unrelated filesystem roots (no common ancestor), the app falls back to flat output (filename only) and logs a warning.

---

## Output sample rate

The output sample rate is chosen per file from the source FLAC's rate (probed with `ffprobe`):

| Source rate | Output rate | Examples |
|-------------|-------------|----------|
| Multiple of **44 100 Hz** | **44.1 kHz** | 44 100, 88 200, 176 400, 352 800 |
| Multiple of **48 000 Hz** | **48 kHz** | 48 000, 96 000, 192 000 |
| Anything else (or probe failed) | **44.1 kHz** *(default)* | 32 000, 22 050, unknown |

The encoder always runs in its highest-quality variable-bitrate mode (`-vbr 5` for `libfdk_aac`, `-q:a 2` for `aac_at` and the native `aac` fallback). `ffprobe` ships with `ffmpeg`, so no extra install is needed.

---

## Encoder quality notes

### libfdk_aac (preferred, CPU)

The Fraunhofer FDK AAC encoder is widely regarded as the highest-quality open-source AAC encoder. The app uses **VBR mode 5** (`-vbr 5`), which targets approximately 256 kbps for stereo content, and enables the `afterburner` quality pass. This encoder is not included in most pre-built ffmpeg binaries due to its non-free licence; you must compile ffmpeg with `--enable-libfdk-aac` yourself (or use a community-provided build).

### aac_at — macOS AudioToolbox (hardware-assisted)

On macOS, the `aac_at` encoder (Apple's AudioToolbox) is preferred when available. It is hardware-assisted on Apple Silicon and produces output quality comparable to libfdk_aac at the same bitrate. The app uses `-q:a 2` (high constant-quality mode) with a 20 kHz cutoff. The sample rate is selected per file as described above.

### aac (native ffmpeg fallback, CPU)

The built-in ffmpeg AAC encoder is used when neither `libfdk_aac` nor `aac_at` is available. Quality at typical bitrates is adequate but slightly below the two preferred encoders. The app uses `-q:a 2`.

The encoder status label in the top-right corner of the header bar shows which encoder is active at startup.

---

## GPU acceleration

At startup the app probes for hardware decode support in this order:

| Platform | Method | Effect |
|----------|--------|--------|
| macOS | AudioToolbox (`aac_at`) | Hardware-assisted AAC encoding |
| Windows / Linux (NVIDIA) | CUDA (`-hwaccel cuda`) | GPU-accelerated FLAC decode; CPU AAC encode |
| Linux (AMD) | VAAPI (`-hwaccel vaapi`) | GPU-accelerated FLAC decode; CPU AAC encode |

Hardware probes that fail are logged as `[INFO]` only — they are never surfaced as warnings to the user. If no GPU acceleration is available the app falls back to fully CPU-based conversion.

The summary panel at the end of each batch shows which hardware acceleration method (if any) was active.

---

## CUE sheet splitting

A `.cue` file is a plain-text index that maps timestamps to individual tracks within a single monolithic audio file (a "disc image"). This format is common for lossless rips of full CDs.

When the app finds a `.flac` file with a matching `.cue` file in the same directory (same base name, e.g. `album.flac` + `album.cue`), it:

1. Parses the CUE sheet to extract track numbers, titles, performers, and `INDEX 01` timestamps.
2. Converts each `MM:SS:FF` timestamp to seconds (`MM×60 + SS + FF÷75`).
3. Calls ffmpeg once per track, using `-ss` (start) and `-t` (duration) to extract only that segment — no temporary file is written; the segment is piped directly into the AAC encoder.
4. Applies per-track metadata (title, track number, performer, album) via `-metadata` flags.
5. Names output files as `{track_number:02d} - {title}.m4a`, sanitizing any characters invalid in filenames.
6. Places all tracks in a subfolder named after the source FLAC file (within the mirrored output path).

If the CUE file is malformed or cannot be parsed, the app falls back to converting the disc image as a single FLAC file and logs a `[WARN]` message.

---

## Metadata handling

- All metadata tags from the source FLAC are preserved via `-map_metadata 0`.
- ReplayGain tags (`REPLAYGAIN_TRACK_GAIN`, `REPLAYGAIN_TRACK_PEAK`, `REPLAYGAIN_ALBUM_GAIN`, `REPLAYGAIN_ALBUM_PEAK`) are explicitly stripped from the output.
- Embedded album art (cover image) is passed through losslessly via `-map 0:v? -c:v copy`.

---

## Platform notes

Tested on:
- **macOS 13+ (Apple Silicon and Intel)**
- **Ubuntu 22.04 / Debian 12**
- **Windows 10 / 11**

The app uses only stdlib modules (`tkinter`, `subprocess`, `threading`, `queue`, `pathlib`, `re`, `shutil`) for its core. The optional `tkinterdnd2` package adds drag-and-drop support and is the only `pip install` step that the app can take advantage of.
