"""Select a benchmark workload without changing the historical defaults."""


def measurement_profile(admission, scale, controller, lab, trial):
    sixteen = admission.get('workload') == 'sixteen'
    load = float(admission.get('load_mbps', 750 if sixteen else 72))
    seconds = 30 if sixteen else 60
    if sixteen:
        command = [str(lab / '.venv/bin/python'), '-u', str(trial / 'run_16source_te.py'),
                   '--trial-dir', str(trial), '--load-mbps', str(load),
                   '--cycles', '3', '--seconds', str(seconds)]
    else:
        command = [str(controller / 'lab.sh'), 'benchmark', '--scale', scale,
                   '--load', str(round(load * 1000)), '--cycles', '3', '--seconds', str(seconds)]
    return dict(command=command, quota='800%' if sixteen else '200%',
                protocols=' '.join(admission.get('protocols', ['udp-native'])),
                flows=6784 if sixteen else 24, offered_load_kbps=round(load * 1000),
                cycles=3, seconds_per_phase=seconds)
