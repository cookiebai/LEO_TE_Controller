#!/usr/bin/env python3
"""Validate the split-run Plan-2 evidence bundle produced by lab66_ext_v3_tcp_v3.py."""
import argparse
import json
import sys
from pathlib import Path

CORE_FLOWS = ['biz020', 'biz021', 'biz022', 'biz023', 'biz024']


def load_json(path, default=None):
    path = Path(path)
    if not path.is_file():
        return default
    return json.loads(path.read_text(encoding='utf-8'))


def check(name, passed, details):
    return {'name': name, 'passed': bool(passed), 'details': details}


def first_not_none(*values):
    for value in values:
        if value is not None:
            return value
    return None


def float_or_none(value):
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def float_or_zero(value):
    return 0.0 if value is None else float(value)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--evidence-dir', required=True)
    ap.add_argument('--output-json', default=None)
    args = ap.parse_args()
    root = Path(args.evidence_dir)

    analysis = load_json(root / 'analysis-mixed.json', {})
    comparison = load_json(root / 'comparison.json', {})
    baseline = load_json(root / 'baseline.json', {})
    te = load_json(root / 'te.json', {})
    protocol = load_json(root / 'protocol-validation.json', {})
    validation = load_json(root / 'validation-summary.json', {})
    timing = load_json(root / 'split-inter-phase-timing.json', {})
    base_clock = load_json(root / 'baseline-run-clock.json', {})
    te_clock = load_json(root / 'te-run-clock.json', {})
    base_exit = load_json(root / 'baseline-iperf-process-exit.json', {})
    te_exit = load_json(root / 'te-iperf-process-exit.json', {})
    sockiso = load_json(root / 'te-socket-isolation.json', {})
    base_runtime = load_json(root / 'baseline-runtime-verification.json', {})
    te_runtime = load_json(root / 'te-runtime-verification.json', {})
    qcapture = load_json(root / 'baseline-queue-capture.json', {})
    queues = load_json(root / 'baseline-queues.json', {})
    plan = load_json(root / 'plan.json', {})
    policy_install = load_json(root / 'policy-install.json', {})
    solve_check = (validation.get('checks') or {}).get('solve') or {}
    strict = analysis.get('strict_rate_acceptance') or {}
    core_rows = analysis.get('core_flows') or {}
    core_overshoot = [
        flow for flow, row in sorted(core_rows.items())
        if float_or_zero(row.get('te_rx_mbps')) > float_or_zero(row.get('configured_mbps')) * 1.02 + 1e-9
    ]
    queue_links = [link for snap in queues.values() for link in (snap.get('links') or []) if isinstance(link, dict)] if isinstance(queues, dict) else []
    queue_max_bytes = max([float_or_zero(row.get('queue_bytes')) for row in queue_links] or [0])
    queue_nonzero = sum(float_or_zero(row.get('queue_bytes')) > 0 for row in queue_links)
    plan_link_metrics = plan.get('link_metrics') if isinstance(plan.get('link_metrics'), list) else []
    plan_queue_max_bytes = max([float_or_zero(row.get('queue_bytes')) for row in plan_link_metrics] or [0])
    plan_solver_queue_max_bytes = max([float_or_zero(row.get('solver_queue_bytes')) for row in plan_link_metrics] or [0])
    plan_nonzero_queue_rows = sum(float_or_zero(row.get('queue_bytes')) > 0 for row in plan_link_metrics)
    queue_snapshots_fresh = []
    captured_at = float_or_none(qcapture.get('captured_at'))
    if isinstance(queues, dict):
        for snap in queues.values():
            try:
                queue_snapshots_fresh.append(captured_at is not None and 0 <= captured_at - float(snap.get('timestamp')) <= 5.0)
            except (TypeError, ValueError):
                queue_snapshots_fresh.append(False)
    solver_as_of = float_or_none(first_not_none(solve_check.get('solver_input_as_of'), plan.get('solver_input_as_of')))
    baseline_measurement_end_at = float_or_none((base_clock.get('phases') or {}).get('baseline_end_at'))
    baseline_traffic_end_at = float_or_none(base_clock.get('end_at'))
    plan_generated_at = float_or_none(plan.get('generated_at'))
    te_start_at = float_or_none(te_clock.get('start_at'))
    ordering = {
        'baseline_measurement_end_at': baseline_measurement_end_at,
        'baseline_traffic_end_at': baseline_traffic_end_at,
        'queue_captured_at': captured_at,
        'queue_capture_offset_after_measurement_end': (captured_at - baseline_measurement_end_at) if captured_at is not None and baseline_measurement_end_at is not None else None,
        'queue_capture_offset_before_traffic_end': (baseline_traffic_end_at - captured_at) if baseline_traffic_end_at is not None and captured_at is not None else None,
        'queue_capture_after_measurement_end_and_before_traffic_end': bool(
            baseline_measurement_end_at is not None and baseline_traffic_end_at is not None and captured_at is not None
            and baseline_measurement_end_at <= captured_at <= baseline_traffic_end_at),
        'plan_generated_at': plan_generated_at,
        'plan_generated_after_baseline_end': bool(plan_generated_at is not None and baseline_traffic_end_at is not None and plan_generated_at >= baseline_traffic_end_at),
        'plan_generated_before_te_start': bool(plan_generated_at is not None and te_start_at is not None and plan_generated_at <= te_start_at),
        'solver_as_of_minus_capture': solver_as_of - captured_at if solver_as_of is not None and captured_at is not None else None,
    }
    qdisc_summary = {
        'baseline': base_runtime.get('qdisc'),
        'te': te_runtime.get('qdisc'),
        'note': 'fq-rate pacing was prevalidated on the container default noqueue qdisc; fq qdisc is therefore not a hard requirement',
    }
    queue_capture_offset_after_measurement_end = ordering['queue_capture_offset_after_measurement_end']
    solver_as_of_minus_capture = ordering['solver_as_of_minus_capture']
    te_r_mbps = float_or_none(te.get('R_mbps'))
    checks = [
        check('comparison_valid', comparison.get('valid') is True, {'valid': comparison.get('valid'), 'checks': comparison.get('checks')}),
        check('protocol_counts_exact', protocol.get('valid') is True and (protocol.get('expected_counts') == {'tcp': 11, 'udp': 13}) and not protocol.get('mismatches') and protocol.get('matches_legacy_sorted_id_parity') is False, {
            'valid': protocol.get('valid'), 'expected_counts': protocol.get('expected_counts'), 'tx_counts': protocol.get('tx_counts'),
            'rx_counts': protocol.get('rx_counts'), 'mismatches': len(protocol.get('mismatches') or []),
            'missing': len(protocol.get('missing') or []), 'matches_legacy_sorted_id_parity': protocol.get('matches_legacy_sorted_id_parity')}),
        check('all_24_flows_demanded_and_received', len(baseline.get('flows', {})) == 24 and len(te.get('flows', {})) == 24 and (baseline.get('receive_coverage') or {}).get('status') == 'complete' and (te.get('receive_coverage') or {}).get('status') == 'complete', {
            'baseline_flows': len(baseline.get('flows', {})), 'te_flows': len(te.get('flows', {})),
            'baseline_receive_coverage': baseline.get('receive_coverage'), 'te_receive_coverage': te.get('receive_coverage')}),
        check('policy_receipts_24_of_24', policy_install.get('execution_status') == 'task1_installation_confirmed' and policy_install.get('installed') == 24 and policy_install.get('expected') == 24 and policy_install.get('failed_or_missing') == 0, {
            'execution_status': policy_install.get('execution_status'), 'expected': policy_install.get('expected'),
            'installed': policy_install.get('installed'), 'failed_or_missing': policy_install.get('failed_or_missing'),
            'transport': policy_install.get('transport'), 'control_port': policy_install.get('control_port')}),
        check('runtime_tcp_fq_rate_and_mss_both_phases', base_runtime.get('valid') is True and te_runtime.get('valid') is True, {
            'baseline': {k: base_runtime.get(k) for k in ('valid', 'tcp_count', 'udp_count', 'tcp_with_mss_1200', 'tcp_with_fq_rate', 'tcp_with_legacy_bitrate', 'udp_with_tcp_only_parameters')},
            'te': {k: te_runtime.get(k) for k in ('valid', 'tcp_count', 'udp_count', 'tcp_with_mss_1200', 'tcp_with_fq_rate', 'tcp_with_legacy_bitrate', 'udp_with_tcp_only_parameters')}}),
        check('qdisc_state_observed_and_prevalidated', bool(base_runtime.get('qdisc')) and bool(te_runtime.get('qdisc')), qdisc_summary),
        check('baseline_and_te_run_ids_distinct', baseline.get('run_id') and te.get('run_id') and baseline.get('run_id') != te.get('run_id'), {
            'baseline_run_id': baseline.get('run_id'), 'te_run_id': te.get('run_id')}),
        check('zero_baseline_state_before_te', base_exit.get('status') == 'all_iperf3_processes_exited' and timing.get('socket_idle_acceptance') is True and timing.get('actual_socket_idle_seconds', 0) >= timing.get('minimum_socket_idle_seconds', 75) and sockiso.get('valid') is True and sockiso.get('residual_total') == 0 and sockiso.get('listener_total') == 24, {
            'baseline_process_exit': base_exit, 'timing': timing,
            'socket_isolation': {k: sockiso.get(k) for k in ('valid', 'checked_nodes', 'residual_total', 'nodes_with_residual')}}),
        check('te_processes_exit_after_measurement', te_exit.get('status') == 'all_iperf3_processes_exited', te_exit),
        check('queue_capture_complete_nonempty_and_timely', qcapture.get('valid') is True and qcapture.get('queue_nodes') == 66 and qcapture.get('fresh_nodes_within_5s') == 66 and qcapture.get('nonzero_queue_links', 0) > 0 and queue_capture_offset_after_measurement_end is not None and 0 <= queue_capture_offset_after_measurement_end <= 1.5 and ordering['queue_capture_after_measurement_end_and_before_traffic_end'], {
            'capture_report': qcapture, 'ordering': ordering, 'queue_file_nodes': len(queues) if isinstance(queues, dict) else 0,
            'queue_file_nonzero_links': queue_nonzero, 'queue_file_max_queue_bytes': queue_max_bytes,
            'all_queue_snapshots_not_after_capture_and_within_5s': bool(queue_snapshots_fresh) and all(queue_snapshots_fresh)}),
        check('solver_postexit_replayed_captured_baseline_snapshot', solve_check.get('post_exit') is True and str(solve_check.get('queues_file') or '').endswith('baseline-queues.json') and solver_as_of_minus_capture is not None and abs(solver_as_of_minus_capture) <= 1e-5 and plan.get('status') == 'PLAN_READY' and len(plan.get('routes') or {}) == 24 and plan_queue_max_bytes > 0 and plan_solver_queue_max_bytes >= plan_queue_max_bytes, {
            'solve_check': solve_check, 'plan_status': plan.get('status'), 'route_count': len(plan.get('routes') or {}),
            'plan_solver_input_as_of': plan.get('solver_input_as_of'), 'capture': qcapture.get('captured_at'),
            'plan_nonzero_queue_rows': plan_nonzero_queue_rows, 'plan_queue_max_bytes': plan_queue_max_bytes,
            'plan_solver_queue_max_bytes': plan_solver_queue_max_bytes, 'ordering': ordering}),
        check('solve_publish_ordered_between_baseline_end_and_te_start', ordering['plan_generated_after_baseline_end'] and ordering['plan_generated_before_te_start'], ordering),
        check('te_network_rate_within_95_5_mbps', strict.get('network_within_95_5_mbps') is True and te_r_mbps is not None and te_r_mbps <= 95.5, {
            'te_R_mbps': te.get('R_mbps'), 'strict': strict}),
        check('all_tcp_nonzero_and_single_flow_caps', strict.get('tcp_all_nonzero') is True and strict.get('tcp_all_within_configured_plus_2pct_mean') is True, strict),
        check('core_biz020_biz024_no_single_flow_overshoot', not core_overshoot and len(core_rows) == 5, {
            'overshoot_flows': core_overshoot, 'core_flows': core_rows}),
    ]
    overall = all(row['passed'] for row in checks)
    out = {
        'format': 'v3-plan2-split-acceptance-v3',
        'evidence_dir': str(root),
        'overall_acceptance_passed': overall,
        'checks': checks,
    }
    payload = json.dumps(out, ensure_ascii=False, indent=2) + '\n'
    if args.output_json:
        Path(args.output_json).write_text(payload, encoding='utf-8')
    sys.stdout.write(payload)
    return 0 if overall else 2


if __name__ == '__main__':
    raise SystemExit(main())
