"""Opt-in VPS check: run one idle scope through the real meter, without writing a profile."""
import argparse
import json
import os
import platform
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import resource_benchmark as rb


class EvidenceMeter(rb.RealScopeMeter):
    """Record the shutdown observations used by the meter, without a second poll."""

    def __init__(self, service_envelope, slice_name):
        super().__init__(service_envelope=service_envelope, slice_name=slice_name)
        self.shutdown_checks = []

    def _systemd_state(self, unit):
        try:
            state = super()._systemd_state(unit)
        except rb.Blocked as exc:
            self.shutdown_checks.append({'unit': unit, 'error': str(exc)})
            raise
        self.shutdown_checks.append({'unit': unit, 'state': state})
        return state


def check(service_path, slice_name):
    env = rb.capture_environment(service_path=service_path)
    reasons = []
    report = {'status': rb.STATUS_BLOCKED, 'kernel': platform.release(),
              'service_cgroup': service_path, 'slice': slice_name, 'environment': env,
              'reasons': reasons, 'measurement': None, 'shutdown_checks': []}
    if not os.path.isdir('/run/systemd/system'):
        reasons.append('systemd system manager unavailable')
    for binary in (rb.SYSTEMD_RUN, rb.SYSTEMCTL):
        if not os.access(binary, os.X_OK):
            reasons.append('not executable: ' + binary)
    if not service_path.startswith('/') or not service_path.endswith('.service'):
        reasons.append('expected an absolute service cgroup path')
    if (env.get('meminfo') or {}).get('SwapTotal') != 0:
        reasons.append('environment.meminfo.SwapTotal must be zero')
    if not rb._valid_environment(env):
        reasons.append('service environment does not meet the benchmark requirements')
    if reasons:
        return report

    meter = EvidenceMeter(env['cgroup'], slice_name)
    report['shutdown_checks'] = meter.shutdown_checks
    try:
        result = meter.measure(rb.IDLE_OP)
    except rb.Blocked as exc:
        reasons.append(str(exc))
    except (rb.BenchmarkError, OSError) as exc:
        report['status'] = rb.STATUS_ERROR
        reasons.append(str(exc))
    else:
        report['measurement'] = result
        report['status'] = result['status']
        if result.get('reason'):
            reasons.append(result['reason'])
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--service-cgroup', default=rb.DEFAULT_SERVICE)
    parser.add_argument('--slice', default=rb.DEFAULT_SCOPE_SLICE)
    args = parser.parse_args()
    report = check(args.service_cgroup, args.slice)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return {rb.STATUS_OK: 0, rb.STATUS_BLOCKED: 2, rb.STATUS_ERROR: 1}[report['status']]


if __name__ == '__main__':
    sys.exit(main())
