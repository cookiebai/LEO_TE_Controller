#!/usr/bin/env python3
"""Derive concise mixed TCP/UDP validation analysis from throughput evidence."""

import argparse
import json
from pathlib import Path

CORE_FLOWS = ['biz020', 'biz021', 'biz022', 'biz023', 'biz024']


def load_json(path, default=None):
    path = Path(path)
    if not path.is_file():
        return default
    return json.loads(path.read_text())


def mean(values):
    rows = [v for v in values if v is not None]
    return sum(rows) / len(rows) if rows else None


def improvement(before, after):
    if before is None or after is None or before <= 0:
        return None
    return (after / before - 1.0) * 100.0


def flow_transport(flow, row):
    value = str(row.get('transport') or '').lower()
    if value in ('tcp', 'udp'):
        return value
    return 'unknown'


def group_summary(flow_ids, baseline, te):
    bflows = baseline.get('flows', {})
    tflows = te.get('flows', {})
    result = {'flow_count': len(flow_ids)}
    for phase, rows in (('baseline', bflows), ('te', tflows)):
        selected = [rows.get(flow, {}) for flow in flow_ids]
        result[phase] = {
            'configured_mbps': sum(float(row.get('configured_mbps') or 0) for row in selected),
            'actual_sent_mbps': sum(float(row.get('actual_sent_mbps') or 0) for row in selected),
            'received_mbps': sum(float(row.get('received_mbps_mean') or 0) for row in selected),
            'max_flow_offered_error_percent': max((float(row.get('offered_error_percent') or 0) for row in selected), default=0.0),
            'mean_flow_offered_error_percent': mean([float(row.get('offered_error_percent') or 0) for row in selected]),
        }
    result['improvement_percent'] = improvement(result['baseline']['received_mbps'], result['te']['received_mbps'])
    return result


def evidence_end_metrics(evidence_root):
    root = Path(evidence_root) if evidence_root else None
    result = {}
    if not root or not root.is_dir():
        return result
    for path in sorted(root.glob('*.json')):
        try:
            row = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        flow = row.get('flow_id')
        role = row.get('measurement_role')
        if not flow or role not in ('tx', 'rx'):
            continue
        end = row.get('iperf_end') or {}
        item = result.setdefault(flow, {})
        if role == 'tx':
            item['retransmits_full_run'] = (end.get('sum_sent') or {}).get('retransmits')
        if role == 'rx':
            udp_sum = end.get('sum') or {}
            item['udp_lost_packets_full_run'] = udp_sum.get('lost_packets')
            item['udp_lost_percent_full_run'] = udp_sum.get('lost_percent')
            item['udp_jitter_ms_full_run'] = udp_sum.get('jitter_ms')
    return result


def per_flow_rows(flow_ids, baseline, te, end_metrics):
    rows = {}
    for flow in flow_ids:
        b = baseline.get('flows', {}).get(flow, {})
        t = te.get('flows', {}).get(flow, {})
        proto = flow_transport(flow, t) if flow_transport(flow, t) != 'unknown' else flow_transport(flow, b)
        configured = t.get('configured_mbps', b.get('configured_mbps'))
        b_rx = b.get('received_mbps_mean')
        t_rx = t.get('received_mbps_mean')
        row = {
            'flow_id': flow,
            'transport': proto,
            'configured_mbps': configured,
            'baseline_rx_mbps': b_rx,
            'te_rx_mbps': t_rx,
            'improvement_percent': improvement(b_rx, t_rx),
            'baseline_actual_sent_mbps': b.get('actual_sent_mbps'),
            'te_actual_sent_mbps': t.get('actual_sent_mbps'),
            'baseline_offered_error_percent': b.get('offered_error_percent'),
            'te_offered_error_percent': t.get('offered_error_percent'),
            'baseline_rx_missing': b.get('rx_missing'),
            'te_rx_missing': t.get('rx_missing'),
            'te_rx_max_one_second_mbps': max(t.get('received_intervals_mbps') or [None]),
            'te_rx_min_one_second_mbps': min(t.get('received_intervals_mbps') or [None]),
        }
        row.update(end_metrics.get(flow, {}))
        rows[flow] = row
    return rows


def analyze(evidence_dir, split_mode=False):
    outdir = Path(evidence_dir)
    baseline = load_json(outdir / 'baseline.json')
    te = load_json(outdir / 'te.json')
    comparison = load_json(outdir / 'comparison.json', {})
    policy_install = load_json(outdir / 'policy-install.json', {})
    protocol = load_json(outdir / 'protocol-validation.json', {})
    if baseline is None or te is None:
        raise RuntimeError('baseline.json and te.json are required')

    flow_ids = sorted(set(baseline.get('flows', {})) | set(te.get('flows', {})))
    transports = {flow: flow_transport(flow, te.get('flows', {}).get(flow, baseline.get('flows', {}).get(flow, {}))) for flow in flow_ids}
    tcp_flows = [flow for flow in flow_ids if transports[flow] == 'tcp']
    udp_flows = [flow for flow in flow_ids if transports[flow] == 'udp']

    evidence_candidates = [
        outdir / 'ground-result' / 'collected' / 'evidence',
        outdir / 'te-ground-result' / 'collected' / 'evidence',
        outdir / 'baseline-ground-result' / 'collected' / 'evidence',
    ]
    evidence_root = next((path for path in evidence_candidates if path.is_dir()), None)
    end_metrics = evidence_end_metrics(evidence_root)
    rows = per_flow_rows(flow_ids, baseline, te, end_metrics)

    groups = {
        'all': group_summary(flow_ids, baseline, te),
        'tcp': group_summary(tcp_flows, baseline, te),
        'udp': group_summary(udp_flows, baseline, te),
        'core_biz020_biz024': group_summary([flow for flow in CORE_FLOWS if flow in rows], baseline, te),
    }

    tcp_acceptance_rows = []
    for flow in sorted(tcp_flows):
        row = rows[flow]
        configured = float(row.get('configured_mbps') or 0)
        te_rx = float(row.get('te_rx_mbps') or 0)
        limit = configured * 1.02
        tcp_acceptance_rows.append({
            'flow_id': flow,
            'configured_mbps': configured,
            'te_rx_mbps': te_rx,
            'te_rx_limit_including_2pct_mbps': limit,
            'te_rx_over_configured_percent': ((te_rx / configured - 1.0) * 100.0) if configured else None,
            'nonzero': te_rx > 0,
            'within_configured_plus_2pct': te_rx <= limit,
            'max_one_second_te_rx_mbps': row.get('te_rx_max_one_second_mbps'),
        })
    network_te = float(te.get('R_mbps') or 0)
    strict = {
        'network_te_cap_mbps': 95.5,
        'network_te_total_mbps': network_te,
        'network_within_95_5_mbps': network_te <= 95.5,
        'tcp_mean_rate_tolerance_percent': 2.0,
        'tcp_all_nonzero': all(row['nonzero'] for row in tcp_acceptance_rows),
        'tcp_all_within_configured_plus_2pct_mean': all(row['within_configured_plus_2pct'] for row in tcp_acceptance_rows),
        'tcp_flows': tcp_acceptance_rows,
    }
    strict['pass'] = (strict['network_within_95_5_mbps'] and strict['tcp_all_nonzero']
                      and strict['tcp_all_within_configured_plus_2pct_mean'])

    policy = {
        'execution_status': policy_install.get('execution_status'),
        'transport': policy_install.get('transport'),
        'control_port': policy_install.get('control_port'),
        'expected': policy_install.get('expected'),
        'exported': policy_install.get('exported'),
        'sent': policy_install.get('sent'),
        'installed': policy_install.get('installed'),
        'failed_or_missing': policy_install.get('failed_or_missing'),
        'receipt_nodes': len(policy_install.get('receipts') or {}),
        'receipt_installed_total': sum(len(item.get('installed') or []) for item in (policy_install.get('receipts') or {}).values()),
    }

    result = {
        'format': 'mixed-throughput-analysis-v2',
        'mode': 'split-independent-runs' if split_mode else 'continuous-online-switch',
        'run_id': te.get('run_id') or baseline.get('run_id'),
        'baseline_run_id': baseline.get('run_id'),
        'te_run_id': te.get('run_id'),
        'comparison_valid': comparison.get('valid'),
        'comparison_checks': comparison.get('checks'),
        'overall': {
            'baseline_R_mbps': baseline.get('R_mbps'),
            'te_R_mbps': te.get('R_mbps'),
            'improvement_percent': comparison.get('improvement_percent', improvement(baseline.get('R_mbps'), te.get('R_mbps'))),
            'paired_offered_basis': comparison.get('paired_offered_basis'),
            'paired_offered_difference_percent': comparison.get('paired_offered_difference_percent'),
        },
        'policy': policy,
        'protocol_validation': protocol,
        'groups': groups,
        'strict_rate_acceptance': strict,
        'core_flows': {flow: rows[flow] for flow in CORE_FLOWS if flow in rows},
        'all_flows': rows,
        'receive_coverage': {
            'baseline': baseline.get('receive_coverage'),
            'te': te.get('receive_coverage'),
        },
        'offered_validation': {
            'baseline': baseline.get('offered_validation'),
            'te': te.get('offered_validation'),
        },
    }
    return result


def markdown(result):
    overall = result['overall']
    strict = result['strict_rate_acceptance']
    lines = [
        '# mixed-mode analysis summary',
        '',
        f"- mode: `{result['mode']}`",
        f"- comparison_valid: `{result.get('comparison_valid')}`",
        f"- overall baseline/TE: {overall['baseline_R_mbps']:.6f} -> {overall['te_R_mbps']:.6f} Mbps, improvement {overall['improvement_percent']:.6f}%",
        f"- policy: {result['policy'].get('execution_status')}, installed {result['policy'].get('installed')}/{result['policy'].get('expected')}, failed_or_missing={result['policy'].get('failed_or_missing')}",
        f"- strict rate acceptance: `{strict['pass']}` (network TE {strict['network_te_total_mbps']:.6f} Mbps <= 95.5 Mbps: `{strict['network_within_95_5_mbps']}`)",
    ]
    for name in ('tcp', 'udp', 'core_biz020_biz024'):
        group = result['groups'][name]
        lines.append(f"- {name}: baseline {group['baseline']['received_mbps']:.6f} Mbps, TE {group['te']['received_mbps']:.6f} Mbps, improvement {group['improvement_percent']:.6f}%")
    lines += [
        '',
        '| flow | proto | configured Mbps | baseline Rx Mbps | TE Rx Mbps | improvement | baseline offered err | TE offered err | loss/retransmits |',
        '|---|---:|---:|---:|---:|---:|---:|---:|---|',
    ]
    for flow, row in result['core_flows'].items():
        if row['transport'] == 'tcp':
            extra = f"retransmits(full run)={row.get('retransmits_full_run')}"
        else:
            extra = f"loss(full run)={row.get('udp_lost_percent_full_run')}"
        lines.append(
            f"| {flow} | {row['transport']} | {row['configured_mbps']:.6f} | {row['baseline_rx_mbps']:.6f} | "
            f"{row['te_rx_mbps']:.6f} | {row['improvement_percent']:.6f}% | "
            f"{row['baseline_offered_error_percent']:.6f}% | {row['te_offered_error_percent']:.6f}% | {extra} |"
        )
    lines.append('')
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--evidence-dir', required=True)
    parser.add_argument('--split-mode', action='store_true')
    args = parser.parse_args()
    outdir = Path(args.evidence_dir)
    result = analyze(outdir, split_mode=args.split_mode)
    (outdir / 'analysis-mixed.json').write_text(json.dumps(result, indent=2, ensure_ascii=False) + '\n')
    (outdir / 'analysis-mixed.md').write_text(markdown(result))
    print(json.dumps({
        'status': 'ok',
        'output': str(outdir / 'analysis-mixed.json'),
        'improvement_percent': result['overall']['improvement_percent'],
        'strict_rate_acceptance': result['strict_rate_acceptance']['pass'],
    }, separators=(',', ':')))


if __name__ == '__main__':
    main()
