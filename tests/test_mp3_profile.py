"""Tests for the MP3 front end (flac2mp3.py).

The conversion engine is shared with the M4A front end and covered by
test_core.py / test_conversion.py; these tests cover only what the MP3
output profile changes.
"""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import flacconvert as app  # noqa: E402
from tests.test_conversion import (  # noqa: E402
    HAVE_FFMPEG, make_flac, make_image, run_batch,
)

HAVE_LAME = HAVE_FFMPEG and "libmp3lame" in subprocess.run(
    ["ffmpeg", "-hide_banner", "-encoders"],
    capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout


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


class TestMp3Profile(unittest.TestCase):
    """Profile wiring, no ffmpeg required."""

    def setUp(self):
        self.cfg = app.EncoderConfig()
        self.cfg.encoder_flags = ["-c:a", "libmp3lame", "-q:a", "0"]

    def _cmd(self, **kw):
        kw.setdefault("profile", app.MP3_PROFILE)
        return app.build_ffmpeg_cmd(Path("/in.flac"), Path("/out.mp3"), {},
                                    self.cfg, **kw)

    def test_profile_identity(self):
        p = app.MP3_PROFILE
        self.assertEqual(p.extension, ".mp3")
        self.assertEqual(p.muxer, "mp3")
        self.assertEqual(p.app_name, "FLAC → MP3")

    def test_rate_is_always_44100(self):
        for rate in (44100, 48000, 88200, 96000, 176400, 192000, 32000, None, 0):
            with self.subTest(rate=rate):
                self.assertEqual(app.MP3_PROFILE.target_rate(rate), 44100)

    def test_command_targets_the_mp3_muxer(self):
        cmd = self._cmd()
        self.assertEqual(cmd[cmd.index("-f") + 1], "mp3")
        self.assertNotIn("-movflags", cmd)
        self.assertIn("-id3v2_version", cmd)
        self.assertEqual(cmd[cmd.index("-id3v2_version") + 1], "3")

    def test_sixteen_bit_input_is_forced(self):
        cfg = app.EncoderConfig()
        app._detect_mp3_encoder(cfg, "libmp3lame")
        self.assertEqual(cfg.sample_fmt, "s16p")
        cmd = app.build_ffmpeg_cmd(Path("/in.flac"), Path("/out.mp3"), {}, cfg,
                                   profile=app.MP3_PROFILE)
        self.assertEqual(cmd[cmd.index("-sample_fmt") + 1], "s16p")

    def test_m4a_profile_still_sets_faststart(self):
        cmd = app.build_ffmpeg_cmd(Path("/in.flac"), Path("/out.m4a"), {},
                                   self.cfg, profile=app.M4A_PROFILE)
        self.assertIn("+faststart", cmd)

    def test_cover_is_labelled_for_id3(self):
        cmd = self._cmd(cover_kind="external", cover_path=Path("/m/cover.jpg"))
        self.assertIn("title=Album cover", cmd)
        self.assertIn("comment=Cover (front)", cmd)
        self.assertIn("-disposition:v:0", cmd)

    def test_no_cover_means_no_id3_labels(self):
        self.assertNotIn("title=Album cover", self._cmd())

    def test_stdin_and_replaygain_handling_are_inherited(self):
        cmd = self._cmd()
        self.assertIn("-nostdin", cmd)
        for tag in app.REPLAYGAIN_TAGS:
            self.assertIn(f"{tag}=", cmd)

    def test_planner_uses_the_mp3_extension(self):
        items = [{"iid": "q1", "path": Path("/m/Album/x.flac"),
                  "cue_path": None, "is_disc_image": False}]
        jobs, _s, _w = app.plan_jobs(items, Path("/out"), app.MP3_PROFILE)
        self.assertEqual(jobs[0].output.suffix, ".mp3")

    def test_convert_options_default_to_m4a(self):
        self.assertIs(app.ConvertOptions().profile, app.M4A_PROFILE)
        self.assertIs(app.ConvertOptions(profile=app.MP3_PROFILE).profile,
                      app.MP3_PROFILE)

    def test_entry_point_imports(self):
        import flac2mp3
        import flac2m4a
        self.assertIs(flac2mp3.MP3_PROFILE, app.MP3_PROFILE)
        self.assertIs(flac2m4a.M4A_PROFILE, app.M4A_PROFILE)


@unittest.skipUnless(HAVE_LAME, "ffmpeg with libmp3lame not available")
class TestMp3EndToEnd(unittest.TestCase):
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

    def _run(self, items, **kw):
        kw.setdefault("profile", app.MP3_PROFILE)
        return run_batch(items, self.out, **kw)

    def test_encoder_detection(self):
        cfg = app.detect_ffmpeg_capabilities(app.MP3_PROFILE)
        self.assertTrue(cfg.ffmpeg_available)
        self.assertEqual(cfg.encoder, "libmp3lame")

    def test_plain_file_produces_playable_mp3(self):
        make_flac(self.src / "track.flac", seconds=4)
        make_image(self.src / "cover.jpg")
        done, _ = self._run([self._item(self.src / "track.flac")])
        self.assertEqual(done["successes"], 1, done["failures"])
        out = next(self.out.rglob("*.mp3"))
        info = probe(out)
        audio = next(s for s in info["streams"] if s["codec_type"] == "audio")
        self.assertEqual(audio["codec_name"], "mp3")
        self.assertEqual(audio["sample_rate"], "44100")
        self.assertEqual(len(cover_streams(info)), 1)

    def test_every_source_rate_lands_at_44100(self):
        for name, rate in (("a.flac", 48000), ("b.flac", 96000), ("c.flac", 32000)):
            with self.subTest(source_rate=rate):
                out = self.out / str(rate)
                out.mkdir(parents=True, exist_ok=True)
                make_flac(self.src / name, seconds=2, rate=rate)
                done, _ = run_batch([self._item(self.src / name)], out,
                                    profile=app.MP3_PROFILE)
                self.assertEqual(done["successes"], 1, done["failures"])
                audio = next(s for s in probe(next(out.rglob("*.mp3")))["streams"]
                             if s["codec_type"] == "audio")
                self.assertEqual(audio["sample_rate"], "44100")

    def test_cue_split_writes_tagged_tracks_with_art(self):
        make_image(self.src / "cover.jpg", color="orange")
        make_flac(self.src / "album.flac", seconds=12)
        (self.src / "album.cue").write_text(
            'PERFORMER "Test Artist"\n'
            'TITLE "Test Album"\n'
            'REM DATE 1999\n'
            'FILE "album.flac" WAVE\n'
            "  TRACK 01 AUDIO\n    TITLE \"First\"\n    INDEX 01 00:00:00\n"
            "  TRACK 02 AUDIO\n    TITLE \"Second\"\n    INDEX 01 00:04:00\n"
            "  TRACK 03 AUDIO\n    TITLE \"Third\"\n    INDEX 01 00:08:00\n",
            encoding="utf-8")
        done, _ = self._run([self._item(self.src / "album.flac")])
        self.assertEqual(done["successes"], 3, done["failures"])
        outs = sorted(self.out.rglob("*.mp3"))
        self.assertEqual(len(outs), 3)
        for o in outs:
            with self.subTest(track=o.name):
                self.assertEqual(o.parent, self.out, "track was buried in a subfolder")
                self.assertEqual(len(cover_streams(probe(o))), 1)
        tags = {k.lower(): v for k, v in
                (probe(outs[0]).get("format", {}).get("tags") or {}).items()}
        self.assertEqual(tags.get("album"), "Test Album")
        self.assertEqual(tags.get("artist"), "Test Artist")
        self.assertEqual(tags.get("title"), "First")
        self.assertEqual(tags.get("track"), "1/3")
        self.assertEqual(tags.get("date"), "1999")

    def test_no_m4a_files_are_produced(self):
        make_flac(self.src / "track.flac", seconds=2)
        self._run([self._item(self.src / "track.flac")])
        self.assertEqual(list(self.out.rglob("*.m4a")), [])
        self.assertEqual(len(list(self.out.rglob("*.mp3"))), 1)


if __name__ == "__main__":
    unittest.main()
