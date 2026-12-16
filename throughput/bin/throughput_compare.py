#!/usr/bin/env python3
"""Compare Baseline and TE throughput summaries while checking offered-load fairness."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from leo_throughput.common import atomic_json, load_json  # noqa: E402


class CompareError(RuntimeError):
    pass


def load_summary(path):
    data = load_json(path)
    if not isinstance(data, dict) or data.get("format") != "leo-throughput-summary-v1":
        raise CompareError(f"not a leo throughput summary: {path}")
    return data


def compare(baseline, te, max_cv, max_pair_difference, max_offered_error, require_positive=True):
    baseline_sent = baseline.get("offered_validation", {}).get("actual_sent_mbps")
    te_sent = te.get("offered_validation", {}).get("actual_sent_mbps")
    b_off=baseline.get('offered_validation',{});t_off=te.get('offered_validation',{})
    protocol_aware='udp_flow_count' in b_off and 'udp_flow_count' in t_off
    pure_tcp=protocol_aware and b_off['udp_flow_count']==t_off['udp_flow_count']==0
    b_paired,t_paired=(b_off.get('actual_udp_sent_mbps'),t_off.get('actual_udp_sent_mbps')) if protocol_aware else (baseline_sent,te_sent)
    if b_paired is None or t_paired is None:
        paired = None
    else:
        paired = abs(b_paired-t_paired)/max(b_paired,t_paired,1e-9)*100.0
    offered_errors = [
        baseline.get("offered_validation", {}).get("max_flow_offered_error_percent"),
        te.get("offered_validation", {}).get("max_flow_offered_error_percent"),
    ]
    offered_errors = [v for v in offered_errors if v is not None]
    checks = {
        "baseline_positive": baseline.get("R_mbps", 0) > 0 if require_positive else True,
        "baseline_cv": baseline.get("cv_percent") is not None and baseline.get("cv_percent") <= max_cv,
        "te_cv": te.get("cv_percent") is not None and te.get("cv_percent") <= max_cv,
        "paired_offered": paired is not None and paired <= max_pair_difference,
        "flow_offered_errors": pure_tcp or (bool(offered_errors) and max(offered_errors) <= max_offered_error),
        "offered_validation_complete": baseline.get("offered_validation", {}).get("status") == "passed" and te.get("offered_validation", {}).get("status") == "passed",
    }
    if baseline.get('phase') or te.get('phase'):
        before,after=baseline.get('phase') or {},te.get('phase') or {}
        checks['same_continuous_run']=(baseline.get('run_id')==te.get('run_id') and before.get('name')=='baseline' and after.get('name')=='te' and before.get('end_at',float('inf'))<=after.get('start_at',-float('inf')))
        checks['same_business_demands']={k:v.get('configured_mbps') for k,v in baseline.get('flows',{}).items()}=={k:v.get('configured_mbps') for k,v in te.get('flows',{}).items()}
    valid = all(checks.values())
    improvement = None
    if baseline.get("R_mbps", 0) > 0:
        improvement = (te.get("R_mbps", 0) / baseline["R_mbps"] - 1.0) * 100.0
    return {
        "format": "leo-throughput-comparison-v1",
        "valid": valid,
        "checks": checks,
        "thresholds": {
            "max_cv_percent": max_cv,
            "max_paired_offered_difference_percent": max_pair_difference,
            "max_flow_offered_error_percent": max_offered_error,
        },
        "paired_offered_difference_percent": paired,
        "paired_offered_basis": 'udp' if protocol_aware else 'all-transports',
        "improvement_percent": improvement,
        "baseline": {
            "R_mbps": baseline.get("R_mbps"),
            "intervals_mbps": baseline.get("intervals_mbps"),
            "actual_sent_mbps": baseline_sent,
            "cv_percent": baseline.get("cv_percent"),
            "offered_validation": baseline.get("offered_validation"),
            "receive_coverage": baseline.get("receive_coverage"),
        },
        "te": {
            "R_mbps": te.get("R_mbps"),
            "intervals_mbps": te.get("intervals_mbps"),
            "actual_sent_mbps": te_sent,
            "cv_percent": te.get("cv_percent"),
            "offered_validation": te.get("offered_validation"),
            "receive_coverage": te.get("receive_coverage"),
        },
    }


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--te", required=True)
    parser.add_argument("--output")
    parser.add_argument("--max-cv-percent", type=float, default=5.0)
    parser.add_argument("--max-paired-offered-difference-percent", type=float, default=1.0)
    parser.add_argument("--max-offered-error-percent", type=float, default=2.0)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        result = compare(
            load_summary(args.baseline),
            load_summary(args.te),
            args.max_cv_percent,
            args.max_paired_offered_difference_percent,
            args.max_offered_error_percent,
        )
        if args.output:
            atomic_json(args.output, result)
        print(json.dumps({"valid": result["valid"], "improvement_percent": result["improvement_percent"], "paired_offered_difference_percent": result["paired_offered_difference_percent"]}, separators=(",", ":")))
        return 0 if result["valid"] else 1
    except (CompareError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"throughput_compare: error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
