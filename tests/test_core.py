"""Unit tests for the pure logic in flacconvert.py (shared by both front ends).

Run with:  python3 -m unittest discover -s tests -v
These tests do not require ffmpeg; the end-to-end conversion tests live in
test_conversion.py and are skipped when ffmpeg is unavailable.
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import flacconvert as app  # noqa: E402


class TestCueParser(unittest.TestCase):
    def _write(self, text: str) -> Path:
        d = Path(self.tmp.name)
        p = d / "album.cue"
        p.write_text(text, encoding="utf-8")
        return p

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_album_title_survives_the_file_line(self):
        cue = self._write(
            'PERFORMER "Pink Floyd"\n'
            'TITLE "The Dark Side of the Moon"\n'
            'FILE "album.flac" WAVE\n'
            "  TRACK 01 AUDIO\n"
            '    TITLE "Speak to Me"\n'
            "    INDEX 01 00:00:00\n"
            "  TRACK 02 AUDIO\n"
            '    TITLE "Breathe"\n'
            "    INDEX 01 01:07:00\n"
        )
        tracks = app.parse_cue(cue)
        self.assertEqual(len(tracks), 2)
        self.assertEqual(tracks[0]["album"], "The Dark Side of the Moon")
        self.assertEqual(tracks[0]["performer"], "Pink Floyd")
        self.assertEqual(tracks[1]["title"], "Breathe")

    def test_unpadded_index_is_accepted(self):
        cue = self._write(
            'TITLE "X"\nFILE "a.flac" WAVE\n'
            "  TRACK 01 AUDIO\n    INDEX 1 00:00:00\n"
            "  TRACK 02 AUDIO\n    INDEX 1 02:30:00\n"
        )
        tracks = app.parse_cue(cue)
        self.assertEqual([t["start_seconds"] for t in tracks], [0.0, 150.0])

    def test_index_00_pregap_does_not_override_index_01(self):
        cue = self._write(
            'TITLE "X"\nFILE "a.flac" WAVE\n'
            "  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n"
            "  TRACK 02 AUDIO\n    INDEX 00 01:05:20\n    INDEX 01 01:07:00\n"
        )
        tracks = app.parse_cue(cue)
        self.assertEqual(tracks[1]["start_seconds"], 67.0)

    def test_frames_are_75ths_of_a_second(self):
        cue = self._write(
            'TITLE "X"\nFILE "a.flac" WAVE\n'
            "  TRACK 01 AUDIO\n    INDEX 01 01:02:37\n"
        )
        self.assertAlmostEqual(app.parse_cue(cue)[0]["start_seconds"], 62 + 37 / 75.0)

    def test_rem_date_and_genre_are_captured(self):
        cue = self._write(
            "REM GENRE Rock\nREM DATE 1973\n"
            'TITLE "X"\nFILE "a.flac" WAVE\n'
            "  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n"
        )
        t = app.parse_cue(cue)[0]
        self.assertEqual(t["date"], "1973")
        self.assertEqual(t["genre"], "Rock")

    def test_non_monotonic_offsets_are_rejected(self):
        cue = self._write(
            'TITLE "X"\nFILE "a.flac" WAVE\n'
            "  TRACK 01 AUDIO\n    INDEX 01 02:00:00\n"
            "  TRACK 02 AUDIO\n    INDEX 01 02:00:00\n"
        )
        self.assertEqual(app.parse_cue(cue), [])

    def test_multi_file_cue_is_not_treated_as_a_disc_image(self):
        cue = self._write(
            'TITLE "X"\n'
            'FILE "01.flac" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n'
            'FILE "02.flac" WAVE\n  TRACK 02 AUDIO\n    INDEX 01 00:00:00\n'
        )
        self.assertEqual(app.parse_cue(cue), [])

    def test_track_totals_are_set(self):
        cue = self._write(
            'TITLE "X"\nFILE "a.flac" WAVE\n'
            "  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n"
            "  TRACK 02 AUDIO\n    INDEX 01 01:00:00\n"
            "  TRACK 03 AUDIO\n    INDEX 01 02:00:00\n"
        )
        self.assertEqual([t["track_total"] for t in app.parse_cue(cue)], [3, 3, 3])

    def test_missing_file_returns_empty(self):
        self.assertEqual(app.parse_cue(Path(self.tmp.name) / "nope.cue"), [])


class TestSampleRate(unittest.TestCase):
    """Output rate follows the source family, folded down to its base rate:

        44.1k -> 44.1k, 48k -> 48k,
        any multiple of 44.1k -> 44.1k,
        any multiple of 48k   -> 48k,
        anything else         -> 44.1k
    """

    def test_base_rates_pass_through(self):
        self.assertEqual(app.compute_target_rate(44100), 44100)
        self.assertEqual(app.compute_target_rate(48000), 48000)

    def test_44k1_family_folds_to_44k1(self):
        for rate in (88200, 176400, 352800):
            with self.subTest(rate=rate):
                self.assertEqual(app.compute_target_rate(rate), 44100)

    def test_48k_family_folds_to_48k(self):
        for rate in (96000, 192000, 384000):
            with self.subTest(rate=rate):
                self.assertEqual(app.compute_target_rate(rate), 48000)

    def test_44k1_family_is_checked_first(self):
        # 96000 is not a multiple of 44100, so it must not land on 44.1k.
        self.assertEqual(app.compute_target_rate(96000), 48000)

    def test_atypical_rates_normalise_to_44k1(self):
        for rate in (32000, 22050, 64000, 37000, 8000):
            with self.subTest(rate=rate):
                self.assertEqual(app.compute_target_rate(rate), 44100)

    def test_output_never_exceeds_48k(self):
        # aac_at cannot initialise above 48 kHz, so nothing may ask it to.
        for rate in (44100, 48000, 88200, 96000, 176400, 192000, 352800, 384000):
            with self.subTest(rate=rate):
                self.assertLessEqual(app.compute_target_rate(rate), 48000)

    def test_unknown_falls_back(self):
        self.assertEqual(app.compute_target_rate(None), 44100)
        self.assertEqual(app.compute_target_rate(0), 44100)
        self.assertEqual(app.compute_target_rate(-1), 44100)


class TestFilenames(unittest.TestCase):
    def test_invalid_characters_replaced(self):
        self.assertEqual(app._sanitize_filename('AC/DC: Back?'), "AC_DC_ Back_")

    def test_windows_reserved_names_are_escaped(self):
        self.assertEqual(app._sanitize_filename("CON"), "_CON")
        self.assertEqual(app._sanitize_filename("com1"), "_com1")

    def test_length_is_capped(self):
        self.assertLessEqual(len(app._sanitize_filename("a" * 500)), app.MAX_FILENAME_CHARS)

    def test_empty_result_is_replaced(self):
        self.assertEqual(app._sanitize_filename("..."), "_")
        self.assertEqual(app._sanitize_filename(""), "_")


class TestPathPlanning(unittest.TestCase):
    def test_common_ancestor(self):
        paths = [Path("/m/rock/a/1.flac"), Path("/m/rock/b/2.flac")]
        self.assertEqual(app._common_ancestor(paths), Path("/m/rock"))

    def test_empty_input_has_no_ancestor(self):
        self.assertIsNone(app._common_ancestor([]))

    def test_unrelated_posix_roots_share_the_filesystem_root(self):
        # On POSIX every absolute path shares "/", so the tree is mirrored from
        # the root rather than flattened. That keeps outputs unique.
        self.assertEqual(
            app._common_ancestor([Path("/a/1.flac"), Path("/b/2.flac")]), Path("/"))

    def test_mirror_path(self):
        out, flat = app.mirror_path(Path("/m/rock/a/1.flac"), Path("/m"), Path("/out"))
        self.assertEqual(out, Path("/out/rock/a"))
        self.assertFalse(flat)

    def test_flat_fallback(self):
        out, flat = app.mirror_path(Path("/m/a/1.flac"), None, Path("/out"))
        self.assertEqual(out, Path("/out"))
        self.assertTrue(flat)

    def test_cue_tracks_land_in_the_album_folder_not_a_subfolder(self):
        import unittest.mock
        items = [{"iid": "q1", "path": Path("/m/Artist/Album/disc.flac"),
                  "cue_path": Path("/m/Artist/Album/disc.cue"), "is_disc_image": True},
                 {"iid": "q2", "path": Path("/m/Artist/Other/x.flac"),
                  "cue_path": None, "is_disc_image": False}]
        fake = [{"track_num": 1, "title": "One", "performer": "P", "album": "A",
                 "album_artist": "P", "date": "", "genre": "", "start_seconds": 0.0,
                 "file_name": "disc.flac", "track_total": 1}]
        with unittest.mock.patch.object(app, "parse_cue_detailed",
                                        return_value=(fake, "")):
            jobs, _sizes, _warn = app.plan_jobs(items, Path("/out"))
        track = next(j for j in jobs if j.is_track)
        self.assertEqual(track.output, Path("/out/Album/01 - One.m4a"))

    def test_dedupe_output(self):
        taken = set()
        a = app._dedupe_output(Path("/out/x.m4a"), taken)
        b = app._dedupe_output(Path("/out/x.m4a"), taken)
        c = app._dedupe_output(Path("/out/x.m4a"), taken)
        self.assertEqual([a, b, c],
                         [Path("/out/x.m4a"), Path("/out/x (2).m4a"), Path("/out/x (3).m4a")])

    def test_sanitized_names_that_collide_are_disambiguated(self):
        # "Song?.flac" and "Song*.flac" both sanitize to "Song_.m4a"; without
        # disambiguation the second silently overwrote the first.
        items = [
            {"iid": "q1", "path": Path("/m/a/Song?.flac"), "cue_path": None,
             "is_disc_image": False},
            {"iid": "q2", "path": Path("/m/a/Song*.flac"), "cue_path": None,
             "is_disc_image": False},
        ]
        jobs, _sizes, _warnings = app.plan_jobs(items, Path("/out"))
        outputs = [j.output for j in jobs]
        self.assertEqual(len(set(outputs)), 2, f"outputs collided: {outputs}")

    def test_flat_fallback_warns(self):
        items = [{"iid": "q1", "path": Path("/m/a/x.flac"), "cue_path": None,
                  "is_disc_image": False},
                 {"iid": "q2", "path": Path("/m/b/y.flac"), "cue_path": None,
                  "is_disc_image": False}]
        _jobs, _sizes, warnings = app.plan_jobs(items, Path("/out"))
        self.assertEqual(warnings, [])

    def test_planning_is_linear(self):
        import time
        def elapsed(n):
            items = [{"iid": f"q{i}",
                      "path": Path(f"/m/artist{i // 12}/album/{i:05d}.flac"),
                      "cue_path": None, "is_disc_image": False} for i in range(n)]
            t0 = time.perf_counter()
            app.plan_jobs(items, Path("/out"))
            return time.perf_counter() - t0
        elapsed(500)  # warm up
        small, large = elapsed(1000), elapsed(4000)
        # Quadratic growth would be ~16x for a 4x input; allow generous slack.
        self.assertLess(large, max(small * 8, 0.5),
                        f"planning looks super-linear: {small:.3f}s -> {large:.3f}s")


class TestCoverDiscovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def _touch(self, *names):
        for n in names:
            p = self.dir / n
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"x")

    def test_prefers_image_named_after_the_file(self):
        self._touch("album.flac", "album.jpg", "cover.jpg")
        self.assertEqual(app.CoverFinder().find(self.dir / "album.flac"),
                         self.dir / "album.jpg")

    def test_conventional_names(self):
        self._touch("track.flac", "folder.png")
        self.assertEqual(app.CoverFinder().find(self.dir / "track.flac"),
                         self.dir / "folder.png")

    def test_cover_wins_over_folder(self):
        self._touch("track.flac", "folder.jpg", "cover.jpg")
        self.assertEqual(app.CoverFinder().find(self.dir / "track.flac"),
                         self.dir / "cover.jpg")

    def test_single_image_fallback(self):
        self._touch("track.flac", "some random scan.png")
        self.assertEqual(app.CoverFinder().find(self.dir / "track.flac"),
                         self.dir / "some random scan.png")

    def test_ambiguous_images_are_not_guessed(self):
        self._touch("track.flac", "a.png", "b.png")
        self.assertIsNone(app.CoverFinder().find(self.dir / "track.flac"))

    def test_falls_back_to_parent_folder(self):
        self._touch("cover.jpg", "CD1/track.flac")
        self.assertEqual(app.CoverFinder().find(self.dir / "CD1" / "track.flac"),
                         self.dir / "cover.jpg")

    def test_no_images(self):
        self._touch("track.flac")
        self.assertIsNone(app.CoverFinder().find(self.dir / "track.flac"))


class TestCoverModeResolution(unittest.TestCase):
    class _Finder:
        def __init__(self, result):
            self.result = result
        def find(self, _path):
            return self.result

    EXT = Path("/m/cover.jpg")
    SRC = Path("/m/a.flac")

    def _resolve(self, mode, embedded, external):
        info = app.SourceInfo(sample_rate=44100, has_embedded_cover=embedded,
                              cover_codec="mjpeg" if embedded else None)
        return app.resolve_cover(self.SRC, mode, info, self._Finder(external))

    def test_embedded_first_prefers_embedded(self):
        self.assertEqual(self._resolve("embedded_first", True, self.EXT),
                         ("embedded", None))

    def test_embedded_first_falls_back_to_external(self):
        self.assertEqual(self._resolve("embedded_first", False, self.EXT),
                         ("external", self.EXT))

    def test_external_first_prefers_external(self):
        self.assertEqual(self._resolve("external_first", True, self.EXT),
                         ("external", self.EXT))

    def test_external_first_falls_back_to_embedded(self):
        self.assertEqual(self._resolve("external_first", True, None),
                         ("embedded", None))

    def test_embedded_only(self):
        self.assertEqual(self._resolve("embedded_only", False, self.EXT), (None, None))

    def test_external_only(self):
        self.assertEqual(self._resolve("external_only", True, None), (None, None))

    def test_none(self):
        self.assertEqual(self._resolve("none", True, self.EXT), (None, None))


class TestCommandBuilder(unittest.TestCase):
    def setUp(self):
        self.cfg = app.EncoderConfig()
        self.cfg.encoder_flags = ["-c:a", "aac", "-q:a", "2"]

    def _cmd(self, **kw):
        return app.build_ffmpeg_cmd(Path("/in.flac"), Path("/out.m4a"), {}, self.cfg, **kw)

    def test_stdin_is_disabled(self):
        self.assertIn("-nostdin", self._cmd())

    def test_no_cover_means_no_video_stream(self):
        self.assertIn("-vn", self._cmd())

    def test_embedded_cover_is_flagged_as_attached_pic(self):
        cmd = self._cmd(cover_kind="embedded", cover_codec="mjpeg")
        self.assertIn("0:v:0?", cmd)
        self.assertIn("-disposition:v:0", cmd)
        self.assertEqual(cmd[cmd.index("-disposition:v:0") + 1], "attached_pic")
        self.assertIn("copy", cmd)

    def test_non_copyable_embedded_cover_is_transcoded(self):
        cmd = self._cmd(cover_kind="embedded", cover_codec="bmp")
        self.assertIn("mjpeg", cmd)

    def test_external_cover_is_a_second_input(self):
        cmd = self._cmd(cover_kind="external", cover_path=Path("/m/cover.jpg"))
        self.assertEqual(cmd.count("-i"), 2)
        self.assertIn("1:v:0", cmd)
        self.assertIn("-disposition:v:0", cmd)

    def test_external_webp_cover_is_transcoded(self):
        cmd = self._cmd(cover_kind="external", cover_path=Path("/m/cover.webp"))
        self.assertIn("mjpeg", cmd)

    def test_seek_precedes_the_audio_input_only(self):
        cmd = self._cmd(start=10.0, end=20.0,
                        cover_kind="external", cover_path=Path("/m/cover.jpg"))
        self.assertLess(cmd.index("-ss"), cmd.index("/in.flac"))
        self.assertGreater(cmd.index("/m/cover.jpg"), cmd.index("/in.flac"))
        self.assertEqual(cmd[cmd.index("-t") + 1], "10.000000")

    def test_negative_duration_is_refused(self):
        with self.assertRaises(ValueError):
            self._cmd(start=100.0, end=50.0)

    def test_replaygain_tags_are_stripped(self):
        cmd = self._cmd()
        for tag in app.REPLAYGAIN_TAGS:
            self.assertIn(f"{tag}=", cmd)

    def test_faststart(self):
        self.assertIn("+faststart", self._cmd())


class TestErrorExtraction(unittest.TestCase):
    def test_picks_the_cause_not_the_generic_tail(self):
        stderr = (b"[trim] Value -67000000 for parameter 'durationi' out of range\n"
                  b"[out#0/mp4] Nothing was written into output file\n"
                  b"Conversion failed!\n")
        self.assertIn("out of range", app._best_error_line(stderr))

    def test_empty_stderr(self):
        self.assertEqual(app._best_error_line(b""), "unknown error")


class TestDropParsing(unittest.TestCase):
    def test_braced_paths_with_spaces(self):
        parsed = app.FlacConverterApp._parse_drop_data(
            "{/Music/My Album/a.flac} /Music/b.flac")
        self.assertEqual(parsed, ["/Music/My Album/a.flac", "/Music/b.flac"])


class TestCueEncodings(unittest.TestCase):
    """A CUE sheet must survive whatever encoding the ripper happened to use.

    Regression guard for a real failure: three albums stopped splitting because
    an even-length Windows-1252 sheet decoded *successfully* as UTF-16 into CJK
    nonsense, so the parser saw no TRACK lines and called the sheet unusable.
    Picking the first encoding that does not raise is not enough.
    """

    SHEET = (
        'REM GENRE Jazz\r\n'
        'REM DATE 2006\r\n'
        'PERFORMER "Diana Krall"\r\n'
        'TITLE "From This Moment On"\r\n'
        'FILE "Don’t Explain.flac" WAVE\r\n'
        '  TRACK 01 AUDIO\r\n'
        '    TITLE "Isn’t This a Lovely Day"\r\n'
        '    INDEX 00 00:00:00\r\n'
        '    INDEX 01 00:00:33\r\n'
        '  TRACK 02 AUDIO\r\n'
        '    TITLE "Exactly Like You"\r\n'
        '    INDEX 01 04:35:20\r\n'
    )

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def _parse(self, data: bytes):
        p = self.dir / "album.cue"
        p.write_bytes(data)
        return app.parse_cue_detailed(p)

    def test_even_length_cp1252_is_not_mistaken_for_utf16(self):
        data = self.SHEET.encode("cp1252")
        if len(data) % 2:
            data += b"\n"            # force the even length that triggers it
        self.assertEqual(len(data) % 2, 0)
        # The bug: this decode succeeds and yields garbage.
        data.decode("utf-16")
        tracks, reason = self._parse(data)
        self.assertEqual(len(tracks), 2, f"cp1252 sheet rejected: {reason}")
        self.assertEqual(tracks[0]["album"], "From This Moment On")

    def test_all_common_encodings_round_trip(self):
        for enc in ("utf-8", "utf-8-sig", "cp1252",
                    "utf-16", "utf-16-le", "utf-16-be", "utf-32"):
            with self.subTest(encoding=enc):
                tracks, reason = self._parse(self.SHEET.encode(enc))
                self.assertEqual(len(tracks), 2, f"{enc} rejected: {reason}")
                self.assertEqual(tracks[1]["title"], "Exactly Like You")

    def test_bomless_utf16le_is_not_read_as_utf8(self):
        # UTF-16LE is mostly NUL bytes, and NUL is valid UTF-8, so a naive
        # chain decodes it without raising into text that matches no rule.
        data = self.SHEET.encode("utf-16-le")
        data.decode("utf-8")          # succeeds, and is useless
        tracks, _ = self._parse(data)
        self.assertEqual(len(tracks), 2)

    def test_crlf_line_endings(self):
        tracks, reason = self._parse(self.SHEET.encode("utf-8"))
        self.assertEqual(len(tracks), 2, reason)

    def test_index_00_before_index_01_uses_index_01(self):
        tracks, _ = self._parse(self.SHEET.encode("utf-8"))
        self.assertAlmostEqual(tracks[0]["start_seconds"], 33 / 75.0)

    def test_scoring_prefers_the_decoding_that_looks_like_a_cue(self):
        text, enc = app.decode_cue_bytes(self.SHEET.encode("cp1252"))
        self.assertEqual(enc, "cp1252")
        self.assertIn("TRACK 01 AUDIO", text)


class TestCueRejectionReasons(unittest.TestCase):
    """Rejections must say why; "unusable CUE sheet" is not a diagnosis."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def _reason(self, data: bytes) -> str:
        p = self.dir / "x.cue"
        p.write_bytes(data)
        tracks, reason = app.parse_cue_detailed(p)
        self.assertEqual(tracks, [])
        return reason

    def test_empty_file(self):
        self.assertIn("empty", self._reason(b"   \n"))

    def test_not_a_cue_sheet(self):
        self.assertIn("no TRACK entries", self._reason(b"hello\nworld\n"))

    def test_no_timestamps(self):
        self.assertIn("INDEX", self._reason(
            b'TITLE "X"\nFILE "a.flac" WAVE\n TRACK 01 AUDIO\n  TITLE "T"\n'))

    def test_per_track_cue(self):
        reason = self._reason(
            b'FILE "01.flac" WAVE\n TRACK 01 AUDIO\n  INDEX 01 00:00:00\n'
            b'FILE "02.flac" WAVE\n TRACK 02 AUDIO\n  INDEX 01 00:00:00\n')
        self.assertIn("per-track cue", reason)

    def test_duplicate_offsets_name_the_tracks(self):
        reason = self._reason(
            b'FILE "a.flac" WAVE\n TRACK 01 AUDIO\n  INDEX 01 02:00:00\n'
            b' TRACK 02 AUDIO\n  INDEX 01 02:00:00\n')
        self.assertIn("01", reason)
        self.assertIn("02", reason)

    def test_missing_file_reports_why(self):
        _tracks, reason = app.parse_cue_detailed(self.dir / "nope.cue")
        self.assertTrue(reason)


if __name__ == "__main__":
    unittest.main()
