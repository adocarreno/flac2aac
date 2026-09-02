#!/usr/bin/env python3
"""
flac2m4a.py — FLAC to M4A/AAC converter.

Front end for the shared converter in flacconvert.py. Everything except the
output format — the queue, CUE handling, cover art, parallel encoding, the GUI —
is shared with flac2mp3.py, so a fix in one reaches both.

Run with:  python3 flac2m4a.py
"""

from flacconvert import M4A_PROFILE, main

if __name__ == "__main__":
    main(M4A_PROFILE)
