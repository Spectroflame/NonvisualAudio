#!/usr/bin/env python3
"""Explicit level B/C recording and comparison; never launched by ordinary pytest."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import sys
import tempfile

import capture_analysis_baseline as baseline
from analysis_pcm_metrics import compare_pcm
from analysis_reference_support import binary_identity, load_object, publish_json_new, run_process, sha256, validate_stored_identity
from analysis_target_worker import capture_matrix


PROVENANCE = baseline.ROOT / "tests/fixtures/analysis_release_provenance.json"
DECODER = baseline.ROOT / "tests/fixtures/analysis_audio/decoder"


def reference_digest(target: str) -> str:
    provenance = load_object(PROVENANCE)
    if provenance.get("schema_version") != 1 or target not in provenance.get("targets", {}):
        raise ValueError("missing historical target provenance")
    for key in ("release", "release_commit", "asset_id", "asset_url", "asset_sha256", "authenticity", "archive_member"):
        if not provenance.get(key):
            raise ValueError("incomplete historical artifact provenance")
    return provenance["targets"][target]["sha256"]


def read_capture(directory: Path) -> dict:
    document = load_object(directory / "capture.json")
    if document.get("schema_version") != 1 or not all(isinstance(document.get(key), dict) for key in ("identity", "environment", "level_b", "level_c")):
        raise ValueError("invalid target reference metadata")
    if "tolerances" in document:
        raise ValueError("tolerances without versioned approval are forbidden; this schema supports none")
    environment = document["environment"]
    if set(environment) != {"architecture", "machine", "numpy", "platform", "python", "python_implementation", "scipy", "soundfile", "system"} or any(not isinstance(value, str) or not value for value in environment.values()):
        raise ValueError("incomplete reference environment")
    identity = document["identity"]
    validate_stored_identity(identity)
    expected_files = {case.filename for case in baseline.corpus_cases()}
    if set(document["level_b"]) != expected_files:
        raise ValueError("incomplete level B coverage")
    from analysis_target_worker import PROJECTS
    required_c = {endpoint + "." + name for name in expected_files for endpoint in ("analyze", "analyze_streaming")}
    required_c.update("project." + name for name in PROJECTS)
    if set(document["level_c"]) != required_c:
        raise ValueError("incomplete level C coverage")
    for name, capture in document["level_c"].items():
        validate_capture(capture, require_audio=True, require_concat=name.startswith("project."))
    fixture_manifest = load_object(DECODER / "manifest.json")
    for fixture_name, entry in document["level_b"].items():
        if not isinstance(entry, dict) or not {"pcm_file", "pcm_sha256", "channels", "frames", "layout", "sample_rate", "exit_code", "fixture_sha256"} <= entry.keys():
            raise ValueError("incomplete PCM metadata")
        name = entry["pcm_file"]
        if not isinstance(name, str) or Path(name).name != name:
            raise ValueError("invalid PCM filename")
        path = directory / name
        if path.is_symlink() or sha256(path) != entry["pcm_sha256"]:
            raise ValueError("reference PCM checksum mismatch")
        if type(entry["channels"]) is not int or entry["channels"] <= 0 or type(entry["frames"]) is not int or entry["frames"] <= 0 or path.stat().st_size != entry["channels"] * entry["frames"] * 4:
            raise ValueError("invalid reference PCM dimensions")
        if type(entry["sample_rate"]) is not int or entry["sample_rate"] <= 0 or not isinstance(entry["layout"], str) or not entry["layout"] or type(entry["exit_code"]) is not int or entry["exit_code"] != 0:
            raise ValueError("invalid successful PCM output metadata")
        if entry["fixture_sha256"] != fixture_manifest["files"][fixture_name]["sha256"]:
            raise ValueError("captured source fixture provenance mismatch")
    return document


def validate_capture(capture, *, require_audio: bool, require_concat: bool = False) -> None:
    if not isinstance(capture, dict) or not {"outcome", "decoder_paths", "processes", "summaries"} <= capture.keys():
        raise ValueError("incomplete production capture")
    outcome = capture["outcome"]
    if not isinstance(outcome, dict) or outcome.get("status") not in {"ok", "error"} or not isinstance(outcome.get("warnings"), list):
        raise ValueError("invalid captured outcome")
    required_outcome = {"status", "warnings", "value" if outcome["status"] == "ok" else "exception"}
    if set(outcome) != required_outcome:
        raise ValueError("incomplete outcome branch")
    for warning in outcome["warnings"]:
        if not isinstance(warning, dict) or set(warning) != {"class", "message"} or not all(isinstance(item, str) for item in warning.values()) or not warning["class"]:
            raise ValueError("invalid captured warning")
    if require_audio:
        if outcome["status"] == "ok":
            from analysis_canonical import deserialize
            from nonvisualaudio.analysis.result import AnalysisResult
            from nonvisualaudio.analysis.project import ProjectResult
            value = outcome.get("value")
            if not isinstance(value, dict) or not isinstance(value.get("report_text"), str) or "metrics" not in value:
                raise ValueError("incomplete captured report/metrics")
            decoded = deserialize(value["metrics"])
            expected_type = ProjectResult if require_concat else AnalysisResult
            if type(decoded) is not expected_type:
                raise ValueError("captured metrics have the wrong result type")
        else:
            error = outcome.get("exception")
            if not isinstance(error, dict) or not {"class", "message", "user_message", "fields"} <= error.keys():
                raise ValueError("incomplete captured user-facing error")
            validate_visible({"user_error": {"type": "dataclass", "class": error["class"], "fields": error["fields"]}})
            from nonvisualaudio.errors import UserFacingError
            rendered = UserFacingError(**error["fields"])
            if error["message"] != str(rendered) or error["user_message"] != rendered.as_message():
                raise ValueError("inconsistent captured user-facing error wording")
        if not isinstance(capture["decoder_paths"], list) or not capture["decoder_paths"] or any(path not in {"libsndfile", "ffmpeg_combined"} for path in capture["decoder_paths"]):
            raise ValueError("missing actual decoder path evidence")
    elif outcome["status"] != "ok" or outcome.get("value") is not None:
        raise ValueError("error workflow did not return normally")
    events = capture["processes"]
    if not isinstance(events, list):
        raise ValueError("invalid process evidence")
    for event in events:
        if not isinstance(event, dict) or set(event) != {"exit_code", "category", "loudness", "concat"} or type(event["exit_code"]) is not int or type(event["loudness"]) is not bool or type(event["concat"]) is not bool:
            raise ValueError("incomplete process evidence")
        if event["category"] != ("success" if event["exit_code"] == 0 else "process_exit"):
            raise ValueError("contradictory process category")
    if require_audio and not any(event["loudness"] for event in events):
        raise ValueError("missing explicit loudness process evidence")
    if require_concat and not any(event["concat"] for event in events):
        raise ValueError("missing concat process evidence")
    if not isinstance(capture["summaries"], list) or any(not isinstance(item, str) or "Summary:" not in item for item in capture["summaries"]):
        raise ValueError("invalid loudness summary evidence")
    if require_audio and not capture["summaries"]:
        raise ValueError("missing loudness summary evidence")


def validate_visible(visible) -> None:
    if not isinstance(visible, dict):
        raise ValueError("missing visible error outcome")
    if set(visible) == {"report", "had_failures"}:
        if not isinstance(visible["report"], str) or not visible["report"].strip() or type(visible["had_failures"]) is not bool:
            raise ValueError("invalid visible report outcome")
        return
    if set(visible) != {"user_error"}:
        raise ValueError("invalid visible outcome branch")
    error = visible["user_error"]
    classes = {"nonvisualaudio.errors." + name for name in (
        "UserFacingError", "AudioDecodeError", "LoudnessMeasurementError", "MissingFFmpegError",
    )}
    if not isinstance(error, dict) or error.get("type") != "dataclass" or error.get("class") not in classes or not isinstance(error.get("fields"), dict) or set(error["fields"]) != {"title", "body", "hint"}:
        raise ValueError("incomplete visible error dataclass")
    if not all(isinstance(value, str) for value in error["fields"].values()) or not error["fields"]["title"] or not error["fields"]["body"]:
        raise ValueError("invalid visible error wording")


def compare_captures(left: Path, right: Path, *, include_errors: bool = True) -> dict:
    a, b = read_capture(left), read_capture(right)
    if a["identity"].get("target") != b["identity"].get("target"):
        raise ValueError("cross-target comparison cannot qualify a candidate")
    failures = baseline._differences(a["environment"], b["environment"], "environment")
    failures.extend(baseline._differences(a["level_c"], b["level_c"], "level_c"))
    if include_errors:
        from analysis_error_cases import NAMES
        errors_a = load_object(left / "errors.json")
        errors_b = load_object(right / "errors.json")
        for errors in (errors_a, errors_b):
            if errors.get("schema_version") != 1 or set(errors.get("cases", {})) != NAMES:
                raise ValueError("incomplete error-reference metadata")
            for capture in errors["cases"].values():
                validate_capture(capture, require_audio=False)
                validate_visible(capture.get("visible"))
                categories = capture.get("internal_exception_categories")
                if not isinstance(categories, list) or any(not isinstance(chain, list) or not chain or any(not isinstance(name, str) or not name for name in chain) for chain in categories):
                    raise ValueError("incomplete user-visible error capture")
        failures.extend(baseline._differences(errors_a, errors_b, "errors"))
    pcm = {}
    for name, entry in a["level_b"].items():
        other = b["level_b"][name]
        failures.extend(baseline._differences(
            {k: v for k, v in entry.items() if k != "pcm_sha256"},
            {k: v for k, v in other.items() if k != "pcm_sha256"}, "level_b." + name,
        ))
        pcm[name] = compare_pcm(
            (left / entry["pcm_file"]).read_bytes(), (right / other["pcm_file"]).read_bytes(),
            channels=entry["channels"], reference_layout=entry["layout"], candidate_layout=other["layout"],
            reference_rate=entry["sample_rate"], candidate_rate=other["sample_rate"],
        )
    return {"pass": not failures and all(item["pass"] for item in pcm.values()),
            "differences": failures, "pcm": pcm}


def worker(binary: Path, target: str, destination: Path, expected_digest: str | None) -> None:
    import os
    if os.getpgrp() != os.getpid():
        raise ValueError("worker requires its own supervised process group")
    import analysis_reference_support as support
    support.SHARE_WORKER_GROUP = True
    identity = binary_identity(binary, target, expected_sha256=expected_digest)
    result = capture_matrix(binary, destination, DECODER)
    if sha256(binary) != identity["sha256"]:
        raise ValueError("binary changed during target capture")
    result["identity"] = identity
    baseline._atomic_write_json(destination / "capture.json", result)


def repeated(binary: Path, target: str, parent: Path, label: str, digest: str | None) -> Path:
    runs = []
    for iteration in range(3):
        destination = parent / f"{label}-{iteration}"
        args = [sys.executable, str(Path(__file__).resolve()), "--worker", "--target", target,
                "--binary", str(binary), "--directory", str(destination)]
        if digest:
            args += ["--expected-sha256", digest]
        result = run_process(args, timeout=180)
        if result.returncode:
            # Worker errors contain only a stable exception class on stderr;
            # full process output is never presented as user-facing error text.
            raise ValueError(f"target worker failed: exit {result.returncode}")
        runs.append(destination)
    if any(not compare_captures(runs[0], run)["pass"] for run in runs[1:]):
        raise ValueError("nondeterministic target repetitions")
    return runs[0]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--record-new-reference", action="store_true")
    mode.add_argument("--record-new-errors", action="store_true")
    mode.add_argument("--compare", action="store_true")
    mode.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--target", required=True)
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--reference-binary", type=Path)
    parser.add_argument("--candidate-binary", type=Path)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--expected-sha256", help=argparse.SUPPRESS)
    parser.add_argument("--self-control", action="store_true")
    parser.add_argument("--report", type=Path, help="write the full diagnostic JSON to a new file")
    args = parser.parse_args()
    stage = "validate arguments and identity"
    try:
        if args.worker:
            if not args.binary:
                raise ValueError("missing worker binary")
            import os
            if os.getpgrp() != os.getpid():
                raise ValueError("worker requires its own supervised process group")
            worker(args.binary, args.target, args.directory, args.expected_sha256)
            return 0
        digest = reference_digest(args.target)
        if not args.reference_binary:
            raise ValueError("an explicit reference binary is required")
        binary_identity(args.reference_binary, args.target, expected_sha256=digest)
        if args.compare:
            if not args.candidate_binary:
                raise ValueError("an explicit candidate binary is required")
            candidate_identity = binary_identity(args.candidate_binary, args.target)
            same = candidate_identity["sha256"] == digest
            if same != args.self_control:
                raise ValueError("self-control must identify exactly the historical binary")
        if args.report and args.report.exists():
            raise ValueError("diagnostic report already exists")
        if args.record_new_reference and args.directory.exists():
            raise ValueError("reference destination exists; overwrite forbidden")
        with tempfile.TemporaryDirectory(prefix="nva-target-") as temporary:
            root = Path(temporary)
            stage = "three historical reference repetitions"
            reference = repeated(args.reference_binary, args.target, root, "reference", digest)
            if args.record_new_errors:
                if not compare_captures(args.directory, reference, include_errors=False)["pass"]:
                    raise ValueError("core reference drift prevents error supplement")
                publish_json_new(args.directory / "errors.json", load_object(reference / "errors.json"))
                print(json.dumps({"recorded_errors_target": args.target, "repetitions": 3, "cases": 5}))
                return 0
            if args.record_new_reference:
                args.directory.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(prefix=".reference-", dir=args.directory.parent) as staging:
                    staged = Path(staging) / "reference"
                    shutil.copytree(reference, staged)
                    if args.directory.exists():
                        raise ValueError("reference destination appeared during recording")
                    staged.rename(args.directory)
                print(json.dumps({"recorded_target": args.target, "repetitions": 3, "level_b_cases": 13, "level_c_cases": 30}))
                return 0
            if not args.candidate_binary:
                raise ValueError("an explicit candidate binary is required")
            if sha256(args.candidate_binary) == digest and not args.self_control:
                raise ValueError("same-binary comparison requires explicit --self-control")
            saved = read_capture(args.directory)
            if saved["identity"].get("sha256") != digest:
                raise ValueError("stored reference identity does not match historical pin")
            drift = compare_captures(args.directory, reference)
            stage = "three candidate repetitions"
            candidate = repeated(args.candidate_binary, args.target, root, "candidate", None)
            comparison = compare_captures(reference, candidate)
            report = {"target": args.target, "self_control": args.self_control,
                      "reference_repetitions": 3, "candidate_repetitions": 3,
                      "drift": drift, "comparison": comparison}
            if args.report:
                publish_json_new(args.report, report)
            print(json.dumps({
                "target": args.target, "self_control": args.self_control,
                "reference_repetitions": 3, "candidate_repetitions": 3,
                "level_b_cases": 13, "level_c_cases": 30, "error_cases": 5,
                "drift_pass": drift["pass"], "comparison_pass": comparison["pass"],
                "environment_differences": sum(item.startswith("environment") for item in drift["differences"] + comparison["differences"]),
                "semantic_differences": len(drift["differences"]) + len(comparison["differences"]),
            }, ensure_ascii=True))
            return 0 if drift["pass"] and comparison["pass"] else 1
    except Exception as exc:
        # No raw exception message: it may carry binary-supplied paths or secrets.
        print(json.dumps({"status": "FAIL", "stage": stage, "category": type(exc).__name__}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
