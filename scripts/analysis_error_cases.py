"""Frozen hostile inputs and capture at the application's existing error boundary."""
from __future__ import annotations

from pathlib import Path
import struct
import tempfile

import capture_analysis_baseline as baseline
from analysis_reference_support import load_object, sha256
from analysis_target_worker import capture_c
from nonvisualaudio.cancellation import Cancellation
from nonvisualaudio.ui import analysis_workflow as workflow


DIRECTORY = baseline.ROOT / "tests/fixtures/analysis_audio/errors"
NAMES = {"corrupt.wav", "truncated.wav", "renamed.mp3", "empty.wav", "long_header.wav"}


def record_new() -> None:
    if DIRECTORY.exists():
        raise ValueError("error fixtures already exist")
    source = baseline.ROOT / "tests/fixtures/analysis_audio/decoder/wav_short_sine_4095.wav"
    raw = source.read_bytes()
    # This is the frozen corpus's inspected PCM WAV header, not a general parser.
    if raw[:4] != b"RIFF" or raw[8:16] != b"WAVEfmt " or raw[36:40] != b"data":
        raise ValueError("unexpected source WAV structure")
    altered = bytearray(raw)
    struct.pack_into("<I", altered, 4, 0xFFFFFFF0)
    struct.pack_into("<I", altered, 40, 0xFFFFFFCC)
    files = {
        "corrupt.wav": b"not an audio container\x00\xff",
        "truncated.wav": raw[:44], "renamed.mp3": raw,
        "empty.wav": b"", "long_header.wav": bytes(altered),
    }
    with tempfile.TemporaryDirectory(prefix=".error-fixtures-", dir=DIRECTORY.parent) as temporary:
        stage = Path(temporary) / "errors"
        stage.mkdir()
        entries = {}
        for name, data in files.items():
            path = stage / name
            path.write_bytes(data)
            entries[name] = {"sha256": sha256(path), "bytes": len(data)}
        baseline._atomic_write_json(stage / "manifest.json", {
            "schema_version": 1, "kind": "error-fixtures", "files": entries,
            "source_sha256": sha256(source),
            "provenance": "fixed mutations of the inspected 44-byte PCM WAV header; no encoder invoked",
            "long_header_declared_seconds": 0xFFFFFFCC / 16000,
            "long_header_actual_frames": 4095,
        })
        stage.rename(DIRECTORY)


def paths() -> dict[str, Path]:
    manifest = load_object(DIRECTORY / "manifest.json")
    if manifest.get("schema_version") != 1 or manifest.get("kind") != "error-fixtures" or set(manifest.get("files", {})) != NAMES:
        raise ValueError("invalid error fixture metadata")
    result = {}
    for name, entry in manifest["files"].items():
        path = DIRECTORY / name
        if path.is_symlink() or sha256(path) != entry["sha256"] or path.stat().st_size != entry["bytes"]:
            raise ValueError("error fixture checksum mismatch")
        result[name] = path
    return result


def capture_errors(binary: Path) -> dict:
    entries = {}
    for name, path in paths().items():
        emitted = []
        internal = []
        original = workflow.analyze

        def observe(*args, **kwargs):
            try:
                return original(*args, **kwargs)
            except Exception as exc:
                # Raw exception messages are not user-visible reference data.
                chain = []
                current = exc
                while current is not None:
                    chain.append(type(current).__module__ + "." + type(current).__name__)
                    current = current.__cause__
                internal.append(chain)
                raise

        callbacks = workflow.AnalysisCallbacks(
            on_done=lambda report, failed: emitted.append({"report": report.to_text(), "had_failures": failed}),
            on_error=lambda error: emitted.append({"user_error": baseline.serialize(error)}),
            on_progress=lambda *args: None, confirm_memory=lambda estimate: True,
        )
        workflow.analyze = observe
        try:
            captured = capture_c(binary, lambda: workflow.run_analysis(
                workflow.AnalysisRequest.create([str(path)], None, None), callbacks, Cancellation(),
            ), require_loudness=False)
        finally:
            workflow.analyze = original
        if captured["outcome"]["status"] != "ok" or len(emitted) != 1:
            raise ValueError("error workflow failed to deliver exactly one user-visible outcome")
        captured["visible"] = emitted[0]
        captured["internal_exception_categories"] = internal
        entries[name] = captured
    return {"schema_version": 1, "cases": entries}
