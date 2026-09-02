# flac2m4a — code audit

Review of `flac2m4a.py` at commit `df211cd` (1 518 lines, single file, Tkinter +
ffmpeg). Every finding below was reproduced against ffmpeg 9.0 before being
written down; the reproduction is quoted with each one. Findings are ordered by
severity.

**Status legend:** ✅ fixed in this change · ⚠️ documented, behaviour deliberately
unchanged · 📋 recommended, not done.

---

## 1. Silent data loss and wrong output

### 1.1 ✅ Successful-looking conversions that produced no audio

`convert_file`/`conversion_worker` decided success purely from ffmpeg's exit
code. ffmpeg exits **0** in at least one case that produces an unusable file: a
start offset past the end of the source.

```
$ ffmpeg -y -loglevel error -ss 9999 -i src.flac -c:a aac -f mp4 past.m4a
ffmpeg RC = 0
-rw-r--r--  257 past.m4a
```

A CUE sheet paired with the wrong FLAC — a common accident in ripped libraries —
therefore produced a full album of 257-byte "tracks", every one logged `[OK]`.

**Fixed.** Offsets are validated against the probed source duration *before*
ffmpeg runs, and every finished output is checked for a plausible size and
duration. A header-only or truncated file is deleted and reported as a failure.

### 1.2 ✅ CUE album titles replaced by the filename

`parse_cue` handled `FILE` by assigning the filename stem to `album_title`. In a
standard CUE sheet `FILE` comes *after* the disc `TITLE`, so it overwrote it.

```
PERFORMER "Pink Floyd"
TITLE "The Dark Side of the Moon"
FILE "album.flac" WAVE
```
parsed to `{'album': 'album', ...}` — every split track was tagged with the
filename instead of the album name.

**Fixed.** `FILE` now only records which audio file the following tracks belong
to. Regression test: `test_album_title_survives_the_file_line`.

### 1.3 ✅ `INDEX 1` silently corrupted neighbouring tracks

The index regex required a zero-padded `INDEX 01`. Sheets written with `INDEX 1`
(legal, and common) fell through, leaving `start_seconds = 0.0`.

Measured on a three-track sheet where track 3 used `INDEX 1`: track 3 started at
0.0, which made track 2's computed duration **negative**:

```
$ ffmpeg -ss 67.0 -i src.flac -t -67.0 ... neg.m4a
[trim] Value -67000000.000000 for parameter 'durationi' out of range
ffmpeg RC = 222        # and a 0-byte neg.m4a left on disk
```

So one unpadded index broke track 3 (whole-album output) *and* track 2 (failed,
0-byte file left behind).

**Fixed.** Both forms are accepted, `INDEX 00` is treated as a pregap, offsets
must strictly increase or the sheet is rejected, and a non-positive duration now
raises before ffmpeg is invoked.

### 1.4 ✅ Colliding output paths overwrote each other

Nothing checked for duplicate output paths. Two sources whose sanitized names
collide — `Song?.flac` and `Song*.flac` both become `Song_.m4a` — wrote to the
same file, and the flat-fallback mode (multiple filesystem roots) made this far
more likely.

**Fixed.** `plan_jobs` tracks claimed output paths and disambiguates with
` (2)`, ` (3)`. Regression test:
`test_sanitized_names_that_collide_are_disambiguated`.

### 1.5 ✅ Unhelpful error messages

Failures reported `stderr`'s **last** line, which is almost always ffmpeg's
generic epilogue rather than the cause:

```
[trim] Value -67000000 for parameter 'durationi' out of range   <- the cause
[out#0/mp4] Nothing was written into output file                <- reported
Conversion failed!
```

**Fixed.** `_best_error_line` scans for the first line that actually names a
cause and skips the generic tail.

### 1.6 ✅ Partial outputs left on disk after cancel or failure

Cancelling mid-file, or any ffmpeg failure, left a truncated `.m4a` behind that
looked like a finished conversion on the next run.

**Fixed.** Partial outputs are removed on failure and on cancellation. Verified:
cancelling a batch of eight 400-second sources left zero partial files and zero
orphaned ffmpeg processes.

### 1.7 ✅ `.FLAC` invisible on case-sensitive filesystems

`scan_folder` used `path.rglob("*.flac")`. On Linux that silently skips
`TRACK.FLAC`. **Fixed** — the walk now matches extensions case-insensitively
(`test_uppercase_extension_is_found_by_scan`).

### 1.8 ✅ CUE sheets found only under one exact name

`f.with_suffix(".cue")` missed `album.flac.cue` and `ALBUM.CUE`. **Fixed** —
`find_cue_for` matches both forms, case-insensitively.

### 1.9 ✅ Multi-`FILE` CUE sheets split the wrong way

A per-track CUE (one `FILE` per track) was treated as a disc image, so its
offsets — all relative to *different* files — were applied to a single FLAC.
**Fixed** — a sheet listing more than one `FILE` is rejected and the source is
converted whole.

### 1.10 ✅ Windows-invalid filenames

`_sanitize_filename` replaced the illegal character set but not reserved device
names (`CON`, `COM1`, `NUL`…), and did not cap length, so a long CUE title could
exceed the Windows path limit. **Fixed**, with tests.

---

## 2. The freeze on large queues

The report was that conversion freezes on queues of 1 000+ items. There was no
single cause; measurements found four, in descending order of impact.

### 2.1 ✅ Quadratic output-path planning — the dominant cost

`conversion_worker` called `mirror_path(flac_path, all_source_paths, dest_root)`
**once per item**, and `mirror_path` recomputed the common ancestor across the
*entire* queue on every call, materialising `list(d.parts)` for every path each
time. That is Θ(n²) with a heavy constant.

Measured (identical inputs, old algorithm vs. new single-pass planning):

| queue size | old | new | speedup |
|-----------:|----:|----:|--------:|
| 200 | 0.02 s | 0.002 s | 13× |
| 400 | 0.10 s | 0.004 s | 29× |
| 800 | 0.42 s | 0.007 s | 60× |

The growth is exactly quadratic — 4× per doubling — so it is unremarkable at
100 files and crippling at 5 000+. Worse, it ran on a worker thread holding the
GIL, so it starved the Tk main loop: the window stops repainting, which is what
"frozen" looks like.

For CUE-heavy queues it was far worse. The expansion list contains one entry per
*track*, so `all_source_paths` for 1 000 discs of 12 tracks holds 12 000 paths,
and the per-disc scan

```python
disc_entries = [e for e in expanded if id(e["source_item"]) == disc_id and e["is_track"]]
```

added another Θ(n²) pass on top.

**Fixed.** `plan_jobs` computes the common ancestor once and builds the whole job
list in a single linear pass; disc grouping falls out of the loop structure
instead of being rediscovered by scanning. `test_planning_is_linear` fails the
build if quadratic behaviour returns.

### 2.2 ✅ Folder scanning ran on the UI thread

`_add_folders` and `_on_drop` called `scan_folder` synchronously from the Tk
callback. Walking a large library — especially on an external or network disk —
blocked the event loop completely: no repaint, no progress, no way to cancel.
This is the most likely trigger for "it froze as soon as I added the folder".

**Fixed.** Scanning runs on a background thread, reports running progress into
the status line, and Cancel stops it.

### 2.3 ✅ Unbounded, unbatched GUI updates

Three compounding problems:

- `_poll_queue` drained the message queue with `while True: get_nowait()` and no
  time limit, so a fast producer could hold the main loop inside one callback
  indefinitely.
- Every log line did its own `Text.insert` **plus** `see("end")`, forcing a
  scroll and repaint per line. Measured ~0.2 ms per line: 3 000 lines ≈ 0.6 s,
  15 000 lines ≈ 3.2 s of pure UI time.
- The log widget grew without bound, and `msg_queue` was unbounded, so a
  backlog could grow arbitrarily large in memory.

**Fixed.** The drain runs under a 30 ms budget per 50 ms tick; log lines are
batched into one widget write per tick; the widget is trimmed to 4 000 lines
(with the full history kept in memory and exportable via **Save Log…**); the
message queue is bounded at 4 096 so the pool applies backpressure, and
cosmetic messages are dropped rather than queued when the UI is behind.

Measured on a 1 200-file batch: 3 907 messages, worst-case tick **0.4 ms**
against a 30 ms budget.

### 2.4 ✅ No parallelism

Conversions ran strictly one ffmpeg at a time on a machine with 8+ cores. Not a
freeze, but it is why a large queue takes long enough to *look* frozen.

**Fixed.** A `ThreadPoolExecutor` runs N encoders concurrently (default:
cores − 1, capped at 8, adjustable in the UI). CUE tracks parallelise too.

**End-to-end result:** 1 200 files (4 s each, art from a folder `cover.jpg`)
planned in **10 ms** and converted in **23.0 s** — 52 files/s with 8 encoders,
zero failures, every sampled output carrying cover art, worst UI tick **0.4 ms**
against a 30 ms budget. That figure includes the new post-conversion
verification probe on every output.

### 2.5 ✅ Cancel could fail to stop anything

```python
if self._current_proc:                 # GUI thread
    self._current_proc[0].terminate()  # worker may clear() in between
```

A race between the check and the index, wrapped in a bare `except: pass`, so a
cancel could silently do nothing and leave the user waiting out a long file.

**Fixed.** A lock-protected `ProcessRegistry` terminates every running process.
Verified: 4 running ffmpeg processes, 0 remaining 0.5 s after cancel, worker
thread exited in 0.01 s.

### 2.6 ✅ Closing the window orphaned ffmpeg

There was no `WM_DELETE_WINDOW` handler. Closing during a batch destroyed the
window while the daemon worker and its ffmpeg children kept running.

**Fixed.** Closing during a batch asks for confirmation, terminates the pool, and
waits briefly for children to be reaped.

### 2.7 ✅ ffmpeg inherited the parent's stdin

Children were spawned without `stdin` redirection. ffmpeg reads stdin for
interactive commands; in a long batch launched from a terminal, successive
processes contend for the tty. **Fixed** — every child gets
`stdin=DEVNULL` and `-nostdin`.

### 2.8 ✅ Two ffprobe processes per file

`probe_sample_rate` spawned one ffprobe per file purely for the sample rate,
and detecting cover art would have needed another. **Fixed** — one `ffprobe`
call per source returns rate, duration and cover-art presence together, cached
per path across all tracks of a disc.

---

## 3. Cover art

### 3.1 ✅ No support for cover images in the source folder

The requested feature. The old command was `-map 0:v? -c:v copy`: only art
already inside the FLAC, nothing else. Libraries that keep art as
`cover.jpg` / `folder.jpg` next to the audio produced M4As with no art at all.

**Implemented.** Cover art now resolves from either the embedded picture or a
separate image file, with a precedence dropdown (default: embedded, then folder
image). Folder images are searched in the file's own directory and one level up;
see the README for the full lookup order. JPEG and PNG are copied; other formats
are re-encoded to JPEG because MP4 accepts only those two.

The external image is added as a **second ffmpeg input**, which matters for CUE
splitting: `-ss` binds only to the input it precedes, so the track offset never
touches the cover.

### 3.2 ✅ Cover streams were not flagged as cover art

`-map 0:v?` copied the picture but never set `-disposition:v:0 attached_pic`. It
survived on ffmpeg 9.0 by luck — the muxer propagated the input disposition —
but nothing in the command asked for it, and it does not hold when the art comes
from a separate input (a plain image input has no `attached_pic` disposition to
inherit, so the result is a one-frame *video track*, which players show in the
scrubber rather than as a cover).

**Fixed.** The disposition is now set explicitly in every path. Verified for
plain files, CUE-split tracks, embedded art and external art.

### 3.3 ✅ `-map 0:v?` was too broad

It mapped *any* video stream, not only attached pictures, and `-c:v copy` would
carry a codec MP4 cannot hold. **Fixed** — `0:v:0?` with an explicit codec
decision based on the probed cover codec, and `-vn` when there is no cover.

### 3.4 ✅ CUE tracks share one cover lookup

Directory listings are cached per folder and probes per source file, so a
12-track disc does one lookup, not twelve.

---

## 4. Encoder and output settings

### 4.1 ✅ "GPU acceleration" did not exist

The startup probe reported CUDA/VAAPI decode and passed `-hwaccel` to every
conversion. Two independent problems:

- `-hwaccel` selects a **video** decoder. FLAC decode and AAC encode have no
  path through it. The flag was inert.
- The probe did not test anything. On a Mac with no NVIDIA hardware:

```
$ ffmpeg -hwaccel cuda -f lavfi -i anullsrc=r=44100 -t 0.1 -c:a aac -f null -
PROBE RC = 0
$ ffmpeg -hwaccel bogusaccel -f lavfi -i anullsrc=r=44100 ...
RC=0
```

  A deliberately invalid accelerator also passes, because the device is only
  initialised when a video stream needs one. The probe would have reported
  "GPU decode: CUDA" on essentially every Windows and Linux machine.

It also cost up to 16 s of startup (two 8-second timeouts) *before* the window
was created — the app looked hung on launch.

**Fixed.** The probe is disabled behind `ENABLE_HWACCEL_PROBE` and the status
line now reports what is actually happening. Real hardware assistance (`aac_at`
on Apple Silicon) is unaffected.

### 4.2 ✅ Low sample rates were needlessly upsampled

`compute_target_rate` returned 44 100 for anything not a multiple of 44.1/48 kHz,
so a 32 kHz or 22.05 kHz source was resampled *upward*, spending bitrate on
content that does not exist. **Fixed** — rates at or below 48 kHz that AAC
supports natively pass through unchanged.

### 4.3 ⚠️ `aac_at -q:a` runs backwards, and the README described it wrongly

This one is a documentation bug, not a code bug — but the docs were wrong in a
way that would mislead anyone tuning it. `aac_at` is the only ffmpeg encoder
whose `-q:a` scale is **inverted**: libavcodec maps it to AudioToolbox as
`127 - q*9`, so lower is better. Measured on pink noise:

| setting | bitrate |
|---------|--------:|
| `aac_at -q:a 0` | 191 kbps |
| `aac_at -q:a 2` (in use) | 152 kbps |
| `aac_at -q:a 5` | 91 kbps |
| `libfdk_aac -vbr 5` | 149 kbps |

So `-q:a 2` is a reasonable setting — roughly equal to `libfdk_aac -vbr 5` —
but it is *not* "highest quality" as the README claimed, and it does not mean
what `-q:a 2` means on the native `aac` encoder (a completely different scale,
~140 kbps).

**Deliberately unchanged.** Altering it would silently change the quality of
every future conversion and make a library inconsistent with what was already
encoded. The README now documents the scale and the measurements so the choice
is explicit. `-cutoff 20000` was dropped from the `aac_at` flags — the encoder
accepts it and ignores it.

### 4.4 ⚠️ 24-bit sources are truncated to 16-bit for `aac_at`

`ffmpeg -h encoder=aac_at` reports `Supported sample formats: s16 u8`. ffmpeg
inserts a conversion automatically, without dither. Inaudible after lossy
encoding, but worth knowing; documented in the README.

### 4.5 ✅ No `+faststart`

MP4s were written with the index at the end, which hurts streaming and slows
first playback on some clients. **Fixed.**

### 4.6 ✅ ReplayGain stripping was incomplete

Only the four `REPLAYGAIN_*` tags were cleared; EBU R128 tags (`R128_TRACK_GAIN`,
`R128_ALBUM_GAIN`) and `REPLAYGAIN_REFERENCE_LOUDNESS` passed through. **Fixed.**

### 4.7 ✅ `-map 0:a` mapped every audio stream

Rare in FLAC, but a multi-stream source would have produced a multi-track M4A.
**Fixed** — `0:a:0`.

---

## 5. Metadata

### 5.1 ✅ CUE metadata was thrown away

`REM DATE`, `REM GENRE`, album artist and the track total were parsed or
available but never written. Track numbers were written as `"3"` rather than
`"3/12"`, so players could not show "3 of 12". **Fixed** — date, genre, album
artist and `track/total` are now applied.

### 5.2 📋 Disc numbers are still ignored

`REM DISCNUMBER` / `REM TOTALDISCS` appear in multi-disc rips and are not read.
Low effort to add; not done because it needs multi-disc fixtures to test
properly.

---

## 6. Code health

### 6.1 ✅ Dead code

`convert_file`, `convert_cue_disc` and `detect_cue_pairs` were fully implemented
but never called — the worker inlined all three. `conversion_worker` took a
`source_roots` parameter it never used, and `VERSION` was never displayed.
Removed or wired up.

### 6.2 ✅ No tests

There were none. Added 69: `tests/test_flac2m4a.py` (53 tests, pure logic, no
external tools) and `tests/test_conversion.py` (16 tests, real ffmpeg
conversions, auto-skipped when ffmpeg is absent). They cover every fixed bug
above, including a guard against the quadratic planning regression.

### 6.3 ✅ `except Exception: pass`

Two sites (`_register_drop_targets`, `_cancel_conversion`) discarded every
exception with no comment and no log line, so a failed drop-target registration
or a failed process kill was invisible. Narrowed, or kept with a stated reason.

### 6.4 ⚠️ Everything lives in one 2 000-line file

Now organised into twelve labelled sections with a clean seam between the pure
logic (sections 1–9) and the Tk layer (sections 10–12) — the tests import the
former without touching the latter. Splitting into a package would be the next
step but adds packaging work for no functional gain today.

### 6.5 📋 No command-line mode

The logic is GUI-only. A `--cli` entry point over the same `plan_jobs` /
`run_job` functions would make batch and scripted use possible, and the split
above already makes it straightforward. Out of scope here.

### 6.6 📋 Untracked files in the working tree

`leads_2026-05-12.csv` — a file of sales-lead contact data — sits in the project
root. It is covered by `.gitignore` (`leads_*.csv`) and is not tracked, so it is
not in the repository, but it is unrelated to this project and holds personal
data. Worth moving somewhere else. `.DS_Store` and `__pycache__/` are likewise
present and ignored.

---

## 7. Smaller items

| # | Finding | Status |
|---|---------|--------|
| 7.1 | Queue de-duplication compared raw `Path` objects, so `./a.flac` and `/abs/a.flac` both enqueued | ✅ compares resolved paths, case-insensitively on macOS/Windows |
| 7.2 | `_truncate_middle` returned a string *longer* than the limit for `max_len ≤ 4` — `half` reaches 0 and `text[-0:]` is the whole string, so `('ABCDEFGHIJ', 4)` gave `'…ABCDEFGHIJ'` | ✅ guarded |
| 7.3 | Removing a queue row did not free its de-duplication key, so a removed file could not be re-added | ✅ fixed |
| 7.4 | Summary printed every failure; a 1 000-failure batch inserted 2 000 lines in one shot | ✅ capped at 200, full list via **Save Log…** |
| 7.5 | No way to skip files already converted, so an interrupted 1 000-file run had to start over | ✅ "Skip files already converted" option |
| 7.6 | The ffmpeg-missing link label was styled as a link but had no click binding | 📋 still cosmetic-only |
| 7.7 | `ffprobe` missing was never reported; output silently defaulted to 44.1 kHz | ✅ warned at startup |
| 7.8 | No log export | ✅ **Save Log…** |
| 7.9 | Windows `Courier New` used for the log where `Consolas` is available | ✅ changed |
| 7.10 | Progress was per-file only; nothing showed how far into a long file a conversion was | 📋 would need `-progress` parsing |
| 7.11 | Hard-coded dark theme with no light mode or contrast option | 📋 |

---

## 8. Regression found in the field after the first pass

### 8.1 ✅ I broke CUE sheets that the original code handled

Three albums stopped splitting and were converted as single files:

```
Diana Krall - From This Moment On.cue: unusable CUE sheet
Diana Krall - Live in Paris.cue: unusable CUE sheet
Keith Jarrett … - Tokyo '96.cue: unusable CUE sheet
```

This was **my regression, not a pre-existing bug**. The original decode chain
was `utf-8-sig → utf-8 → latin-1`. In section 5 I extended it to
`utf-8-sig → utf-8 → utf-16 → cp1252 → latin-1`, intending to support UTF-16
sheets. Inserting `utf-16` ahead of the 8-bit encodings was the mistake.

All three files are Windows-1252 with CRLF endings, and all three have an
**even byte length**. `bytes.decode("utf-16")` does not raise on arbitrary
even-length data — it produces CJK nonsense:

```
old chain picked: utf-16  -> 0 'TRACK' hits
    first line: '䕒⁍䕇剎⁅慊空…'
new chain picked: cp1252  -> 11 'TRACK' hits
    first line: 'REM GENRE Jazz'
```

The parser then matched no rules, returned an empty track list, and the sheet
was reported as unusable. Verified that the original code decoded all three as
latin-1 and found their tracks.

The same class of bug ran the other way: UTF-16LE **without** a BOM is mostly
NUL bytes, and NUL is valid UTF-8, so `utf-8` succeeded and produced text full
of NULs that matched nothing.

**Fixed.** `decode_cue_bytes` now honours an explicit BOM first (UTF-32 tested
before UTF-16, since they share their opening bytes), detects BOM-less UTF-16
by NUL density, and otherwise *scores* each candidate on whether the decoded
text actually contains CUE keywords rather than trusting the first one that
does not raise. All seven common encodings now round-trip.

The lesson generalises: "the decode did not raise" is not evidence the decode
was correct. Guarded by `TestCueEncodings`, which builds an even-length cp1252
sheet, asserts that decoding it as UTF-16 succeeds, and requires the parser to
read it correctly anyway.

### 8.2 ✅ "unusable CUE sheet" was not a diagnosis

The warning named no cause, so three different failures were indistinguishable
and I could not tell from the log what had gone wrong. `parse_cue_detailed` now
returns a reason with every rejection:

| Situation | Reported as |
|---|---|
| Empty file | `file is empty` |
| Not a cue sheet | `no TRACK entries found (decoded as utf-8) — is this really a CUE sheet?` |
| Tracks but no offsets | `11 TRACK entries but none had a usable INDEX timestamp` |
| One FILE per track | `indexes 2 separate audio files, so it is a per-track cue rather than a single disc image` |
| Bad offsets | `tracks 04 and 05 both start at 120.00s — offsets must increase` |

### 8.3 Verified against the real album

`Tokyo '96` now splits into 10 tracks with correct durations, `track/total`,
album, artist and date, curly apostrophes intact (confirming the cp1252 reading),
and cover art from the folder JPEG on every track.

**What this says about the original audit:** every fix in sections 1–7 was
verified against synthetic fixtures — generated sine tones and CUE sheets I
wrote myself, all UTF-8. That caught the logic bugs but could not catch an
encoding assumption, because I generated the very inputs the assumption was
about. Real files from a real library found it in one run.

---

## 9. Follow-up changes requested after field use

### 9.1 ✅ CUE tracks were buried one level too deep

Split tracks went to `<dest>/<mirrored album>/<disc image stem>/NN - Title.m4a`.
A folder of individual FLACs lands in `<dest>/<mirrored album>/`, so disc images
sat one level deeper than everything else. Tracks now write directly into the
mirrored album folder. Verified on two real albums.

### 9.2 ✅ Sample-rate policy restated

Section 4.2 changed the policy to pass low rates through untouched. The rule is
now family-based folding, with nothing above 48 kHz:

| Source | Output |
|---|---|
| 44 100 | 44 100 |
| 48 000 | 48 000 |
| multiple of 44 100 (88.2 / 176.4 / 352.8) | 44 100 |
| multiple of 48 000 (96 / 192 / 384) | 48 000 |
| anything else, or unknown | 44 100 |

An unusual low rate such as 32 kHz is resampled *up* to 44.1 kHz under this
rule. `test_output_never_exceeds_48k` guards the ceiling.

### 9.3 ⚠️ Bit depth cannot be expressed in AAC

A request to make output bit depth follow the source (16→16, 24→24) cannot be
satisfied by this converter, and the reason is the codec rather than the
implementation. AAC stores quantized frequency coefficients, not PCM samples;
there is no bit depth in the bitstream. The encoders confirm it:

```
$ ffmpeg -h encoder=aac_at      | grep 'sample formats'
   Supported sample formats: s16 u8
$ ffmpeg -h encoder=libfdk_aac  | grep 'sample formats'
   Supported sample formats: s16
$ ffmpeg -h encoder=alac        | grep 'sample formats'
   Supported sample formats: s32p s16p
```

ALAC is the only `.m4a` codec that carries depth, and a 24/96 ALAC with cover
art was verified as producing `alac,s32p,96000,24`. Adopting it would make the
output lossless and roughly FLAC-sized. Not done: the target library is AAC.

### 9.4 Measured while investigating: aac_at fails above 48 kHz

Worth recording even though the rate policy now avoids it. `aac_at` cannot be
initialised above 48 kHz:

```
$ ffmpeg -i s24_96.flac -c:a aac_at -q:a 2 -ar 96000 out.m4a
[aac_at] AudioToolbox init error: 1718449215     (rc=171)
```

`libfdk_aac` and the native `aac` encoder both handle 88 200 and 96 000
correctly. If the rate ceiling is ever raised, macOS will need a per-file
encoder fallback.

---

## 10. Second front end: flac2mp3 (now a separate repository)

> `flac2mp3` was subsequently split out to
> [adocarreno/flac2mp3](https://github.com/adocarreno/flac2mp3). `flacconvert.py`
> is kept byte-identical between the two repositories, so an engine fix is
> copied rather than re-derived. This section records how the split was made
> possible.

A second app was requested — same workflow, MP3 output, fixed 16/44.1.

### 10.1 Shared engine rather than a copy

Duplicating 2 100 lines would have meant fixing every future bug twice, and the
bugs found in this audit were subtle enough that a divergent copy would quietly
rot. Instead the module was renamed `flacconvert.py` and given an
`OutputProfile` describing everything that differs:

```python
OutputProfile(key, app_name, extension, muxer, container_flags,
              detect_encoder, target_rate, rate_note,
              cover_metadata_flags, encoder_sample_fmt)
```

`flac2m4a.py` and `flac2mp3.py` are now four-line entry points selecting a
profile. The 86 existing tests passed unchanged against the refactored engine,
which is what made the change safe to do at all.

### 10.2 MP3 profile

| Aspect | Value |
|---|---|
| Encoder | `libmp3lame -q:a 0` (LAME VBR V0, ~245 kbps) |
| Sample rate | fixed 44 100 Hz for every source |
| Encoder input | `-sample_fmt s16p` |
| Container | `-f mp3 -id3v2_version 3 -write_id3v1 1` |
| Cover art | ID3 `APIC`, labelled `Album cover` / `Cover (front)` |

Missing `libmp3lame` is detected at startup and reported rather than failing
per file.

### 10.3 ✅ 16-bit encoder input, now enforced and measured

Sections 4.4 and 9.3 treated bit depth as inapplicable to a lossy codec and
stopped there. That was half an answer. The bitstream indeed has no bit depth —
but the PCM format handed to the encoder does, it is observable, and **it was
not 16-bit by default**.

Measured with `-v verbose`, reading the format ffmpeg feeds the encoder from a
24-bit source:

| Encoder | Fed by default | After this change |
|---|---|---|
| `libmp3lame` | `s32p` (24-bit) | **`s16p`** |
| `aac_at` | `s16` | `s16` (now explicit) |
| `libfdk_aac` | `s16` | `s16` (now explicit) |
| `aac` (native) | `fltp` | `fltp` — cannot be changed |

The MP3 front end was therefore handing LAME 24-bit samples in the very case the
requirement was about. `-sample_fmt` moved from the output profile to
`EncoderConfig`, where it belongs: bit depth is a property of the encoder, not
the container. The two preferred AAC encoders accept only `s16` regardless, and
now say so explicitly; output was verified byte-identical before and after.

ffmpeg's native `aac` encoder supports `fltp` only and aborts on
`-sample_fmt s16` ("Specified sample format s16p is not supported by the aac
encoder"), so that one path stays float and is reported as a `WARN` in the log
at startup instead of silently differing from what was asked.

`tests/test_bit_depth.py` runs ffmpeg and parses what the encoder was actually
fed, rather than asserting the flag was present — including a test that fails if
ffmpeg ever starts defaulting to 16-bit, which would make the flag redundant.

**The lesson, again:** "the format cannot express X" was true but incomplete, and
stopping at the true half hid a real defect one layer down. The user pressing on
the point was right.

### 10.4 Verified

An album fixture reproducing the awkward real-world case — Windows-1252 CUE with
CRLF and an even byte length, curly apostrophes, an unpadded `INDEX 1`, a folder
JPEG, and a 24/96 source — split into three MP3s at 44.1 kHz, each with an
embedded cover, correct `n/total`, album, artist and date, and the `/` in a track
title sanitised. 102 tests pass.

---

## Verification summary

```
$ python3 -m unittest discover -s tests
Ran 95 tests in 5.6s (this repo; 111 including the MP3 front end)
OK (skipped=1)          # skip = webp cover test, no libwebp in this ffmpeg build
```

| Scenario | Result |
|----------|--------|
| 1 200 files (4 s each), 8 encoders | 23.0 s, 1 200/1 200 OK, 25/25 sampled outputs carry cover art |
| Planning 1 200 files | 10 ms (was seconds, and quadratic) |
| GUI responsiveness under load | worst tick 0.4 ms of a 30 ms budget |
| Cancel mid-batch | 4 ffmpeg processes → 0 in 0.5 s, worker exits in 0.01 s, no partial files |
| CUE split, 3 tracks | correct album/artist/title/`track/total`, correct durations, cover on every track |
| CUE offsets past end of source | reported as a mismatch, no file written |
| Real cp1252/CRLF sheets (3 albums) | all parse; `Tokyo '96` splits to 10 correct tracks with art |
| CUE sheet encodings | utf-8, utf-8-sig, cp1252, utf-16, utf-16-le/be, utf-32 all round-trip |
| CUE output location | 21 tracks from 2 real albums, all directly in the album folder |
| Rate folding | 96k source -> 48k output, 176.4k -> 44.1k, 44.1k -> 44.1k |
| MP3 front end | 24/96 + cp1252 CUE -> 3 MP3s at 44.1 kHz, art and tags intact |
| Encoder input depth | libmp3lame fed s16p; aac_at/libfdk_aac s16; native aac fltp (cannot pin) |
