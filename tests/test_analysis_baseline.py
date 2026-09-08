"""Self-tests and coverage guards for the immutable analysis baseline."""

from __future__ import annotations

import copy
import importlib.util
import io
import json
from pathlib import Path
import sys
from types import ModuleType

import numpy as np
import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "capture_analysis_baseline.py"


def _load_harness() -> ModuleType:
    spec = importlib.util.spec_from_file_location("capture_analysis_baseline", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def harness() -> ModuleType:
    return _load_harness()


def test_serializer_preserves_float_and_array_details(harness: ModuleType) -> None:
    source = np.asfortranarray(np.array([[0.1, -0.0], [np.inf, np.nan]], dtype=np.float64))

    encoded = harness.serialize(source)

    assert encoded["dtype"] == "<f8"
    assert encoded["shape"] == [2, 2]
    assert encoded["order"] == "F"
    assert [item["hex"] for item in encoded["values"]] == [
        float(0.1).hex(),
        float(-0.0).hex(),
        float(np.inf).hex(),
        float(np.nan).hex(),
    ]


def test_manifest_covers_every_phase_one_requirement(harness: ModuleType) -> None:
    cases = harness.corpus_cases()
    coverage = harness._coverage(cases, {"libsndfile", "ffmpeg_combined"})

    assert set(coverage["formats"]) >= {
        "WAV", "AIFF", "FLAC", "OGG", "MP3", "M4A/AAC", "Opus", "WMA"
    }
    assert set(coverage["decoder_paths"]) == {"libsndfile", "ffmpeg_combined"}
    assert set(coverage["channels"]) == {"mono", "stereo", "multichannel_gt_2"}
    assert set(coverage["sample_rates"]) >= {8000, 44100, 48000, 96000}
    assert set(coverage["length_boundaries"]) >= {
        "length_4095",
        "length_4096",
        "length_4097",
        "under_4096",
        "multiple_4096",
        "dynamics_block_minus_one",
        "dynamics_block_exact",
        "dynamics_block_plus_one",
    }
    assert set(coverage["signal_characteristics"]) >= {
        "silence",
        "full_scale_clipping",
        "pure_sine",
        "noise",
        "two_peaks_at_minimum_separation",
        "one_channel_resonance",
        "antiphase_stereo",
        "uncorrelated_stereo",
    }
    assert coverage["chunk_sizes"] == [1, 999, 48000, 65536]
    assert coverage["entrypoints"] == [
        "analyze_streaming", "analyze", "analyze_project"
    ]
    assert set(coverage["special_inputs"]) >= {
        "empty_file", "missing_file", "empty_buffer", "nan_buffer", "inf_buffer"
    }


def test_corpus_data_really_has_the_declared_boundaries_and_signals(
    harness: ModuleType,
) -> None:
    cases = {case.case_id: case for case in harness.corpus_cases()}

    assert cases["wav_silence_2000"].samples.shape == (2000,)
    assert not np.any(cases["wav_silence_2000"].samples)
    assert cases["wav_short_sine_4095"].samples.shape == (4095,)
    assert np.any(cases["wav_short_sine_4095"].samples)
    assert cases["aiff_full_scale_4096"].samples.shape == (4096, 2)
    assert np.max(cases["aiff_full_scale_4096"].samples) == 1.0
    assert np.min(cases["aiff_full_scale_4096"].samples) == -1.0
    assert cases["flac_sine_4097"].samples.shape == (4097,)
    assert cases["ogg_noise_two_windows"].samples.shape == (8192,)
    assert cases["wav_multichannel"].samples.shape[1] == 4

    assert cases["wav_dynamics_minus_one"].samples.shape[0] == 3 * 8000 - 1
    assert cases["wav_dynamics_exact"].samples.shape[0] == 3 * 8000
    assert cases["wav_dynamics_plus_one"].samples.shape[0] == 3 * 8000 + 1

    antiphase = cases["m4a_antiphase_stereo"].samples
    assert np.array_equal(antiphase[:, 0], -antiphase[:, 1])
    uncorrelated = cases["mp3_uncorrelated_stereo"].samples
    assert abs(float(np.corrcoef(uncorrelated.T)[0, 1])) < 0.05

    expected_ratio = 2.0**harness.PEAK_MIN_SEPARATION_OCTAVES
    assert harness.TWO_PEAK_HIGH_HZ / harness.TWO_PEAK_LOW_HZ == expected_ratio
    one_channel = cases["wma_one_channel_resonance"].samples
    left_power = abs(np.vdot(one_channel[:, 0], harness._sine(24000, 48000, 2400.0)))
    right_power = abs(np.vdot(one_channel[:, 1], harness._sine(24000, 48000, 2400.0)))
    assert left_power > right_power * 100


def _small_document(harness: ModuleType) -> dict:
    return {
        "schema_version": harness.SCHEMA_VERSION,
        "environment": {"python": "test"},
        "generator": {"seed": harness.SEED},
        "equality_rules": {},
        "coverage": {},
        "entries": [
            {
                "id": "file.mutation_target",
                "capture": {
                    "status": "ok",
                    "value": {"peak_db": {"type": "float", "hex": (-1.0).hex()}},
                    "warnings": [],
                },
            }
        ],
    }


def test_record_is_atomic_and_check_accepts_exact_document(
    harness: ModuleType, tmp_path: Path
) -> None:
    baseline = tmp_path / "baseline.json"
    document = _small_document(harness)
    output = io.StringIO()

    assert harness.record_baseline(
        baseline, collector=lambda: copy.deepcopy(document), output=output
    ) == 0
    assert baseline.exists()
    assert not list(tmp_path.glob(".*.tmp"))

    output = io.StringIO()
    assert harness.check_baseline(
        baseline, collector=lambda: copy.deepcopy(document), output=output
    ) == 0
    assert "1 Korpuseinträge geprüft; 0 Abweichungen" in output.getvalue()


def test_check_reports_intentionally_corrupted_field_in_plain_text(
    harness: ModuleType, tmp_path: Path
) -> None:
    actual = _small_document(harness)
    corrupted = copy.deepcopy(actual)
    corrupted["entries"][0]["capture"]["value"]["peak_db"]["hex"] = (-2.0).hex()
    baseline = tmp_path / "corrupted.json"
    baseline.write_text(json.dumps(corrupted), encoding="utf-8")
    output = io.StringIO()

    exit_code = harness.check_baseline(
        baseline, collector=lambda: copy.deepcopy(actual), output=output
    )

    message = output.getvalue()
    assert exit_code == 1
    assert "file.mutation_target" in message
    assert "peak_db.hex" in message
    assert (-2.0).hex() in message
    assert (-1.0).hex() in message


def test_strict_environment_rejects_drift_and_always_reports_counts(harness, tmp_path):
    expected = _small_document(harness)
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps(expected))
    actual = copy.deepcopy(expected)
    actual["environment"]["python"] = "changed"
    output = io.StringIO()
    assert harness.check_baseline(
        path, collector=lambda: actual, output=output, strict_environment=True,
    ) == 1
    assert "Umgebungsunterschiede: 1; nicht genehmigt: 1" in output.getvalue()
    assert "Ergebnisabweichungen: 0; Korpuseinträge: 1" in output.getvalue()
    output = io.StringIO()
    assert harness.check_baseline(
        path, collector=lambda: expected, output=output, strict_environment=True,
    ) == 0
    assert "Umgebungsunterschiede: 0; nicht genehmigt: 0" in output.getvalue()


def test_platform_approval_never_approves_other_environment_fields(harness, tmp_path):
    expected = _small_document(harness)
    expected["environment"]["platform"] = "old"
    actual = copy.deepcopy(expected)
    actual["environment"]["platform"] = "new"
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps(expected))
    approvals = tmp_path / "approvals.json"
    approvals.write_text(json.dumps({"schema_version": 1, "approvals": [{
        "field": "platform", "expected": "old", "actual": "new",
        "decision": "explicit test decision", "date": "2026-09-08",
    }]}))
    output = io.StringIO()
    assert harness.check_baseline(
        path, collector=lambda: actual, output=output, strict_environment=True,
        environment_approvals=approvals,
    ) == 0
    actual["environment"]["python"] = "different"
    assert harness.check_baseline(
        path, collector=lambda: actual, output=io.StringIO(), strict_environment=True,
        environment_approvals=approvals,
    ) == 1


def test_fixture_mode_never_transcodes_or_replaces_missing_input(harness, monkeypatch, tmp_path):
    import shutil
    source = ROOT / "tests/fixtures/analysis_audio/decoder"
    target = tmp_path / "fixtures"
    shutil.copytree(source, target)
    (target / "m4a_antiphase_stereo.m4a").unlink()

    def forbidden(*args, **kwargs):
        pytest.fail("fixture mode must not call the encoder or resolve FFmpeg")

    monkeypatch.setattr(harness, "_transcode", forbidden)
    monkeypatch.setattr(harness, "find_ffmpeg", forbidden)
    with pytest.raises(ValueError, match="fixture missing"):
        harness.collect_baseline(fixture_directory=target)


@pytest.mark.parametrize("args", [
    ["--record", "--fixture-directory", "fixtures"],
    ["--check", "--strict-environment"],
    ["--check", "--ffmpeg-path", "/missing"],
])
def test_explicit_mode_rejects_incomplete_or_recording_requests(harness, args):
    assert harness.main(args) == 2


def test_check_applies_relative_tolerance_only_to_raw_welch_psd(
    harness: ModuleType, tmp_path: Path
) -> None:
    actual = _small_document(harness)
    actual["entries"][0]["capture"]["value"] = {
        "welch_short_psd": harness.serialize(np.array([1.0, 2.0], dtype=np.float64)),
        "rounded_metric": {"type": "float", "hex": (3.0).hex()},
    }
    within = copy.deepcopy(actual)
    within["entries"][0]["capture"]["value"]["welch_short_psd"]["values"][0][
        "hex"
    ] = (1.0 + 5e-13).hex()
    baseline = tmp_path / "welch-within.json"
    baseline.write_text(json.dumps(within), encoding="utf-8")
    output = io.StringIO()
    assert harness.check_baseline(
        baseline, collector=lambda: copy.deepcopy(actual), output=output
    ) == 0

    outside = copy.deepcopy(actual)
    outside["entries"][0]["capture"]["value"]["welch_short_psd"]["values"][0][
        "hex"
    ] = (1.0 + 2e-12).hex()
    baseline = tmp_path / "welch-outside.json"
    baseline.write_text(json.dumps(outside), encoding="utf-8")
    output = io.StringIO()
    assert harness.check_baseline(
        baseline, collector=lambda: copy.deepcopy(actual), output=output
    ) == 1
    assert "relative Toleranz 1e-12" in output.getvalue()


def test_check_rejects_valid_json_with_wrong_top_level_shape(
    harness: ModuleType, tmp_path: Path
) -> None:
    baseline = tmp_path / "list.json"
    baseline.write_text("[]", encoding="utf-8")
    output = io.StringIO()

    exit_code = harness.check_baseline(
        baseline, collector=lambda: _small_document(harness), output=output
    )

    assert exit_code == 2
    assert "oberste JSON-Struktur muss ein Objekt sein" in output.getvalue()


def test_committed_baseline_matches_current_code(harness: ModuleType) -> None:
    pytest.importorskip(
        "scipy", reason="the immutable corpus includes pinned scipy references"
    )
    if not harness.DEFAULT_BASELINE.exists():
        pytest.fail("analysis baseline is missing; run capture_analysis_baseline.py --record")
    output = io.StringIO()

    exit_code = harness.check_baseline(output=output)

    assert exit_code == 0, output.getvalue()


def test_committed_baseline_contains_reports_metrics_errors_and_invariant_chunks(
    harness: ModuleType,
) -> None:
    document = json.loads(harness.DEFAULT_BASELINE.read_text(encoding="utf-8"))
    entries = {entry["id"]: entry for entry in document["entries"]}

    assert set(document["coverage"]["formats"]) >= {
        "WAV", "AIFF", "FLAC", "OGG", "MP3", "M4A/AAC", "Opus", "WMA"
    }
    assert set(document["coverage"]["decoder_paths"]) == {
        "libsndfile", "ffmpeg_combined"
    }
    assert entries["file.wav_short_sine_4095"]["capture"]["status"] == "ok"
    assert entries["file.wav_silence_2000"]["capture"]["status"] == "error"

    for entry in entries.values():
        capture = entry["capture"]
        if entry["kind"] in {"single_file", "project"} and capture["status"] == "ok":
            value = capture["value"]
            assert value["report_text"].endswith("\n")
            assert value["metrics"]["type"] == "dataclass"
        if entry["kind"] == "error":
            assert capture["status"] == "error"
            assert capture["exception"]["class"]
            assert capture["exception"].get("user_message")

    cadence_captures = [
        entries[f"streamers.chunk_{chunk_size}"]["capture"]
        for chunk_size in harness.CHUNK_SIZES
    ]
    cadence_values = []
    for capture in cadence_captures:
        value = copy.deepcopy(capture["value"])
        value.pop("feed_lengths")
        cadence_values.append(value)
    assert all(value == cadence_values[0] for value in cadence_values[1:])

    for chunk_size in harness.CHUNK_SIZES:
        encoded = entries[f"streamers.chunk_{chunk_size}"]["capture"]["value"]
        feed_lengths = encoded["feed_lengths"]["items"]
        assert max(feed_lengths) == chunk_size

    def metric_float(entry_id: str, group: str, field: str) -> float:
        encoded = entries[entry_id]["capture"]["value"]["metrics"]
        value = encoded["fields"][group]["fields"][field]
        return float.fromhex(value["hex"])

    assert abs(metric_float("file.mp3_uncorrelated_stereo", "stereo", "mean_correlation")) < 0.1
    assert metric_float("file.m4a_antiphase_stereo", "stereo", "mean_correlation") <= -0.99

    def peak_frequencies(entry_id: str) -> list[float]:
        encoded = entries[entry_id]["capture"]["value"]["metrics"]
        peak_items = encoded["fields"]["spectrum"]["fields"]["peaks"]["items"]
        return [float.fromhex(item["fields"]["frequency_hz"]["hex"]) for item in peak_items]

    opus_peaks = peak_frequencies("file.opus_two_peaks")
    assert any(abs(value - harness.TWO_PEAK_LOW_HZ) < 25.0 for value in opus_peaks)
    assert any(abs(value - harness.TWO_PEAK_HIGH_HZ) < 25.0 for value in opus_peaks)
    assert any(
        abs(value - 2400.0) < 25.0
        for value in peak_frequencies("file.wma_one_channel_resonance")
    )
