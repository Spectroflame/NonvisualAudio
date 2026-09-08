#!/usr/bin/env python3
"""Explicit, non-overwriting creation of phase-6a decoder fixtures."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile

import capture_analysis_baseline as baseline
from analysis_reference_support import bind_ffmpeg, gold_identity, sha256


def freeze(destination: Path, binary: Path, target: str) -> None:
    if destination.exists():
        raise ValueError("fixture destination already exists; overwriting is forbidden")
    identity = gold_identity(binary, target)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".freeze-", dir=destination.parent) as temporary:
        stage = Path(temporary) / "fixtures"
        stage.mkdir()
        entries = {}
        codecs = {
            "WAV": "pcm_s16le", "AIFF": "pcm_s16be", "FLAC": "flac", "OGG": "vorbis",
            "MP3": "mp3", "M4A/AAC": "aac", "Opus": "opus", "WMA": "wmav2",
        }
        with bind_ffmpeg(binary, baseline):
            for case in baseline.corpus_cases():
                path = baseline._write_case(stage, case)
                entries[case.filename] = {
                    "sha256": sha256(path), "container": case.format_name,
                    "codec": codecs[case.format_name], "sample_rate": case.sample_rate,
                    "channels": 1 if case.samples.ndim == 1 else case.samples.shape[1],
                    "provenance": (
                        "capture_analysis_baseline.py corpus_cases seed 20260815; "
                        + ("FFmpeg 8.1-tessus" if case.format_name in {"MP3", "M4A/AAC", "Opus", "WMA"}
                           else "soundfile " + baseline.sf.__version__ + " / libsndfile " + baseline.sf.__libsndfile_version__)
                    ),
                }
        if sha256(binary) != identity["sha256"]:
            raise ValueError("fixture encoder changed during freezing")
        baseline._atomic_write_json(stage / "manifest.json", {
            "schema_version": 1, "kind": "decoder-fixtures", "files": entries,
            "encoder_sha256": identity["sha256"], "encoder_identity": identity,
            "encoder_provenance": {
                "archive_url": "https://evermeet.cx/ffmpeg/ffmpeg-8.1.zip",
                "signature_url": "https://evermeet.cx/ffmpeg/ffmpeg-8.1.zip.sig",
                "verified_primary_fingerprint": "20F6EA3E0CFD6B4C53447A73476C4B611A660874",
                "verification_date": "2026-09-08",
            },
        })
        # A new directory is published only after every fixture and manifest is complete.
        # A concurrent destination creation is rejected if it contains any data.
        if destination.exists():
            raise ValueError("fixture destination appeared during freezing")
        stage.rename(destination)
    print(f"PASS: {len(entries)} Decoder-Fixtures eingefroren.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record-new-fixtures", action="store_true", required=True)
    parser.add_argument("--destination", required=True, type=Path)
    parser.add_argument("--ffmpeg-path", required=True, type=Path)
    parser.add_argument("--target", required=True)
    args = parser.parse_args()
    try:
        freeze(args.destination, args.ffmpeg_path, args.target)
    except (OSError, ValueError, RuntimeError) as exc:
        print("FAIL: " + json.dumps(str(exc), ensure_ascii=True))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
