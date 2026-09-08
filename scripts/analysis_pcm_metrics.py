"""Strict PCM comparison and diagnostic metrics, formula schema 1.

No diagnostic number grants a tolerance. Byte inequality always fails.
Inputs are little-endian float32, frames first, and finite. Arithmetic uses
float64; full-signal spectra use an unwindowed rFFT divided by frame count.
"""
from __future__ import annotations

import numpy as np


def _rms(values: np.ndarray, axis=None):
    return np.sqrt(np.mean(values * values, axis=axis))


def _db(value: float) -> float | str:
    return float(20 * np.log10(value)) if value > 0 else "negative_infinity"


def _correlations(values: np.ndarray) -> list[list[float | None]]:
    centered = values - np.mean(values, axis=0)
    norms = np.sqrt(np.sum(centered * centered, axis=0))
    return [
        [float(np.dot(centered[:, i], centered[:, j]) / (norms[i] * norms[j]))
         if norms[i] and norms[j] else None for j in range(values.shape[1])]
        for i in range(values.shape[1])
    ]


def compare_pcm(reference: bytes, candidate: bytes, *, channels: int,
                reference_layout: str, candidate_layout: str,
                reference_rate: int, candidate_rate: int,
                tolerances=None) -> dict:
    if tolerances is not None:
        raise ValueError("PCM tolerances are disabled; versioned user-approved limits are required")
    if type(channels) is not int or channels < 1:
        raise ValueError("invalid PCM channel count")
    if type(reference_rate) is not int or reference_rate <= 0 or type(candidate_rate) is not int or candidate_rate <= 0:
        raise ValueError("invalid sample rate")
    if not reference_layout or not candidate_layout:
        raise ValueError("channel order evidence is required")
    frame_bytes = channels * 4
    if len(reference) % frame_bytes or len(candidate) % frame_bytes:
        raise ValueError("incomplete PCM frame")
    frames = len(reference) // frame_bytes
    candidate_frames = len(candidate) // frame_bytes
    if frames != candidate_frames or reference_layout != candidate_layout or reference_rate != candidate_rate:
        return {
            "schema_version": 1, "pass": False, "reason": "PCM structure mismatch",
            "reference_frames": frames, "candidate_frames": candidate_frames,
            "reference_layout": reference_layout, "candidate_layout": candidate_layout,
            "reference_rate": reference_rate, "candidate_rate": candidate_rate,
        }
    a = np.frombuffer(reference, dtype="<f4").reshape(frames, channels).astype(np.float64)
    b = np.frombuffer(candidate, dtype="<f4").reshape(frames, channels).astype(np.float64)
    if not np.isfinite(a).all() or not np.isfinite(b).all():
        raise ValueError("non-finite PCM is not a valid decoder reference")
    changed = np.frombuffer(reference, dtype="<u4") != np.frombuffer(candidate, dtype="<u4")
    indices = np.flatnonzero(changed)
    result = {
        "schema_version": 1, "pass": reference == candidate, "frames": frames,
        "differing_samples": int(indices.size),
        "first_differing_sample": int(indices[0]) if indices.size else None,
    }
    if not frames:
        return {**result, "metrics": None, "reason": "empty PCM"}
    delta = b - a
    noise = float(_rms(delta))
    signal = float(_rms(a))
    snr = (_db(signal / noise) if noise else
           ("positive_infinity" if signal else "undefined_both_silent"))
    spectrum_a = np.fft.rfft(a, axis=0) / frames
    spectrum_b = np.fft.rfft(b, axis=0) / frames
    spectrum_delta = np.abs(spectrum_b) - np.abs(spectrum_a)
    mono_a, mono_b = a.mean(axis=1), b.mean(axis=1)
    result["metrics"] = {
        "max_absolute_error": float(np.max(np.abs(delta))), "rms_error": noise,
        "snr_db": snr, "dc_error_per_channel": np.mean(delta, axis=0).tolist(),
        "reference_peak_db_per_channel": [_db(float(v)) for v in np.max(np.abs(a), axis=0)],
        "candidate_peak_db_per_channel": [_db(float(v)) for v in np.max(np.abs(b), axis=0)],
        "reference_rms_db_per_channel": [_db(float(v)) for v in _rms(a, axis=0)],
        "candidate_rms_db_per_channel": [_db(float(v)) for v in _rms(b, axis=0)],
        "reference_channel_correlations": _correlations(a),
        "candidate_channel_correlations": _correlations(b),
        "mono_mean_max_absolute_error": float(np.max(np.abs(mono_b - mono_a))),
        "mono_mean_rms_error": float(_rms(mono_b - mono_a)),
        "spectrum_magnitude_max_absolute_error": float(np.max(np.abs(spectrum_delta))),
        "spectrum_magnitude_rms_error": float(_rms(spectrum_delta)),
    }
    return result
