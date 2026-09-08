#!/usr/bin/env python3
"""Level A: frozen PCM and result dataclasses, without any FFmpeg execution."""
from __future__ import annotations

import argparse
from dataclasses import fields
import json
from pathlib import Path
import tempfile
import types
from typing import get_args, get_origin, get_type_hints, Union

import numpy as np
import soundfile as sf

import capture_analysis_baseline as baseline
from analysis_reference_support import GOLD_SHA256, GOLD_TARGET, fixture_paths, gold_identity, load_object, run_process, sha256, validate_stored_identity
from nonvisualaudio.analysis import result as result_types
from nonvisualaudio.analysis.project import ProjectResult


DEFAULT = baseline.ROOT / "tests/fixtures/analysis_audio/canonical"
DECODER = baseline.ROOT / "tests/fixtures/analysis_audio/decoder"


def analyze_pcm(samples: np.ndarray, sample_rate: int, chunk_size: int) -> dict:
    dynamics = baseline.DynamicsStreamer(sample_rate)
    spectrum = baseline.SpectrumStreamer(sample_rate)
    stereo = baseline.StereoStreamer(sample_rate)
    for start in range(0, samples.shape[0], chunk_size):
        block = samples[start:start + chunk_size]
        mono = block.mean(axis=1, dtype=np.float32)
        dynamics.feed(mono)
        spectrum.feed(mono)
        if samples.shape[1] == 2:
            stereo.feed(block)
    return {
        "dynamics": dynamics.finalize(), "spectrum": spectrum.finalize(),
        "stereo": stereo.finalize(), "raw_psd_sum": spectrum._psd_sum,
        "raw_segment_count": spectrum._n_segments,
    }


def _matches_type(value, annotation) -> bool:
    origin = get_origin(annotation)
    arguments = get_args(annotation)
    if origin in (Union, types.UnionType):
        return any(_matches_type(value, item) for item in arguments)
    if origin is tuple:
        return isinstance(value, tuple) and len(arguments) == 2 and arguments[1] is Ellipsis and all(_matches_type(item, arguments[0]) for item in value)
    return type(value) is annotation


def deserialize(value):
    """Decode only the fixed dataclass vocabulary; never import a data-supplied name."""
    if not isinstance(value, dict):
        return value
    kind = value.get("type")
    if kind == "float":
        return float.fromhex(value["hex"])
    if kind == "tuple":
        return tuple(deserialize(item) for item in value["items"])
    if kind == "list":
        return [deserialize(item) for item in value["items"]]
    if kind == "dataclass":
        allowed = {
            "nonvisualaudio.analysis.result." + name: getattr(result_types, name)
            for name in ("AnalysisResult", "FileInfo", "LoudnessMetrics", "DynamicsMetrics",
                         "SpectrumMetrics", "StereoMetrics", "SpectralPeak", "BandEnergies")
        }
        allowed["nonvisualaudio.analysis.project.ProjectResult"] = ProjectResult
        cls = allowed.get(value.get("class"))
        if cls is None or set(value["fields"]) != {field.name for field in fields(cls)}:
            raise ValueError("unknown or incomplete frozen report dataclass")
        decoded = {key: deserialize(item) for key, item in value["fields"].items()}
        annotations = get_type_hints(cls)
        if any(not _matches_type(item, annotations[key]) for key, item in decoded.items()):
            raise ValueError("frozen result field has the wrong type")
        return cls(**decoded)
    if kind is not None:
        raise ValueError("unsupported frozen report value")
    return {key: deserialize(item) for key, item in value.items()}


def check(directory: Path = DEFAULT) -> list[str]:
    baseline.localization.load("en")
    manifest = load_object(directory / "manifest.json")
    if manifest.get("schema_version") != 1 or manifest.get("kind") != "canonical-pcm":
        raise ValueError("invalid canonical PCM schema")
    identity = manifest.get("decoder_identity")
    validate_stored_identity(identity)
    if identity["sha256"] != GOLD_SHA256 or identity["target"] != GOLD_TARGET:
        raise ValueError("canonical decoder provenance mismatch")
    source_manifest = load_object(DECODER / "manifest.json")
    expected_names = {case.case_id + ".wav" for case in baseline.corpus_cases()} | {"synthetic_cadence.wav"}
    expected_sources = {case.case_id + ".wav": case.filename for case in baseline.corpus_cases()}
    if not isinstance(manifest.get("files"), list) or {entry.get("filename") for entry in manifest["files"]} != expected_names or len(manifest["files"]) != len(expected_names):
        raise ValueError("incomplete canonical PCM coverage")
    failures = []
    for entry in manifest["files"]:
        name = entry["filename"]
        if Path(name).name != name:
            raise ValueError("invalid canonical filename")
        path = directory / name
        if entry.get("format") != "WAV FLOAT":
            raise ValueError("missing canonical PCM format")
        if name == "synthetic_cadence.wav":
            if entry.get("provenance") != "capture_analysis_baseline cadence, seed 20260815 offset 40":
                raise ValueError("missing synthetic PCM provenance")
        else:
            source = entry.get("source_fixture")
            source_info = source_manifest["files"].get(source)
            if source != expected_sources[name] or not source_info or entry.get("source_sha256") != source_info["sha256"] or entry.get("decoder_sha256") != GOLD_SHA256:
                raise ValueError("missing or contradictory canonical source provenance")
        if path.is_symlink() or sha256(path) != entry["sha256"]:
            raise ValueError("canonical PCM checksum mismatch")
        samples, rate = sf.read(path, dtype="float32", always_2d=True)
        if rate != entry["sample_rate"] or list(samples.shape) != entry["shape"]:
            raise ValueError("canonical PCM shape/rate mismatch")
        required_chunks = {str(chunk) for chunk in baseline.CHUNK_SIZES} if name == "synthetic_cadence.wav" else {"65536"}
        if set(entry["captures"]) != required_chunks:
            raise ValueError("incomplete canonical cadence coverage")
        for chunk, expected in entry["captures"].items():
            actual = baseline.capture(lambda: analyze_pcm(samples, rate, int(chunk)))
            failures.extend(baseline._differences(expected, actual, name + "." + chunk))
    gold = load_object(baseline.DEFAULT_BASELINE)
    # Also retain the original cadence and exceptional-buffer expectations.
    samples, _ = sf.read(directory / "synthetic_cadence.wav", dtype="float32", always_2d=True)
    for entry in gold["entries"]:
        if entry["kind"] == "chunk_cadence":
            actual = baseline.capture(lambda: baseline._streamer_value(samples[:, 0], samples, entry["chunk_size"]))
        elif entry["id"] == "buffer.empty":
            actual = baseline.capture(lambda: baseline._streamer_value(np.zeros(0, dtype=np.float32), np.zeros((0, 2), dtype=np.float32), 1))
        elif entry["id"] == "buffer.nan":
            actual = baseline.capture(lambda: baseline._nonfinite_value(np.array([0, np.nan, .5], dtype=np.float32)))
        elif entry["id"] == "buffer.inf":
            actual = baseline.capture(lambda: baseline._nonfinite_value(np.array([0, np.inf, -np.inf], dtype=np.float32)))
        else:
            continue
        failures.extend(baseline._differences(entry["capture"], actual, entry["id"]))
    # These dataclasses include frozen loudness values. Neither decoder nor
    # measurement entrypoints are called while rendering the real reports.
    for entry in gold["entries"]:
        capture = entry["capture"]
        if entry["kind"] not in {"single_file", "project"} or capture["status"] != "ok":
            continue
        result = deserialize(capture["value"]["metrics"])
        if entry["kind"] == "project":
            report = baseline.build_project_report(result).to_text()
        else:
            report = baseline.build_report(
                result, title=baseline.t("report.title.single", filename=result.file_info.filename),
            ).to_text()
        failures.extend(baseline._differences(capture["value"]["report_text"], report, entry["id"]))
    return failures


def record(directory: Path, binary: Path, target: str) -> None:
    if directory.exists():
        raise ValueError("canonical reference already exists; overwrite forbidden")
    identity = gold_identity(binary, target)
    cases = baseline.corpus_cases()
    inputs = fixture_paths(DECODER, [case.filename for case in cases])
    baseline.localization.load("en")
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".canonical-", dir=directory.parent) as temporary:
        stage = Path(temporary) / "pcm"
        stage.mkdir()
        entries = []
        for case in cases:
            destination = stage / (case.case_id + ".wav")
            result = run_process([
                str(binary), "-hide_banner", "-nostdin", "-v", "error", "-n",
                "-i", str(inputs[case.filename]), "-map", "0:a:0", "-c:a", "pcm_f32le",
                "-f", "wav", str(destination),
            ])
            if result.returncode:
                raise ValueError(f"canonical decoding failed: exit {result.returncode}")
            samples, rate = sf.read(destination, dtype="float32", always_2d=True)
            entries.append({
                "filename": destination.name, "sha256": sha256(destination),
                "sample_rate": rate, "shape": list(samples.shape), "format": "WAV FLOAT",
                "source_fixture": case.filename, "source_sha256": sha256(inputs[case.filename]),
                "decoder_sha256": identity["sha256"],
                "captures": {"65536": baseline.capture(lambda: analyze_pcm(samples, rate, 65536))},
            })
        # The existing cadence gold provides independently frozen strict expectations.
        # Copy the exact synthetic input, not a decoder-dependent approximation.
        mono = (baseline._sine(65537, 48000, 440.0, 0.35)
                + baseline._noise(65537, 1, 40, 0.03)).astype(np.float32)
        samples = np.column_stack((mono, np.roll(mono, 17))).astype(np.float32)
        path = stage / "synthetic_cadence.wav"
        sf.write(path, samples, 48000, subtype="FLOAT")
        entries.append({
            "filename": path.name, "sha256": sha256(path), "sample_rate": 48000,
            "shape": list(samples.shape), "format": "WAV FLOAT",
            "provenance": "capture_analysis_baseline cadence, seed 20260815 offset 40",
            "captures": {str(chunk): baseline.capture(lambda chunk=chunk: analyze_pcm(samples, 48000, chunk))
                         for chunk in baseline.CHUNK_SIZES},
        })
        if sha256(binary) != identity["sha256"]:
            raise ValueError("canonical decoder changed during recording")
        baseline._atomic_write_json(stage / "manifest.json", {
            "schema_version": 1, "kind": "canonical-pcm", "decoder_identity": identity,
            "files": entries,
        })
        if directory.exists():
            raise ValueError("canonical destination appeared during recording")
        stage.rename(directory)
    print(f"PASS: {len(entries)} kanonische PCM-Fixtures aufgezeichnet.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--record-new", action="store_true")
    parser.add_argument("--directory", type=Path, default=DEFAULT)
    parser.add_argument("--ffmpeg-path", type=Path)
    parser.add_argument("--target")
    args = parser.parse_args()
    if args.record_new:
        if not args.ffmpeg_path or not args.target:
            parser.error("recording requires explicit FFmpeg and target")
        record(args.directory, args.ffmpeg_path, args.target)
        return 0
    if args.ffmpeg_path or args.target:
        parser.error("level A checking has no FFmpeg input")
    failures = check(args.directory)
    print(json.dumps({"level": "A", "differences": failures}, ensure_ascii=True))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
