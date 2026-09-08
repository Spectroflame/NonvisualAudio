import importlib.util
from pathlib import Path

import numpy as np
import pytest

spec = importlib.util.spec_from_file_location("pcm_metrics", Path(__file__).resolve().parents[1] / "scripts/analysis_pcm_metrics.py")
metrics = importlib.util.module_from_spec(spec)
spec.loader.exec_module(metrics)


def compare(a, b, **kwargs):
    options = dict(channels=2, reference_layout="stereo", candidate_layout="stereo",
                   reference_rate=48000, candidate_rate=48000)
    options.update(kwargs)
    return metrics.compare_pcm(np.asarray(a, dtype="<f4").tobytes(),
                               np.asarray(b, dtype="<f4").tobytes(), **options)


def test_known_dc_offset_and_error_locations():
    result = compare([[1, -1], [1, -1]], [[1, -1], [0, 0]])
    assert result["pass"] is False
    assert result["first_differing_sample"] == 2
    assert result["differing_samples"] == 2
    assert result["metrics"]["max_absolute_error"] == 1
    assert result["metrics"]["rms_error"] == pytest.approx(2 ** -0.5)
    assert result["metrics"]["snr_db"] == pytest.approx(3.010299956639812)
    assert result["metrics"]["dc_error_per_channel"] == [-0.5, 0.5]
    assert result["metrics"]["mono_mean_max_absolute_error"] == 0


def test_negative_zero_remains_a_byte_difference():
    result = compare([[0, 0]], [[0, -0.0]])
    assert not result["pass"]
    assert result["first_differing_sample"] == 1
    assert result["metrics"]["max_absolute_error"] == 0


def test_silence_and_empty_are_explicit():
    result = compare([[0, 0]], [[0, 0]])
    assert result["pass"]
    assert result["metrics"]["snr_db"] == "undefined_both_silent"
    assert result["metrics"]["reference_channel_correlations"] == [[None, None], [None, None]]
    assert compare([], [])["metrics"] is None


@pytest.mark.parametrize("value", [np.nan, np.inf, -np.inf])
def test_nonfinite_pcm_is_rejected(value):
    with pytest.raises(ValueError, match="non-finite"):
        compare([[value, 0]], [[value, 0]])


@pytest.mark.parametrize("change", [{"candidate_layout": "R,L"}, {"candidate_rate": 44100}])
def test_structure_cannot_be_normalized(change):
    assert not compare([[1, -1]], [[1, -1]], **change)["pass"]


def test_frame_count_mismatch_is_a_failure():
    assert not compare([[0, 0]], [[0, 0], [0, 0]])["pass"]


def test_tolerance_without_approval_is_rejected():
    with pytest.raises(ValueError, match="tolerances are disabled"):
        compare([[0, 0]], [[0, 0]], tolerances={"absolute": 1})


def test_channel_exchange_changes_correlation_and_spectral_metrics():
    a = np.array([[1, 0], [-1, 0], [1, 0], [-1, 0]])
    result = compare(a, a[:, ::-1])
    assert not result["pass"]
    assert result["metrics"]["spectrum_magnitude_max_absolute_error"] == 1


def test_correlations_snr_and_spectral_rms_have_known_values():
    a = [[1, -1], [-1, 1], [1, -1], [-1, 1]]
    result = compare(a, a)
    assert np.asarray(result["metrics"]["reference_channel_correlations"]) == pytest.approx(np.array([[1, -1], [-1, 1]]))
    assert result["metrics"]["snr_db"] == "positive_infinity"
    result = compare(np.zeros((4, 2)), a)
    assert result["metrics"]["snr_db"] == "negative_infinity"
    assert result["metrics"]["spectrum_magnitude_rms_error"] == pytest.approx(1 / np.sqrt(3))
