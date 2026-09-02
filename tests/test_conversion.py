"""End-to-end conversion tests. Requires ffmpeg and ffprobe on PATH.

Run with:  python3 -m unittest tests.test_conversion -v
"""

import json
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import flacconvert as app  # noqa: E402

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _run(cmd):
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)


def make_flac(path: Path, seconds=6, rate=44100, cover: Path = None):
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-y", "-loglevel", "error",
           "-f", "lavfi", "-i", f"sine=f=440:r={rate}:d={seconds}", "-ac", "2"]
    if cover:
        cmd += ["-i", str(cover), "-map", "0:a", "-map", "1:v",
                "-c:v", "copy", "-disposition:v", "attached_pic"]
    cmd += ["-c:a", "flac", str(path)]
    _run(cmd)


def make_image(path: Path, color="red", size="400x400"):
    path.parent.mkdir(parents=True, exist_ok=True)
    _run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
          "-i", f"color=c={color}:s={size}:d=1", "-frames:v", "1", str(path)])


def probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=index,codec_type,codec_name,sample_rate:"
         "stream_disposition=attached_pic:format=duration:format_tags",
         "-of", "json", str(path)],
        capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout
    return json.loads(out)


def cover_streams(info: dict) -> list:
    return [s for s in info.get("streams", [])
            if s.get("codec_type") == "video"
            and (s.get("disposition") or {}).get("attached_pic")]


def run_batch(items, dest, **opt_kw):
    """Drive conversion_worker synchronously and return the 'done' message."""
    profile = opt_kw.get("profile") or app.M4A_PROFILE
    cfg = app.detect_ffmpeg_capabilities(profile)
    opts = app.ConvertOptions(**opt_kw)
    q = queue.Queue(maxsize=app.MSG_QUEUE_MAXSIZE)
    cancel = threading.Event()
    registry = app.ProcessRegistry()
    messages = []
    stop = threading.Event()

    def drain():
        while not stop.is_set():
            try:
                messages.append(q.get(timeout=0.05))
            except queue.Empty:
                pass

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    app.conversion_worker(items, dest, cfg, opts, q, cancel, registry)
    stop.set()
    reader.join(timeout=2)
    while True:
        try:
            messages.append(q.get_nowait())
        except queue.Empty:
            break
    done = [m for m in messages if m["type"] == "done"]
    return done[-1], messages


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg/ffprobe not available")
class TestEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.src = self.root / "src"
        self.out = self.root / "out"
        self.src.mkdir()
        self.out.mkdir()

    def _item(self, path, iid="q1"):
        cue = app.find_cue_for(path)
        return {"iid": iid, "path": path, "cue_path": cue,
                "is_disc_image": cue is not None}

    # -- cover art -----------------------------------------------------
    def test_external_folder_image_is_embedded(self):
        make_image(self.src / "cover.jpg")
        make_flac(self.src / "Album" / "track.flac")
        make_image(self.src / "Album" / "folder.jpg", color="blue")
        done, _ = run_batch([self._item(self.src / "Album" / "track.flac")], self.out)
        self.assertEqual(done["successes"], 1, done["failures"])
        out = next(self.out.rglob("*.m4a"))
        pics = cover_streams(probe(out))
        self.assertEqual(len(pics), 1)
        self.assertIn(pics[0]["codec_name"], ("mjpeg", "png"))

    def test_embedded_cover_is_preserved(self):
        make_image(self.root / "art.jpg")
        make_flac(self.src / "track.flac", cover=self.root / "art.jpg")
        done, _ = run_batch([self._item(self.src / "track.flac")], self.out)
        self.assertEqual(done["successes"], 1, done["failures"])
        self.assertEqual(len(cover_streams(probe(next(self.out.rglob("*.m4a"))))), 1)

    def test_source_without_art_gains_the_folder_image(self):
        make_flac(self.src / "track.flac")
        make_image(self.src / "cover.png", color="green")
        done, _ = run_batch([self._item(self.src / "track.flac")], self.out)
        self.assertEqual(done["successes"], 1, done["failures"])
        self.assertEqual(len(cover_streams(probe(next(self.out.rglob("*.m4a"))))), 1)

    def test_cover_mode_none_produces_no_picture(self):
        make_flac(self.src / "track.flac")
        make_image(self.src / "cover.jpg")
        done, _ = run_batch([self._item(self.src / "track.flac")], self.out,
                            cover_mode="none")
        self.assertEqual(done["successes"], 1, done["failures"])
        self.assertEqual(cover_streams(probe(next(self.out.rglob("*.m4a")))), [])

    def test_webp_cover_is_transcoded_to_jpeg(self):
        make_flac(self.src / "track.flac")
        make_image(self.src / "cover.png")
        try:
            _run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(self.src / "cover.png"),
                  "-c:v", "libwebp", "-frames:v", "1", str(self.src / "cover.webp")])
        except subprocess.CalledProcessError:
            self.skipTest("no libwebp encoder")
        (self.src / "cover.png").unlink()
        done, _ = run_batch([self._item(self.src / "track.flac")], self.out)
        self.assertEqual(done["successes"], 1, done["failures"])
        pics = cover_streams(probe(next(self.out.rglob("*.m4a"))))
        self.assertEqual(len(pics), 1)
        self.assertEqual(pics[0]["codec_name"], "mjpeg")

    # -- CUE splitting --------------------------------------------------
    def _make_disc(self):
        make_image(self.src / "cover.jpg", color="orange")
        make_flac(self.src / "album.flac", seconds=12)
        (self.src / "album.cue").write_text(
            'PERFORMER "Test Artist"\n'
            'TITLE "Test Album"\n'
            'REM DATE 1999\n'
            'FILE "album.flac" WAVE\n'
            "  TRACK 01 AUDIO\n"
            '    TITLE "First"\n'
            "    INDEX 01 00:00:00\n"
            "  TRACK 02 AUDIO\n"
            '    TITLE "Second"\n'
            "    INDEX 1 00:04:00\n"
            "  TRACK 03 AUDIO\n"
            '    TITLE "Third: A/B"\n'
            "    INDEX 01 00:08:00\n", encoding="utf-8")
        return self.src / "album.flac"

    def test_cue_split_tracks_all_carry_cover_art(self):
        flac = self._make_disc()
        done, _ = run_batch([self._item(flac)], self.out)
        self.assertEqual(done["total"], 3)
        self.assertEqual(done["successes"], 3, done["failures"])
        outs = sorted(self.out.rglob("*.m4a"))
        self.assertEqual(len(outs), 3)
        for out in outs:
            with self.subTest(track=out.name):
                self.assertEqual(len(cover_streams(probe(out))), 1,
                                 f"{out.name} lost its cover art")

    def test_cue_split_metadata_and_durations(self):
        flac = self._make_disc()
        run_batch([self._item(flac)], self.out)
        outs = sorted(self.out.rglob("*.m4a"))
        first = probe(outs[0])
        tags = {k.lower(): v for k, v in
                (first.get("format", {}).get("tags") or {}).items()}
        self.assertEqual(tags.get("album"), "Test Album",
                         "album tag should come from the CUE TITLE, not the filename")
        self.assertEqual(tags.get("artist"), "Test Artist")
        self.assertEqual(tags.get("title"), "First")
        self.assertEqual(tags.get("track"), "1/3")
        self.assertAlmostEqual(float(first["format"]["duration"]), 4.0, delta=0.3)

    def test_unsafe_track_title_is_sanitized(self):
        flac = self._make_disc()
        run_batch([self._item(flac)], self.out)
        names = sorted(p.name for p in self.out.rglob("*.m4a"))
        self.assertEqual(names[2], "03 - Third_ A_B.m4a")

    # -- correctness guards ---------------------------------------------
    def test_empty_output_is_reported_as_a_failure(self):
        # A CUE whose offsets run past the end of the audio used to produce a
        # 257-byte file and be logged as a success.
        make_flac(self.src / "short.flac", seconds=3)
        (self.src / "short.cue").write_text(
            'TITLE "T"\nFILE "short.flac" WAVE\n'
            "  TRACK 01 AUDIO\n    INDEX 01 05:00:00\n", encoding="utf-8")
        done, _ = run_batch([self._item(self.src / "short.flac")], self.out)
        self.assertEqual(done["successes"], 0)
        self.assertEqual(len(done["failures"]), 1)
        reason = done["failures"][0][1].lower()
        self.assertTrue(
            "does not match" in reason or "empty" in reason or "expected" in reason,
            f"unhelpful failure reason: {reason}")
        self.assertEqual(list(self.out.rglob("*.m4a")), [],
                         "an empty output file was left on disk")

    def test_truncated_output_is_rejected(self):
        # Ask for a 20s track out of a 4s source: ffmpeg exits 0 and writes 4s.
        make_flac(self.src / "short.flac", seconds=4)
        job = app.Job(source=self.src / "short.flac", output=self.out / "x.m4a",
                      iid=None, label="x", start=0.0, end=20.0)
        cfg = app.detect_ffmpeg_capabilities()
        status, message = app.run_job(
            job, cfg, app.ConvertOptions(), app.ProbeCache(), app.CoverFinder(),
            threading.Event(), app.ProcessRegistry())
        self.assertEqual(status, "failed", message)
        self.assertIn("expected", message)
        self.assertFalse(job.output.exists())

    def test_last_cue_track_runs_to_the_end_of_the_source(self):
        flac = self._make_disc()
        run_batch([self._item(flac)], self.out)
        last = sorted(self.out.rglob("*.m4a"))[-1]
        self.assertAlmostEqual(float(probe(last)["format"]["duration"]), 4.0, delta=0.3)

    def test_skip_existing(self):
        make_flac(self.src / "track.flac")
        run_batch([self._item(self.src / "track.flac")], self.out)
        done, _ = run_batch([self._item(self.src / "track.flac")], self.out,
                            skip_existing=True)
        self.assertEqual(done["skipped"], 1)
        self.assertEqual(done["successes"], 0)

    def test_high_resolution_rates_fold_to_their_family_base(self):
        for name, rate, expected in (("hi48.flac", 96000, "48000"),
                                     ("hi44.flac", 176400, "44100"),
                                     ("cd.flac", 44100, "44100")):
            with self.subTest(source_rate=rate):
                out = self.out / str(rate)
                out.mkdir(parents=True, exist_ok=True)
                make_flac(self.src / name, seconds=3, rate=rate)
                done, _ = run_batch([self._item(self.src / name)], out)
                self.assertEqual(done["successes"], 1, done["failures"])
                info = probe(next(out.rglob("*.m4a")))
                audio = next(s for s in info["streams"]
                             if s["codec_type"] == "audio")
                self.assertEqual(audio["sample_rate"], expected)

    def test_cue_tracks_are_not_buried_in_a_subfolder(self):
        flac = self._make_disc()
        run_batch([self._item(flac)], self.out)
        outs = sorted(self.out.rglob("*.m4a"))
        self.assertEqual(len(outs), 3)
        for o in outs:
            self.assertEqual(o.parent, self.out,
                             f"{o.name} was written into a subfolder")

    def test_directory_structure_is_mirrored(self):
        for name in ("Rock/AlbumA/1.flac", "Rock/AlbumB/2.flac", "Jazz/AlbumC/3.flac"):
            make_flac(self.src / name, seconds=2)
        items = [self._item(self.src / n, iid=f"q{i}") for i, n in enumerate(
            ("Rock/AlbumA/1.flac", "Rock/AlbumB/2.flac", "Jazz/AlbumC/3.flac"))]
        done, _ = run_batch(items, self.out, workers=3)
        self.assertEqual(done["successes"], 3, done["failures"])
        produced = sorted(str(p.relative_to(self.out)) for p in self.out.rglob("*.m4a"))
        self.assertEqual(produced, ["Jazz/AlbumC/3.m4a", "Rock/AlbumA/1.m4a",
                                    "Rock/AlbumB/2.m4a"])

    def test_parallel_batch_completes(self):
        items = []
        for i in range(12):
            p = self.src / f"album{i % 3}" / f"track{i}.flac"
            make_flac(p, seconds=2)
            items.append(self._item(p, iid=f"q{i}"))
        make_image(self.src / "cover.jpg")
        done, _ = run_batch(items, self.out, workers=4)
        self.assertEqual(done["successes"], 12, done["failures"])
        self.assertEqual(done["total"], 12)
        self.assertEqual(len(list(self.out.rglob("*.m4a"))), 12)

    def test_uppercase_extension_is_found_by_scan(self):
        make_flac(self.src / "lower.flac", seconds=1)
        shutil.copy(self.src / "lower.flac", self.src / "UPPER.FLAC")
        found = {p.name for p in app.scan_folder(self.src)}
        self.assertIn("UPPER.FLAC", found)
        self.assertIn("lower.flac", found)


if __name__ == "__main__":
    unittest.main()
