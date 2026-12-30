"""V1 resource-profile benchmark: measurement, statistics and profile authority.

This module measures the incremental peak memory of every operation that the
ResourceGate admits, converts those measurements into a complete profile and
commits that profile through an atomic, recoverable write.

Design baseline: Resource Profile V1 stage C specification v3.

Hard rules enforced here (never relaxable by ``--force``):

* A formal measurement MUST read the peak from the cgroup v2 ``memory.peak``
  counter inside a dedicated ``systemd-run --scope`` unit. Polling and estimated
  peaks are refused: the operation is reported BLOCKED instead.
* The increment is ``final_peak - pre_current`` measured in one scope. A
  backwards counter is rejected as an invalid/reset sample; a valid high-water
  counter can only overstate, never understate, the real growth.
* A formal profile is produced only when every operation is measurable and the
  measuring scope is cgroup-environment EQUIVALENT to the service cgroup.
  ``NOT_EQUIVALENT`` and ``INDETERMINATE`` both forbid a formal profile.
* The three installer operations are never measured on the running host; they
  require externally supplied measurements that pass schema, integrity and
  local environment-equivalence validation.

The module only reads kernel interfaces; it never writes cgroup files except an
optional, purely optional, ``memory.peak`` reset, and it never stops or starts a
service. Importing it has no side effects.
"""
from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import resource_probe as rp

# ------------------------------------------------------------------ identity --

BENCHMARK_VERSION = 'resource-benchmark-v1'
PROFILE_SCHEMA_VERSION = 1
EXTERNAL_SCHEMA = 'resource-external-measurement-v1'
EXTERNAL_SCHEMA_VERSION = 1
PROBE_VERSION_EXPECTED = 'resource-probe-v1'

# ------------------------------------------------------------- policy values --

N_MIN = 5                 # minimum valid samples per operation
IQR_FENCE = 1.5           # Tukey outlier fence multiplier
RATIO_MAX = 1.0           # rejection ceiling for observed relative dispersion
DISCOUNT_MAX = 0.5        # rejection ceiling for the available lower-tail discount
RAM_LIMIT = 200_000_000   # application accounting ceiling, never a systemd property
MAX_PROFILE_BYTES = 262144  # main.py reads through auth.loads
DEFAULT_PROFILE_PATH = '/etc/node-panel/resource-profile.json'
DEFAULT_SERVICE = '/system.slice/node-panel.service'
SCOPE_NAME = re.compile(r'vps-bench-[0-9a-f]{32}\.scope')
SYSTEMD_RUN = '/usr/bin/systemd-run'
SYSTEMCTL = '/usr/bin/systemctl'
MEASUREMENT_METHOD = 'systemd-run --scope + memory.peak'
UNCERTAIN_SUFFIX = '.uncertain'   # persisted COMMIT_UNCERTAIN marker next to the profile
DEFAULT_SCOPE_SLICE = 'system.slice'
CONTROLLER_REQUIRED = 'memory'
DEFAULT_TIMEOUT = 120
ACK_TIMEOUT = 10

# ------------------------------------------------------------ op registry ----

AUTH_OPS = ('initialize', 'login', 'change-password', 'recovery', 'api-change',
            'export', 'restore', 'key-rotation', 'backup', 'key-cleanup')
PANEL_OPS = ('xray-test', 'qr', 'diagnostics')
INSTALL_OPS = ('install-panel', 'install-xray', 'install-cloudflared')
MODULE_METADATA_OP = 'module-metadata'

# Operations measured locally on the target host.
LOCAL_OPS = AUTH_OPS + PANEL_OPS + (MODULE_METADATA_OP,)
# Operations that may never be measured on the running host.
EXTERNAL_OPS = INSTALL_OPS
# The complete, closed set of gate operations.
ALL_OPS = AUTH_OPS + PANEL_OPS + (MODULE_METADATA_OP,) + INSTALL_OPS

LANE = dict((op, 'login' if op == 'login' else 'normal') for op in ALL_OPS)

# An internal baseline measurement: the scope idles for a short window so the
# peak jitter of an otherwise empty scope can be measured.
IDLE_OP = 'idle'
IDLE_WINDOW = 0.5

# Status vocabulary.
STATUS_OK = 'ok'
STATUS_BLOCKED = 'blocked'
STATUS_ERROR = 'error'
STATUS_COMPLETE = 'complete'
STATUS_INCOMPLETE = 'incomplete'

# cgroup equivalence vocabulary.
EQUIVALENT = 'EQUIVALENT'
NOT_EQUIVALENT = 'NOT_EQUIVALENT'
INDETERMINATE = 'INDETERMINATE'

# Commit outcome vocabulary.
COMMITTED = 'COMMITTED'
ABORTED = 'ABORTED'
COMMIT_UNCERTAIN = 'COMMIT_UNCERTAIN'


class BenchmarkError(Exception):
    """Base class for every benchmark failure."""


class Blocked(BenchmarkError):
    """A trustworthy measurement is impossible; the operation must be BLOCKED."""


class NotEquivalent(BenchmarkError):
    """The measuring scope is not cgroup-equivalent to the service cgroup."""


class Rejected(BenchmarkError):
    """A measured value crossed a safety rejection threshold."""


class UncertainWrite(BenchmarkError):
    """A rename completed but its durability could not be proven (fsync failed)."""


class OperationFailed(BenchmarkError):
    """A recorded operation ran but did not complete successfully.

    A non-zero exit status, a timeout or a launch failure must never be
    accepted as a valid measurement sample, so the fixture that produced it
    raises instead of returning a value the caller could ignore.
    """


# ------------------------------------------------------------- small helpers --

def _utcnow():
    return datetime.now(timezone.utc)


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)


def _parse_json(raw):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError('duplicate key')
        return obj

    def finite(text):
        number = float(text)
        if not math.isfinite(number):
            raise ValueError('non-finite number')
        return number

    try:
        return json.loads(raw, object_pairs_hook=unique, parse_float=finite, parse_constant=finite)
    except RecursionError:
        raise ValueError('excessive JSON nesting') from None


def _read_document(path):
    with open(path, 'rb') as stream:
        raw = stream.read(MAX_PROFILE_BYTES + 1)
    if len(raw) > MAX_PROFILE_BYTES:
        raise BenchmarkError('document exceeds size limit')
    return raw


def _sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def _median(values):
    ordered = sorted(values)
    n = len(ordered)
    if not n:
        return 0.0
    mid = n // 2
    if n % 2:
        return float(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _nonneg_int_field(text, name):
    if not re.fullmatch(r'\d+', text):
        raise BenchmarkError(name + ': expected a non-negative integer')
    return int(text)


# ------------------------------------------------------------- peak reading --

def compute_increment(pre_current, final_peak):
    """Return ``final_peak - pre_current`` from one cgroup scope.

    A cgroup v2 high-water counter dominates every earlier reading, so for a
    freshly created scope ``final_peak >= pre_current``.  A counter that moves
    backwards is a reset, cgroup replacement or otherwise inconsistent sample;
    it is rejected rather than silently converted to zero.
    """
    if pre_current is None or final_peak is None:
        raise BenchmarkError('increment requires both a prior current and a peak')
    if type(pre_current) is not int or type(final_peak) is not int:
        raise BenchmarkError('increment requires integer readings')
    if pre_current < 0 or final_peak < 0:
        raise BenchmarkError('increment requires non-negative readings')
    if final_peak < pre_current:
        raise BenchmarkError('memory.peak is below the pre-operation current reading')
    return final_peak - pre_current


def read_peak_value(source, dir_path):
    """Read ``memory.peak``; return ``(value, status)`` or ``(None, reason)``.

    ``status`` is ``ok``, ``absent``, ``permission``, ``malformed`` or ``error``.
    A missing counter is never interpreted as zero growth.
    """
    base = dir_path.rstrip('/')
    try:
        raw = source.read_text(base + '/memory.peak', rp.CGROUP_FILE_LIMIT)
    except rp.MissingFile:
        return None, 'absent'
    except rp.PermissionDenied:
        return None, 'permission'
    except (rp.ReadError, rp.FormatError):
        return None, 'error'
    text = raw.strip()
    if not re.fullmatch(r'\d+', text):
        return None, 'malformed'
    return int(text), 'ok'


def read_current_value(source, dir_path):
    base = dir_path.rstrip('/')
    raw = source.read_text(base + '/memory.current', rp.CGROUP_FILE_LIMIT)
    return _nonneg_int_field(raw.strip(), 'memory.current')


def read_self_memory(source=None):
    """Sample this process's own ``memory.current`` and ``memory.peak``."""
    src = source if source is not None else rp.Source('/')
    rel = rp.read_self_cgroup(src)
    mount = rp.read_mountinfo(src)
    start = rp.map_cgroup_dir(rel, mount['mount_root'], mount['mount_point'])
    current = read_current_value(src, start)
    peak, status = read_peak_value(src, start)
    return {'dir': start, 'current': current, 'peak': peak, 'peak_status': status}


@contextmanager
def _peak_window(source, directory):
    """The reset baseline belongs to the open file description, not the path.

    Read-only kernels retain the lifetime peak of this *fresh* scope. That may
    include preparation and is conservative. Never write to a synthetic tree.
    """
    path = source._resolve(directory.rstrip('/') + '/memory.peak')
    reset = 'unsupported'
    flags = os.O_NOFOLLOW | os.O_CLOEXEC
    writable = source.root == Path('/')
    unsupported = (errno.EINVAL, errno.EROFS, errno.ENOTSUP)
    try:
        if writable:
            try:
                fd = os.open(path, flags | os.O_RDWR)
            except OSError as exc:
                if exc.errno not in unsupported:
                    raise
                writable = False
        if not writable:
            fd = os.open(path, flags | os.O_RDONLY)
    except OSError as exc:
        raise Blocked('memory.peak reset cannot be opened: ' + type(exc).__name__) from None
    try:
        if writable:
            try:
                reset = 'applied' if os.write(fd, b'0') == 1 else 'failed'
            except OSError as exc:
                reset = 'unsupported' if exc.errno in unsupported else 'failed'
        yield fd, reset
    finally:
        os.close(fd)


# ------------------------------------------------------ cgroup limit chain ---

def _read_limit(source, dir_path, name):
    """Read a memory limit that may be ``max``; return ``(value, status)``.

    ``status`` is ``ok``, ``unlimited``, ``absent``, ``permission`` or ``error``.
    An unreadable limit is never treated as unlimited.
    """
    base = dir_path.rstrip('/')
    try:
        raw = source.read_text(base + '/' + name, rp.CGROUP_FILE_LIMIT)
    except rp.MissingFile:
        return None, 'absent'
    except rp.PermissionDenied:
        return None, 'permission'
    except (rp.ReadError, rp.FormatError):
        return None, 'error'
    text = raw.strip()
    if text == 'max':
        return None, 'unlimited'
    if not re.fullmatch(r'\d+', text):
        return None, 'error'
    return int(text), 'ok'


def _read_word_list(source, path):
    try:
        raw = source.read_text(path, rp.CGROUP_FILE_LIMIT)
    except rp.MissingFile:
        return [], 'absent'
    except rp.PermissionDenied:
        return [], 'permission'
    except (rp.ReadError, rp.FormatError):
        return [], 'error'
    return raw.split(), 'ok'


def read_controllers(source, mount_point):
    """Read controller availability and which controllers are enabled downward."""
    base = mount_point.rstrip('/')
    controllers, cstat = _read_word_list(source, base + '/cgroup.controllers')
    subtree, sstat = _read_word_list(source, base + '/cgroup.subtree_control')
    return {'controllers': controllers, 'controllers_status': cstat,
            'subtree': subtree, 'subtree_status': sstat}


def _extended_level(source, base_dir, namespace):
    """A frozen-probe level plus the benchmark-only limit interfaces.

    ``resource_probe`` is archived and must not change, so the extra interfaces
    (``memory.high``, ``memory.swap.max`` and the per-level
    ``cgroup.subtree_control``) are read here, directly, without touching it.
    """
    level = dict(rp.read_cgroup_level(source, base_dir, namespace))
    high, high_status = _read_limit(source, base_dir, 'memory.high')
    swap, swap_status = _read_limit(source, base_dir, 'memory.swap.max')
    subtree, subtree_status = _read_word_list(source, base_dir.rstrip('/') + '/cgroup.subtree_control')
    level.update({'high': high, 'high_status': high_status,
                  'swap_max': swap, 'swap_max_status': swap_status,
                  'subtree': subtree, 'subtree_status': subtree_status})
    return level


def _chain_dirs(mount_point, target_dir):
    """Return ``[target..mount_point]`` (deepest first), refusing escapes."""
    stop = mount_point.rstrip('/') or '/'
    prefix = stop if stop.endswith('/') else stop + '/'
    node = target_dir.rstrip('/') or '/'
    if node != stop and not node.startswith(prefix):
        raise rp.CgroupError('cgroup directory lies outside the mount point')
    dirs = []
    while True:
        dirs.append(node)
        if node == stop:
            return dirs
        parent = str(Path(node).parent)
        if parent == node:
            raise rp.CgroupError('cgroup ancestry reached the filesystem root')
        node = parent


def read_envelope(source, rel_path=None):
    """Return the full cgroup v2 limit envelope of a process or cgroup path.

    Extends the frozen probe chain with the interfaces the benchmark must read
    directly: ``memory.high``, ``memory.swap.max``, ``cgroup.controllers`` and
    ``cgroup.subtree_control`` at every level. ``rel_path`` selects an arbitrary
    cgroup (the service cgroup or a measuring scope); ``None`` means this
    process. The frozen probe already proves the mount boundary and rejects any
    symlinked or escaping component for the mapped directory.
    """
    mount = rp.read_mountinfo(source)
    mount_root, mount_point = mount['mount_root'], mount['mount_point']
    if rel_path is None:
        rel = rp.read_self_cgroup(source)
    else:
        rel = str(rel_path)
        if not rel.startswith('/'):
            rel = '/' + rel
    if '..' in Path(rel).parts:
        raise rp.CgroupError('cgroup path escapes the hierarchy root')
    start = rp.map_cgroup_dir(rel, mount_root, mount_point)
    if not source.is_dir(start):
        raise rp.CgroupError('mapped cgroup directory does not exist')
    levels = []
    for dir_path in _chain_dirs(mount_point, start):
        rp._assert_within_mount(source, mount_point, dir_path)
        namespace = rp._namespace_path(dir_path, mount_point, mount_root)
        levels.append(_extended_level(source, dir_path, namespace))
    return {'valid': True, 'version': 2, 'mount_root': mount_root,
            'mount_point': mount_point, 'self_path': rel,
            'controllers': read_controllers(source, mount_point),
            'levels': levels}


def _level_statuses_known(level):
    """True when a level's limit interfaces are readable (or truly unlimited).

    An unreadable ``memory.high``/``memory.swap.max`` can never be interpreted
    as "no limit". Subtree-controller readability is judged separately by
    :func:`_controller_chain`, which knows whether a level is a genuine leaf.
    """
    return (level['high_status'] in ('ok', 'unlimited') and
            level['swap_max_status'] in ('ok', 'unlimited'))


def _controller_chain(env):
    """Return ``(indeterminate, reasons)`` for controller availability/enabling.

    The memory controller must be *available* to the namespace and *enabled*
    (``cgroup.subtree_control``) by every parent including the mount root.
    Only a genuine leaf may expose no ``cgroup.subtree_control``.
    A middle ancestor that must enable the controller downward but exposes no
    (or an unreadable) interface can never be proven enabled and is therefore
    INDETERMINATE, regardless of whether the numeric limits happen to match.
    """
    ctl = env.get('controllers') or {}
    if (ctl.get('controllers_status') != 'ok' or ctl.get('subtree_status') != 'ok'
            or not isinstance(ctl.get('controllers'), list) or not isinstance(ctl.get('subtree'), list)):
        return True, []
    reasons = []
    if CONTROLLER_REQUIRED not in ctl.get('controllers', []):
        reasons.append('memory controller is not available to the namespace')
    levels = env.get('levels') or []
    if not levels or levels[-1].get('subtree') != ctl['subtree']:
        return True, []
    for index, level in enumerate(levels):
        is_leaf = index == 0
        status = level.get('subtree_status')
        if status in ('permission', 'error'):
            return True, []
        if status == 'ok':
            if not isinstance(level.get('subtree'), list):
                return True, []
            if not is_leaf and CONTROLLER_REQUIRED not in level['subtree']:
                reasons.append('level %s does not enable the memory controller' % level.get('path'))
        elif status == 'absent':
            if not is_leaf:
                # A middle ancestor has children; without its subtree control we
                # cannot prove the memory controller is enabled downward.
                return True, []
        else:
            return True, []
    return False, reasons


def _limit_tuple(level):
    return (level['max'], level['high'], level['swap_max'])


def _valid_boundary(env):
    """Validate both kernel and imported envelopes before comparing limits."""
    if (not isinstance(env, dict) or env.get('valid') is not True or env.get('version') != 2
            or not isinstance(env.get('levels'), list) or not env['levels']
            or not isinstance(env.get('controllers'), dict)):
        return False
    try:
        root, mount = env['mount_root'], env['mount_point']
        if not root.startswith('/') or not mount.startswith('/') or not env['self_path'].startswith('/'):
            return False
        start = rp.map_cgroup_dir(env['self_path'], root, mount)
        dirs = _chain_dirs(mount, start)
        if len(dirs) != len(env['levels']):
            return False
        for path, level in zip(dirs, env['levels']):
            if level['path'] != rp._namespace_path(path, mount, root) or level['dir'] != path:
                return False
            if level['max_unlimited'] is not (level['max'] is None):
                return False
            if any(v is not None and (type(v) is not int or v < 0) for v in _limit_tuple(level)):
                return False
            for key in ('high', 'swap_max'):
                if level[key + '_status'] != ('unlimited' if level[key] is None else 'ok'):
                    return False
        return True
    except (KeyError, TypeError, AttributeError, rp.ProbeError):
        return False


def _boundary_digest(env):
    # A fresh scope has a different leaf name, but must share the entire parent chain.
    return _sha256(_canonical([env['mount_root'], env['mount_point'], env['controllers'],
                               [[level['path'] if i else None, *_limit_tuple(level),
                                 level['subtree'] if i else None]
                                for i, level in enumerate(env['levels'])]]).encode())


def compare_environments(service, scope):
    """Compare two limit envelopes; return ``{'state', 'reasons'}``.

    ``INDETERMINATE`` dominates: an unreadable limit or enablement interface can
    never be treated as "no limit", so it forbids equivalence. Only an
    ``EQUIVALENT`` result may produce a formal measurement. Levels are aligned
    by position from the mount root, so a renamed scope leaf is fine while a
    differing limit value, a differing depth or a disabled controller is not.
    """
    if not _valid_boundary(service) or not _valid_boundary(scope):
        return {'state': INDETERMINATE, 'reasons': ['environment not valid']}
    reasons = []
    for env, label in ((service, 'service'), (scope, 'scope')):
        indeterminate, env_reasons = _controller_chain(env)
        if indeterminate:
            return {'state': INDETERMINATE,
                    'reasons': [label + ' controller chain is unreadable']}
        reasons.extend(label + ': ' + reason for reason in env_reasons)
    for env, label in ((service, 'service'), (scope, 'scope')):
        for index, level in enumerate(env.get('levels', [])):
            if not _level_statuses_known(level):
                return {'state': INDETERMINATE,
                        'reasons': [label + ' level %d has an unreadable limit interface' % index]}
    if service.get('mount_root') != scope.get('mount_root') or service.get('mount_point') != scope.get('mount_point'):
        reasons.append('cgroup mount differs')
    if len(service.get('levels', [])) != len(scope.get('levels', [])):
        reasons.append('ancestry depth differs')
    left = list(reversed(service.get('levels', [])))
    right = list(reversed(scope.get('levels', [])))
    for index, (a, b) in enumerate(zip(left, right)):
        if index < len(left) - 1 and a['path'] != b['path']:
            reasons.append('ancestor path differs')
        if _limit_tuple(a) != _limit_tuple(b):
            reasons.append('level %d limits differ %r != %r' % (index, _limit_tuple(a), _limit_tuple(b)))
    if not reasons and _boundary_digest(service) != _boundary_digest(scope):
        reasons.append('controller enablement differs')
    if reasons:
        return {'state': NOT_EQUIVALENT, 'reasons': reasons}
    return {'state': EQUIVALENT, 'reasons': []}


def overall_equivalence(service_envelope, scope_envelopes):
    """Worst-case equivalence across every captured measuring scope."""
    if service_envelope is None:
        return {'state': INDETERMINATE, 'reasons': ['service cgroup envelope is unavailable']}
    if not scope_envelopes:
        return {'state': INDETERMINATE, 'reasons': ['no measuring scope envelope was captured']}
    state = EQUIVALENT
    reasons = []
    for envelope in scope_envelopes:
        verdict = compare_environments(service_envelope, envelope)
        reasons.extend(verdict['reasons'])
        if verdict['state'] == NOT_EQUIVALENT:
            return {'state': NOT_EQUIVALENT, 'reasons': reasons}
        if verdict['state'] == INDETERMINATE:
            state = INDETERMINATE
    return {'state': state, 'reasons': reasons}


def environment_fingerprint(env):
    """SHA256 over the static, dynamic-value-free part of an environment block."""
    cg = env.get('cgroup') or {}
    system = env.get('system') or {}
    mem = env.get('meminfo') or {}
    levels = cg.get('levels') or []
    static = {
        'arch': system.get('arch'), 'cpu_count': system.get('cpu_count'),
        'page_size': system.get('page_size'), 'python_version': system.get('python_version'),
        'MemTotal': mem.get('MemTotal'), 'SwapTotal': mem.get('SwapTotal'),
        'mount_root': cg.get('mount_root'), 'mount_point': cg.get('mount_point'),
        'controllers': cg.get('controllers'),
        'version': cg.get('version'),
        'levels': [[l.get('path'), l.get('max'), l.get('high'), l.get('swap_max'),
                    l.get('subtree')] for l in levels],
    }
    return _sha256(_canonical(static).encode('ascii'))


def capture_environment(source=None, system=None, clock=None, service_path=None):
    """Collect one cgroup/memory environment block for measurement or export."""
    src = source if source is not None else rp.Source('/')
    env = {'benchmark_version': BENCHMARK_VERSION, 'probe_version': rp.PROBE_VERSION,
           'generated_at': (clock if clock is not None else _utcnow)().isoformat(),
           'valid': False, 'issues': [], 'system': system if system is not None else rp.read_system(),
           'meminfo': None, 'cgroup': None}
    try:
        env['meminfo'] = rp.read_meminfo(src)
    except rp.ProbeError as exc:
        env['issues'].append({'scope': 'meminfo', 'status': 'required', 'detail': str(exc)})
    try:
        envelope = read_envelope(src, service_path)
        env['cgroup'] = envelope
        verdict = compare_environments(envelope, envelope)
        env['issues'].extend(verdict['reasons'])
        env['valid'] = env['meminfo'] is not None and verdict['state'] == EQUIVALENT
    except rp.CgroupUnsupported as exc:
        env['issues'].append({'scope': 'cgroup', 'status': 'unsupported', 'detail': str(exc)})
        env['cgroup'] = {'valid': False, 'reason': str(exc)}
    except rp.ProbeError as exc:
        env['issues'].append({'scope': 'cgroup', 'status': 'invalid', 'detail': str(exc)})
        env['cgroup'] = {'valid': False, 'reason': str(exc)}
    env['fingerprint'] = environment_fingerprint(env) if env['valid'] else None
    return env


# ------------------------------------------------------------- statistics ----

def _quantile(ordered, fraction):
    """Linear-interpolated quantile of an already-sorted sequence."""
    n = len(ordered)
    if n == 1:
        return float(ordered[0])
    position = (n - 1) * fraction
    low = int(math.floor(position))
    high = int(math.ceil(position))
    if low == high:
        return float(ordered[low])
    weight = position - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


def tukey_filter(values, fence=IQR_FENCE):
    """Split values with a Tukey IQR fence; return ``(kept, rejected)``."""
    ordered = sorted(values)
    n = len(ordered)
    if n < 4:
        return list(ordered), []
    q1 = _quantile(ordered, 0.25)
    q3 = _quantile(ordered, 0.75)
    iqr = q3 - q1
    low = q1 - fence * iqr
    high = q3 + fence * iqr
    kept = [v for v in ordered if low <= v <= high]
    rejected = [v for v in ordered if v < low or v > high]
    return kept, rejected


def sample_summary(values):
    return {'n': len(values), 'min': min(values) if values else None,
            'max': max(values) if values else None, 'median': _median(values) if values else None}


def comp_ratio(values):
    """Relative dispersion ``(max - min) / median`` for one operation."""
    if not values:
        return 0.0
    low, high = min(values), max(values)
    base = _median(values)
    if base <= 0:
        # Undefined relative dispersion is a rejection, never JSON Infinity.
        return 0.0 if high == low else RATIO_MAX + 1.0
    return (high - low) / base


def drawdown(series):
    """Largest non-negative step decline of an ``available`` series."""
    worst = 0
    for before, after in zip(series, series[1:]):
        worst = max(worst, max(0, before - after))
    return worst


def safety_discount(series):
    """Relative gap between the median and the minimum of an ``available`` series."""
    if not series:
        return 0.0
    base = _median(series)
    if base <= 0:
        return 0.0
    return (base - min(series)) / base


def compute_constants(per_op_samples, idle_peak_samples, available_series):
    """Derive the four compensation constants from measured samples."""
    ratios = dict((op, comp_ratio(values)) for op, values in per_op_samples.items())
    comp_ratio_value = max(ratios.values()) if ratios else 0.0
    comp_margin = (max(idle_peak_samples) - min(idle_peak_samples)) if idle_peak_samples else 0
    decline = drawdown(available_series)
    return {'comp_ratio': comp_ratio_value,
            'comp_margin': comp_margin,
            'comp_reserve_margin': decline + comp_margin,
            'safety_discount': safety_discount(available_series),
            'drawdown': decline,
            'per_op_ratio': ratios}


def op_budget(values, constants):
    """A statistical outlier is not proof that a real high-water mark was false."""
    peak = max(values) if values else 0
    return max(math.ceil(peak * (1.0 + constants['comp_ratio'])) + int(constants['comp_margin']), 1)


def available_floor(available_series, discount):
    """Conservative usable memory: the session minimum scaled by the discount."""
    if (not available_series or type(discount) not in (int, float) or
            not math.isfinite(discount) or not 0 <= discount <= 1 or
            any(type(value) is not int or value < 0 for value in available_series)):
        raise BenchmarkError('available_floor requires at least one sample')
    return int(min(available_series) * (1.0 - discount))


def feasibility(profiles, reserve, floor):
    """Worst-case concurrent feasibility: reserve + one normal op + one login."""
    login = profiles.get('login')
    others = [profiles[op] for op in ALL_OPS if op != 'login']
    if login is None or not others:
        raise BenchmarkError('a complete profile is required for feasibility')
    required = reserve + max(others) + login
    return {'feasible': required <= floor, 'required': required, 'available_floor': floor}


def rejection_reasons(constants):
    """Safety rejection thresholds; these are gates, not compensation values."""
    reasons = []
    if constants.get('comp_ratio', 0.0) > RATIO_MAX:
        reasons.append('observed relative dispersion exceeds RATIO_MAX')
    if constants.get('safety_discount', 0.0) > DISCOUNT_MAX:
        reasons.append('available lower-tail discount exceeds DISCOUNT_MAX')
    return reasons


# ------------------------------------------------------- measurement scope ----

def _cleanup_fixture(fixture, prepared):
    """Release a fixture after measurement; return an issue string or ``None``.

    Cleanup must never be silent: a failure to remove the temporary auth vault
    is reported so it can be surfaced in the run report. Only the fixture's own
    freshly created state is ever removed, never pre-existing user data.
    """
    if fixture is None or not hasattr(fixture, 'cleanup'):
        return None
    try:
        fixture.cleanup(prepared)
    except Exception as exc:  # noqa: BLE001 - report, never hide
        return 'fixture cleanup failed: ' + _describe_exception(exc)
    return None


def _describe_exception(exc):
    """Render an exception with its notes, so a chained failure is not lost.

    A preparation error can carry an attached cleanup failure as a note; folding
    the notes into the message keeps both visible in the run report rather than
    only in a traceback.
    """
    text = type(exc).__name__ + ': ' + str(exc)
    for note in getattr(exc, '__notes__', ()) or ():
        text += ' [' + str(note) + ']'
    return text


def _scope_change_problem(before, after):
    """Check two observations of the same scope, including its lifetime peak."""
    if (compare_environments(before, after)['state'] != EQUIVALENT or
            before['self_path'] != after['self_path']):
        return 'scope limits, membership or ancestry changed during measurement'
    left, right = before['levels'], after['levels']
    for leaf in (left[0], right[0]):
        if (leaf.get('peak_status') != 'ok' or type(leaf.get('peak')) is not int or
                type(leaf.get('current')) is not int or not 0 <= leaf['current'] <= leaf['peak']):
            return 'scope memory.peak is unavailable or inconsistent'
    if right[0]['peak'] < left[0]['peak']:
        return 'scope lifetime peak decreased during measurement'
    for index, (old, new) in enumerate(zip(left, right)):
        for events in (old.get('events'), new.get('events')):
            if (not isinstance(events, dict) or not all(k in events for k in rp.EVENT_KEYS_REQUIRED) or
                    any(type(n) is not int or n < 0 for n in events.values())):
                return 'cgroup events are unavailable during measurement'
        if old['events'] != new['events'] or old.get('events_low_present') != new.get('events_low_present'):
            return 'cgroup memory pressure or OOM event changed at level %d' % index
    return None


def _scope_identity(src, directory, unit, pid):
    if not SCOPE_NAME.fullmatch(unit) or Path(directory).name != unit:
        raise Blocked('unexpected scope unit')
    members = src.read_text(directory + '/cgroup.procs', rp.CGROUP_FILE_LIMIT).split()
    if members != [str(pid)]:
        raise Blocked('scope is not exclusively occupied by the controller')
    st = os.stat(src._resolve(directory), follow_symlinks=False)
    return st.st_dev, st.st_ino


def run_scope_operation(op, source=None, capabilities=None, *, unit=None):
    """One prepared operation, with cleanup on every exit from the window."""
    src = source if source is not None else rp.Source('/')
    fixture = prepared = None
    result = {'op': op, 'unit': unit, 'pid': os.getpid(), 'status': STATUS_BLOCKED}
    try:
        if src.root == Path('/') and unit is None:
            raise Blocked('a dedicated measuring scope is required')
        probe = read_self_memory(src)
        directory = probe['dir']
        if probe['peak_status'] != 'ok':
            raise Blocked('memory.peak ' + probe['peak_status'])
        if unit is not None:
            identity = _scope_identity(src, directory, unit, os.getpid())
        envelope = read_envelope(src)
        if (envelope['levels'][0]['dir'] != directory or
                compare_environments(envelope, envelope)['state'] != EQUIVALENT):
            raise Blocked('invalid measuring scope envelope')
        if op != IDLE_OP:
            fixture = build_fixture(op, capabilities)
            prepared = fixture.prepare()
        with _peak_window(src, directory) as (fd, reset):
            if reset not in ('applied', 'unsupported'):
                raise Blocked('memory.peak reset failed')
            before = read_self_memory(src)
            if (before['dir'] != directory or before['peak_status'] != 'ok' or
                    before['peak'] < before['current']):
                raise Blocked('pre-operation cgroup changed or peak unavailable')
            if op == IDLE_OP:
                time.sleep(IDLE_WINDOW)
            elif fixture.invoke(prepared) not in (None, 0):
                raise OperationFailed(op + ' reported a non-zero outcome')
            # Only this descriptor carries the reset baseline. New opens see the
            # lifetime peak, which can include a much larger preparation cost.
            try:
                peak = _nonneg_int_field(os.pread(fd, 64, 0).decode('ascii').strip(), 'memory.peak')
            except (OSError, UnicodeError, BenchmarkError) as exc:
                raise Blocked('cannot read scope peak: ' + str(exc)) from exc
        after = read_self_memory(src)
        if (after['dir'] != directory or after['peak_status'] != 'ok' or
                not before['current'] <= peak <= after['peak'] or after['peak'] < before['peak'] or
                (reset == 'unsupported' and peak < before['peak'])):
            raise Blocked('inconsistent final peak or cgroup changed')
        if unit is not None and _scope_identity(src, directory, unit, os.getpid()) != identity:
            raise Blocked('scope was replaced')
        final = read_envelope(src)
        problem = _scope_change_problem(envelope, final)
        if problem:
            raise Blocked(problem)
        if final['levels'][0]['peak'] < after['peak']:
            raise Blocked('scope lifetime peak decreased after measurement')
        result.update(status=STATUS_OK, increment=compute_increment(before['current'], peak),
                      pre_current=before['current'], final_peak=peak, reset=reset,
                      scope_envelope=envelope, final_scope_envelope=final,
                      boundary=_boundary_digest(envelope))
    except (Blocked, rp.ProbeError) as exc:
        result['reason'] = _describe_exception(exc)
    except Exception as exc:
        result.update(status=STATUS_ERROR, reason=_describe_exception(exc))
    finally:
        issue = _cleanup_fixture(fixture, prepared)
        result['cleanup_issue'] = issue
        if issue:
            result.update(status=STATUS_ERROR, reason='; '.join(filter(None, (result.get('reason'), issue))))
    return result


_RESULT_PREFIX = 'RESULT '


def encode_result(result):
    return _RESULT_PREFIX + _canonical(result) + '\n'


def decode_result(line):
    if not line.startswith(_RESULT_PREFIX) or not line.endswith('\n') or len(line) > MAX_PROFILE_BYTES:
        raise BenchmarkError('malformed scope result line')
    try:
        result = _parse_json(line[len(_RESULT_PREFIX):])
    except ValueError:
        raise BenchmarkError('malformed scope result JSON') from None
    if not isinstance(result, dict) or result.get('status') not in (STATUS_OK, STATUS_ERROR, STATUS_BLOCKED):
        raise BenchmarkError('malformed scope result')
    return result


def scope_properties(service_envelope):
    """systemd properties that replicate the service leaf's memory limits.

    The measuring scope must reproduce the service cgroup's limit envelope so
    that the comparison can be EQUIVALENT. An unreadable limit is refused here
    rather than silently left unlimited.
    """
    levels = service_envelope.get('levels') or []
    if not levels:
        raise BenchmarkError('service envelope has no cgroup levels')
    leaf = levels[0]
    properties = []
    if leaf.get('max_unlimited'):
        properties.append('MemoryMax=infinity')
    else:
        properties.append('MemoryMax=' + str(leaf['max']))
    for prop, key, status_key in (('MemoryHigh', 'high', 'high_status'),
                                  ('MemorySwapMax', 'swap_max', 'swap_max_status')):
        status = leaf.get(status_key)
        if status == 'unlimited':
            properties.append(prop + '=infinity')
        elif status == 'ok' and leaf.get(key) is not None:
            properties.append(prop + '=' + str(leaf[key]))
        else:
            raise BenchmarkError('cannot replicate ' + prop + ' from an unreadable interface')
    return properties


def build_scope_argv(systemd_run, op, slice_name=DEFAULT_SCOPE_SLICE, unit=None, python=None,
                     properties=None, capabilities_path=None):
    """Build the ``systemd-run`` argv that runs one measured operation.

    The control process stays alive until the parent acknowledges the result, so
    the scope unit is never destroyed before its peak has been captured. The
    scope replicates the service leaf's memory limits through ``properties`` and
    receives an optional capability specification file so panel/module
    operations can be measured against a genuinely deployed capability.
    """
    unit = unit or ('vps-bench-' + secrets.token_hex(16) + '.scope')
    if not SCOPE_NAME.fullmatch(unit) or not re.fullmatch(r'[A-Za-z0-9_.-]+\.slice', slice_name):
        raise BenchmarkError('invalid scope or slice name')
    runner = python or sys.executable
    # Scope mode is synchronous and inherits our Popen pipes. --wait/--pipe
    # are transient-service options and conflict with --scope.
    argv = [systemd_run, '--scope', '--quiet', '--collect',
            '--unit=' + unit, '--slice=' + slice_name]
    for prop in (properties or []):
        argv.append('--property=' + prop)
    argv.extend(['--property=RuntimeMaxSec=300', '--', runner, os.path.abspath(__file__),
                 '_scope-control', op, '--unit', unit])
    if capabilities_path:
        argv.extend(['--capabilities', os.path.abspath(capabilities_path)])
    return argv


class RealScopeMeter:
    """Measure one operation inside a dedicated ``systemd-run --scope`` unit.

    The parent reads exactly one RESULT line, then writes an ACK that releases
    the control process. The unit therefore cannot be torn down before the peak
    was read and handed back.
    """

    def __init__(self, systemd_run=None, slice_name=DEFAULT_SCOPE_SLICE, timeout=DEFAULT_TIMEOUT,
                 popen=None, service_envelope=None, capabilities_path=None):
        self.systemd_run = systemd_run
        self.slice_name = slice_name
        self.timeout = timeout
        self.popen = popen
        self.service_envelope = service_envelope
        self.capabilities_path = capabilities_path

    def _binary(self):
        if self.popen is not None:  # injected process transport in unit tests
            return self.systemd_run or SYSTEMD_RUN
        if self.systemd_run and os.path.realpath(self.systemd_run) != SYSTEMD_RUN:
            raise Blocked('a custom scope launcher is not a formal meter')
        if not all(os.access(p, os.X_OK) for p in (SYSTEMD_RUN, SYSTEMCTL)):
            raise Blocked('systemd-run unavailable; no scope measurement')
        return SYSTEMD_RUN

    @staticmethod
    def _read_line_with_timeout(stream, timeout, limit=MAX_PROFILE_BYTES):
        """Read one bounded protocol line. Readiness only promises *some* bytes.

        Use the same deadline for every fragment, without leaving a reader
        thread holding the stream lock when the parent needs to close the pipe.
        """
        deadline = time.monotonic() + timeout
        data = bytearray()
        try:
            fd = stream.fileno()
            while len(data) < limit:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                    return None, 'timeout'
                chunk = os.read(fd, min(8192, limit - len(data)))
                if not chunk:
                    return None, 'EOF'
                data.extend(chunk)
                if b'\n' in chunk:
                    return data.decode('ascii'), None
            return None, 'protocol line too long'
        except (OSError, ValueError) as exc:
            return None, type(exc).__name__

    def _terminate(self, proc, unit):
        """Address only this run's fresh scope, including descendants in other sessions."""
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Blocked('cannot reap scope controller: ' + unit) from exc
        finally:
            if self.popen is None:
                try:
                    subprocess.run([SYSTEMCTL, 'stop', unit], capture_output=True, timeout=15)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    raise Blocked('scope stop failed: ' + unit) from exc
                finally:
                    self._confirm_scope_stopped(unit, timeout=5)

    @staticmethod
    def _systemd_state(unit):
        try:
            state = subprocess.run([SYSTEMCTL, 'show', unit, '-p', 'LoadState', '-p', 'ActiveState',
                                    '-p', 'SubState', '-p', 'MainPID', '-p', 'ControlGroup'],
                                   capture_output=True, timeout=5, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Blocked('cannot inspect scope state: ' + unit) from exc
        if state.returncode:
            raise Blocked('cannot inspect scope state: ' + unit)
        values = {}
        output = state.stdout.decode('utf-8', 'replace') if isinstance(state.stdout, bytes) else (state.stdout or '')
        for line in output.splitlines():
            if '=' in line:
                key, value = line.split('=', 1)
                values[key] = value
        return values

    def _confirm_scope_stopped(self, unit, timeout=5):
        """Prove that the scope unit and its cgroup no longer run the sample."""
        deadline = time.monotonic() + timeout
        while True:
            state = self._systemd_state(unit)
            load, active = state.get('LoadState'), state.get('ActiveState')
            gone = load == 'not-found' and active in (None, 'inactive')
            inactive = load == 'loaded' and active == 'inactive'
            if ((gone or inactive) and state.get('MainPID', '0') == '0' and
                    state.get('SubState', 'dead') == 'dead'):
                return
            if load != 'loaded' or active not in ('active', 'activating', 'deactivating'):
                raise Blocked('scope state is incomplete or inconsistent: ' + unit)
            if time.monotonic() >= deadline:
                raise Blocked('scope shutdown not confirmed: ' + unit)
            time.sleep(0.05)

    def _confirm_result(self, result, unit, op):
        if result.get('unit') != unit or result.get('op') != op:
            raise Blocked('wrong scope or operation in RESULT')
        if result['status'] != STATUS_OK:
            return
        if not _valid_local_result(result, op):
            raise Blocked('invalid controller identity or scope evidence')
        pid, scope = result['pid'], result['scope_envelope']
        if compare_environments(self.service_envelope, scope)['state'] != EQUIVALENT:
            raise Blocked('scope is not equivalent to the service')
        src = rp.Source('/')
        # Check kernel membership independently while the child is waiting for ACK.
        if '0::' + scope['self_path'] not in src.read_text('/proc/%d/cgroup' % pid, rp.CGROUP_FILE_LIMIT).splitlines():
            raise Blocked('controller does not belong to the reported scope')
        observed = read_envelope(src, scope['self_path'])
        _scope_identity(src, observed['levels'][0]['dir'], unit, pid)
        if _scope_change_problem(result['final_scope_envelope'], observed):
            raise Blocked('scope evidence disagrees with the kernel')

    def measure(self, op, fixture=None):
        if op != IDLE_OP and op not in ALL_OPS:
            raise BenchmarkError('unknown operation')
        if op in EXTERNAL_OPS:
            raise Blocked('installer operations require external measurements')
        popen = self.popen or subprocess.Popen
        properties = None
        if self.service_envelope is not None:
            properties = scope_properties(self.service_envelope)
        unit = 'vps-bench-' + secrets.token_hex(16) + '.scope'
        argv = build_scope_argv(self._binary(), op, self.slice_name, unit=unit, properties=properties,
                                capabilities_path=self.capabilities_path)
        try:
            proc = popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True, start_new_session=True)
        except OSError as exc:
            raise Blocked('scope launch failed: ' + type(exc).__name__) from None
        deadline = time.monotonic() + self.timeout
        finished = False
        try:
            line, failure = self._read_line_with_timeout(proc.stdout, self.timeout)
            if failure or not line:
                raise Blocked('scope measurement failed: ' + (failure or 'EOF'))
            result = decode_result(line)
            self._confirm_result(result, unit, op)
            proc.stdin.write('ACK\n')
            proc.stdin.flush()
            if proc.wait(timeout=max(0, deadline - time.monotonic())) != 0:
                raise Blocked('scope controller did not exit successfully')
            self._confirm_scope_stopped(unit, timeout=max(1, min(5, self.timeout)))
            finished = True
            return result
        except (OSError, ValueError, rp.ProbeError, subprocess.TimeoutExpired) as exc:
            raise Blocked('scope control failed: ' + str(exc)) from exc
        finally:
            try:
                if not finished:
                    self._terminate(proc, unit)
            finally:
                for stream in (proc.stdin, proc.stdout):
                    if hasattr(stream, 'close'):
                        stream.close()


class FakeMeter:
    """Deterministic meter used only to exercise the harness contract in tests.

    When a fixture is supplied it is prepared, invoked and cleaned for real, so
    tests can prove sample-to-sample fixture isolation without a systemd scope.
    """

    def __init__(self, results):
        self.results = results
        self.calls = []

    def measure(self, op, fixture=None):
        self.calls.append(op)
        if fixture is not None:
            prepared = None
            try:
                prepared = fixture.prepare()
                fixture.invoke(prepared)
            finally:
                if prepared is not None and hasattr(fixture, 'cleanup'):
                    fixture.cleanup(prepared)
        value = self.results.get(op)
        if callable(value):
            value = value(op)
        if value is None:
            return {'op': op, 'status': STATUS_BLOCKED, 'reason': 'no fake result'}
        return dict(value)


# -------------------------------------------------------------- fixtures -----

PW = 'benchmark-password-000000000000'
PW2 = 'benchmark-password-111111111111'
INDEP_PW = 'independent-backup-password-00000'
TOKEN_OPS = ('change-password', 'api-change', 'export', 'restore', 'key-rotation', 'backup', 'key-cleanup')


class _NullGate:
    """Permissive gate used only for measurement fixtures, never in production."""

    def __call__(self, kind):
        return self._cm()

    @contextmanager
    def _cm(self):
        yield

    def checkpoint(self, extra=0):
        return None


class _VaultFixture:
    """Own a fresh private vault from mkdir through teardown, even on failed setup."""

    def __init__(self):
        self._roots = {}

    @contextmanager
    def _prepare_vault(self, prefix, gate, parent=None):
        import auth
        root = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
        prepared = {'root': root, 'auth': None, 'token': None}
        self._roots[id(prepared)] = root
        try:
            prepared['auth'] = auth.Auth(str(root), gate=gate)
            yield prepared
        except BaseException as exc:
            issue = _cleanup_fixture(self, prepared)
            if issue:
                exc.add_note(issue)
            raise

    def cleanup(self, prepared=None):
        if not prepared:
            return
        root = self._roots.pop(id(prepared), None)
        if root is None:
            return
        errors = []
        if prepared.get('auth') is not None:
            try:
                prepared['auth'].close()
            except Exception as exc:
                errors.append(_describe_exception(exc))
        try:
            shutil.rmtree(root)
        except FileNotFoundError:
            if os.path.lexists(root):
                errors.append('temporary vault not fully removed: ' + str(root))
        except Exception as exc:
            errors.append('cannot remove temporary vault ' + str(root) + ': ' + _describe_exception(exc))
        if errors:
            raise OSError('; '.join(errors))


class AuthFixture(_VaultFixture):
    """Fresh, isolated auth vault for one operation sample.

    ``prepare`` builds a brand new vault state for every sample so a state
    changing operation can never inherit the previous sample's mutations. If
    any prerequisite step (initialize/login/export) fails, the vault and its
    temporary root are torn down before the error propagates, so a failed
    preparation never leaks a directory or a half-built credential store.
    """

    def __init__(self, op):
        super().__init__()
        self.op = op

    def prepare(self):
        try:
            import auth as auth_module
        except ImportError as exc:
            raise Blocked('auth business dependency unavailable: ' + str(exc)) from None
        with self._prepare_vault('rpb-auth-', _NullGate()) as prepared:
            vault = prepared['auth']
            if self.op != 'initialize':
                prepared['recovery'] = vault.initialize(PW, PW, local_authority=True)
            if self.op in TOKEN_OPS:
                prepared['token'] = vault.login(PW, source='127.0.0.1')
                # Exercise the real object loops, leaving one free slot for create_api.
                for index in range(auth_module.MAX_APIS - int(self.op == 'api-change')):
                    vault.create_api(prepared['token'], 'benchmark-%02d' % index)
            if self.op == 'login':
                for _ in range(4):
                    vault.login(PW, source='127.0.0.1')
            if self.op == 'restore':
                prepared['package'] = vault.export_backup(prepared['token'], INDEP_PW)
            if self.op == 'key-cleanup':
                # Retire a generation beyond both protected backup slots.
                vault.rotate_keys(prepared['token'])
                vault.rotate_keys(prepared['token'])
            if self.op != 'initialize':
                prepared['revision'] = vault.state()['revision']
        return prepared

    def invoke(self, prepared):
        op = self.op
        vault = prepared['auth']
        token = prepared['token']
        if op == 'initialize':
            recovery = vault.initialize(PW, PW, local_authority=True)
            if vault.state()['recovery'] != _sha256(recovery.encode()):
                raise OperationFailed('initialization did not persist the recovery record')
        elif op == 'login':
            vault.validate(vault.login(PW, source='127.0.0.1'))
        elif op == 'change-password':
            vault.change_password(token, PW, PW2, PW2, source='127.0.0.1')
        elif op == 'recovery':
            vault.recover(prepared['recovery'], PW2, PW2, source='127.0.0.1')
        elif op == 'api-change':
            record = vault.create_api(token, 'benchmark')
            vault.delete_api(token, record['id'], 'benchmark')
        elif op == 'export':
            if not vault.export_backup(token, INDEP_PW):
                raise OperationFailed('empty export')
        elif op == 'restore':
            vault.restore_backup(token, prepared['package'], INDEP_PW)
        elif op == 'key-rotation':
            vault.rotate_keys(token)
        elif op == 'backup':
            if vault.local_backup(token) != prepared['revision']:
                raise OperationFailed('backup revision mismatch')
        elif op == 'key-cleanup':
            if vault.collect_objects(token) <= 0:
                raise OperationFailed('no retired objects collected')
        else:
            raise Blocked('no auth fixture for ' + op)
        if op in ('change-password', 'recovery', 'restore', 'key-rotation', 'api-change'):
            if vault.state()['revision'] != prepared['revision'] + (2 if op == 'api-change' else 1):
                raise OperationFailed('vault operation did not commit')


# ------------------------------------------------- capability binding (P0-5) --
#
# The benchmark -- never the operator -- binds every capability-driven operation
# to its real business entry point. The operator's capability file may only
# *enable* an operation; it can never name an executable, an interpreter, an
# argv, a printed result or a timeout, because a subprocess that merely exits
# zero (or prints a convincing JSON blob) is no proof that a business operation
# ran. The benchmark constructs the real object graph from function.py's own
# classes and invokes the real method in-process inside the measuring scope, and
# it is the *real return value* -- not anything a process printed -- that is
# verified.

# Panel/module operations that require a genuinely deployed capability.
CAPABILITY_OPS = PANEL_OPS + (MODULE_METADATA_OP,)

# The canonical real business entry point behind every capability-driven
# operation. These names are the benchmark's own binding; they are never taken
# from operator input and are used only to document and construct the call.
CAPABILITY_ENTRYPOINTS = {
    'qr': 'function.PanelBackend.qr',
    'diagnostics': 'function.PanelBackend.detail',
    'xray-test': 'function.XraySelfTest.__call__',
    'module-metadata': 'function.ModuleInstaller.prepare',
}

# Deployed locations the benchmark uses to construct the real object graph.
PANEL_CONFIG_PATH = '/etc/node-panel/panel-config.json'
XRAY_CONFIG_PATH = '/usr/local/etc/xray/config.json'
XRAY_BINARY = '/usr/local/bin/xray'

# Fields a capability specification must never carry: each names something the
# benchmark would have to *execute* or print, so they are refused outright.
CAPABILITY_COMMAND_FIELDS = ('entrypoint', 'argv', 'command', 'exec', 'program',
                             'shell', 'result', 'timeout', 'interpreter')


def _capability_spec_problem(op, spec):
    """Return a reason when an operator capability spec tries to name a command.

    A valid specification is the boolean ``true`` (or an empty object), which
    only *enables* the operation. Any object that carries a command-bearing field
    is refused, so a capability file can never smuggle in an arbitrary command,
    an interpreter or a result to print.
    """
    if spec is True:
        return None
    if isinstance(spec, dict):
        named = sorted(k for k in CAPABILITY_COMMAND_FIELDS if k in spec)
        if named:
            return ('names ' + ', '.join(named) + '; the benchmark binds the ' + op +
                    ' business entry itself and refuses operator-supplied commands')
        if spec:
            return 'carries unexpected fields: ' + ', '.join(sorted(spec))
        return None
    if spec is False or spec is None:
        return 'is not enabled'
    return 'is malformed'


def _verify_module_metadata(repo, result):
    if (not isinstance(result, dict) or not result.get('confirmation') or not result.get('version')
            or not re.fullmatch('[0-9a-f]{64}', str(result.get('sha256')))
            or not str(result.get('source')).startswith('https://github.com/' + str(repo) + '/releases/')):
        return 'expected an official release, digest and confirmation'
    return None


def _verify_qr(result):
    """Return a reason when ``qr`` did not return a real SVG payload."""
    import base64
    import binascii
    if not isinstance(result, str) or not result:
        return 'expected a base64 SVG payload'
    try:
        raw = base64.b64decode(result, validate=True)
    except (ValueError, binascii.Error):
        return 'payload is not valid base64'
    from xml.etree import ElementTree
    try:
        svg = ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        return 'malformed SVG image'
    if svg.tag != '{http://www.w3.org/2000/svg}svg' or not any(
            p.get('d') for p in svg.iter('{http://www.w3.org/2000/svg}path')):
        return 'missing QR image paths'
    return None


def _verify_diagnostics(result):
    """Return a reason when ``detail`` did not return a diagnostics mapping."""
    if not isinstance(result, dict):
        return 'expected a diagnostics mapping'
    for key in ('dns', 'tcp', 'https'):
        if not str(result.get(key)).startswith('正常'):
            return 'server diagnostics did not complete: ' + key
    if not result.get('egress_ip'):
        return 'egress lookup incomplete'
    return None


# Builder that constructs the real object graph for one capability operation.
# The benchmark owns this registry: an operation's entry point is never taken
# from operator input.
def _capability_build_qr(function, vault, gate, panel_config, xray_config, prepared):
    if not Path(xray_config).is_file():
        raise Blocked('qr requires a readable Xray configuration at ' + str(xray_config))
    xray = function.XrayTransaction(vault.store, xray_config, gate, None, None, vault.validate)
    backend = _capability_backend(function, vault, gate, panel_config, xray)
    nodes = backend.nodes(prepared['token'], True)
    if not nodes:
        raise Blocked('qr requires a configured Xray node; none is available')
    prepared['ident'] = max(nodes, key=lambda node: len(node['uri']))['id']
    return backend


def _capability_backend(function, vault, gate, panel_config, xray=None):
    import active as active_module
    coordinator = function.Coordinator(vault, active_module.Active(), gate, xray=xray)
    return function.PanelBackend(coordinator, panel_config=panel_config)


class CapabilityRunner(_VaultFixture):
    """Benchmark-owned binding from an operation to its real business call.

    The benchmark constructs the real object graph with function.py's real
    classes and calls the real business method in-process, inside the measuring
    scope, so the operation's memory is charged to that scope. The operator
    supplies no command of any kind: :meth:`prepare` refuses any specification
    that names one, and refuses any operation whose real dependencies cannot be
    satisfied. A real return value is always required; a printed blob or a zero
    exit status can never stand in for it.
    """

    def __init__(self, op, capability=True, *, panel_config=None, xray_config=None,
                 gate=None, workspace=None):
        super().__init__()
        self.op = op
        self.capability = capability
        self.panel_config = Path(panel_config) if panel_config is not None else Path(PANEL_CONFIG_PATH)
        self.xray_config = Path(xray_config) if xray_config is not None else Path(XRAY_CONFIG_PATH)
        self.gate = gate if gate is not None else _NullGate()
        self.workspace = Path(workspace) if workspace is not None else None

    def prepare(self):
        if self.op not in CAPABILITY_OPS:
            raise Blocked(self.op + ' has no capability-driven business entry point')
        problem = _capability_spec_problem(self.op, self.capability)
        if problem is not None:
            raise Blocked(self.op + ' capability ' + problem)
        try:
            import function
        except ImportError as exc:
            raise Blocked('business dependency unavailable: ' + str(exc)) from None
        if self.op == 'xray-test':
            src = rp.Source('/')
            unit = Path(rp.read_self_cgroup(src)).name
            if not SCOPE_NAME.fullmatch(unit) or not os.access(XRAY_BINARY, os.X_OK) or not self.xray_config.is_file():
                raise Blocked('xray-test requires an isolated benchmark scope, Xray and its configuration')

            def in_scope(argv):
                # The controller already owns a fresh scope. A sibling transient
                # service would exclude Xray from this scope's peak accounting.
                _scope_identity(src, read_self_memory(src)['dir'], unit, os.getpid())
                return argv, None

            runner = function.BoundedCommand(self.gate, in_scope)
            return {'tester': function.XraySelfTest(runner, XRAY_BINARY),
                    'transaction': function.XrayTransaction(None, self.xray_config, self.gate, None, None, None)}
        with self._prepare_vault('rpb-cap-', self.gate, self.workspace) as prepared:
            vault = prepared['auth']
            if self.op in ('qr', 'diagnostics', 'module-metadata'):
                vault.initialize(PW, PW, local_authority=True)
                prepared['token'] = vault.login(PW, source='127.0.0.1')
            if self.op == 'module-metadata':
                backend = _capability_backend(function, vault, self.gate, self.panel_config)
                prepared['installer'] = function.ModuleInstaller(backend, None)
            elif self.op == 'qr':
                prepared['backend'] = _capability_build_qr(function, vault, self.gate, self.panel_config,
                                                           self.xray_config, prepared)
            elif self.op == 'diagnostics':
                prepared['backend'] = _capability_backend(function, vault, self.gate, self.panel_config)
                prepared['headers'] = {'CF-Connecting-IP': '1.1.1.1'}  # fixed public test address
            return prepared

    def invoke(self, prepared):
        op = self.op
        if op == 'xray-test':
            raw, _ = prepared['transaction']._read()
            prepared['tester'](raw)  # XraySelfTest raises on any unsuccessful -test
            return 0
        if op == 'module-metadata':
            installer = prepared['installer']
            for name in ('xray', 'cloudflared'):
                result = installer.prepare(prepared['token'], name)
                problem = _verify_module_metadata(installer.SOURCES[name][0], result)
                if problem:
                    raise OperationFailed(problem)
            return 0
        elif op == 'qr':
            result = prepared['backend'].qr(prepared['token'], prepared['ident'])
            problem = _verify_qr(result)
        elif op == 'diagnostics':
            backend = prepared['backend']
            visitor = backend.detail(prepared['token'], 'visitor', prepared['headers'])
            if visitor.get('ip') != prepared['headers']['CF-Connecting-IP'] or visitor.get('asn') in (None, '', '未获取'):
                raise OperationFailed('visitor network lookup incomplete')
            result = backend.detail(prepared['token'], 'serverdiag', prepared['headers'])
            problem = _verify_diagnostics(result)
        else:
            raise Blocked(op + ' has no capability-driven business entry point')
        if problem is not None:
            raise OperationFailed(op + ' business operation did not produce the expected result: ' +
                                  problem)
        return 0


def build_fixture(op, capabilities=None):
    if op in AUTH_OPS:
        return AuthFixture(op)
    if op in CAPABILITY_OPS:
        caps = capabilities if capabilities is not None else default_capabilities()
        return CapabilityRunner(op, caps.get(op, False))
    if op in EXTERNAL_OPS:
        raise Blocked(op + ' must be measured externally')
    raise BenchmarkError('unknown operation ' + str(op))


def default_capabilities():
    """No capability is assumed.

    Panel and module operations stay BLOCKED until a deployment *enables* them;
    enabling only permits the benchmark to attempt its own real binding, which
    still BLOCKS when the operation's real dependencies are unavailable.
    """
    return {}


def load_capabilities(path):
    """Load a capability enablement file, refusing any operator-supplied command.

    ``None`` yields the fail-closed default. The file must be a JSON object that
    maps each operation to ``true`` (or an empty object). Any entry that names an
    executable, an argv, an interpreter or a result to print is refused, so the
    file can never smuggle in an arbitrary command.
    """
    if not path:
        return default_capabilities()
    raw = _read_document(path)
    try:
        doc = _parse_json(raw)
    except (ValueError, UnicodeError):
        raise BenchmarkError('capability specification is not valid JSON') from None
    if not isinstance(doc, dict):
        raise BenchmarkError('capability specification must be an object')
    for op, spec in doc.items():
        if op not in CAPABILITY_OPS:
            raise BenchmarkError('unknown capability ' + op)
        problem = _capability_spec_problem(op, spec)
        if problem is not None:
            raise BenchmarkError('capability ' + str(op) + ' ' + problem)
    return doc


# ---------------------------------------------------------------- measurer ---

READING_FIELDS = ('op', 'unit', 'status', 'reset', 'pre_current', 'final_peak', 'increment',
                  'boundary', 'cleanup_issue')


def _valid_reading(record, op, boundary):
    if not isinstance(record, dict) or not all(k in record for k in READING_FIELDS):
        return False
    pre, peak, delta = record['pre_current'], record['final_peak'], record['increment']
    return (record['status'] == STATUS_OK and record['op'] == op and record['cleanup_issue'] is None
            and record['reset'] in ('applied', 'unsupported') and record['boundary'] == boundary
            and isinstance(record['unit'], str) and SCOPE_NAME.fullmatch(record['unit']) is not None
            and all(type(n) is int for n in (pre, peak, delta)) and 0 <= pre <= peak
            and delta == peak - pre and delta < RAM_LIMIT)


def _valid_local_result(record, op):
    """Check live scope evidence before reducing it to the profile's reading fields."""
    scope, final = record.get('scope_envelope'), record.get('final_scope_envelope')
    pid = record.get('pid')
    if (op not in (*LOCAL_OPS, IDLE_OP) or type(pid) is not int or pid <= 0 or
            _scope_change_problem(scope, final)):
        return False
    return (_valid_reading(record, op, _boundary_digest(scope)) and
            Path(scope['self_path']).name == record['unit'] and
            record['final_peak'] <= final['levels'][0]['peak'] and
            (record['reset'] == 'applied' or record['final_peak'] >= scope['levels'][0]['peak']))


def measure_operation(meter, op, fixture, samples=N_MIN, *, observe=None):
    """Collect ``samples`` measurements for one operation.

    The meter owns fixture handling: the real scope meter rebuilds a fresh,
    isolated fixture inside the scope for every sample, while the fake meter
    prepares/invokes/cleans the supplied fixture so isolation can be asserted.
    A meter that cannot obtain a trustworthy measurement reports it as a
    BLOCKED sample instead of aborting the whole run.
    """
    results = []
    for _ in range(samples):
        if observe:
            observe()
        try:
            result = dict(meter.measure(op, fixture))
            if result.get('op') != op:
                raise BenchmarkError('meter reported a different operation')
        except Blocked as exc:
            result = {'op': op, 'status': STATUS_BLOCKED, 'reason': str(exc)}
        except BenchmarkError as exc:
            result = {'op': op, 'status': STATUS_ERROR,
                      'reason': type(exc).__name__ + ': ' + str(exc)}
        except Exception as exc:  # noqa: BLE001 - one bad sample cannot become a valid sample
            result = {'op': op, 'status': STATUS_ERROR,
                      'reason': _describe_exception(exc)}
        if observe:
            observe()
        results.append(result)
    return results


def summarize_operation(results):
    """Reduce per-sample results into one operation record."""
    good = []
    invalid = []
    seen = set()
    op = results[0].get('op') if results else None
    for record in results:
        if record.get('status') != STATUS_OK or record.get('cleanup_issue'):
            continue
        if not _valid_local_result(record, op) or record['unit'] in seen:
            invalid.append('invalid scope or peak evidence')
        else:
            seen.add(record['unit'])
            good.append(record)
    increments = [r['increment'] for r in good]
    blocked = [r.get('reason', 'blocked') for r in results if r.get('status') == STATUS_BLOCKED]
    errors = [r.get('reason', 'error') for r in results if r.get('status') == STATUS_ERROR]
    if blocked:
        return {'status': STATUS_BLOCKED, 'samples': increments, 'reasons': blocked}
    if errors or invalid:
        reasons = errors + invalid
        return {'status': STATUS_ERROR, 'samples': [], 'reasons': reasons}
    if len(good) != len(results) or _sample_values_problem(increments):
        return {'status': STATUS_ERROR, 'samples': [], 'reasons': ['invalid measurement or cleanup']}
    if len(good) < N_MIN:
        return {'status': STATUS_BLOCKED, 'samples': increments,
                'reasons': ['fewer than N_MIN valid samples; collect more samples']}
    # Tukey is diagnostic only.  A high business peak is still a valid kernel
    # observation and must remain in the conservative budget input.  Dropping
    # it here would both understate the budget and make a five-sample run appear
    # complete after silently deleting a real sample.
    _kept, outliers = tukey_filter(increments)
    return {'status': STATUS_OK, 'samples': increments, 'filtered': list(increments),
            'readings': [{k: r.get(k) for k in READING_FIELDS} for r in good], 'source': 'local',
            'rejected': [], 'outliers': outliers, 'summary': sample_summary(increments)}


# --------------------------------------------------------- external import ---

def external_digest(doc):
    """Integrity digest over the document with its ``integrity`` field removed."""
    body = dict(doc)
    body.pop('integrity', None)
    return _sha256(_canonical(body).encode('ascii'))


def _timestamp(value):
    try:
        return isinstance(value, str) and datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _valid_environment(env):
    if (not isinstance(env, dict) or env.get('valid') is not True or env.get('issues') != [] or
            env.get('probe_version') != PROBE_VERSION_EXPECTED or env.get('benchmark_version') != BENCHMARK_VERSION
            or not _timestamp(env.get('generated_at'))):
        return False
    cg, system, mem = env.get('cgroup'), env.get('system'), env.get('meminfo')
    if not isinstance(system, dict) or not isinstance(mem, dict):
        return False
    if any(not isinstance(system.get(key), str) or not system[key] for key in ('arch', 'python_version')):
        return False
    if any(type(v) is not int or v <= 0 for v in (system.get('cpu_count'), system.get('page_size'), mem.get('MemTotal'))):
        return False
    return (type(mem.get('SwapTotal')) is int and mem['SwapTotal'] == 0 and
            compare_environments(cg, cg)['state'] == EQUIVALENT and
            env.get('fingerprint') == environment_fingerprint(env))


def _check_readings(readings, samples, op, boundary, seen):
    if not isinstance(readings, list) or len(readings) != len(samples):
        raise BenchmarkError(op + ': raw scope evidence missing')
    for reading, value in zip(readings, samples):
        if (not _valid_reading(reading, op, boundary) or reading['increment'] != value or
                reading['unit'] in seen):
            raise BenchmarkError(op + ': repeated scope or inconsistent peak evidence')
        seen.add(reading['unit'])


def validate_external_document(doc, local_environment, expected_op=None):
    try:
        return _validate_external(doc, local_environment, expected_op)
    except (BenchmarkError, KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError) as exc:
        return {'verified': False, 'issues': ['invalid external evidence: ' + str(exc)],
                'operation': expected_op, 'increments': []}


def _validate_external(doc, local_environment, expected_op):
    """Validate one external measurement document.

    ``verified`` requires the schema, the operator block, integrity, at least
    N_MIN samples and a *locally recomputed* EQUIVALENT cgroup environment. A
    missing local service envelope is **not** a pass: without it the local
    environment-equivalence check cannot run, so the document is refused rather
    than reported as verified. A SHA256 digest proves integrity only; it cannot
    prove the operator identity or the measuring environment is genuine.
    """
    issues = []
    if not isinstance(doc, dict):
        return {'verified': False, 'issues': ['document is not an object'], 'operation': None, 'increments': []}
    if doc.get('schema') != EXTERNAL_SCHEMA:
        issues.append('unexpected schema')
    if type(doc.get('schema_version')) is not int or doc['schema_version'] != EXTERNAL_SCHEMA_VERSION:
        issues.append('unexpected schema_version')
    op = doc.get('operation')
    if op not in EXTERNAL_OPS:
        issues.append('operation is not an external installer operation')
    if expected_op is not None and op != expected_op:
        issues.append('operation does not match the slot being filled')
    if doc.get('benchmark_version') != BENCHMARK_VERSION:
        issues.append('unexpected benchmark_version')
    if doc.get('probe_version') != PROBE_VERSION_EXPECTED:
        issues.append('unexpected probe_version')
    n = doc.get('n')
    samples = doc.get('samples')
    if type(n) is not int or n < N_MIN:
        issues.append('n below N_MIN')
    if not isinstance(samples, list) or len(samples) < N_MIN:
        issues.append('samples below N_MIN')
    if isinstance(samples, list) and any(type(s) is not int or s < 0 or s >= RAM_LIMIT for s in samples):
        issues.append('samples must be byte counts below the hardware ceiling')
    if type(n) is int and isinstance(samples, list) and n != len(samples):
        issues.append('n does not match sample count')
    operator = doc.get('operator')
    if not isinstance(operator, dict) or not all(isinstance(operator.get(k), str) and operator.get(k).strip()
                                                for k in ('name', 'contact', 'collected_at')):
        issues.append('operator block incomplete')
    elif not _timestamp(operator['collected_at']):
        issues.append('invalid operator collection time')
    artifact = doc.get('artifact')
    if (doc.get('method') != MEASUREMENT_METHOD or not isinstance(artifact, dict) or
            not isinstance(artifact.get('version'), str) or not artifact['version'].strip() or
            not isinstance(artifact.get('sha256'), str) or not re.fullmatch('[a-f0-9]{64}', artifact['sha256'])):
        issues.append('missing measurement method or artifact identity')
    environment = doc.get('environment')
    if not _valid_environment(local_environment):
        issues.append('local service environment is unavailable; equivalence cannot be verified')
    elif not _valid_environment(environment) or doc.get('fingerprint') != environment['fingerprint']:
        issues.append('invalid external environment or fingerprint')
    else:
        equivalence = compare_environments(local_environment['cgroup'], environment['cgroup'])
        if (equivalence['state'] != EQUIVALENT or environment_fingerprint(
                dict(environment, cgroup=local_environment['cgroup'])) != local_environment['fingerprint']):
            issues.append('external environment is not EQUIVALENT')
    if not issues:
        # Outlier filtering is never an authority gate.  All valid external
        # samples remain part of the conservative budget and are retained as
        # auditable raw readings; dispersion is handled by ``comp_ratio``.
        _check_readings(doc.get('readings'), samples, op, _boundary_digest(environment['cgroup']), set())
    integrity = doc.get('integrity')
    if not isinstance(integrity, dict) or integrity.get('algorithm') != 'sha256':
        issues.append('integrity block missing')
    elif integrity.get('digest') != external_digest(doc):
        issues.append('integrity digest mismatch')
    verified = not issues
    return {'verified': verified, 'issues': issues, 'operation': op,
            'increments': list(samples) if verified else []}


def load_external_document(raw):
    if len(raw) > MAX_PROFILE_BYTES:
        raise BenchmarkError('external document exceeds size limit')
    try:
        return _parse_json(raw)
    except (ValueError, UnicodeError) as exc:
        raise BenchmarkError('external document is not valid JSON') from None


# ------------------------------------------------------------- profile I/O ---

# Every profile field that must be integrity-protected. The fingerprint is
# computed over exactly these fields so tampering with operations, environment,
# generated_at, budgets, status or equivalence is always detected.
PROFILE_PROTECTED_FIELDS = (
    'schema_version', 'benchmark_version', 'probe_version', 'status',
    'generated_at', 'cgroup_equivalence', 'profiles', 'reserve',
    'available_floor', 'constants', 'operations', 'environment_fingerprint',
    'environment', 'issues', 'observations',
)


def profile_fingerprint(profile):
    """SHA256 over every integrity-protected field of a profile.

    The fingerprint must cover the complete measurement evidence, not merely the
    top-level summary, so that any change to a protected field is caught at load
    time instead of silently accepted.
    """
    protected = dict((key, profile.get(key)) for key in PROFILE_PROTECTED_FIELDS)
    return _sha256(_canonical(protected).encode('ascii'))


def build_profile(operations, constants, profiles, reserve, floor, env, equivalence, *, generated_at=None,
                  issues=None, observations=None):
    """Assemble a profile document from measurement results.

    ``status`` is ``complete`` only when every one of the 17 operations is
    measured or externally verified, equivalence is EQUIVALENT, no rejection
    threshold was crossed, and the worst-case concurrency check passes. The
    feasibility gate uses the v3 formula
    ``required = reserve + max(profiles[op] for op != 'login') + profiles['login']``
    and refuses to report a formal profile complete when ``required`` exceeds
    the available floor.
    """
    all_ok = all(operations.get(op, {}).get('status') == STATUS_OK for op in ALL_OPS)
    reasons = list(rejection_reasons(constants))
    if equivalence != EQUIVALENT:
        reasons.append('cgroup environment is ' + equivalence)
    if not all_ok:
        reasons.append('not every operation has a trustworthy measurement')
    reasons.extend(issues or [])
    status = STATUS_COMPLETE if not reasons else STATUS_INCOMPLETE
    # A formal profile must additionally be feasible under worst-case
    # concurrency; otherwise it may only be retained as an incomplete candidate.
    if status == STATUS_COMPLETE:
        if set(profiles) != set(ALL_OPS):
            reasons.append('a complete profile must budget every operation')
            status = STATUS_INCOMPLETE
        else:
            records_problem = _complete_records_problem(operations)
            if records_problem is not None:
                reasons.append(records_problem)
                status = STATUS_INCOMPLETE
            else:
                verdict = feasibility(profiles, reserve, floor)
                if not verdict['feasible']:
                    reasons.append('worst-case feasibility fails: reserve + max(normal) + login = %d '
                                   'exceeds available_floor %d' % (verdict['required'], floor))
                    status = STATUS_INCOMPLETE
    profile = {
        'schema_version': PROFILE_SCHEMA_VERSION,
        'benchmark_version': BENCHMARK_VERSION,
        'probe_version': PROBE_VERSION_EXPECTED,
        'status': status,
        'generated_at': (generated_at or _utcnow()).isoformat(),
        'cgroup_equivalence': equivalence,
        'profiles': dict(profiles),
        'reserve': int(reserve),
        'available_floor': int(floor),
        'constants': dict(constants),
        'operations': operations,
        'observations': observations or {},
        'environment_fingerprint': environment_fingerprint(env) if env else None,
        'environment': env,
        'issues': reasons,
    }
    if status == STATUS_COMPLETE:
        try:
            _verify_measurements(profile)
        except BenchmarkError as exc:
            profile['issues'].append(str(exc))
            profile['status'] = STATUS_INCOMPLETE
    profile['fingerprint'] = profile_fingerprint(profile)
    return profile


def _sample_values_problem(samples):
    """Return a reason when ``samples`` is not a list of non-negative integers.

    ``bool`` is deliberately rejected: ``type(True) is bool``, never ``int``, so
    a boolean can never masquerade as a byte-count sample.
    """
    if not isinstance(samples, list):
        return 'must be a list'
    for value in samples:
        if type(value) is not int or not 0 <= value < RAM_LIMIT:
            return 'must contain only non-negative integer increments below RAM_LIMIT'
    return None


def _complete_records_problem(operations):
    """Return a reason when records cannot support a formal (complete) profile.

    A formal profile requires every operation to be measured (``ok``) with at
    least :data:`N_MIN` valid samples. This is enforced at generation time as
    well as at load/write time, so no entry point can emit a formal profile that
    carries a single sample per operation.
    """
    for op in ALL_OPS:
        record = operations.get(op)
        if not isinstance(record, dict) or record.get('status') != STATUS_OK:
            return 'operation ' + op + ' has no trustworthy measurement'
        samples = record.get('samples')
        problem = _sample_values_problem(samples)
        if problem is not None:
            return 'operation ' + op + ' samples ' + problem
        if len(samples) < N_MIN:
            return ('operation ' + op + ' has fewer than %d valid samples, so the profile '
                    'cannot be complete' % N_MIN)
    return None


def _verify_measurements(profile):
    """Reconstruct all derived values without trusting the summary or its digest."""
    env = profile['environment']
    if (profile['issues'] or not _valid_environment(env) or
            profile['environment_fingerprint'] != env['fingerprint'] or
            not env['cgroup']['self_path'].endswith('.service')):
        raise BenchmarkError('complete profile requires an issue-free service environment')
    observations = profile['observations']
    if not isinstance(observations, dict) or observations.get('method') != MEASUREMENT_METHOD:
        raise BenchmarkError('missing scope observations')
    boundary = _boundary_digest(env['cgroup'])
    seen = set()
    idle = observations.get('idle')
    if not isinstance(idle, list) or len(idle) < N_MIN or _sample_values_problem(idle):
        raise BenchmarkError('invalid idle baseline')
    _check_readings(observations.get('idle_readings'), idle, IDLE_OP, boundary, seen)
    per_op = {}
    for op in ALL_OPS:
        record = profile['operations'][op]
        samples = record['samples']
        if (len(samples) < N_MIN or record.get('filtered') != samples or record.get('rejected')
                or record.get('reasons')):
            raise BenchmarkError(op + ': inconsistent raw samples')
        if op in EXTERNAL_OPS:
            doc = record.get('document')
            verdict = validate_external_document(doc, env, op)
            if record.get('source') != 'external' or not verdict['verified'] or verdict['increments'] != samples:
                raise BenchmarkError(op + ': invalid external measurement')
            readings = doc['readings']
        else:
            if record.get('source') != 'local' or record.get('summary') != sample_summary(samples):
                raise BenchmarkError(op + ': incorrect local result summary')
            readings = record.get('readings')
        _check_readings(readings, samples, op, boundary, seen)
        per_op[op] = samples
    available = observations.get('available')
    expected = 2 * (len(idle) + sum(len(per_op[op]) for op in LOCAL_OPS))
    if (not isinstance(available, list) or len(available) != expected or
            any(type(v) is not int or not 0 < v <= RAM_LIMIT for v in available)):
        raise BenchmarkError('incomplete service available series')
    constants = compute_constants(per_op, idle, available)
    if rejection_reasons(constants) or _canonical(profile['constants']) != _canonical(constants):
        raise BenchmarkError('compensation constants rejected or inconsistent')
    if (profile['reserve'] <= 0 or profile['reserve'] != constants['comp_reserve_margin'] or
            profile['available_floor'] != available_floor(available, constants['safety_discount']) or
            profile['profiles'] != {op: op_budget(values, constants) for op, values in per_op.items()}):
        raise BenchmarkError('derived reserve, floor or budgets disagree with measurements')


def validate_profile(profile):
    try:
        return _validate_profile(profile)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError) as exc:
        raise BenchmarkError('malformed profile evidence: ' + type(exc).__name__) from None


def _validate_profile(profile):
    """Full structural and integrity validation; raises ``BenchmarkError``.

    ``loads_profile`` only turns bytes into a dict and then defers entirely to
    this function, so there is no weaker entry point that bypasses the checks.
    The required-field set, field types, operation set, status, version and the
    fingerprint value are all verified here. Deliberately never uses ``assert``,
    so the checks stay effective under ``python -O``.
    """
    if not isinstance(profile, dict):
        raise BenchmarkError('profile must be an object')
    for key in PROFILE_PROTECTED_FIELDS + ('fingerprint',):
        if key not in profile:
            raise BenchmarkError('profile missing ' + key)
    if set(profile) != set(PROFILE_PROTECTED_FIELDS) | {'fingerprint'}:
        raise BenchmarkError('unknown profile fields')
    if type(profile['schema_version']) is not int or profile['schema_version'] != PROFILE_SCHEMA_VERSION:
        raise BenchmarkError('unsupported profile schema_version')
    if profile['benchmark_version'] != BENCHMARK_VERSION:
        raise BenchmarkError('unsupported benchmark_version')
    if profile['probe_version'] != PROBE_VERSION_EXPECTED:
        raise BenchmarkError('unsupported probe_version')
    status = profile['status']
    if status not in (STATUS_COMPLETE, STATUS_INCOMPLETE):
        raise BenchmarkError('invalid profile status')
    generated_at = profile['generated_at']
    if not _timestamp(generated_at):
        raise BenchmarkError('generated_at must be a non-empty timestamp string')
    equivalence = profile['cgroup_equivalence']
    if equivalence not in (EQUIVALENT, NOT_EQUIVALENT, INDETERMINATE):
        raise BenchmarkError('invalid cgroup_equivalence')
    profiles = profile['profiles']
    if not isinstance(profiles, dict):
        raise BenchmarkError('profiles must be an object')
    if 'normal' in profiles:
        raise BenchmarkError('profiles must not define a normal lane budget')
    if not set(profiles) <= set(ALL_OPS):
        raise BenchmarkError('profiles contains an unknown operation')
    for op, value in profiles.items():
        if type(value) is not int or not 0 < value < RAM_LIMIT:
            raise BenchmarkError('invalid budget for ' + op)
    if status == STATUS_COMPLETE and set(profiles) != set(ALL_OPS):
        raise BenchmarkError('a complete profile must budget exactly the 17 operations')
    reserve = profile['reserve']
    floor = profile['available_floor']
    # An INCOMPLETE candidate may legitimately carry no reserve or floor yet
    # (no usable session), so the nonzero bounds are only required for a profile
    # that claims to be complete and therefore authoritative.
    if type(reserve) is not int or not 0 <= reserve < RAM_LIMIT:
        raise BenchmarkError('invalid reserve')
    if type(floor) is not int or not 0 <= floor <= RAM_LIMIT:
        raise BenchmarkError('invalid available_floor')
    if status == STATUS_COMPLETE and reserve <= 0:
        raise BenchmarkError('a complete profile requires a positive reserve')
    if status == STATUS_COMPLETE and floor <= 0:
        raise BenchmarkError('a complete profile requires a positive available_floor')
    constants = profile['constants']
    if not isinstance(constants, dict):
        raise BenchmarkError('constants must be an object')
    for key in ('comp_ratio', 'comp_margin', 'comp_reserve_margin', 'safety_discount'):
        if key not in constants:
            raise BenchmarkError('constants missing ' + key)
        if type(constants[key]) not in (int, float):
            raise BenchmarkError('constant ' + key + ' must be numeric')
    operations = profile['operations']
    if not isinstance(operations, dict):
        raise BenchmarkError('operations must be an object')
    if not set(operations) <= set(ALL_OPS):
        raise BenchmarkError('operations contains an unknown operation')
    for op, record in operations.items():
        if not isinstance(record, dict):
            raise BenchmarkError('operation record for ' + op + ' must be an object')
        if record.get('status') not in (STATUS_OK, STATUS_BLOCKED, STATUS_ERROR):
            raise BenchmarkError('operation ' + op + ' has an invalid status')
        problem = _sample_values_problem(record.get('samples'))
        if problem is not None:
            raise BenchmarkError('operation ' + op + ' samples ' + problem)
    if status == STATUS_COMPLETE:
        if set(operations) != set(ALL_OPS):
            raise BenchmarkError('a complete profile must record every operation')
        if any(operations[op].get('status') != STATUS_OK for op in ALL_OPS):
            raise BenchmarkError('a complete profile must have a measurement for every operation')
        # A formal profile needs at least N_MIN valid samples per operation; a
        # single sample can never be promoted to complete.
        for op in ALL_OPS:
            if len(operations[op]['samples']) < N_MIN:
                raise BenchmarkError('a complete profile requires at least %d valid samples for %s'
                                     % (N_MIN, op))
        if equivalence != EQUIVALENT:
            raise BenchmarkError('a complete profile requires EQUIVALENT cgroup environment')
        _verify_measurements(profile)
        verdict = feasibility(profiles, reserve, floor)
        if not verdict['feasible']:
            raise BenchmarkError('profile is infeasible: required %d exceeds available_floor %d'
                                 % (verdict['required'], floor))
    env_fp = profile['environment_fingerprint']
    if env_fp is not None and not re.fullmatch(r'[0-9a-f]{64}', str(env_fp)):
        raise BenchmarkError('invalid environment_fingerprint')
    environment = profile['environment']
    if environment is not None and not isinstance(environment, dict):
        raise BenchmarkError('environment must be an object or null')
    if not isinstance(profile['issues'], list):
        raise BenchmarkError('issues must be a list')
    fingerprint = profile['fingerprint']
    if not re.fullmatch(r'[0-9a-f]{64}', str(fingerprint)):
        raise BenchmarkError('invalid fingerprint')
    if fingerprint != profile_fingerprint(profile):
        raise BenchmarkError('profile fingerprint mismatch')
    return True


def dumps_profile(profile):
    raw = _canonical(profile).encode('ascii')
    if len(raw) > MAX_PROFILE_BYTES:
        raise BenchmarkError('profile exceeds size limit')
    return raw


def loads_profile(raw):
    """Parse bytes into a profile and fully validate it.

    Responsibilities are split cleanly: this function only decodes the bytes,
    while every semantic and integrity rule lives in :func:`validate_profile`.
    """
    if len(raw) > MAX_PROFILE_BYTES:
        raise BenchmarkError('profile exceeds size limit')
    try:
        profile = _parse_json(raw)
    except (ValueError, UnicodeError) as exc:
        raise BenchmarkError('profile is not valid JSON') from None
    validate_profile(profile)
    return profile


# ---------------------------------------------------- atomic profile writer --

def _fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_fd(fd):
    """Flush one open descriptor's bytes and metadata to stable storage.

    Kept as its own seam so the write-ahead journal's *file* fsync is distinct
    from the *directory* fsync: both must complete before a formal replacement
    is allowed, and a test can fail exactly one of them.
    """
    os.fsync(fd)


def _atomic_write(path, raw, mode=0o600, *, before_replace=None):
    """Write ``raw`` to ``path`` through a same-directory rename, then fsync.

    Raises :class:`UncertainWrite` when the rename has already happened but the
    directory fsync failed: at that point the new bytes are visible and the
    durability of the rename cannot be proven.
    """
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix='.rpb-', dir=directory)
    replaced = False
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, 'wb', closefd=False) as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(fd)
        os.close(fd)
        fd = None
        if before_replace is not None:
            before_replace()
        os.replace(tmp, path)
        replaced = True
    finally:
        if fd is not None:
            os.close(fd)
        if not replaced:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
    try:
        _fsync_dir(directory)
    except OSError as exc:
        raise UncertainWrite('rename completed but directory fsync failed: ' + type(exc).__name__) from None


# ------------------------------------------------ protected-file safety ------

def _canonical_target(path):
    """Absolute, symlink-resolved form of a path, used only for aliasing checks."""
    return os.path.realpath(os.path.abspath(path))


def _read_fd(fd, limit):
    """Read at most ``limit`` bytes from an already-verified descriptor."""
    chunks = []
    remaining = limit
    while remaining > 0:
        chunk = os.read(fd, min(remaining, 1 << 16))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b''.join(chunks)


def _file_trust_problem(st):
    """Reject an existing profile file whose ownership or mode is unsafe."""
    if st.st_uid not in (0, os.geteuid()):
        return 'file is owned by uid ' + str(st.st_uid)
    if st.st_mode & 0o022:
        return 'file is writable by group or others'
    if st.st_nlink != 1:
        return 'file has unexpected link count'
    return None


def _symlink_problem(path):
    """Return a reason when ``path`` exists but is a symlink or non-regular file."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return 'cannot inspect: ' + type(exc).__name__
    if stat.S_ISLNK(st.st_mode):
        return 'path is a symbolic link'
    if not stat.S_ISREG(st.st_mode):
        return 'path is not a regular file'
    return None


def _parent_directory_problem(path):
    """Reject a parent directory where an atomic replace would be unsafe.

    The directory's type, owner and mode are all verified: a non-directory, a
    directory owned by neither root nor this process, or one that is group- or
    world-writable (without the sticky bit) can never host a protected file.
    """
    parent = os.path.dirname(os.path.abspath(path)) or '/'
    if os.path.realpath(parent) != parent:
        return 'symbolic link in parent path'
    try:
        st = os.stat(parent)
    except OSError as exc:
        return 'parent directory unreadable: ' + type(exc).__name__
    if not stat.S_ISDIR(st.st_mode):
        return 'parent is not a directory'
    if st.st_uid not in (0, os.geteuid()):
        return 'parent directory is owned by uid ' + str(st.st_uid)
    if st.st_mode & 0o002 and not st.st_mode & stat.S_ISVTX:
        return 'parent directory is world-writable without the sticky bit'
    if st.st_mode & 0o020:
        return 'parent directory is group-writable'
    return None


class ProfileWriter:
    """Atomic, recoverable commit of a formal profile plus a same-directory backup.

    The two files are replaced independently; they are deliberately *not*
    presented as a single atomic transaction. A formal replace that succeeded
    but whose directory fsync failed (or whose re-read did not match) puts the
    writer into COMMIT_UNCERTAIN and persists a marker file next to the profile,
    so the uncertain state survives the process and blocks every later write
    until :meth:`recheck` confirms the on-disk state. ``--force`` can never skip
    that recovery check.
    """

    def __init__(self, path=DEFAULT_PROFILE_PATH, backup_suffix='.bak', *, service_path=DEFAULT_SERVICE):
        if backup_suffix != '.bak':
            raise BenchmarkError('a single canonical backup path is required')
        self.path = os.path.abspath(path)
        self.service_path = service_path
        self.backup_path = self.path + backup_suffix
        self.journal_path = self.path + UNCERTAIN_SUFFIX
        self.guard_path = self.path + '.pending'
        self.journal_temp_path = self.journal_path + '.tmp'
        self.guard_temp_path = self.guard_path + '.tmp'
        self.directory = os.path.dirname(self.path)
        self.disabled = False
        self.uncertain = self._journal_present()

    @contextmanager
    def _locked(self):
        problem = _parent_directory_problem(self.path)
        if problem:
            raise BenchmarkError(problem)
        # Lock the stable parent inode, not a file replaced by the transaction.
        fd = os.open(self.directory, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def candidate_path(self):
        base, ext = os.path.splitext(self.path)
        return base + '.candidate' + ext

    def candidate_conflict(self, candidate_path):
        """Return a reason when ``candidate_path`` aliases a protected file.

        A candidate is written before any formal commit, so it must be proven
        distinct from both the formal profile and its backup *before* a single
        byte is written. Paths are canonicalised (absolute with symlinks
        resolved), so ``./`` prefixes, aliases and symlinked parents cannot
        smuggle the candidate onto a protected path. The check never depends on
        a later :meth:`install` call noticing the problem.
        """
        candidate = _canonical_target(candidate_path)
        if candidate == _canonical_target(self.path):
            return 'candidate path resolves onto the formal profile path'
        if candidate == _canonical_target(self.backup_path):
            return 'candidate path resolves onto the backup profile path'
        if candidate in (_canonical_target(self.journal_path), _canonical_target(self.guard_path),
                         _canonical_target(self.journal_temp_path), _canonical_target(self.guard_temp_path)):
            return 'candidate conflicts with a transaction file'
        try:
            st = os.lstat(candidate_path)
        except FileNotFoundError:
            return None
        except OSError as exc:
            return str(exc)
        return _symlink_problem(candidate_path) or _file_trust_problem(st)

    def _journal_status(self):
        """Classify the write-ahead journal as ``'absent'``, ``'ok'`` or a reason.

        The journal is read through the same descriptor-level chain used for the
        protected files (``O_NOFOLLOW``, ``fstat`` type/owner/mode, device/inode
        re-check), so a symlink, a non-regular file, an untrusted owner or a file
        swapped mid-read is never mistaken for a valid journal. Fail-closed: a
        journal that exists but cannot be read, cannot be trusted or cannot be
        parsed is never treated as absent; only an ``'ok'`` journal may ever
        release the write block (see :meth:`recheck`). Read/write are checked
        independently of the formal file's parent directory, so a presence probe
        cannot be turned into a spurious failure.
        """
        return self._read_journal()[0]

    def _read_journal(self):
        if self._transaction_temp_present():
            return 'journal write pending', None
        raw, reason = self._read_file(self.journal_path, check_parent=False)
        guard, guard_error = self._read_file(self.guard_path, check_parent=False)
        if reason == 'absent':
            return ('absent' if guard_error == 'absent' else 'missing journal'), None
        if reason is not None:
            return reason, None
        try:
            doc = _parse_json(raw)
        except (ValueError, UnicodeError):
            return 'corrupt', None
        if (not isinstance(doc, dict) or len(raw) > MAX_PROFILE_BYTES or
                set(doc) != {'version', 'reason', 'generated_at', 'formal', 'backup', 'transaction',
                             'old_formal', 'old_backup'} or type(doc['version']) is not int or doc['version'] != 1
                or not isinstance(doc['reason'], str) or not doc['reason'] or not _timestamp(doc['generated_at'])
                or doc['formal'] != self.path or doc['backup'] != self.backup_path
                or any(v is not None and (not isinstance(v, str) or not re.fullmatch('[a-f0-9]{64}', v))
                       for v in (doc['old_formal'], doc['old_backup'], doc['transaction']))
                or (doc['old_backup'] and not doc['old_formal']) or guard_error or guard != _sha256(raw).encode()):
            return 'corrupt', None
        return 'ok', doc

    def _journal_present(self):
        """True when any marker exists; an unreadable/corrupt marker still counts."""
        return self._transaction_temp_present() or self._journal_status() != 'absent'

    def _transaction_temp_present(self):
        """A crash during WAL construction is itself an uncertain state."""
        for path in (self.journal_temp_path, self.guard_temp_path):
            try:
                os.lstat(path)
            except FileNotFoundError:
                continue
            except OSError:
                return True
            return True
        return False

    @staticmethod
    def _read_file(path, *, check_parent=True):
        """Read a protected file through a verified descriptor; ``(raw, reason)``.

        The file is opened with ``O_NOFOLLOW`` and then judged by its *descriptor*
        (``os.fstat``), not merely by a path-based ``lstat``: the device and inode
        of the descriptor are confirmed to match the path, the descriptor must be
        a regular file, and its ownership and mode must be trustworthy. The bytes
        are read from that same verified descriptor, and the path is inspected
        once more afterwards so a replacement during the read is detected. The
        parent directory's type, owner and mode are verified first, unless the
        caller passes ``check_parent=False`` (the journal reader does, because a
        mere presence probe must not be turned into a failure by an unrelated,
        separately-checked parent problem). ``reason`` is ``None`` on success,
        otherwise a short description of why the bytes cannot be trusted. A
        symlink is never followed, and the descriptor is always closed, including
        on every error path.
        """
        if check_parent:
            parent_problem = _parent_directory_problem(path)
            if parent_problem is not None:
                return None, parent_problem
        try:
            pre = os.lstat(path)
        except FileNotFoundError:
            return None, 'absent'
        except OSError as exc:
            return None, 'unreadable: ' + type(exc).__name__
        if stat.S_ISLNK(pre.st_mode):
            return None, 'symbolic link'
        if not stat.S_ISREG(pre.st_mode):
            return None, 'not a regular file'
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            return None, 'absent'
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return None, 'symbolic link'
            return None, 'unreadable: ' + type(exc).__name__
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return None, 'not a regular file'
            problem = _file_trust_problem(st)
            if problem is not None:
                return None, problem
            # The opened descriptor must be the very file the path names; a swap
            # between the lstat and the open shows up as a differing inode/device.
            if (st.st_dev, st.st_ino) != (pre.st_dev, pre.st_ino):
                return None, 'changed during open'
            try:
                raw = _read_fd(fd, MAX_PROFILE_BYTES + 1)
            except OSError as exc:
                return None, 'unreadable: ' + type(exc).__name__
        finally:
            os.close(fd)
        # Re-inspect the path after reading from the verified descriptor so a
        # replacement during the read is caught.
        try:
            post = os.lstat(path)
        except FileNotFoundError:
            return None, 'changed during read (absent)'
        except OSError as exc:
            return None, 'changed during read (' + type(exc).__name__ + ')'
        if (post.st_dev, post.st_ino, post.st_ctime_ns) != (st.st_dev, st.st_ino, st.st_ctime_ns):
            return None, 'changed during read'
        return raw, None

    @staticmethod
    def _verify(raw):
        if raw is None:
            return False, None, ['file absent']
        try:
            profile = loads_profile(raw)
            if profile['status'] != STATUS_COMPLETE:
                raise BenchmarkError('incomplete is never a valid formal profile or backup')
        except BenchmarkError as exc:
            return False, None, [str(exc)]
        return True, profile, []

    def _write_file(self, path, raw, intent, pair):
        def check_transaction():
            # Staging and syncing the temporary file can take time. Check the
            # expected state after that work, immediately before the rename.
            if not self._transaction_matches(intent, pair):
                raise BenchmarkError('transaction or protected files changed before replacement')

        _atomic_write(path, raw, before_replace=check_transaction)

    def _journal_payload(self, reason, transaction=None, old_formal=None, old_backup=None):
        """Build the journal document: transaction identity plus recovery info."""
        return {'version': 1, 'reason': reason, 'generated_at': _utcnow().isoformat(),
                'formal': self.path, 'backup': self.backup_path, 'transaction': transaction,
                'old_formal': _sha256(old_formal) if old_formal is not None else None,
                'old_backup': _sha256(old_backup) if old_backup is not None else None}

    def _persist_journal(self, payload, *, exclusive):
        """Make the journal durable; returns ``(persisted, detail)``.

        Crash-safety is what matters here, not visibility. The bytes are written
        to a descriptor opened with ``O_NOFOLLOW`` and, when ``exclusive`` is set,
        ``O_CREAT|O_EXCL`` (so a symlink or a pre-existing file is refused), then
        flushed with a *file* fsync **and** a *directory* fsync before the call
        reports success. Only when both fsyncs succeeded is the journal re-read
        through the verified-descriptor chain and confirmed to carry exactly the
        bytes written. Any failure — an unsafe or pre-existing path, a write
        error, either fsync, or a read-back mismatch — returns ``(False, reason)``
        so the caller stops *before* touching the formal profile. A file that is
        merely visible is never reported as durable.
        """
        raw = _canonical(payload).encode('ascii')
        parent_problem = _parent_directory_problem(self.journal_path)
        if parent_problem is not None:
            return False, 'journal parent directory is unsafe: ' + parent_problem
        if not exclusive or self._journal_present():
            return False, 'journal already exists or non-exclusive write requested'
        # Independent intent witness: losing the WAL alone cannot look like a
        # clean startup. Both files are built privately and atomically renamed;
        # neither protected marker is ever opened for truncation.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW

        def write_durable(path, data):
            fd = os.open(path, flags, 0o600)
            try:
                while data:
                    n = os.write(fd, data)
                    if not n:
                        raise OSError('short journal write')
                    data = data[n:]
                _fsync_fd(fd)
            finally:
                os.close(fd)

        def remove_temp(path):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass

        try:
            # The guard is an intent witness.  It is installed first so a crash
            # between the two renames cannot be mistaken for a clean startup.
            write_durable(self.guard_temp_path, _sha256(raw).encode())
            os.replace(self.guard_temp_path, self.guard_path)
            write_durable(self.journal_temp_path, raw)
            os.replace(self.journal_temp_path, self.journal_path)
            # This is the durability point for the journal rename and the
            # guard rename.  Formal files are untouched until after it passes.
            _fsync_dir(self.directory)
        except OSError as exc:
            remove_temp(self.guard_temp_path)
            remove_temp(self.journal_temp_path)
            return False, 'journal persistence failed: ' + str(exc)
        if self._read_journal() != ('ok', payload):
            return False, 'journal read-back failed'
        return True, None

    def _transaction_matches(self, expected, pair):
        """Check the WAL and both file digests for this exact transaction step.

        The directory lock serializes writers, but other tools may edit a file
        during a write or fsync. Only a confirmed absence matches a null digest.
        """
        formal, backup = pair
        for path, digest in ((self.path, formal), (self.backup_path, backup)):
            raw, reason = self._read_file(path)
            if digest is None:
                if reason != 'absent':
                    return False
            elif reason is not None or _sha256(raw) != digest:
                return False
        return self._read_journal() == ('ok', expected)

    def _clear_journal(self, expected, pair):
        """Only retire the WAL if the confirmed file pair still matches."""
        if not self._transaction_matches(expected, pair):
            return False
        try:
            os.unlink(self.journal_path)
            os.unlink(self.guard_path)
            _fsync_dir(self.directory)
        except OSError:
            if not self._journal_present():
                self._persist_journal(expected, exclusive=True)
            return False
        return not self._journal_present()

    def _scan(self):
        """Read-only view of the recoverable state of both protected files."""
        formal_raw, formal_reason = self._read_file(self.path)
        backup_raw, backup_reason = self._read_file(self.backup_path)
        formal_valid, formal, formal_issues = self._verify(formal_raw)
        backup_valid, backup, backup_issues = self._verify(backup_raw)
        if formal_raw is None and formal_reason not in (None, 'absent'):
            formal_issues = [formal_reason]
        if backup_raw is None and backup_reason not in (None, 'absent'):
            backup_issues = [backup_reason]
        return {'formal_valid': formal_valid, 'formal_issues': formal_issues,
                'formal_digest': _sha256(formal_raw) if formal_valid else None,
                'backup_digest': _sha256(backup_raw) if backup_valid else None,
                'pair_valid': (formal_valid or formal_reason == 'absent') and
                              (backup_valid or backup_reason == 'absent') and not (backup_valid and not formal_valid),
                'backup_valid': backup_valid, 'backup_issues': backup_issues,
                'formal': formal, 'backup': backup,
                'recoverable': bool(formal_valid or backup_valid),
                'uncertain': bool(self.uncertain or self._journal_present())}

    def recheck(self):
        try:
            with self._locked():
                return self._recheck_locked()
        except (OSError, BenchmarkError) as exc:
            return {'released': False, 'uncertain': True, 'marker': str(exc), 'formal_valid': False}

    def _recheck_locked(self):
        """Verify both protected files and release a persisted block when safe.

        This is the explicit recovery checkpoint. It re-reads the formal profile
        and its backup independently; only when it can confirm a trustworthy
        on-disk state *and* the journal is well-formed does it clear the journal
        *durably* (unlink plus directory fsync) and release the write block. A
        missing, unreadable, unparseable or unsafe journal, a formal/backup pair
        that cannot be confirmed, or a journal whose removal is not proven to
        survive a crash, all keep the block (fail-closed). The two files are
        never described as a single atomic transaction.
        """
        state = self._scan()
        status, doc = self._read_journal()
        released = False
        outcome = None
        if doc and doc['transaction'] and state['pair_valid']:
            pair = state['formal_digest'], state['backup_digest']
            old = doc['old_formal']
            # Only the three exact durable prefixes are possible. A valid but
            # unrelated backup or formal file cannot release this transaction.
            if pair == (doc['transaction'], old):
                outcome = COMMITTED
            elif pair in ((old, doc['old_backup']), (old, old)):
                outcome = ABORTED
            if outcome is not None:
                _fsync_dir(self.directory)
                released = self._clear_journal(doc, pair)
        if released:
            state['outcome'] = outcome
            self.disabled = False
            self.uncertain = False
        else:
            self.uncertain = self.disabled or self.uncertain or status != 'absent' or not state['pair_valid']
        state['released'] = released
        state['uncertain'] = self.uncertain
        state['marker'] = status
        return state

    def install(self, candidate_raw, *, force=False, confirmed=False):
        try:
            with self._locked():
                return self._install_locked(candidate_raw, force, confirmed)
        except (OSError, BenchmarkError) as exc:
            if self._journal_present():
                self.disabled = self.uncertain = True
                return {'state': COMMIT_UNCERTAIN, 'reasons': [str(exc)]}
            return {'state': ABORTED, 'reasons': [str(exc)]}

    def _install_locked(self, candidate_raw, force, confirmed):
        """Commit a candidate profile to the formal path through a write-ahead log.

        The protocol is: (1) the recovery gate below runs first and ``--force``
        can never skip it; (2) a write-ahead journal, carrying the transaction
        identity and recovery information, is made durable (file fsync plus
        directory fsync) *before* any change to the formal profile — if it cannot
        be made durable the commit stops with the formal profile untouched; (3)
        the backup and then the formal file are replaced; (4) the formal file is
        re-read and must match the candidate bytes; (5) only once the durable
        formal state is proven is the journal durably removed, which releases the
        block. A replace that completed without a proven directory fsync, a
        re-read mismatch, or a journal that cannot be cleared, all enter
        COMMIT_UNCERTAIN and poison the writer across processes until
        :meth:`recheck` confirms the on-disk state. ``force`` only permits
        replacing an existing *valid* formal profile; it never bypasses
        completeness, equivalence, feasibility, confirmation or the recovery.
        """
        # Cross-process recovery first: a persisted journal (or an in-memory
        # block) refuses every write until an explicit recheck confirms the
        # state. This runs before ``force`` is consulted, so --force can never
        # skip it.
        if self.disabled or self.uncertain or self._journal_present():
            self.disabled = True
            self.uncertain = True
            return {'state': COMMIT_UNCERTAIN,
                    'reasons': ['a previous commit is uncertain; run recheck to confirm the '
                                'formal and backup files before writing again'],
                    'recheck': self._scan()}
        if confirmed is not True:
            return {'state': ABORTED, 'reasons': ['interactive confirmation not provided']}
        valid, profile, issues = self._verify(candidate_raw)
        if not valid:
            return {'state': ABORTED, 'reasons': ['invalid candidate: ' + '; '.join(issues)]}
        live = capture_environment(service_path=self.service_path)
        if not _valid_environment(live) or live['fingerprint'] != profile['environment_fingerprint']:
            return {'state': ABORTED, 'reasons': ['service environment is unavailable or changed']}
        # Filesystem safety before any write: refuse to read or replace a
        # symlinked or non-regular formal/backup file, or to write inside an
        # unsafe parent directory.
        for label, target in (('formal', self.path), ('backup', self.backup_path)):
            problem = _symlink_problem(target)
            if problem is not None:
                return {'state': ABORTED, 'reasons': [label + ' path is unsafe: ' + problem]}
        parent_problem = _parent_directory_problem(self.path)
        if parent_problem is not None:
            return {'state': ABORTED, 'reasons': ['formal parent directory is unsafe: ' + parent_problem]}
        existing_raw, existing_reason = self._read_file(self.path)
        backup_raw, backup_reason = self._read_file(self.backup_path)
        for label, raw, reason in (('formal', existing_raw, existing_reason), ('backup', backup_raw, backup_reason)):
            if reason != 'absent' and (reason or not self._verify(raw)[0]):
                return {'state': ABORTED, 'reasons': [label + ' cannot be confirmed; refusing replacement']}
        existing_valid = existing_raw is not None
        if backup_raw is not None and not existing_valid:
            return {'state': ABORTED, 'reasons': ['orphaned backup requires recovery']}
        if existing_valid and force is not True:
            return {'state': ABORTED, 'reasons': ['a valid formal profile exists; --force required']}
        # --- write-ahead journal: record the intent durably BEFORE any change ---
        transaction = hashlib.sha256(candidate_raw).hexdigest()
        intent = self._journal_payload('commit in progress', transaction, existing_raw, backup_raw)
        persisted, detail = self._persist_journal(intent, exclusive=True)
        if not persisted:
            reason = ('the write-ahead journal could not be made durable (' + str(detail) +
                      '); refusing to change the formal profile')
            if self._journal_present():
                self.disabled = self.uncertain = True
                reason += '; retained journal requires recheck'
                return {'state': COMMIT_UNCERTAIN, 'reasons': [reason]}
            return {'state': ABORTED, 'reasons': [reason]}
        old = intent['old_formal']
        # Each rename starts from a specific (formal, backup) digest pair. A
        # failed write can retire the WAL only if that pair is still intact.
        writes = []
        if existing_valid:
            writes.append(('backup', self.backup_path, existing_raw, (old, intent['old_backup'])))
        writes.append(('formal', self.path, candidate_raw, (old, old)))
        for label, path, raw, pair in writes:
            try:
                self._write_file(path, raw, intent, pair)
            except BenchmarkError as exc:
                # Includes UncertainWrite after a successful rename.
                return self.mark_uncertain(label + ': ' + str(exc))
            except OSError as exc:
                reason = label + ' write failed: ' + type(exc).__name__
                if not self._clear_journal(intent, pair):
                    return self.mark_uncertain(reason)
                return {'state': ABORTED, 'reasons': [reason]}
        reread, _reread_reason = self._read_file(self.path)
        if reread != candidate_raw:
            return self.mark_uncertain('formal re-read did not match the candidate bytes')
        # --- confirm: the durable formal state is proven; clear the journal ---
        if not self._clear_journal(intent, (transaction, old)):
            return self.mark_uncertain('final file pair or durable journal removal could not be confirmed')
        return {'state': COMMITTED, 'reasons': [], 'fingerprint': profile['fingerprint'],
                'backup_written': existing_valid}

    def mark_uncertain(self, reason):
        """Enter COMMIT_UNCERTAIN after a post-replace durability failure.

        Never truncate, replace or discard the original transaction identity.
        """
        self.disabled = True
        self.uncertain = True
        status = self._journal_status()
        persisted, detail = status == 'ok', status
        if status == 'absent':
            # No known transaction: persist a manual block, never auto-release it.
            persisted, detail = self._persist_journal(self._journal_payload(reason), exclusive=True)
        result = {'state': COMMIT_UNCERTAIN, 'reasons': [reason],
                  'recheck': self._scan(), 'marker_persisted': persisted}
        if not persisted:
            result['reasons'].append('the COMMIT_UNCERTAIN journal could not be made durable (' +
                                     str(detail) + '); this process still refuses every further write')
        return result


# --------------------------------------------------------- orchestration -----

def available_sampler(service_envelope, source=None):
    """Sample real available memory and cgroup headroom once per boundary.

    ``RAM_LIMIT`` is the application accounting ceiling.  It is a cap on the
    resulting observation, never a pool from which the current cgroup usage is
    subtracted.  Cgroup headroom is derived only from actual ``memory.max``
    limits, while host headroom comes from ``MemAvailable``.
    """
    src = source or rp.Source('/')

    def sample():
        if not service_envelope:
            return None
        try:
            now = read_envelope(src, service_envelope['self_path'])
            if compare_environments(service_envelope, now)['state'] != EQUIVALENT:
                return None
            levels = now['levels']
            margins = [rp.read_meminfo(src)['MemAvailable']]
            for level in levels:
                if not level['max_unlimited']:
                    headroom = level['max'] - level['current']
                    if headroom < 0:
                        return None
                    margins.append(headroom)
            value = min(margins)
            if type(value) is not int or value <= 0:
                return None
            return min(value, RAM_LIMIT)
        except (rp.ProbeError, OSError):
            return None
    return sample


class MeasurementSession:
    """Run the idle baseline and every local operation through one meter."""

    def __init__(self, meter, sampler, capabilities=None, samples=N_MIN,
                 service_envelope=None, idle_samples=None):
        self.meter = meter
        self.sampler = sampler
        self.capabilities = capabilities if capabilities is not None else default_capabilities()
        self.samples = samples
        self.service_envelope = service_envelope
        self.idle_samples = idle_samples if idle_samples is not None else samples

    def run(self, local_ops=None):
        ops = list(local_ops if local_ops is not None else LOCAL_OPS)
        available, envelopes, issues = [], [], []
        idle, idle_readings = [], []
        seen = set()

        def observe():
            value = self.sampler() if self.sampler else None
            if type(value) is int and 0 < value <= RAM_LIMIT:
                available.append(value)
            elif 'incomplete service available observations' not in issues:
                issues.append('incomplete service available observations')

        operations, per_op = {}, {}
        for op in [IDLE_OP, *ops]:
            count = self.idle_samples if op == IDLE_OP else self.samples
            fixture = None
            if op != IDLE_OP:
                try:
                    fixture = build_fixture(op, self.capabilities)
                except Blocked as exc:
                    operations[op] = {'status': STATUS_BLOCKED, 'samples': [], 'reasons': [str(exc)]}
                    issues.append(op + ': ' + str(exc))
                    continue
                except BenchmarkError as exc:
                    operations[op] = {'status': STATUS_ERROR, 'samples': [],
                                      'reasons': [type(exc).__name__ + ': ' + str(exc)]}
                    issues.append(op + ': ' + str(exc))
                    continue
            results = measure_operation(self.meter, op, fixture, count, observe=observe)
            for result in results:
                if result.get('status') != STATUS_OK:
                    continue
                envelope = result.get('scope_envelope')
                if (_valid_local_result(result, op) and result['unit'] not in seen and
                        compare_environments(self.service_envelope, envelope)['state'] == EQUIVALENT):
                    seen.add(result['unit'])
                    envelopes.append(envelope)
                else:
                    result.update(status=STATUS_BLOCKED, reason='invalid, repeated or non-equivalent scope sample')
            if op == IDLE_OP:
                idle_readings = [{k: r[k] for k in READING_FIELDS} for r in results if r.get('status') == STATUS_OK]
                idle = [r['increment'] for r in idle_readings]
                if len(idle) < N_MIN or len(idle) != count:
                    issues.append('insufficient or failed idle measurements')
                continue
            record = summarize_operation(results)
            operations[op] = record
            if record['status'] == STATUS_OK:
                per_op[op] = record['samples']
        return {'operations': operations, 'per_op': per_op, 'idle': idle,
                'idle_readings': idle_readings, 'issues': issues,
                'available': available, 'scope_envelopes': envelopes}


def parse_external_specs(items):
    """Parse ``op=path`` CLI items into an ordered mapping."""
    specs = {}
    for item in items or []:
        if '=' not in item:
            raise BenchmarkError('external specification must be op=path: ' + item)
        op, path = item.split('=', 1)
        if op not in EXTERNAL_OPS:
            raise BenchmarkError('external specification names a non-installer operation: ' + op)
        if op in specs or not path:
            raise BenchmarkError('missing or duplicate external input for ' + op)
        specs[op] = path
    return specs


def load_external_operations(specs, local_environment):
    """Validate every externally supplied installer measurement.

    A missing, unverifiable or non-equivalent document leaves the operation
    BLOCKED. No measured value is ever fabricated to complete the profile.
    """
    records = {}
    for op in EXTERNAL_OPS:
        path = specs.get(op)
        if not path:
            records[op] = {'status': STATUS_BLOCKED, 'samples': [], 'source': 'external',
                           'reasons': ['no external measurement supplied']}
            continue
        try:
            raw = _read_document(path)
        except (OSError, BenchmarkError) as exc:
            records[op] = {'status': STATUS_BLOCKED, 'samples': [], 'source': 'external',
                           'reasons': ['external document unreadable: ' + type(exc).__name__]}
            continue
        try:
            doc = load_external_document(raw)
        except BenchmarkError as exc:
            records[op] = {'status': STATUS_BLOCKED, 'samples': [], 'source': 'external',
                           'reasons': [str(exc)]}
            continue
        verdict = validate_external_document(doc, local_environment, expected_op=op)
        if verdict['verified']:
            _kept, outliers = tukey_filter(verdict['increments'])
            records[op] = {'status': STATUS_OK, 'samples': verdict['increments'],
                           'filtered': list(verdict['increments']), 'rejected': [], 'outliers': outliers,
                           'source': 'external', 'document': doc}
        else:
            records[op] = {'status': STATUS_BLOCKED, 'samples': [], 'source': 'external',
                           'reasons': verdict['issues']}
    return records


def compose_profile(outcome, externals, env, equivalence, *, generated_at=None):
    """Merge local and external results into one profile document."""
    operations = dict(outcome['operations'])
    operations.update(externals)
    per_op = {op: record['samples'] for op, record in operations.items() if record['status'] == STATUS_OK}
    available = outcome['available']
    constants = compute_constants(per_op, outcome['idle'], available)
    issues = list(equivalence.get('reasons') or []) + list(outcome.get('issues', []))
    if not _valid_environment(env):
        issues.append('missing or invalid service environment, or swap enabled')
    reserve = int(constants['comp_reserve_margin'])
    if not 0 < reserve < RAM_LIMIT:
        issues.append('derived reserve must be positive and below the application limit')
        reserve = 0
    if available and all(type(value) is int and 0 < value <= RAM_LIMIT for value in available):
        floor = min(RAM_LIMIT, available_floor(available, constants['safety_discount']))
    else:
        floor = 0
        issues.append('no usable available sample was collected; reserve and floor are unavailable')
    if not 0 <= floor <= RAM_LIMIT:
        issues.append('derived available_floor is outside the hardware ceiling')
        floor = 0
    profiles = {}
    for op in ALL_OPS:
        record = operations.get(op)
        if record and record.get('status') == STATUS_OK:
            values = per_op[op]
            if values:
                budget = op_budget(values, constants)
                if 0 < budget < RAM_LIMIT:
                    profiles[op] = budget
                else:
                    issues.append(op + ' budget is outside the application limit')
    return build_profile(operations, constants, profiles, reserve, floor, env,
                         equivalence['state'], generated_at=generated_at, issues=issues,
                         observations={'method': MEASUREMENT_METHOD, 'available': available,
                                       'idle': outcome['idle'], 'idle_readings': outcome['idle_readings']})


# ------------------------------------------------------------------- CLI -----

def _cmd_env(args):
    env = capture_environment()
    sys.stdout.write(json.dumps(env, indent=2, ensure_ascii=False) + '\n')
    return 0 if env['valid'] else 3


def _read_ack(timeout=ACK_TIMEOUT):
    """Wait for the controller acknowledgement without orphaning a scope."""
    line, _failure = RealScopeMeter._read_line_with_timeout(sys.stdin, timeout, limit=4)
    return line


def _cmd_scope_control(args):
    capabilities = None
    if args.capabilities:
        try:
            capabilities = load_capabilities(args.capabilities)
        except BenchmarkError:
            capabilities = {}
    result = run_scope_operation(args.op, capabilities=capabilities, unit=args.unit)
    sys.stdout.write(encode_result(result))
    sys.stdout.flush()
    # Stay alive until the parent acknowledges, so the scope unit survives
    # until the peak has been handed back.
    return 0 if _read_ack() == 'ACK\n' else 2


def _cmd_verify(args):
    try:
        raw = _read_document(args.profile)
        profile = loads_profile(raw)
    except (OSError, BenchmarkError) as exc:
        sys.stderr.write('INVALID: ' + str(exc) + '\n')
        return 1
    sys.stdout.write(json.dumps({'status': profile['status'], 'fingerprint': profile['fingerprint']}) + '\n')
    return 0


def _cmd_recheck(args):
    writer = ProfileWriter(args.profile)
    state = writer.recheck()
    sys.stdout.write(json.dumps(state, indent=2, ensure_ascii=False) + '\n')
    return 0 if not state['uncertain'] and (state['formal_valid'] or state['released']) else 2


def _cmd_install(args):
    writer = ProfileWriter(args.profile, service_path=args.service_cgroup)
    conflict = writer.candidate_conflict(args.candidate)
    raw, reason = writer._read_file(args.candidate)
    if conflict or reason:
        sys.stderr.write('candidate refused: ' + (conflict or reason) + '\n')
        return 2
    result = writer.install(raw, force=args.force, confirmed=args.yes)
    sys.stdout.write(json.dumps(result, indent=2, ensure_ascii=False) + '\n')
    return 0 if result['state'] == COMMITTED else 2


def _cmd_external(args):
    """Validate one external installer measurement document, nothing more."""
    source = rp.Source(args.root) if args.root else rp.Source('/')
    env = capture_environment(source, service_path=args.service_cgroup) if args.service_cgroup else None
    try:
        raw = _read_document(args.document)
        doc = load_external_document(raw)
    except (OSError, BenchmarkError) as exc:
        sys.stderr.write('INVALID: ' + str(exc) + '\n')
        return 1
    verdict = validate_external_document(doc, env)
    verdict['local_envelope_present'] = _valid_environment(env)
    sys.stdout.write(json.dumps(verdict, indent=2, ensure_ascii=False) + '\n')
    return 0 if verdict['verified'] else 2


def _cmd_benchmark(args):
    """Measure every local operation and assemble the profile document.

    The three installer operations are only ever taken from validated external
    documents. A blocking condition (no ``memory.peak``, no scope, no service
    cgroup, a non-equivalent environment, an unprovisioned capability) yields an
    INCOMPLETE profile that may only be written to the candidate path. The
    candidate path is proven distinct from the formal profile and its backup
    before any write, so an incomplete candidate can never overwrite them.
    """
    writer = ProfileWriter(args.profile, service_path=args.service_cgroup)
    candidate_path = args.candidate or writer.candidate_path()
    conflict = writer.candidate_conflict(candidate_path)
    if conflict is not None:
        sys.stderr.write('candidate path refused: ' + conflict + '\n')
        return 1
    source = rp.Source(args.root) if args.root else rp.Source('/')
    env = capture_environment(source, service_path=args.service_cgroup)
    service_envelope = env['cgroup'] if _valid_environment(env) else None
    try:
        capabilities = load_capabilities(args.capabilities)
    except (BenchmarkError, OSError) as exc:
        sys.stderr.write('capability specification invalid: ' + str(exc) + '\n')
        return 1
    try:
        specs = parse_external_specs(args.external)
    except BenchmarkError as exc:
        sys.stderr.write(str(exc) + '\n')
        return 1
    meter = RealScopeMeter(systemd_run=args.systemd_run, slice_name=args.slice,
                           timeout=args.timeout, service_envelope=service_envelope,
                           capabilities_path=args.capabilities)
    session = MeasurementSession(meter, available_sampler(service_envelope, source), capabilities,
                                 samples=args.samples, service_envelope=service_envelope,
                                 idle_samples=args.samples)
    if not service_envelope or args.root or args.samples < N_MIN or args.timeout <= 0:
        reason = 'formal run requires a real service environment, positive timeout and >=5 samples'
        outcome = {'operations': {op: {'status': STATUS_BLOCKED, 'samples': [], 'reasons': [reason]}
                                  for op in LOCAL_OPS}, 'scope_envelopes': [], 'available': [],
                   'idle': [], 'idle_readings': [], 'issues': [reason]}
    else:
        outcome = session.run()
    externals = load_external_operations(specs, env)
    equivalence = overall_equivalence(service_envelope, outcome['scope_envelopes'])
    profile = compose_profile(outcome, externals, env, equivalence)
    candidate_raw = dumps_profile(profile)
    candidate_written, candidate_issue = False, None
    try:
        conflict = writer.candidate_conflict(candidate_path) or _parent_directory_problem(candidate_path)
        if conflict:
            raise BenchmarkError(conflict)
        _atomic_write(candidate_path, candidate_raw)
        if writer._read_file(candidate_path)[0] != candidate_raw:
            raise BenchmarkError('candidate read-back mismatch')
        candidate_written = True
    except UncertainWrite:
        candidate_issue = 'candidate rename completed but its directory fsync failed'
    except BenchmarkError as exc:
        candidate_issue = str(exc)
    except OSError as exc:
        candidate_issue = 'candidate write failed: ' + type(exc).__name__
    report = {
        'status': profile['status'],
        'cgroup_equivalence': equivalence['state'],
        'operations': dict((op, {'status': record.get('status'), 'source': record.get('source', 'local'),
                                 'reasons': record.get('reasons', [])})
                           for op, record in profile['operations'].items()),
        'profiles': profile['profiles'],
        'reserve': profile['reserve'],
        'available_floor': profile['available_floor'],
        'rejection_reasons': rejection_reasons(profile['constants']),
        'issues': list(profile['issues']) + ([candidate_issue] if candidate_issue else []),
        'candidate_path': candidate_path,
        'candidate_written': candidate_written,
    }
    success = candidate_written and profile['status'] == STATUS_COMPLETE
    if args.install and success:
        report['install'] = writer.install(candidate_raw, force=args.force, confirmed=args.yes)
        success = report['install']['state'] == COMMITTED
    sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=False) + '\n')
    return 0 if success else 2


def main(argv=None):
    parser = argparse.ArgumentParser(description='V1 resource-profile benchmark')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('env', help='print the local cgroup environment block')
    p_ctrl = sub.add_parser('_scope-control', help=argparse.SUPPRESS)
    p_ctrl.add_argument('op')
    p_ctrl.add_argument('--unit', required=True)
    p_ctrl.add_argument('--capabilities')
    p_bench = sub.add_parser('benchmark', help='measure local operations and assemble a profile')
    p_bench.add_argument('--profile', default=DEFAULT_PROFILE_PATH)
    p_bench.add_argument('--candidate', help='candidate path (defaults to <profile>.candidate.json)')
    p_bench.add_argument('--service-cgroup', default=DEFAULT_SERVICE)
    p_bench.add_argument('--slice', default=DEFAULT_SCOPE_SLICE)
    p_bench.add_argument('--systemd-run')
    p_bench.add_argument('--timeout', type=int, default=DEFAULT_TIMEOUT)
    p_bench.add_argument('--samples', type=int, default=N_MIN)
    p_bench.add_argument('--capabilities', help='enable built-in operations only (op -> true or {})')
    p_bench.add_argument('--external', action='append', default=[],
                         help='installer measurement as op=path (repeatable)')
    p_bench.add_argument('--root', help='alternate filesystem root (testing only)')
    p_bench.add_argument('--install', action='store_true')
    p_bench.add_argument('--force', action='store_true')
    p_bench.add_argument('--yes', action='store_true')
    p_external = sub.add_parser('external', help='validate an external installer measurement document')
    p_external.add_argument('--document', required=True)
    p_external.add_argument('--service-cgroup', default=None)
    p_external.add_argument('--root')
    p_verify = sub.add_parser('verify', help='validate a profile document')
    p_verify.add_argument('--profile', required=True)
    p_recheck = sub.add_parser('recheck', help='describe the formal/backup recovery state')
    p_recheck.add_argument('--profile', default=DEFAULT_PROFILE_PATH)
    p_install = sub.add_parser('install', help='atomically commit a complete candidate profile')
    p_install.add_argument('--candidate', required=True)
    p_install.add_argument('--profile', default=DEFAULT_PROFILE_PATH)
    p_install.add_argument('--service-cgroup', default=DEFAULT_SERVICE)
    p_install.add_argument('--force', action='store_true')
    p_install.add_argument('--yes', action='store_true')
    args = parser.parse_args(argv)
    handlers = {'env': _cmd_env, '_scope-control': _cmd_scope_control, 'benchmark': _cmd_benchmark,
                'external': _cmd_external, 'verify': _cmd_verify,
                'recheck': _cmd_recheck, 'install': _cmd_install}
    try:
        return handlers[args.command](args)
    except (BenchmarkError, OSError, subprocess.SubprocessError) as exc:
        sys.stderr.write(str(exc) + '\n')
        return 2


if __name__ == '__main__':
    sys.exit(main())
