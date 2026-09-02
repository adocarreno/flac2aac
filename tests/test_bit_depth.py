"""Bit depth must be 16-bit at the encoder input, wherever the encoder allows it.

Neither AAC nor MP3 stores a bit depth in the bitstream — both are perceptual
codecs whose frames hold quantized frequency data, not PCM samples. The one
thing that *is* controllable is the PCM format handed to the encoder, and it is
not 16-bit by default: ffmpeg feeds LAME s32p from a 24-bit source unless told
otherwise. These tests measure what ffmpeg actually does rather than trusting
the flag to have been accepted.
"""

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import flacconvert as app  # noqa: E402

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
_FED_RE = re.compile(r"-> ch:\d+ chl:\S+ fmt:(\S+) r:(\d+)Hz")


def encoder_input_format(cmd: list) -> str:
    """Run an ffmpeg command verbosely and report the format the encoder is fed."""
    verbose = list(cmd)
    verbose[verbose.index("-loglevel") + 1] = "verbose"
    result = subprocess.run(verbose, capture_output=True, text=True,
                            stdin=subprocess.DEVNULL)
    matches = _FED_RE.findall(result.stderr)
    return matches[-1][0] if matches else ""


class TestBitDepthWiring(unittest.TestCase):
    """No ffmpeg needed: the detection functions must pin 16-bit where possible."""

    def _cfg(self, detect, encoders):
        cfg = app.EncoderConfig()
        cfg.ffmpeg_available = True
        detect(cfg, encoders)
        return cfg

    def test_mp3_pins_16_bit(self):
        cfg = self._cfg(app._detect_mp3_encoder, "libmp3lame")
        self.assertEqual(cfg.sample_fmt, "s16p")

    def test_aac_at_pins_16_bit(self):
        cfg = self._cfg(app._detect_aac_encoder, "aac_at libfdk_aac aac")
        if cfg.encoder == "aac_at":
            self.assertEqual(cfg.sample_fmt, "s16")

    def test_libfdk_pins_16_bit(self):
        cfg = app.EncoderConfig()
        cfg.ffmpeg_available = True
        app._detect_aac_encoder(cfg, "libfdk_aac aac")
        if cfg.encoder == "libfdk_aac":
            self.assertEqual(cfg.sample_fmt, "s16")

    def test_native_aac_is_left_float_and_says_so(self):
        # The native encoder supports fltp only; -sample_fmt s16 aborts ffmpeg.
        cfg = app.EncoderConfig()
        cfg.ffmpeg_available = True
        app._detect_aac_encoder(cfg, "aac")
        self.assertEqual(cfg.encoder, "aac")
        self.assertIsNone(cfg.sample_fmt)
        self.assertIn("cannot be pinned", cfg.bit_depth_note)

    def test_every_encoder_explains_its_bit_depth(self):
        for detect, encoders in ((app._detect_mp3_encoder, "libmp3lame"),
                                 (app._detect_aac_encoder, "aac_at"),
                                 (app._detect_aac_encoder, "libfdk_aac aac"),
                                 (app._detect_aac_encoder, "aac")):
            with self.subTest(encoders=encoders):
                self.assertTrue(self._cfg(detect, encoders).bit_depth_note)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not available")
class TestBitDepthMeasured(unittest.TestCase):
    """Ask ffmpeg what it actually fed the encoder."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        cls.src24 = d / "s24.flac"
        cls.src16 = d / "s16.flac"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                        "-i", "sine=f=440:r=96000:d=2", "-ac", "2",
                        "-sample_fmt", "s32", "-bits_per_raw_sample", "24",
                        "-c:a", "flac", str(cls.src24)],
                       check=True, stdin=subprocess.DEVNULL)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                        "-i", "sine=f=440:r=44100:d=2", "-ac", "2",
                        "-sample_fmt", "s16", "-c:a", "flac", str(cls.src16)],
                       check=True, stdin=subprocess.DEVNULL)
        cls.out = d / "out"
        cls.out.mkdir()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _run(self, profile, source):
        cfg = app.detect_ffmpeg_capabilities(profile)
        if not cfg.ffmpeg_available:
            self.skipTest(f"no encoder for {profile.key}")
        out = self.out / f"{profile.key}-{source.stem}{profile.extension}"
        cmd = app.build_ffmpeg_cmd(source, out, {}, cfg,
                                   sample_rate=profile.target_rate(96000),
                                   profile=profile)
        return cfg, encoder_input_format(cmd)

    def test_mp3_encoder_is_fed_16_bit(self):
        for src in (self.src24, self.src16):
            with self.subTest(source=src.name):
                _cfg, fed = self._run(app.MP3_PROFILE, src)
                self.assertEqual(fed, "s16p",
                                 f"LAME was fed {fed!r}, not 16-bit")

    def test_m4a_encoder_is_fed_16_bit_when_it_can_be(self):
        cfg, fed = self._run(app.M4A_PROFILE, self.src24)
        if cfg.sample_fmt is None:
            self.assertEqual(cfg.encoder, "aac", "only native aac may stay float")
            self.assertEqual(fed, "fltp")
        else:
            self.assertTrue(fed.startswith("s16"),
                            f"{cfg.encoder} was fed {fed!r}, not 16-bit")

    def test_without_the_flag_lame_would_get_24_bit(self):
        # Guards the reason the flag exists: ffmpeg does not default to 16-bit.
        cmd = ["ffmpeg", "-nostdin", "-y", "-loglevel", "error",
               "-i", str(self.src24), "-map", "0:a:0", "-vn",
               "-c:a", "libmp3lame", "-q:a", "0", "-ar", "44100",
               "-f", "mp3", str(self.out / "unflagged.mp3")]
        if not shutil.which("ffmpeg"):
            self.skipTest("no ffmpeg")
        fed = encoder_input_format(cmd)
        if fed:
            self.assertNotEqual(fed, "s16p",
                                "test premise broken: ffmpeg now defaults to 16-bit")

    def test_mp3_output_is_44100(self):
        cfg = app.detect_ffmpeg_capabilities(app.MP3_PROFILE)
        if not cfg.ffmpeg_available:
            self.skipTest("no libmp3lame")
        out = self.out / "rate.mp3"
        cmd = app.build_ffmpeg_cmd(self.src24, out, {}, cfg, sample_rate=44100,
                                   profile=app.MP3_PROFILE)
        subprocess.run(cmd, check=True, capture_output=True,
                       stdin=subprocess.DEVNULL)
        rate = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=sample_rate", "-of", "csv=p=0", str(out)],
            capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout.strip()
        self.assertEqual(rate, "44100")


if __name__ == "__main__":
    unittest.main()
