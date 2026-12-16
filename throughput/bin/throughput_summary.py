#!/usr/bin/env python3
"""Align per-flow one-second evidence and compute network-wide mean throughput.

For every selected one-second window k, the script sums the actual receive rate
r_s[k] of every business flow s.  It then reports the exact time expectation
R = (1/K) * sum_k sum_s r_s[k], after discarding the configured warmup windows.
"""

import argparse
import json
import os
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from leo_throughput.common import (  # noqa: E402
    FORMAT_VERSION,
    add_redis_arguments,
    atomic_json,
    infer_address_family,
    load_json,
    sanitize_run_id,
)
from leo_throughput.redis_client import RedisError, safe_redis_url, write_json  # noqa: E402
from leo_throughput.endpoints import demand_rate_kbps

sys.path.insert(0, str(Path(__file__).resolve().parent))
from iperf3_wrap import normalize_iperf  # noqa: E402


class SummaryError(RuntimeError):
    pass


def is_iperf_json(data):
    return isinstance(data, dict) and isinstance(data.get("intervals"), list) and isinstance(data.get("start"), dict) and "test_start" in data.get("start", {})


def window_rate_mbps(window):
    if window.get("mbps") is not None:
        return float(window["mbps"])
    seconds = float(window.get("seconds") or (float(window["end"]) - float(window["start"])))
    if seconds <= 0:
        raise SummaryError("evidence contains a non-positive window length")
    return float(window.get("bytes", 0)) * 8.0 / seconds / 1_000_000.0


def normalize_unified(data):
    windows = data.get("windows")
    if not isinstance(windows, list) or not windows:
        raise SummaryError("unified evidence has no windows")
    normalized = []
    for index, item in enumerate(windows):
        try:
            start = float(item["start"])
            end = float(item["end"])
            seconds = float(item.get("seconds") or end - start)
            byte_count = int(round(float(item.get("bytes", 0))))
            rate = window_rate_mbps({**item, "seconds": seconds})
            normalized.append({
                "index": int(item.get("index", index)),
                "start": start,
                "end": end,
                "seconds": seconds,
                "bytes": byte_count,
                "mbps": rate,
                "packets": item.get("packets"),
                "omitted": bool(item.get("omitted", False)),
            })
        except (KeyError, TypeError, ValueError) as exc:
            raise SummaryError(f"invalid unified evidence window {index}") from exc
    normalized.sort(key=lambda item: item["start"])
    return normalized


def normalize_legacy(data):
    start = data.get("start_at")
    if start is None:
        raise SummaryError("legacy evidence has no start_at")
    if isinstance(data.get("bytes_per_second"), list):
        rates = [float(v) * 8.0 / 1_000_000.0 for v in data["bytes_per_second"]]
    elif isinstance(data.get("intervals_mbps"), list):
        rates = [float(v) for v in data["intervals_mbps"]]
    else:
        raise SummaryError("legacy evidence has neither bytes_per_second nor intervals_mbps")
    windows = []
    for index, rate in enumerate(rates):
        byte_count = rate * 1_000_000.0 / 8.0
        windows.append({
            "index": index,
            "start": float(start) + index,
            "end": float(start) + index + 1,
            "seconds": 1.0,
            "bytes": int(round(byte_count)),
            "mbps": rate,
            "packets": data.get("packets", [None] * len(rates))[index] if isinstance(data.get("packets"), list) else None,
            "omitted": False,
        })
    return windows


def infer_flow_from_name(path, demand_ids=()):
    stem = Path(path).name
    if stem.endswith(".json"):
        stem = stem[:-5]
    for flow in sorted((str(f) for f in demand_ids), key=len, reverse=True):
        if stem == flow or stem.startswith(flow + ".") or stem.startswith(flow + "-") or stem.startswith(flow + "_"):
            return flow
    lowered = stem.lower()
    for suffix in (".tx", "-tx", "_tx", ".rx", "-rx", "_rx", ".client", "-client", "_client", ".server", "-server", "_server"):
        if lowered.endswith(suffix):
            return stem[:-len(suffix)]
    return None


def infer_role_from_name(path):
    lowered = Path(path).name.lower()
    if any(token in lowered for token in (".tx.", "-tx.", "_tx.", ".client.", "-client.", "_client.")) or lowered.endswith((".tx.json", "-tx.json", "_tx.json", ".client.json", "-client.json", "_client.json")):
        return "tx"
    if any(token in lowered for token in (".rx.", "-rx.", "_rx.", ".server.", "-server.", "_server.", ".iface.", "-iface.", "_iface.")) or lowered.endswith((".rx.json", "-rx.json", "_rx.json", ".server.json", "-server.json", "_server.json", ".iface.json", "-iface.json", "_iface.json")):
        return "rx"
    return None


def load_evidence_file(path, demand_ids=(), forced_flow=None, forced_role=None):
    path = Path(path)
    try:
        raw = load_json(path)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None

    flow = forced_flow or raw.get("flow_id") or infer_flow_from_name(path, demand_ids)
    role = forced_role or raw.get("measurement_role") or infer_role_from_name(path)
    measurement_type = raw.get("measurement_type")
    if raw.get("format") == FORMAT_VERSION:
        try:
            windows = normalize_unified(raw)
        except SummaryError:
            return None
    elif is_iperf_json(raw):
        if role not in ("tx", "rx"):
            # Import-time inference is reliable because iperf streams carry a
            # sender boolean.  normalize_iperf performs that inference itself.
            role = forced_role
        try:
            normalized = normalize_iperf(raw, flow_id=flow, role=role, source_path=path)
            role = normalized["measurement_role"]
            windows = normalize_unified(normalized)
            measurement_type = "iperf3"
        except (ValueError, SummaryError):
            return None
    elif isinstance(raw.get("bytes_per_second"), list) or isinstance(raw.get("intervals_mbps"), list):
        try:
            windows = normalize_legacy(raw)
            measurement_type = measurement_type or "legacy-probe"
        except (SummaryError, TypeError, ValueError):
            return None
    else:
        return None

    if not flow or role not in ("tx", "rx"):
        return None
    return {
        "flow_id": str(flow),
        "role": role,
        "path": str(path),
        "windows": windows,
        "measurement_type": measurement_type or "unknown",
        "run_id": raw.get("run_id"),
        "node": raw.get("node"),
        "raw": raw,
    }


def parse_mapping(value):
    if "=" not in value:
        raise argparse.ArgumentTypeError("mapping must have the form FLOW=PATH")
    flow, path = value.split("=", 1)
    if not flow or not path:
        raise argparse.ArgumentTypeError("mapping must have nonempty FLOW and PATH")
    return flow, Path(path)


def load_demands(path):
    if not path:
        return []
    raw = load_json(path)
    if isinstance(raw, dict) and isinstance(raw.get("demands"), list):
        raw = raw["demands"]
    if not isinstance(raw, list):
        raise SummaryError("demands must be a JSON list or an object containing a demands list")
    demands = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict) or not item.get("id"):
            raise SummaryError(f"demand {index} has no id")
        demand = dict(item)
        demand["id"] = str(demand["id"])
        demands.append(demand)
    return demands


def configured_mbps(demand):
    try:
        return demand_rate_kbps(demand)/1000.0
    except ValueError:
        return None


def collect_evidence(args, demands, warnings=None):
    demand_ids = [d["id"] for d in demands]
    evidence = {}
    explicit = []
    for role, values in (("tx", args.tx or []), ("rx", args.rx or [])):
        for flow, path in values:
            explicit.append((flow, role, path))
    for demand in demands:
        for role, key in (("tx", "tx_result"), ("rx", "rx_result")):
            if demand.get(key):
                explicit.append((demand["id"], role, Path(demand[key])))
    for flow, role, path in explicit:
        item = load_evidence_file(path, demand_ids, forced_flow=flow, forced_role=role)
        if item is None:
            if warnings is not None:
                warnings.append({'flow_id':flow,'role':role,'warning':'explicit evidence unavailable','path':str(path)})
            continue
        key = (item["flow_id"], role)
        if key in evidence:
            raise SummaryError(f"duplicate {role} evidence for {item['flow_id']}")
        evidence[key] = item

    for directory in args.evidence_dir or []:
        root = Path(directory)
        if not root.is_dir():
            raise SummaryError(f"evidence directory does not exist: {root}")
        for path in sorted(root.rglob("*.json")):
            item = load_evidence_file(path, demand_ids)
            if item is None:
                continue
            key = (item["flow_id"], item["role"])
            if key in evidence and evidence[key]["path"] != item["path"]:
                raise SummaryError(f"duplicate {item['role']} evidence for {item['flow_id']}: {evidence[key]['path']} and {item['path']}")
            evidence[key] = item
    if not evidence and not demands:
        raise SummaryError("no throughput evidence found")
    return evidence


def ordered_flows(demands, evidence, allow_extra=False):
    demand_ids = [d["id"] for d in demands]
    evidence_ids = sorted({flow for flow, _role in evidence})
    if demands:
        extra = [flow for flow in evidence_ids if flow not in demand_ids]
        if extra and not allow_extra:
            raise SummaryError("evidence contains flows absent from demands: " + ",".join(extra) + " (use --allow-extra-flows if intentional)")
        return demand_ids
    return evidence_ids


def require_window_lengths(evidence):
    warnings = []
    for key, item in evidence.items():
        for window in item["windows"]:
            if not 0.75 <= window["seconds"] <= 1.25:
                warnings.append({"flow_id": key[0], "role": key[1], "index": window["index"], "seconds": window["seconds"], "warning": "nominal window differs from one second"})
    return warnings


def align_rx_series(rx_evidence, warmup, duration, min_overlap):
    if warmup < 0 or duration < 1:
        raise SummaryError("warmup must be nonnegative and duration must be positive")
    post = {}
    for flow, item in rx_evidence.items():
        if len(item["windows"]) < warmup + 1:
            raise SummaryError(f"{flow}: rx evidence does not extend beyond warmup")
        post[flow] = item["windows"][warmup:]
    base_origin = max(windows[0]["start"] for windows in post.values())
    shifts = {}
    selected = {}
    residuals = {}
    for flow, windows in post.items():
        shift = int(round(base_origin - windows[0]["start"]))
        shifts[flow] = shift
        if shift < 0 or len(windows) < shift + duration:
            raise SummaryError(f"{flow}: rx evidence lacks {duration} aligned windows after warmup")
        chosen = windows[shift:shift + duration]
        selected[flow] = chosen
        residuals[flow] = max(abs(chosen[k]["start"] - (base_origin + k)) for k in range(duration))

    aligned = []
    minimum_overlap = 1.0
    maximum_skew = 0.0
    for k in range(duration):
        starts = [selected[flow][k]["start"] for flow in selected]
        ends = [selected[flow][k]["end"] for flow in selected]
        overlap = max(0.0, min(ends) - max(starts))
        minimum_overlap = min(minimum_overlap, overlap)
        maximum_skew = max(maximum_skew, max(starts) - min(starts))
        if overlap < min_overlap:
            raise SummaryError(f"aligned window {k} overlap is only {overlap:.3f}s; evidence cannot be honestly aligned")
        aligned.append({
            "index": k,
            "reference_start": base_origin + k,
            "reference_end": base_origin + k + 1,
            "observed_start_min": min(starts),
            "observed_start_max": max(starts),
            "observed_end_min": min(ends),
            "observed_end_max": max(ends),
            "overlap_seconds": overlap,
        })
    return selected, {
        "base_origin": base_origin,
        "integer_shifts_seconds": shifts,
        "max_residual_offset_seconds": max(residuals.values()) if residuals else 0.0,
        "max_window_start_spread_seconds": maximum_skew,
        "minimum_overlap_seconds": minimum_overlap,
    }


def align_optional_series(windows, warmup, duration, base_origin):
    post = windows[warmup:]
    if not post:
        raise SummaryError("evidence does not extend beyond warmup")
    shift = int(round(base_origin - post[0]["start"]))
    if shift < 0 or len(post) < shift + duration:
        raise SummaryError("optional evidence lacks aligned windows")
    return post[shift:shift + duration], shift


def mean(values):
    return sum(values) / len(values) if values else None


def phase_window(args):
    if not getattr(args,'phase',None):
        return None
    plan=load_json(args.phase_plan)
    clock=plan.get('clock') or {}; phases=clock.get('phases') or {}
    if not phases or plan.get('run_id')!=clock.get('run_id'):
        raise SummaryError('Missing continuous measurement schedule')
    if args.run_id and args.run_id!=clock['run_id']:
        raise SummaryError('Phase run ID mismatch')
    args.run_id=clock['run_id']
    if args.phase=='baseline':
        start,end=phases['baseline_start_at'],phases['baseline_end_at']
    else:
        te=plan.get('te_window') or {}
        if te.get('run_id')!=args.run_id:
            raise SummaryError('TE measurement was not marked')
        start,end=te['start_at'],te['end_at']
        if start<phases['baseline_end_at'] or end>clock['end_at']:
            raise SummaryError('TE window lies outside the continuous run')
    duration=int(round(end-start))
    if duration<1 or abs(end-start-duration)>1e-3:
        raise SummaryError('Invalid phase duration')
    if args.duration is not None and args.duration!=duration:
        raise SummaryError('Requested duration differs from recorded phase')
    args.duration=duration;args.warmup=0
    return {'name':args.phase,'start_at':start,'end_at':end,'duration':duration}


def select_phase(windows,origin,duration):
    selected={};ambiguous=set()
    for w in windows:
        index=round(w['start']-origin)
        if not 0<=index<duration or abs(w['start']-(origin+index))>.25 or abs(w['end']-(origin+index+1))>.25 or w.get('omitted'):
            continue
        if index in selected:
            ambiguous.add(index)
        selected[index]=w
    missing=[i for i in range(duration) if i not in selected or i in ambiguous]
    return [selected[i] if i not in missing else {'start':origin+i,'end':origin+i+1,'seconds':1,'bytes':0,'mbps':0,'imputed':True}
            for i in range(duration)],missing


def summarize(args):
    phase=phase_window(args)
    demands = load_demands(args.demands)
    if phase and not demands:
        raise SummaryError('Phase measurement requires the shared demand list')
    demand_map = {d["id"]: d for d in demands}
    warnings = []
    evidence = collect_evidence(args, demands, warnings)
    if phase:
        evidence={key:item for key,item in evidence.items() if item.get('run_id')==args.run_id}
    flows = ordered_flows(demands, evidence, allow_extra=args.allow_extra_flows)
    if args.duration is None or args.warmup < 0 or args.duration < 1:
        raise SummaryError('warmup must be nonnegative and duration must be positive')
    rx_evidence = {}
    tx_evidence = {}
    for flow in flows:
        if (flow, "rx") in evidence:
            rx_evidence[flow] = evidence[(flow, "rx")]
        if (flow, "tx") in evidence:
            tx_evidence[flow] = evidence[(flow, "tx")]

    missing_rx = [flow for flow in flows if flow not in rx_evidence]
    warnings.extend(require_window_lengths(evidence))
    warnings.extend({'flow_id':flow,'role':'rx','warning':'missing receive evidence; counted as zero'} for flow in missing_rx)
    missing_rx_windows={}
    if phase:
        rx_selected={}
        for flow in flows:
            rx_selected[flow],missing=select_phase(rx_evidence.get(flow,{}).get('windows',[]),phase['start_at'],args.duration)
            if missing:missing_rx_windows[flow]=missing
        missing_rx=[flow for flow in flows if len(missing_rx_windows.get(flow,[]))==args.duration]
        alignment={'base_origin':phase['start_at'],'reference_source':'shared_phase','integer_shifts_seconds':{},
                   'max_residual_offset_seconds':None,'max_window_start_spread_seconds':None,'minimum_overlap_seconds':None}
    elif rx_evidence:
        rx_selected, alignment = align_rx_series(rx_evidence, args.warmup, args.duration, args.min_overlap_seconds)
        alignment['reference_source'] = 'rx'
    else:
        # When no receiver reports, preserve the zero result without inventing
        # receiver timestamps. TX can provide a reference for offered statistics.
        starts = [item['windows'][args.warmup]['start'] for item in tx_evidence.values()
                  if len(item['windows']) > args.warmup]
        rx_selected = {}
        alignment = {'base_origin':max(starts) if starts else None,
                     'reference_source':'tx' if starts else 'unavailable',
                     'integer_shifts_seconds':{},'max_residual_offset_seconds':None,
                     'max_window_start_spread_seconds':None,'minimum_overlap_seconds':None}
    tx_selected = {}
    tx_alignment_errors = {}
    tx_shifts = {}
    for flow, item in tx_evidence.items():
        try:
            if phase:
                selected,missing=select_phase(item['windows'],phase['start_at'],args.duration)
                if missing:raise SummaryError('TX phase contains missing windows')
                tx_selected[flow]=selected;tx_shifts[flow]=0
                continue
            if alignment['base_origin'] is None:
                raise SummaryError('No measurement time reference')
            tx_selected[flow], tx_shifts[flow] = align_optional_series(item["windows"], args.warmup, args.duration, alignment["base_origin"])
        except SummaryError as exc:
            tx_alignment_errors[flow] = str(exc)

    intervals = []
    offered_intervals = []
    windows_output = []
    for k in range(args.duration):
        rates = {flow: window_rate_mbps(rx_selected[flow][k]) if flow in rx_selected else 0.0 for flow in flows}
        offered = {}
        for flow, selected in tx_selected.items():
            offered[flow] = window_rate_mbps(selected[k])
        total = sum(rates.values())
        intervals.append(total)
        offered_intervals.append(sum(offered.values()))
        row = dict(alignment and {
            "index": k,
            "reference_start": alignment["base_origin"] + k if alignment['base_origin'] is not None else None,
            "reference_end": alignment["base_origin"] + k + 1 if alignment['base_origin'] is not None else None,
            "flow_received_mbps": rates,
            "total_received_mbps": total,
        })
        if offered:
            row["flow_offered_mbps"] = offered
            row["total_offered_mbps"] = sum(offered.values())
        windows_output.append(row)

    total_mean = mean(intervals)
    cv_percent = statistics.pstdev(intervals) / total_mean * 100.0 if total_mean and len(intervals) > 1 else (0.0 if total_mean else None)
    flow_details = {}
    flow_errors = []
    available_error_values = []
    missing_tx = []
    missing_config = []
    for flow in flows:
        rx_rates = [window_rate_mbps(item) for item in rx_selected[flow]] if flow in rx_selected else [0.0]*args.duration
        configured = configured_mbps(demand_map.get(flow, {})) if flow in demand_map else None
        detail = {
            "received_intervals_mbps": rx_rates,
            "received_mbps_mean": mean(rx_rates),
            "configured_mbps": configured,
            "rx_measurement_type": rx_evidence.get(flow,{}).get("measurement_type"),
            "rx_evidence": rx_evidence.get(flow,{}).get("path"),
            "rx_node": rx_evidence.get(flow,{}).get("node"),
            "rx_missing": flow in missing_rx,
            "rx_missing_windows":missing_rx_windows.get(flow,[]),
            "transport":str((tx_evidence.get(flow) or rx_evidence.get(flow) or {}).get('raw',{}).get('transport','unknown')).lower(),
        }
        if flow in tx_selected:
            tx_rates = [window_rate_mbps(item) for item in tx_selected[flow]]
            actual = mean(tx_rates)
            detail.update({
                "offered_intervals_mbps": tx_rates,
                "actual_sent_mbps": actual,
                "tx_measurement_type": tx_evidence[flow]["measurement_type"],
                "tx_evidence": tx_evidence[flow]["path"],
                "tx_node": tx_evidence[flow].get("node"),
            })
            if configured and configured > 0:
                error = abs(actual - configured) / configured * 100.0
                detail["offered_error_percent"] = error
                if detail['transport']!='tcp':available_error_values.append(error)
                if detail['transport']!='tcp' and error > args.max_offered_error_percent:
                    flow_errors.append({"flow_id": flow, "offered_error_percent": error})
            else:
                detail["offered_error_percent"] = None
                missing_config.append(flow)
        else:
            detail.update({"offered_intervals_mbps": None, "actual_sent_mbps": None, "offered_error_percent": None})
            missing_tx.append(flow)
            if flow in tx_alignment_errors:
                detail["tx_alignment_error"] = tx_alignment_errors[flow]
        flow_details[flow] = detail

    if missing_tx or missing_config:
        offered_status = "incomplete"
    elif flow_errors:
        offered_status = "failed"
    else:
        offered_status = "passed"
    configured_total_values = [configured_mbps(demand_map.get(flow, {})) for flow in flows if flow in demand_map and configured_mbps(demand_map.get(flow, {})) is not None]
    actual_sent_values = [flow_details[flow]["actual_sent_mbps"] for flow in flows if flow_details[flow].get("actual_sent_mbps") is not None]
    offered_validation = {
        "status": offered_status,
        "missing_tx_evidence": missing_tx,
        "missing_configured_rate": missing_config,
        "tx_alignment_errors": tx_alignment_errors,
        "max_flow_offered_error_percent": max(available_error_values) if available_error_values else None,
        "max_allowed_flow_error_percent": args.max_offered_error_percent,
        "flows_exceeding_threshold": flow_errors,
        "actual_sent_mbps": sum(actual_sent_values) if actual_sent_values else None,
        "configured_sent_mbps": sum(configured_total_values) if configured_total_values else None,
        "udp_flow_count":sum(d['transport']!='tcp' for d in flow_details.values()),
        "actual_udp_sent_mbps":sum(d.get('actual_sent_mbps') or 0 for d in flow_details.values() if d['transport']!='tcp'),
    }
    if offered_validation["actual_sent_mbps"] is not None and offered_validation["configured_sent_mbps"]:
        offered_validation["aggregate_offered_error_percent"] = abs(
            offered_validation["actual_sent_mbps"] - offered_validation["configured_sent_mbps"]
        ) / offered_validation["configured_sent_mbps"] * 100.0
    else:
        offered_validation["aggregate_offered_error_percent"] = None

    run_ids = sorted({item["run_id"] for item in evidence.values() if item.get("run_id")})
    run_id = sanitize_run_id(args.run_id or (run_ids[0] if len(run_ids) == 1 else "manual"))
    summary = {
        "format": "leo-throughput-summary-v1",
        "status": "ok",
        "run_id": run_id,
        "phase":phase,
        "formula": "R = (1/K) * sum_{k=1..K} sum_{s in S} r_s[k]",
        "window_seconds": 1,
        "K": args.duration,
        "warmup_seconds": args.warmup,
        "R_mbps": total_mean,
        "time_expected_total_received_mbps": total_mean,
        "intervals_mbps": intervals,
        "offered_intervals_mbps": offered_intervals if tx_selected else None,
        "cv_percent": cv_percent,
        "windows": windows_output,
        "flows": flow_details,
        "alignment": {**alignment, "tx_integer_shifts_seconds": tx_shifts},
        "offered_validation": offered_validation,
        "receive_coverage": {
            "expected_flows":len(flows),"measured_flows":len(flows)-len(missing_rx),
            "missing_flows":missing_rx,"missing_value_mbps":0.0,
            "missing_windows":missing_rx_windows,
            "status":"complete" if not missing_rx and not missing_rx_windows else "partial" if len(missing_rx)<len(flows) else "missing",
        },
        "evidence_warnings": warnings,
        "evidence_files": [
            {"flow_id": flow, "role": role, "path": item["path"], "measurement_type": item["measurement_type"]}
            for (flow, role), item in sorted(evidence.items())
        ],
    }
    return run_id, summary


def write_summary_output(summary, args, run_id):
    if args.output:
        atomic_json(args.output, summary)
    redis_url = args.redis_url or os.environ.get("TE_THROUGHPUT_REDIS_URL")
    if redis_url:
        suffix = ':'+summary['phase']['name'] if summary.get('phase') else ''
        key = args.redis_key or f"leo:throughput:{run_id}{suffix}:summary"
        try:
            write_json(redis_url, key, summary, mode=args.redis_mode, maxlen=args.redis_maxlen)
            summary["redis"] = {"ok": True, "url": safe_redis_url(redis_url), "key": key, "mode": args.redis_mode}
        except (RedisError, OSError, ValueError) as exc:
            summary["redis"] = {"ok": False, "url": safe_redis_url(redis_url), "key": key, "mode": args.redis_mode, "error": str(exc)}
        if args.output:
            atomic_json(args.output, summary)
    if not args.output:
        print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(json.dumps({"status": "ok", "output": str(args.output), "R_mbps": summary["R_mbps"], "K": summary["K"]}, separators=(",", ":")))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demands", help="controller demand JSON; authoritative demand field in kbit/s")
    parser.add_argument("--evidence-dir", action="append", help="directory recursively containing tx/rx evidence JSON; may be repeated")
    parser.add_argument("--tx", action="append", type=parse_mapping, help="explicit FLOW=PATH offered-load evidence")
    parser.add_argument("--rx", action="append", type=parse_mapping, help="explicit FLOW=PATH receive evidence")
    parser.add_argument("--warmup", type=int, default=0, help="number of initial one-second windows to discard")
    parser.add_argument("--duration", type=int, help="K: number of post-warmup one-second windows")
    parser.add_argument('--phase',choices=('baseline','te'))
    parser.add_argument('--phase-plan',help='collect-manifest.json containing the shared phase schedule')
    parser.add_argument("--output", help="summary JSON output path")
    parser.add_argument("--run-id")
    parser.add_argument("--allow-extra-flows", action="store_true")
    parser.add_argument("--min-overlap-seconds", type=float, default=0.5)
    parser.add_argument("--max-offered-error-percent", type=float, default=2.0)
    parser.add_argument("--strict-offered", action="store_true", help="exit nonzero when offered-rate validation fails or is incomplete")
    add_redis_arguments(parser)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.phase and not args.phase_plan:
            raise SummaryError('--phase requires --phase-plan')
        if not 0 <= args.min_overlap_seconds <= 1:
            raise SummaryError("min-overlap-seconds must be in 0..1")
        run_id, summary = summarize(args)
        write_summary_output(summary, args, run_id)
        if args.strict_offered and summary["offered_validation"]["status"] != "passed":
            return 3
    except (SummaryError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"throughput_summary: error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
