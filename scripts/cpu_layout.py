"""CPU reservations for the two observed workstation layouts."""
import os
from pathlib import Path


def select_cpu_layout(model, available, *, unlock_pcores=False):
    available = set(available)
    if 'i9-13900K' in model and available == set(range(32)):
        if unlock_pcores:
            return dict(reserved='0-3', experiment='4-31', experiment_start=4, experiment_end=32, reserved_count=4)
        return dict(reserved='0-15', experiment='16-31', experiment_start=16, experiment_end=32, reserved_count=16)
    if '285K' in model and available == set(range(24)):
        return dict(reserved='0-7', experiment='8-23', experiment_start=8, experiment_end=24, reserved_count=8)
    raise ValueError('CPU型号或可用CPU编号与已核对的13900K/285K布局不符')


def current_cpu_layout(*, unlock_pcores=False):
    model = next((line.split(':', 1)[1].strip() for line in Path('/proc/cpuinfo').read_text().splitlines() if line.startswith('model name')), '')
    return select_cpu_layout(model, os.sched_getaffinity(0), unlock_pcores=unlock_pcores)


def render_cpu_layout(source, layout):
    """Apply the selected layout to a new trial, preserving historical scripts."""
    start, end = layout['experiment_start'], layout['experiment_end']
    reserved_regex = '|'.join(str(i) for i in range(layout['reserved_count']))
    return (source.replace('16-31', layout['experiment'])
            .replace('0-15', layout['reserved'])
            .replace('range(16,32)', f'range({start},{end})')
            .replace('cpu(?:[0-9]|1[0-5]) ', f'cpu(?:{reserved_regex}) '))
