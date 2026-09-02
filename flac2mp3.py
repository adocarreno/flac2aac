#!/usr/bin/env python3
"""
flac2mp3.py — FLAC to MP3 converter.

Front end for the shared converter in flacconvert.py, identical in workflow to
flac2m4a.py: the same queue, CUE splitting, cover-art embedding, mirrored output
tree, parallel encoding and cancellation.

Differences from the M4A front end:
  * libmp3lame at VBR V0 (~245 kbps average) instead of AAC
  * output is fixed at 16-bit / 44.1 kHz for every source, rather than
    following the source's sample-rate family
  * cover art is written as an ID3v2.3 APIC frame instead of an MP4 atom

Run with:  python3 flac2mp3.py
"""

from flacconvert import MP3_PROFILE, main

if __name__ == "__main__":
    main(MP3_PROFILE)
