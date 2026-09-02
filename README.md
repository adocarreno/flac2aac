# flac2m4a / flac2mp3

Two cross-platform desktop GUI applications that convert FLAC audio to **M4A/AAC**
or **MP3**, with CUE sheet splitting, cover-art embedding, a live conversion
queue, drag-and-drop input, a mirrored output tree, and parallel encoding.

```bash
python3 flac2m4a.py     # FLAC -> M4A/AAC
python3 flac2mp3.py     # FLAC -> MP3
```

Both are front ends over one shared engine:

| File | Role |
|------|------|
| `flacconvert.py` | The engine — queue, CUE handling, cover art, encoding, GUI. Not run directly. |
| `flac2m4a.py` | Entry point selecting the M4A/AAC output profile. |
| `flac2mp3.py` | Entry point selecting the MP3 output profile. |

Only the *output profile* differs: file extension, container, encoder, sample-rate
policy and how cover art is attached. Everything else is the same code, so a fix
in one reaches both.

| | flac2m4a | flac2mp3 |
|---|---|---|
| Encoder | `aac_at` / `libfdk_aac` / `aac` | `libmp3lame` at VBR **V0** (~245 kbps) |
| Sample rate | follows the source family (see below) | **always 44.1 kHz** |
| Cover art | MP4 cover atom | ID3v2.3 `APIC` frame |
| Container extras | `+faststart` | ID3v2.3 + ID3v1 tags |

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
# Clone or download, then run whichever converter you want:
python3 flac2m4a.py      # M4A / AAC
python3 flac2mp3.py      # MP3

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
6. **Options row** — choose where cover art comes from, how many encoders run in parallel, and whether to skip files that have already been converted.
7. **Choose Output Folder** — select where converted files will be written. The app mirrors the source directory structure under this root.
8. **Convert** — starts the conversion queue. A progress bar and live log show status; the queue rows update in place.
9. **Cancel** — stops every running ffmpeg process and abandons the rest of the queue. Files already converted are kept; partially written files are deleted. During a folder scan, Cancel stops the scan.
10. **Save Log…** — writes the complete run log to a file. The on-screen log is capped at 4 000 lines for responsiveness, but the saved file contains everything.

Adding a folder (by button or by drag-and-drop) walks it on a background thread, so the window stays responsive and the scan can be cancelled — important when pointing the app at a large library on a slow or networked disk.

### Output folder structure

The app preserves relative paths. Given files from `/Music/Rock/Album/track.flac` and output root `/Output`, the result is `/Output/Rock/Album/track.m4a`.

If files come from multiple unrelated filesystem roots (no common ancestor), the app falls back to flat output (filename only) and logs a warning.

---

## Large queues and parallelism

Conversion runs a pool of ffmpeg processes rather than one at a time. The
**Parallel encoders** control sets the pool size; the default is one less than
the number of CPU cores, capped at 8. Encoding a single AAC stream is largely
single-threaded, so throughput scales close to linearly with the pool size until
the disk becomes the bottleneck.

Everything that scales with queue size is linear: the output tree is planned in
one pass before any encoding starts, GUI updates are batched and rate-limited,
and the message channel between the worker and the window is bounded so a fast
pool applies backpressure instead of growing an unbounded backlog.

A reference run on an M-series Mac: **1 200 four-second files planned in 10 ms
and converted in 23 s** with 8 parallel encoders — 52 files per second — with a
worst-case UI frame time of 0.4 ms.

If two queued files would produce the same output path — for example
`Song?.flac` and `Song*.flac`, which both sanitize to `Song_.m4a` — the second is
written as `Song_ (2).m4a` rather than silently overwriting the first.

---

## Output sample rate (flac2m4a)

The output sample rate is chosen per file from the source FLAC's rate (probed with `ffprobe`):

| Source rate | Output rate | Examples |
|-------------|-------------|----------|
| **44 100 Hz** | **44.1 kHz** | 44 100 |
| **48 000 Hz** | **48 kHz** | 48 000 |
| Any multiple of **44 100 Hz** | **44.1 kHz** | 88 200, 176 400, 352 800 |
| Any multiple of **48 000 Hz** | **48 kHz** | 96 000, 192 000, 384 000 |
| Anything else (or probe failed) | **44.1 kHz** *(default)* | 32 000, 22 050, unknown |

High-resolution material is folded down to its own family's base rate rather
than kept at 88.2/96 kHz. AAC is lossy and its psychoacoustic model discards
ultrasonic content regardless, playback support above 48 kHz is patchy, and
`aac_at` cannot be initialised there at all. Output therefore never exceeds
48 kHz.

Rates outside both families are normalised to 44.1 kHz, so an unusual low rate
such as 32 kHz is resampled upward.

### Bit depth

Both apps pin the encoder input to **16-bit** wherever the encoder allows it.

First, what it is *not*: neither AAC nor MP3 stores a bit depth. Both are
perceptual codecs whose frames hold quantized frequency coefficients rather than
PCM samples, so there is no such thing as a 16-bit or 24-bit AAC or MP3 file,
and nothing in either container records one. What *is* controllable, and what
these apps control, is the PCM format handed to the encoder.

That distinction matters because the default is not 16-bit. Measured on a 24-bit
source, with `-v verbose` reporting the format ffmpeg feeds the encoder:

| Encoder | Fed by default | With the app's flags |
|---|---|---|
| `libmp3lame` | `s32p` — 24-bit | **`s16p`** |
| `aac_at` | `s16` | `s16` |
| `libfdk_aac` | `s16` | `s16` |
| `aac` (native) | `fltp` | `fltp` — see below |

So MP3 needed an explicit `-sample_fmt s16p`; without it LAME is handed 24-bit
samples. The two preferred AAC encoders accept nothing but 16-bit anyway, and
the flag is now passed explicitly there too so the intent is visible rather than
incidental — verified to produce byte-identical output.

The exception is ffmpeg's **native `aac` encoder, which supports `fltp` and
nothing else**; `-sample_fmt s16` makes it abort with "Specified sample format
s16p is not supported by the aac encoder". Input therefore stays float on that
path, and the app says so in the log at startup rather than silently doing
something other than what you asked. This only applies when neither `aac_at`
(macOS) nor `libfdk_aac` is available.

Every conversion logs its encoder input at startup, for example:

```
[10:26:20] Encoder input: 16-bit input (enforced with -sample_fmt s16p)
```

If you need a bit depth carried through into the file itself, the codec for that
is ALAC (Apple Lossless), which stores 16- or 24-bit PCM losslessly in an `.m4a`.
That is a different tool from either of these: the files land near FLAC size.

Each source file is probed exactly once, with a single `ffprobe` call that
returns the sample rate, the duration and whether the file carries embedded
cover art. `ffprobe` ships with `ffmpeg`, so no extra install is needed; if it is
missing the app warns and falls back to 44.1 kHz output.

---

## MP3 output (flac2mp3)

`flac2mp3.py` is the same application with a different output profile.

**Encoder.** `libmp3lame` at `-q:a 0` — LAME's highest VBR preset, averaging
roughly 245 kbps on real music. (A pure test tone compresses far below that;
don't be alarmed by a low bitrate on synthetic input.) If your ffmpeg was built
without `--enable-libmp3lame` the app says so on startup and refuses to convert.

**Resolution is fixed at 16-bit / 44.1 kHz** for every source, regardless of what
the FLAC contains. A 24/96 source and a 16/44.1 source both produce a 16-bit
44.1 kHz MP3. See [Bit depth](#bit-depth) for exactly what "16-bit" controls.

**Cover art** becomes an ID3v2.3 `APIC` frame, labelled `Album cover` /
`Cover (front)` so players recognise it as front cover art. Discovery works
exactly as for M4A — embedded picture or folder image, same precedence dropdown.
JPEG and PNG are copied; other formats are re-encoded to JPEG.

**Tags** are written as ID3v2.3 (widest player support) plus an ID3v1 tag for
very old software. Track numbers are written as `n/total`.

Everything else — the queue, CUE splitting, the mirrored output tree, parallel
encoding, cancellation, output verification, the log — behaves identically to
the M4A app and is documented in the sections above.

---

## Encoder quality notes

### libfdk_aac (preferred, CPU)

The Fraunhofer FDK AAC encoder is widely regarded as the highest-quality open-source AAC encoder. The app uses **VBR mode 5** (`-vbr 5`), which targets approximately 256 kbps for stereo content, and enables the `afterburner` quality pass. This encoder is not included in most pre-built ffmpeg binaries due to its non-free licence; you must compile ffmpeg with `--enable-libfdk-aac` yourself (or use a community-provided build).

### aac_at — macOS AudioToolbox (hardware-assisted)

On macOS, the `aac_at` encoder (Apple's AudioToolbox) is preferred when available. It is hardware-assisted on Apple Silicon and produces output quality comparable to libfdk_aac at the same bitrate. The app uses `-q:a 2`.

**Note on the `aac_at` quality scale.** Unlike every other ffmpeg encoder, `aac_at`'s `-q:a` runs from 0 to 14 with *lower* meaning *better* — libavcodec maps it to AudioToolbox as `127 - q * 9`. `-q:a 2` therefore means 109/127, not "quality 2". Measured on dense material it lands around 150 kbps, essentially the same as `libfdk_aac -vbr 5` (149 kbps); `-q:a 0` would be the true maximum at about 191 kbps. The `-cutoff` option is accepted but ignored by this encoder, so it is no longer passed.

`aac_at` only accepts `s16`/`u8` input, so 24-bit FLAC sources are converted down to 16 bits by ffmpeg before encoding. This is inaudible after lossy encoding but worth knowing if you are comparing encoders.

### aac (native ffmpeg fallback, CPU)

The built-in ffmpeg AAC encoder is used when neither `libfdk_aac` nor `aac_at` is available. Quality at typical bitrates is adequate but slightly below the two preferred encoders. The app uses `-q:a 2`.

The encoder status label in the top-right corner of the header bar shows which encoder is active at startup.

---

## A note on "GPU acceleration"

Earlier versions probed for CUDA and VAAPI at startup and reported "GPU decode"
in the status bar. That was not real, and the probe has been removed:

- ffmpeg's `-hwaccel` flag selects a **video** decoder. There is no hardware path for FLAC decoding or AAC encoding through it, so the flag did nothing in an audio-only pipeline.
- The probe itself did not test anything. `ffmpeg -hwaccel cuda -f lavfi -i anullsrc … -c:a aac -f null -` exits 0 on a machine with no NVIDIA GPU at all, because the accelerator is only initialised when a video stream actually needs it. A deliberately invalid accelerator name also exits 0. The probe therefore reported CUDA on essentially any Windows or Linux machine.
- It cost up to 16 seconds of startup time, during which the window had not been created yet.

Real acceleration still applies where it exists: on macOS, `aac_at` encodes
through AudioToolbox, which is hardware-assisted on Apple Silicon. Everywhere
else, throughput comes from running several encoders in parallel. The probe code
is still present behind the `ENABLE_HWACCEL_PROBE` constant if you want to
experiment with it.

---

## CUE sheet splitting

A `.cue` file is a plain-text index that maps timestamps to individual tracks within a single monolithic audio file (a "disc image"). This format is common for lossless rips of full CDs.

When the app finds a `.flac` file with a matching `.cue` file in the same
directory — `album.cue` or `album.flac.cue`, matched case-insensitively — it:

1. Parses the CUE sheet for track numbers, titles, performers, `REM DATE`, `REM GENRE`, and `INDEX` timestamps. Both `INDEX 01` and the unpadded `INDEX 1` are accepted; `INDEX 00` is treated as a pregap and only used when no `INDEX 01` follows.
2. Converts each `MM:SS:FF` timestamp to seconds (`MM×60 + SS + FF÷75`).
3. Calls ffmpeg once per track, using `-ss` (start) and `-t` (duration) to extract only that segment — no temporary file is written.
4. Applies per-track metadata (title, `track/total`, artist, album artist, album, date, genre).
5. Names output files as `{track_number:02d} - {title}.m4a`, sanitizing characters invalid in filenames, Windows reserved names (`CON`, `COM1`, …), and over-long names.
6. Writes all tracks directly into the mirrored album folder — the same place a folder of individual FLACs would land, not a subfolder named after the disc image.

Tracks are converted in parallel like any other queue item, and the queue row
shows aggregate progress (`Converting (7/12)`).

A CUE sheet is rejected — and the disc image is converted as a single file with
a `[WARN]` — when it cannot be decoded, has no usable `INDEX` timestamps, lists
more than one `FILE` (that is a per-track cue, not a disc image), or has offsets
that do not strictly increase. A sheet whose offsets run past the end of the
audio is caught before ffmpeg is invoked and reported as a mismatch rather than
producing silent tracks.

---

## Metadata handling

- All metadata tags from the source FLAC are preserved via `-map_metadata 0`.
- ReplayGain and EBU R128 loudness tags (`REPLAYGAIN_*`, `R128_*`) are explicitly stripped from the output.
- Every output is written with `-movflags +faststart`, so the MP4 index sits at the front of the file.
- Every conversion is verified after the fact: a non-zero ffmpeg exit, a header-only output, or an output substantially shorter than requested is reported as a failure and the file is deleted. ffmpeg exits 0 in several of those cases, so exit status alone is not trusted.

---

## Cover art

Every output file gets an embedded cover image where one can be found. Art can
come from two places:

| Source | How it is found |
|--------|-----------------|
| **Embedded** | The attached picture already inside the source FLAC. |
| **Folder image** | A separate image file sitting next to the source. |

Folder images are looked for in the file's own directory and then one level up
(so `Album/cover.jpg` is found for `Album/CD1/track.flac`), in this order:

1. an image named after the source file — `album.flac` → `album.jpg`
2. a conventional cover name — `cover`, `folder`, `front`, `albumart`, `album`, `art`, `artwork`, `thumb`, and names beginning or ending with one of those
3. the only image in the folder, if there is exactly one

Recognised extensions are `.jpg`, `.jpeg`, `.png`, `.webp`, `.bmp`, `.tif` and
`.tiff`. JPEG and PNG are copied into the MP4 untouched; anything else is
re-encoded to JPEG, because MP4 cover art must be JPEG or PNG. If a folder holds
several images and none matches a known name, none is guessed.

The **Cover art** dropdown chooses the precedence:

| Mode | Behaviour |
|------|-----------|
| *Embedded, then folder image* (default) | Use the file's own art; fall back to a folder image. |
| *Folder image, then embedded* | Prefer the folder image, which is usually higher resolution. |
| *Embedded only* | Never read folder images. |
| *Folder image only* | Ignore whatever is inside the source file. |
| *No cover art* | Write audio only. |

The cover stream is explicitly flagged `attached_pic`, which is what players use
to tell an album cover from a video track. For CUE-split discs the image is
attached to **every** track, and it is added as a second ffmpeg input so that the
per-track `-ss` offset never applies to it.

---

## Platform notes

Tested on:
- **macOS 13+ (Apple Silicon and Intel)**
- **Ubuntu 22.04 / Debian 12**
- **Windows 10 / 11**

The app uses only stdlib modules (`tkinter`, `subprocess`, `threading`, `queue`, `concurrent.futures`, `pathlib`, `re`, `json`, `shutil`) for its core. The optional `tkinterdnd2` package adds drag-and-drop support and is the only `pip install` step that the app can take advantage of.

---

## Tests

```bash
python3 -m unittest discover -s tests -v
```

`tests/test_core.py` covers the pure logic (CUE parsing, path planning, filename
sanitizing, cover-art resolution, command construction) and needs no external
tools. `tests/test_conversion.py` runs real M4A conversions end to end, and
`tests/test_mp3_profile.py` covers the MP3 profile and its own end-to-end runs.
The end-to-end tests skip themselves automatically when ffmpeg, ffprobe or
libmp3lame is unavailable.

---

## Audit

[`AUDIT.md`](AUDIT.md) records the findings from a full review of the codebase —
what was wrong, how each finding was verified, and what changed.
