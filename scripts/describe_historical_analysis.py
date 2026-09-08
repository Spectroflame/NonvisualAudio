#!/usr/bin/env python3
"""Describe historical cross-target differences without granting any equivalence."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import capture_analysis_baseline as baseline
from compare_analysis_targets import read_capture
from analysis_pcm_metrics import compare_pcm
from analysis_reference_support import publish_json_new


def describe(left: Path, right: Path) -> dict:
    a, b = read_capture(left), read_capture(right)
    pcm = {}
    reports = []
    outcomes = []
    for name, entry in a["level_b"].items():
        other = b["level_b"][name]
        pcm[name] = compare_pcm(
            (left / entry["pcm_file"]).read_bytes(), (right / other["pcm_file"]).read_bytes(),
            channels=entry["channels"], reference_layout=entry["layout"], candidate_layout=other["layout"],
            reference_rate=entry["sample_rate"], candidate_rate=other["sample_rate"],
        )
    for name, entry in a["level_c"].items():
        other = b["level_c"][name]
        if entry["outcome"] != other["outcome"]:
            outcomes.append(name)
        text_a = entry["outcome"].get("value", {}).get("report_text")
        text_b = other["outcome"].get("value", {}).get("report_text")
        if text_a != text_b:
            reports.append({"case": name, "left_report": text_a, "right_report": text_b})
    return {
        "schema_version": 1, "kind": "historical-diagnosis-not-qualification",
        "left_target": a["identity"]["target"], "right_target": b["identity"]["target"],
        "left_binary_sha256": a["identity"]["sha256"], "right_binary_sha256": b["identity"]["sha256"],
        "pcm": pcm, "differing_outcomes": outcomes, "differing_reports": reports,
        "visible_differences_require_user_decision": bool(reports),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--left", type=Path, required=True)
    parser.add_argument("--right", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output already exists")
    result = describe(args.left, args.right)
    publish_json_new(args.output, result)
    print(json.dumps({
        "kind": result["kind"], "pcm_cases_different": sum(not item["pass"] for item in result["pcm"].values()),
        "outcomes_different": len(result["differing_outcomes"]),
        "reports_different": len(result["differing_reports"]),
        "report_cases": [item["case"] for item in result["differing_reports"]],
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
