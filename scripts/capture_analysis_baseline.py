#!/usr/bin/env python3
"""Record or verify the immutable analysis reference corpus.

The generated JSON is deliberately verbose. Floats use ``float.hex()``,
arrays retain dtype, shape and memory order, and exceptions retain both their
Python type and user-facing wording. This makes later scipy-removal work fail
loudly if implementation and former in-tree reference drift together.
"""

from __future__ import annotations

import argparse
import copy
import dataclasses
import json
import os
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import numpy as np
import soundfile as sf

from nonvisualaudio import localization
from nonvisualaudio.analysis.dynamics import DynamicsStreamer
from nonvisualaudio.analysis.pipeline import analyze, analyze_streaming
from nonvisualaudio.analysis.project import analyze_project
from nonvisualaudio.analysis.spectrum import (
    PEAK_MIN_SEPARATION_OCTAVES,
    SpectrumStreamer,
)
from nonvisualaudio.analysis.stereo import StereoStreamer
from nonvisualaudio.audio.ffmpeg_runner import find_ffmpeg
from nonvisualaudio.errors import UserFacingError
from nonvisualaudio.localization import t
from nonvisualaudio.reporting.builder import build_report
from nonvisualaudio.reporting.project_report import build_project_report


SCHEMA_VERSION = 1
SEED = 20260815
DEFAULT_BASELINE = ROOT / "tests" / "fixtures" / "analysis_baseline.json"
CHUNK_SIZES = (1, 999, 48000, 65536)
_MAX_REPORTED_DIFFERENCES = 50
TWO_PEAK_LOW_HZ = 600.0
TWO_PEAK_HIGH_HZ = TWO_PEAK_LOW_HZ * 2.0**PEAK_MIN_SEPARATION_OCTAVES


@dataclass(frozen=True)
class CorpusCase:
    """One deterministic audio file and the requirements it covers."""

    case_id: str
    filename: str
    sample_rate: int
    samples: np.ndarray
    format_name: str
    tags: tuple[str, ...]


def _rng(offset: int) -> np.random.Generator:
    return np.random.default_rng(SEED + offset)


def _sine(n_samples: int, sample_rate: int, frequency: float, amplitude: float = 0.5) -> np.ndarray:
    times = np.arange(n_samples, dtype=np.float64) / float(sample_rate)
    return (amplitude * np.sin(2.0 * np.pi * frequency * times)).astype(np.float32)


def _noise(n_samples: int, channels: int, offset: int, scale: float = 0.2) -> np.ndarray:
    shape = n_samples if channels == 1 else (n_samples, channels)
    return (_rng(offset).standard_normal(shape) * scale).astype(np.float32)


def corpus_cases() -> tuple[CorpusCase, ...]:
    """Return the fixed synthetic corpus before container encoding."""
    full_scale = np.where(np.arange(4096) % 2 == 0, 1.0, -1.0).astype(np.float32)
    full_scale_stereo = np.column_stack((full_scale, full_scale))

    antiphase_left = _sine(12000, 48000, 997.0, 0.8)
    antiphase = np.column_stack((antiphase_left, -antiphase_left)).astype(np.float32)

    two_peak = (
        _sine(24000, 48000, TWO_PEAK_LOW_HZ, 0.45)
        + _sine(24000, 48000, TWO_PEAK_HIGH_HZ, 0.45)
        + _noise(24000, 1, 6, 0.01)
    ).astype(np.float32)

    resonance_noise = _noise(24000, 2, 7, 0.03)
    resonance_noise[:, 0] += _sine(24000, 48000, 2400.0, 0.6)

    multichannel = np.column_stack(
        tuple(_sine(10000, 48000, frequency, 0.2) for frequency in (110.0, 220.0, 440.0, 880.0))
    ).astype(np.float32)

    return (
        CorpusCase(
            "wav_silence_2000",
            "wav_silence_2000.wav",
            8000,
            np.zeros(2000, dtype=np.float32),
            "WAV",
            ("mono", "silence", "under_4096", "rate_8000"),
        ),
        CorpusCase(
            "wav_short_sine_4095",
            "wav_short_sine_4095.wav",
            8000,
            _sine(4095, 8000, 440.0),
            "WAV",
            ("mono", "pure_sine", "length_4095", "under_4096", "rate_8000"),
        ),
        CorpusCase(
            "aiff_full_scale_4096",
            "aiff_full_scale_4096.aiff",
            44100,
            full_scale_stereo,
            "AIFF",
            ("stereo", "full_scale_clipping", "length_4096", "rate_44100"),
        ),
        CorpusCase(
            "flac_sine_4097",
            "flac_sine_4097.flac",
            48000,
            _sine(4097, 48000, 1000.0),
            "FLAC",
            ("mono", "pure_sine", "length_4097", "rate_48000"),
        ),
        CorpusCase(
            "ogg_noise_two_windows",
            "ogg_noise_two_windows.ogg",
            96000,
            _noise(8192, 1, 3),
            "OGG",
            ("mono", "noise", "multiple_4096", "rate_96000"),
        ),
        CorpusCase(
            "mp3_uncorrelated_stereo",
            "mp3_uncorrelated_stereo.mp3",
            44100,
            _noise(12000, 2, 4),
            "MP3",
            ("stereo", "uncorrelated_stereo", "rate_44100"),
        ),
        CorpusCase(
            "m4a_antiphase_stereo",
            "m4a_antiphase_stereo.m4a",
            48000,
            antiphase,
            "M4A/AAC",
            ("stereo", "antiphase_stereo", "rate_48000"),
        ),
        CorpusCase(
            "opus_two_peaks",
            "opus_two_peaks.opus",
            48000,
            two_peak,
            "Opus",
            ("mono", "two_peaks_at_minimum_separation", "rate_48000"),
        ),
        CorpusCase(
            "wma_one_channel_resonance",
            "wma_one_channel_resonance.wma",
            48000,
            resonance_noise,
            "WMA",
            ("stereo", "one_channel_resonance", "rate_48000"),
        ),
        CorpusCase(
            "wav_multichannel",
            "wav_multichannel.wav",
            48000,
            multichannel,
            "WAV",
            ("multichannel_gt_2", "pure_sines", "rate_48000"),
        ),
        CorpusCase(
            "wav_dynamics_minus_one",
            "wav_dynamics_minus_one.wav",
            8000,
            _noise(23999, 1, 9),
            "WAV",
            ("mono", "noise", "dynamics_block_minus_one", "rate_8000"),
        ),
        CorpusCase(
            "wav_dynamics_exact",
            "wav_dynamics_exact.wav",
            8000,
            _noise(24000, 1, 10),
            "WAV",
            ("mono", "noise", "dynamics_block_exact", "rate_8000"),
        ),
        CorpusCase(
            "wav_dynamics_plus_one",
            "wav_dynamics_plus_one.wav",
            8000,
            _noise(24001, 1, 11),
            "WAV",
            ("mono", "noise", "dynamics_block_plus_one", "rate_8000"),
        ),
    )


def _run_external(args: Sequence[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
    """Run one deterministic helper process and reject every nonzero exit."""
    completed = subprocess.run(
        list(args),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        stderr = json.dumps(completed.stderr, ensure_ascii=True)[1:-1]
        raise RuntimeError(
            f"external audio helper failed with exit code {completed.returncode}: {stderr[:500]}"
        )
    return completed


def _transcode(path: Path, samples: np.ndarray, sample_rate: int, codec: str) -> None:
    source = path.with_name(f".{path.stem}-source.wav")
    sf.write(str(source), samples, sample_rate, format="WAV", subtype="PCM_16")
    codec_args: dict[str, tuple[str, ...]] = {
        "MP3": ("-c:a", "libmp3lame", "-b:a", "128k"),
        "M4A/AAC": ("-c:a", "aac", "-b:a", "128k"),
        "Opus": ("-c:a", "libopus", "-b:a", "96k"),
        "WMA": ("-c:a", "wmav2", "-b:a", "128k"),
    }
    try:
        _run_external(
            (
                find_ffmpeg(),
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-i",
                str(source),
                "-map_metadata",
                "-1",
                "-vn",
                *codec_args[codec],
                str(path),
            ),
            timeout=60.0,
        )
    finally:
        source.unlink(missing_ok=True)


def _write_case(directory: Path, case: CorpusCase) -> Path:
    path = directory / case.filename
    if case.format_name in {"MP3", "M4A/AAC", "Opus", "WMA"}:
        _transcode(path, case.samples, case.sample_rate, case.format_name)
    else:
        options: dict[str, str] = {
            "WAV": "PCM_16",
            "AIFF": "PCM_16",
            "FLAC": "PCM_16",
            "OGG": "VORBIS",
        }
        sf.write(
            str(path),
            case.samples,
            case.sample_rate,
            format=case.format_name,
            subtype=options[case.format_name],
        )
    return path


def _decoder_path(path: Path) -> str:
    try:
        sf.info(str(path))
    except Exception:
        return "ffmpeg_combined"
    return "libsndfile"


def _class_name(value: object) -> str:
    cls = type(value)
    return f"{cls.__module__}.{cls.__qualname__}"


def serialize(value: Any) -> Any:
    """Convert a result to stable, lossless, JSON-compatible data."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return {"type": "float", "hex": value.hex()}
    if isinstance(value, complex):
        return {
            "type": "complex",
            "real_hex": value.real.hex(),
            "imag_hex": value.imag.hex(),
        }
    if isinstance(value, np.generic):
        return {
            "type": "numpy_scalar",
            "dtype": value.dtype.str,
            "value": serialize(value.item()),
        }
    if isinstance(value, np.ndarray):
        if value.flags.c_contiguous:
            order = "C"
        elif value.flags.f_contiguous:
            order = "F"
        else:
            order = "non_contiguous"
        return {
            "type": "ndarray",
            "dtype": value.dtype.str,
            "shape": list(value.shape),
            "order": order,
            "values": [serialize(item) for item in value.ravel(order="C")],
        }
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            "type": "dataclass",
            "class": _class_name(value),
            "fields": {
                field.name: serialize(getattr(value, field.name))
                for field in dataclasses.fields(value)
            },
        }
    if isinstance(value, tuple):
        return {"type": "tuple", "items": [serialize(item) for item in value]}
    if isinstance(value, list):
        return {"type": "list", "items": [serialize(item) for item in value]}
    if isinstance(value, Mapping):
        return {str(key): serialize(item) for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))}
    raise TypeError(f"unsupported baseline value: {_class_name(value)}")


def _serialize_exception(exc: BaseException) -> dict[str, Any]:
    result: dict[str, Any] = {
        "class": _class_name(exc),
        "message": str(exc),
    }
    if isinstance(exc, UserFacingError):
        result["user_message"] = exc.as_message()
        result["fields"] = serialize(exc)["fields"]
    return result


def capture(call: Callable[[], Any]) -> dict[str, Any]:
    """Capture a return value or exception together with visible warnings."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            value = call()
        except Exception as exc:  # noqa: BLE001 - exceptions are corpus output
            outcome = {"status": "error", "exception": _serialize_exception(exc)}
        else:
            outcome = {"status": "ok", "value": serialize(value)}
    outcome["warnings"] = [
        {"class": _class_name(item.message), "message": str(item.message)}
        for item in caught
    ]
    return outcome


def _single_file_value(path: Path, endpoint: str) -> dict[str, Any]:
    if endpoint == "analyze":
        result = analyze(path)
    elif endpoint == "analyze_streaming":
        result = analyze_streaming(path)
    else:
        raise ValueError(f"unknown analysis endpoint: {endpoint}")
    report = build_report(
        result,
        title=t("report.title.single", filename=result.file_info.filename),
    ).to_text()
    return {"metrics": result, "report_text": report}


def _streamer_value(mono: np.ndarray, stereo: np.ndarray, chunk_size: int) -> dict[str, Any]:
    dynamics = DynamicsStreamer(48000)
    spectrum = SpectrumStreamer(48000)
    stereo_streamer = StereoStreamer(48000)
    feed_lengths: list[int] = []
    for start in range(0, mono.shape[0], chunk_size):
        mono_chunk = mono[start : start + chunk_size]
        stereo_chunk = stereo[start : start + chunk_size]
        feed_lengths.append(mono_chunk.shape[0])
        dynamics.feed(mono_chunk)
        spectrum.feed(mono_chunk)
        stereo_streamer.feed(stereo_chunk)
    raw_psd = (
        spectrum._psd_sum / spectrum._n_segments
        if spectrum._n_segments
        else np.zeros(0, dtype=np.float64)
    )
    return {
        "dynamics": dynamics.finalize(),
        "spectrum": spectrum.finalize(),
        "stereo": stereo_streamer.finalize(),
        "raw_spectrum_psd": raw_psd,
        "raw_spectrum_segment_count": spectrum._n_segments,
        "feed_lengths": feed_lengths,
    }


def _nonfinite_value(values: np.ndarray) -> dict[str, Any]:
    dynamics = DynamicsStreamer(48000)
    spectrum = SpectrumStreamer(48000)
    stereo = StereoStreamer(48000)
    dynamics.feed(values)
    spectrum.feed(values)
    stereo.feed(np.column_stack((values, values)))
    return {
        "dynamics": dynamics.finalize(),
        "spectrum": spectrum.finalize(),
        "stereo": stereo.finalize(),
    }


def _raw_scipy_references() -> dict[str, Any]:
    from scipy import fft as scipy_fft
    from scipy import signal

    segment = (
        _sine(4096, 48000, 440.0, 0.35)
        + _noise(4096, 1, 30, 0.02)
    ).astype(np.float64)
    window = signal.get_window("hann", 4096).astype(np.float64)
    windowed = segment * window
    short = (_sine(4095, 48000, 997.0) + _noise(4095, 1, 31, 0.01)).astype(np.float64)
    freqs, psd = signal.welch(
        short,
        fs=48000,
        window="hann",
        nperseg=short.size,
        noverlap=short.size // 2,
        scaling="density",
        detrend=False,
    )
    plateau = np.array([0.0, 1.0, 3.0, 3.0, 3.0, 1.0, 0.0], dtype=np.float64)
    separated = np.array([0.0, 5.0, 0.0, 4.0, 0.0, 6.0, 0.0], dtype=np.float64)
    plateau_idx, plateau_properties = signal.find_peaks(plateau, height=2.0)
    separated_idx, separated_properties = signal.find_peaks(separated, distance=3)
    return {
        "hann_window": window,
        "windowed_segment": windowed,
        "rfft": scipy_fft.rfft(windowed),
        "welch_short_freqs": freqs,
        "welch_short_psd": psd,
        "find_peaks_plateau_indices": plateau_idx,
        "find_peaks_plateau_properties": plateau_properties,
        "find_peaks_distance_indices": separated_idx,
        "find_peaks_distance_properties": separated_properties,
    }


def _environment() -> dict[str, Any]:
    import scipy

    ffmpeg = _run_external((find_ffmpeg(), "-version"), timeout=15.0)
    return {
        "python": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "numpy": np.__version__,
        "scipy": scipy.__version__,
        "soundfile": sf.__version__,
        "ffmpeg_version_and_build_options": ffmpeg.stdout,
        "platform": platform.platform(),
        "system": platform.system(),
        "machine": platform.machine(),
        "architecture": f"{struct.calcsize('P') * 8}bit",
    }


def _coverage(cases: Sequence[CorpusCase], decoder_paths: set[str]) -> dict[str, Any]:
    tags = {tag for case in cases for tag in case.tags}
    return {
        "formats": sorted({case.format_name for case in cases}),
        "decoder_paths": sorted(decoder_paths),
        "channels": sorted(tag for tag in tags if tag in {"mono", "stereo", "multichannel_gt_2"}),
        "sample_rates": sorted({case.sample_rate for case in cases}),
        "length_boundaries": sorted(tag for tag in tags if tag.startswith("length_") or tag.startswith("dynamics_block_") or tag in {"under_4096", "multiple_4096"}),
        "signal_characteristics": sorted(tag for tag in tags if tag not in {"mono", "stereo", "multichannel_gt_2"} and not tag.startswith("length_") and not tag.startswith("rate_") and not tag.startswith("dynamics_block_") and tag not in {"under_4096", "multiple_4096"}),
        "chunk_sizes": list(CHUNK_SIZES),
        "entrypoints": ["analyze_streaming", "analyze", "analyze_project"],
        "special_inputs": ["empty_file", "missing_file", "empty_buffer", "nan_buffer", "inf_buffer"],
    }


def collect_baseline(*, fixture_directory: Path | None = None) -> dict[str, Any]:
    """Run the complete corpus through production and reference paths."""
    localization.load("en")
    cases = corpus_cases()
    frozen = None
    if fixture_directory is not None:
        from analysis_reference_support import fixture_paths

        frozen = fixture_paths(fixture_directory, [case.filename for case in cases])
    entries: list[dict[str, Any]] = []
    decoder_paths: set[str] = set()

    with tempfile.TemporaryDirectory(prefix="nonvisualaudio-baseline-") as raw_dir:
        directory = Path(raw_dir)
        paths: dict[str, Path] = {}
        for case in cases:
            if frozen is None:
                path = _write_case(directory, case)
            else:
                path = directory / case.filename
                shutil.copyfile(frozen[case.filename], path)
            paths[case.case_id] = path
            decoder = _decoder_path(path)
            decoder_paths.add(decoder)
            endpoint = "analyze" if case.case_id == "wav_dynamics_exact" else "analyze_streaming"
            entries.append(
                {
                    "id": f"file.{case.case_id}",
                    "kind": "single_file",
                    "format": case.format_name,
                    "decoder_path": decoder,
                    "sample_rate": case.sample_rate,
                    "source_shape": list(case.samples.shape),
                    "source_dtype": case.samples.dtype.str,
                    "tags": list(case.tags),
                    "endpoint": endpoint,
                    "capture": capture(lambda path=path, endpoint=endpoint: _single_file_value(path, endpoint)),
                }
            )

        project_paths = [paths["aiff_full_scale_4096"], paths["flac_sine_4097"]]
        entries.append(
            {
                "id": "project.mixed_rate_and_channels",
                "kind": "project",
                "endpoint": "analyze_project",
                "capture": capture(
                    lambda: {
                        "metrics": (project := analyze_project(project_paths, project_name="Baseline Project")),
                        "report_text": build_project_report(project).to_text(),
                    }
                ),
            }
        )

        empty_path = directory / "empty.audio"
        empty_path.touch()
        missing_path = directory / "missing.wav"
        for error_id, path in (("empty_file", empty_path), ("missing_file", missing_path)):
            entries.append(
                {
                    "id": f"error.{error_id}",
                    "kind": "error",
                    "endpoint": "analyze",
                    "capture": capture(lambda path=path: analyze(path)),
                }
            )

    cadence_sample_count = 65537
    cadence_mono = (
        _sine(cadence_sample_count, 48000, 440.0, 0.35)
        + _noise(cadence_sample_count, 1, 40, 0.03)
    ).astype(np.float32)
    cadence_stereo = np.column_stack(
        (cadence_mono, np.roll(cadence_mono, 17))
    ).astype(np.float32)
    for chunk_size in CHUNK_SIZES:
        entries.append(
            {
                "id": f"streamers.chunk_{chunk_size}",
                "kind": "chunk_cadence",
                "chunk_size": chunk_size,
                "capture": capture(
                    lambda chunk_size=chunk_size: _streamer_value(
                        cadence_mono, cadence_stereo, chunk_size
                    )
                ),
            }
        )

    entries.extend(
        (
            {
                "id": "buffer.empty",
                "kind": "special_buffer",
                "capture": capture(
                    lambda: _streamer_value(
                        np.zeros(0, dtype=np.float32),
                        np.zeros((0, 2), dtype=np.float32),
                        1,
                    )
                ),
            },
            {
                "id": "buffer.nan",
                "kind": "special_buffer",
                "capture": capture(
                    lambda: _nonfinite_value(
                        np.array([0.0, np.nan, 0.5], dtype=np.float32)
                    )
                ),
            },
            {
                "id": "buffer.inf",
                "kind": "special_buffer",
                "capture": capture(
                    lambda: _nonfinite_value(
                        np.array([0.0, np.inf, -np.inf], dtype=np.float32)
                    )
                ),
            },
            {
                "id": "scipy.raw_references",
                "kind": "scipy_reference",
                "capture": capture(_raw_scipy_references),
            },
        )
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "environment": _environment(),
        "generator": {
            "seed": SEED,
            "api": "numpy.random.default_rng",
            "bit_generator": _rng(0).bit_generator.__class__.__name__,
            "numpy_version": np.__version__,
        },
        "equality_rules": {
            "report_text": "exact string equality",
            "rounded_metric_fields": "exact equality of float.hex encodings",
            "raw_psd_phase_3_and_4": "np.array_equal",
            "raw_psd_welch_phase_5": "relative error <= 1e-12 and exact rounded output",
            "peak_indices": "exact array equality",
            "errors": "exact exception class and user-facing text",
        },
        "coverage": _coverage(cases, decoder_paths),
        "entries": entries,
    }


def _atomic_write_json(path: Path, document: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(document, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise


def _display(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=True, sort_keys=True)
    return text if len(text) <= 400 else text[:397] + "..."


def _differences(expected: Any, actual: Any, path: str = "baseline") -> list[str]:
    if type(expected) is not type(actual):
        return [f"{path}: Soll {_display(expected)}, Ist {_display(actual)}"]
    if isinstance(expected, dict):
        if _is_welch_psd(path, expected, actual):
            return _relative_ndarray_differences(expected, actual, path, rtol=1e-12)
        differences: list[str] = []
        all_keys = sorted(set(expected) | set(actual))
        for key in all_keys:
            child_path = f"{path}.{key}"
            if key not in expected:
                differences.append(f"{child_path}: Soll <fehlt>, Ist {_display(actual[key])}")
            elif key not in actual:
                differences.append(f"{child_path}: Soll {_display(expected[key])}, Ist <fehlt>")
            else:
                differences.extend(_differences(expected[key], actual[key], child_path))
            if len(differences) >= _MAX_REPORTED_DIFFERENCES:
                break
        return differences
    if isinstance(expected, list):
        differences = []
        if len(expected) != len(actual):
            differences.append(f"{path}.length: Soll {len(expected)}, Ist {len(actual)}")
        for index, (expected_item, actual_item) in enumerate(zip(expected, actual)):
            label = index
            if isinstance(expected_item, dict) and "id" in expected_item:
                label = expected_item["id"]
            differences.extend(
                _differences(expected_item, actual_item, f"{path}[{label}]")
            )
            if len(differences) >= _MAX_REPORTED_DIFFERENCES:
                break
        return differences
    if expected != actual:
        return [f"{path}: Soll {_display(expected)}, Ist {_display(actual)}"]
    return []


def _is_welch_psd(path: str, expected: Mapping[str, Any], actual: Mapping[str, Any]) -> bool:
    return (
        path.endswith("welch_short_psd")
        and expected.get("type") == "ndarray"
        and actual.get("type") == "ndarray"
    )


def _serialized_float(value: Any) -> float | None:
    if not isinstance(value, dict) or value.get("type") != "float":
        return None
    raw = value.get("hex")
    if not isinstance(raw, str):
        return None
    try:
        return float.fromhex(raw)
    except ValueError:
        return None


def _relative_ndarray_differences(
    expected: Mapping[str, Any],
    actual: Mapping[str, Any],
    path: str,
    *,
    rtol: float,
) -> list[str]:
    expected_metadata = {key: value for key, value in expected.items() if key != "values"}
    actual_metadata = {key: value for key, value in actual.items() if key != "values"}
    differences = _differences(expected_metadata, actual_metadata, f"{path}.metadata")
    expected_values = expected.get("values")
    actual_values = actual.get("values")
    if not isinstance(expected_values, list) or not isinstance(actual_values, list):
        return differences + [
            f"{path}.values: Soll {_display(expected_values)}, Ist {_display(actual_values)}"
        ]
    if len(expected_values) != len(actual_values):
        differences.append(
            f"{path}.values.length: Soll {len(expected_values)}, Ist {len(actual_values)}"
        )
    for index, (expected_item, actual_item) in enumerate(zip(expected_values, actual_values)):
        expected_float = _serialized_float(expected_item)
        actual_float = _serialized_float(actual_item)
        equal = False
        if expected_float is not None and actual_float is not None:
            if np.isnan(expected_float) or np.isnan(actual_float):
                equal = np.isnan(expected_float) and np.isnan(actual_float)
            elif np.isinf(expected_float) or np.isinf(actual_float):
                equal = expected_float == actual_float
            elif expected_float == 0.0:
                equal = actual_float == expected_float
            else:
                equal = abs(actual_float - expected_float) / abs(expected_float) <= rtol
        if not equal:
            differences.append(
                f"{path}.values[{index}]: Soll {_display(expected_item)}, Ist {_display(actual_item)}, relative Toleranz {rtol}"
            )
        if len(differences) >= _MAX_REPORTED_DIFFERENCES:
            break
    return differences


def _document_error(document: Any) -> str | None:
    if not isinstance(document, dict):
        return "oberste JSON-Struktur muss ein Objekt sein"
    if document.get("schema_version") != SCHEMA_VERSION:
        return f"schema_version muss {SCHEMA_VERSION} sein"
    if not isinstance(document.get("environment"), dict):
        return "environment muss ein Objekt sein"
    if not isinstance(document.get("entries"), list):
        return "entries muss eine Liste sein"
    return None


def _without_environment(document: Mapping[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(dict(document))
    result.pop("environment", None)
    return result


def record_baseline(
    path: Path = DEFAULT_BASELINE,
    *,
    collector: Callable[[], dict[str, Any]] = collect_baseline,
    output: TextIO = sys.stdout,
) -> int:
    document = collector()
    _atomic_write_json(path, document)
    print(
        f"PASS: {len(document['entries'])} Korpuseinträge atomar aufgezeichnet.",
        file=output,
    )
    return 0


def check_baseline(
    path: Path = DEFAULT_BASELINE,
    *,
    collector: Callable[[], dict[str, Any]] = collect_baseline,
    output: TextIO = sys.stdout,
    strict_environment: bool = False,
    environment_approvals: Path | None = None,
) -> int:
    try:
        with path.open("r", encoding="utf-8") as handle:
            expected = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        safe_error = json.dumps(str(exc), ensure_ascii=True)[1:-1]
        print(f"FAIL: Referenzdatei konnte nicht gelesen werden: {safe_error}", file=output)
        return 2

    validation_error = _document_error(expected)
    if validation_error is not None:
        print(f"FAIL: Referenzdatei ist strukturell ungültig: {validation_error}", file=output)
        return 2

    actual = collector()
    validation_error = _document_error(actual)
    if validation_error is not None:
        print(f"FAIL: Aktuelle Aufzeichnung ist strukturell ungültig: {validation_error}", file=output)
        return 2
    environment_differences = _differences(
        expected.get("environment"), actual.get("environment"), "environment"
    )
    differences = _differences(
        _without_environment(expected), _without_environment(actual)
    )
    unapproved = environment_differences
    if strict_environment:
        from analysis_reference_support import approved_environment

        accepted = approved_environment(
            expected["environment"], actual["environment"], environment_approvals,
        )
        unapproved = _differences(
            {k: v for k, v in expected["environment"].items() if k not in accepted},
            {k: v for k, v in actual["environment"].items() if k not in accepted},
            "environment",
        )
        print(
            f"Umgebungsunterschiede: {len(environment_differences)}; "
            f"nicht genehmigt: {len(unapproved)}. "
            f"Ergebnisabweichungen: {len(differences)}; "
            f"Korpuseinträge: {len(actual['entries'])}.",
            file=output,
        )
    if differences:
        print(
            f"FAIL: {len(differences)} Abweichungen in {len(actual['entries'])} Korpuseinträgen erkannt.",
            file=output,
        )
        for difference in differences[:_MAX_REPORTED_DIFFERENCES]:
            print(f"Abweichung in {difference}", file=output)
        return 1

    if strict_environment and unapproved:
        print("FAIL: Nicht genehmigte Umgebungsabweichung.", file=output)
        for difference in unapproved:
            print(difference, file=output)
        return 1

    print(
        f"PASS: {len(actual['entries'])} Korpuseinträge geprüft; 0 Abweichungen.",
        file=output,
    )
    if environment_differences:
        print(
            f"Hinweis: {len(environment_differences)} Unterschiede zur aufgezeichneten Referenzumgebung; die Analysewerte stimmen dennoch exakt.",
            file=output,
        )
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--record", action="store_true", help="Referenzdatei atomar neu schreiben")
    mode.add_argument("--check", action="store_true", help="aktuellen Code exakt mit der Referenz vergleichen")
    parser.add_argument(
        "--baseline",
        type=Path,
        default=DEFAULT_BASELINE,
        help="abweichender Pfad, hauptsächlich für isolierte Harness-Tests",
    )
    parser.add_argument("--ffmpeg-path", type=Path)
    parser.add_argument("--fixture-directory", type=Path)
    parser.add_argument("--target", choices=("macos-x86_64-rosetta",))
    parser.add_argument("--strict-environment", action="store_true")
    parser.add_argument("--environment-approvals", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        explicit = any((
            args.ffmpeg_path, args.fixture_directory, args.target,
            args.strict_environment, args.environment_approvals,
        ))
        if explicit:
            if args.record:
                raise ValueError("explicit fixture/reference mode cannot record or overwrite the gold corpus")
            if not args.ffmpeg_path or not args.target:
                raise ValueError("explicit reference mode requires FFmpeg path and target")
            if args.environment_approvals and not args.strict_environment:
                raise ValueError("environment approvals require strict mode")
            from analysis_reference_support import bind_ffmpeg, gold_identity, sha256

            identity = gold_identity(args.ffmpeg_path, args.target)
            print("Binarynachweis: " + json.dumps(identity, ensure_ascii=True, sort_keys=True))
            with bind_ffmpeg(args.ffmpeg_path, sys.modules[__name__]):
                result = check_baseline(
                    args.baseline,
                    collector=lambda: collect_baseline(fixture_directory=args.fixture_directory),
                    strict_environment=args.strict_environment,
                    environment_approvals=args.environment_approvals,
                )
            if sha256(args.ffmpeg_path) != identity["sha256"]:
                raise ValueError("FFmpeg changed during the gold check")
            return result
        if args.record:
            return record_baseline(args.baseline)
        return check_baseline(args.baseline)
    except Exception as exc:
        safe_error = json.dumps(str(exc), ensure_ascii=True)[1:-1]
        print(f"FAIL: Baseline-Harness abgebrochen ({_class_name(exc)}): {safe_error}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
