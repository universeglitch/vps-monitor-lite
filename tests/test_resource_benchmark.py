"""Stage C tests for resource_benchmark: measurement, statistics and authority.

These tests never launch a real systemd scope, never install, stop or restart
anything, and never run an installer operation on the host. A real VPS is only
required to observe BLOCKED; measurement is exercised through the fake meter and
the injectable fixture contract.
"""
import copy
import errno
import inspect
import io
import itertools
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import resource_benchmark as rb
import resource_probe as rp

REPO = Path(__file__).resolve().parents[1]

DEFAULT_EVENTS = 'low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\n'
CONTROLLERS = 'cpuset cpu io memory pids\n'


def _leaf(maximum=200000000, high=0, swap='0'):
    return {'path': '/x', 'dir': '/x', 'current': 1000, 'max': maximum,
            'max_unlimited': maximum is None, 'peak': 1200, 'peak_status': 'ok',
            'events': {'low': 0, 'high': 0, 'max': 0, 'oom': 0, 'oom_kill': 0},
            'events_low_present': True, 'high': high, 'high_status': 'ok' if high is not None else 'absent',
            'swap_max': None if swap == 'max' else int(swap), 'swap_max_status': 'unlimited' if swap == 'max' else 'ok',
            'subtree': [], 'subtree_status': 'absent'}


def synthetic_env():
    mount = '/sys/fs/cgroup'
    levels = []
    for path in (rb.DEFAULT_SERVICE, '/system.slice', '/'):
        level = _leaf() if not levels else _leaf(maximum=None, high=None, swap='max')
        if levels:
            level.update(high_status='unlimited', subtree=['memory'], subtree_status='ok')
        level.update(path=path, dir=mount + path.rstrip('/'))
        levels.append(level)
    env = {'benchmark_version': rb.BENCHMARK_VERSION, 'probe_version': rb.PROBE_VERSION_EXPECTED,
           'valid': True, 'issues': [], 'generated_at': '2026-01-01T00:00:00Z',
           'system': rp.read_system(), 'meminfo': {'MemTotal': 2048000000, 'SwapTotal': 0},
           'cgroup': {'valid': True, 'version': 2, 'mount_root': '/', 'mount_point': mount,
                      'self_path': rb.DEFAULT_SERVICE, 'levels': levels,
                      'controllers': {'controllers': CONTROLLERS.split(), 'controllers_status': 'ok',
                                      'subtree': ['memory'], 'subtree_status': 'ok'}}}
    env['fingerprint'] = rb.environment_fingerprint(env)
    return env


_units = itertools.count(1)


def reading(op, delta, env):
    return {'unit': 'vps-bench-%032x.scope' % next(_units), 'op': op, 'status': rb.STATUS_OK,
            'pre_current': 1000, 'final_peak': 1000 + delta, 'increment': delta,
            'reset': 'applied', 'cleanup_issue': None, 'boundary': rb._boundary_digest(env['cgroup'])}


def local_result(op, delta, env, *, unit=None):
    row = reading(op, delta, env)
    if unit is not None:
        row['unit'] = unit
    scope = copy.deepcopy(env['cgroup'])
    scope['self_path'] = '/system.slice/' + row['unit']
    scope['levels'][0].update(path=scope['self_path'], dir=scope['mount_point'] + scope['self_path'])
    final = copy.deepcopy(scope)
    final['levels'][0]['peak'] = max(scope['levels'][0]['peak'], row['final_peak'])
    return dict(row, pid=os.getpid(), scope_envelope=scope, final_scope_envelope=final)


def make_doc(env, op='install-panel', samples=(1000, 1010, 1020, 1005, 1015)):
    """Build a self-consistent external measurement document for ``envelope``."""
    doc = {'schema': rb.EXTERNAL_SCHEMA,
           'schema_version': rb.EXTERNAL_SCHEMA_VERSION,
           'benchmark_version': rb.BENCHMARK_VERSION,
           'probe_version': rb.PROBE_VERSION_EXPECTED,
           'operation': op,
           'n': len(samples),
           'samples': list(samples),
           'operator': {'name': 'ops', 'contact': 'ops@example.invalid',
                        'collected_at': '2026-01-01T00:00:00Z'},
           'environment': copy.deepcopy(env), 'method': rb.MEASUREMENT_METHOD,
           'artifact': {'version': '1.0', 'sha256': 'b' * 64},
           'readings': [reading(op, n, env) for n in samples]}
    doc['environment']['fingerprint'] = rb.environment_fingerprint(env)
    doc['fingerprint'] = rb.environment_fingerprint(doc['environment'])
    doc['integrity'] = {'algorithm': 'sha256', 'digest': rb.external_digest(doc)}
    return doc


# ------------------------------------------------ capability test support --
# The benchmark -- never the operator -- binds every capability-driven operation
# to its real business entry point, and only the *real return value* of that
# method is verified. There is no field for a command, an interpreter or a
# printed result, so the helpers below construct the real object graph that
# function.py's own classes expect instead of fabricating a success.

def _write_json(path, value):
    Path(path).write_bytes(json.dumps(value).encode('utf-8'))
    return path


def panel_config_file(directory, metadata=None):
    """Real panel-config content, in the shape ``PanelBackend.metadata`` reads."""
    return _write_json(os.path.join(directory, 'panel.json'),
                       metadata if metadata is not None
                       else {'ws': {'listen_port': 8443, 'host': 'example.com', 'port': 443}})


def xray_config_file(directory):
    """A minimal but real Xray configuration with one VLESS/WS inbound."""
    inbound = {'protocol': 'vless', 'port': 10000, 'tag': 'vps-monitor-ws',
               'settings': {'clients': [{'id': '11111111-1111-1111-1111-111111111111'}]},
               'streamSettings': {'network': 'ws', 'security': 'tls',
                                  'wsSettings': {'path': '/ws'}}}
    return _write_json(os.path.join(directory, 'xray.json'), {'inbounds': [inbound]})


def enabled_caps(*ops):
    """Enablement-only capability specs: each named op is turned on with ``True``."""
    return dict((op, True) for op in ops)


def _fail_fsync_dir_on(call_index):
    """Patch target that fails the directory fsync on exactly one call.

    A write-ahead journal must fsync its directory *and* the formal replace must
    fsync its directory, so "the journal directory fsync failed" and "the formal
    directory fsync failed" are distinct failures. Failing one call by index lets
    a test reproduce each without weakening the other.
    """
    real = rb._fsync_dir
    state = {'n': 0}

    def patched(path):
        state['n'] += 1
        if state['n'] == call_index:
            raise OSError('directory fsync refused')
        return real(path)
    return patched


def _fail_open_for(suffix):
    """Patch target for ``os.open`` that refuses one path suffix only."""
    real = os.open

    def patched(path, *args, **kwargs):
        if os.fspath(path).endswith(suffix):
            raise OSError('open refused')
        return real(path, *args, **kwargs)
    return patched


def _fail_unlink_for(suffix):
    """Patch target for ``os.unlink`` that refuses one path suffix only."""
    real = os.unlink

    def patched(path, *args, **kwargs):
        if os.fspath(path).endswith(suffix):
            raise OSError('unlink refused')
        return real(path, *args, **kwargs)
    return patched


def _fail_replace_for(suffix):
    """Patch one atomic rename while allowing unrelated renames to proceed."""
    real = os.replace

    def patched(source, target):
        if os.fspath(source).endswith(suffix) or os.fspath(target).endswith(suffix):
            raise OSError('replace refused')
        return real(source, target)
    return patched


def _closable():
    class _Handle:
        def close(self):
            pass
    return _Handle()


_STAT_FIELDS = {'mode': 0, 'ino': 1, 'dev': 2, 'nlink': 3, 'uid': 4, 'gid': 5,
                'size': 6, 'atime': 7, 'mtime': 8, 'ctime': 9}


def _mutate_stat(st, **fields):
    """Return a copy of a stat result with selected fields overridden."""
    values = list(st)
    for name, value in fields.items():
        values[_STAT_FIELDS[name]] = value
    return os.stat_result(values)


class Tree:
    """Builds a temporary /proc + cgroup2 tree for one namespace."""

    def __init__(self, root):
        self.root = Path(root)

    def put(self, rel, text):
        target = self.root / rel.lstrip('/')
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        return target

    def level(self, rel, current=1000000, maximum=200000000, high=0, swap='0',
              subtree=None, peak=1200000, events=DEFAULT_EVENTS):
        base = rel.rstrip('/')
        self.put(base + '/memory.current', str(current))
        self.put(base + '/memory.max', 'max' if maximum is None else str(maximum))
        if events is not None:
            self.put(base + '/memory.events', events)
        if peak is not None:
            self.put(base + '/memory.peak', str(peak))
        if high is not None:
            self.put(base + '/memory.high', 'max' if high == 'max' else str(high))
        if swap is not None:
            self.put(base + '/memory.swap.max', str(swap))
        if subtree is not None:
            self.put(base + '/cgroup.subtree_control', subtree)

    def standard(self, mount_point='/sys/fs/cgroup',
                 self_path='/system.slice/node-panel.service', controllers=True):
        self.put('proc/self/mountinfo',
                 '29 23 0:26 / %s rw - cgroup2 cgroup2 rw\n' % mount_point)
        self.put('proc/self/cgroup', '0::%s\n' % self_path)
        self.put('proc/meminfo',
                 'MemTotal:        2000000 kB\nMemAvailable:    1500000 kB\n'
                 'SwapTotal:             0 kB\nSwapFree:              0 kB\n')
        pre = mount_point.rstrip('/')
        if controllers:
            self.put(pre + '/cgroup.controllers', CONTROLLERS)
        self.put(pre + '/cgroup.subtree_control', 'memory\n')
        self.level(pre + self_path, current=1000000, maximum=200000000, high=0,
                   swap='0', subtree=None, peak=1200000)
        self.level(pre + '/system.slice', current=5000000, maximum=None, high='max',
                   swap='max', subtree='memory\n')
        self.level(pre, current=9000000, maximum=None, high='max', swap='max', subtree=None)
        return self

    def scope(self, path='/system.slice/run-abc.scope', maximum=200000000, high=0, swap='0'):
        pre = '/sys/fs/cgroup'
        self.level(pre + path, current=1000000, maximum=maximum, high=high, swap=swap,
                   subtree=None, peak=1200000)
        return path

    def source(self):
        return rp.Source(self.root)


class BenchBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def tree(self, **kwargs):
        return Tree(self.tmp.name).standard(**kwargs)


class WriterBase(BenchBase):
    def setUp(self):
        super().setUp()
        self.live = self.enterContext(mock.patch.object(rb, 'capture_environment', return_value=synthetic_env()))


# ------------------------------------------------------------- increments ----

class IncrementTests(BenchBase):
    def test_basic_increment(self):
        self.assertEqual(rb.compute_increment(100, 250), 150)

    def test_increment_rejects_a_counter_reset(self):
        with self.assertRaises(rb.BenchmarkError):
            rb.compute_increment(250, 100)

    def test_increment_rejects_missing(self):
        with self.assertRaises(rb.BenchmarkError):
            rb.compute_increment(None, 10)
        with self.assertRaises(rb.BenchmarkError):
            rb.compute_increment(10, None)

    def test_increment_rejects_non_integer(self):
        with self.assertRaises(rb.BenchmarkError):
            rb.compute_increment(1.5, 3)
        with self.assertRaises(rb.BenchmarkError):
            rb.compute_increment(-1, 3)

    def test_increment_not_underestimate(self):
        # A high-water peak dominates every earlier reading.
        for pre in (0, 100, 500):
            for peak in (100, 400, 1000):
                if peak >= pre:
                    self.assertGreaterEqual(rb.compute_increment(pre, peak), peak - pre)
                else:
                    with self.assertRaises(rb.BenchmarkError):
                        rb.compute_increment(pre, peak)


# ---------------------------------------------------------------- peak I/O ---

class PeakReadTests(BenchBase):
    def test_peak_ok(self):
        tree = self.tree()
        value, status = rb.read_peak_value(tree.source(), '/sys/fs/cgroup/system.slice/node-panel.service')
        self.assertEqual((value, status), (1200000, 'ok'))

    def test_peak_absent_is_not_zero(self):
        tree = self.tree()
        os.remove(str(Path(self.dir) / 'sys/fs/cgroup/system.slice/node-panel.service/memory.peak'))
        value, status = rb.read_peak_value(tree.source(), '/sys/fs/cgroup/system.slice/node-panel.service')
        self.assertIsNone(value)
        self.assertEqual(status, 'absent')

    def test_peak_malformed(self):
        tree = self.tree()
        Path(self.dir, 'sys/fs/cgroup/system.slice/node-panel.service/memory.peak').write_text('nope\n')
        value, status = rb.read_peak_value(tree.source(), '/sys/fs/cgroup/system.slice/node-panel.service')
        self.assertIsNone(value)
        self.assertEqual(status, 'malformed')


# ------------------------------------------------------------- statistics ----

class StatisticsTests(unittest.TestCase):
    def test_quantile_interpolates(self):
        self.assertEqual(rb._quantile([1, 2, 3, 4], 0.25), 1.75)
        self.assertEqual(rb._quantile([1, 2, 3, 4], 0.75), 3.25)
        self.assertEqual(rb._quantile([5], 0.5), 5.0)

    def test_tukey_rejects_extreme(self):
        kept, rejected = rb.tukey_filter([10, 10, 10, 10, 1000])
        self.assertEqual(rejected, [1000])
        self.assertEqual(kept, [10, 10, 10, 10])

    def test_tukey_small_sample_kept_whole(self):
        kept, rejected = rb.tukey_filter([1, 2, 3])
        self.assertEqual(kept, [1, 2, 3])
        self.assertEqual(rejected, [])

    def test_comp_ratio(self):
        self.assertEqual(rb.comp_ratio([10, 10, 10]), 0.0)
        self.assertAlmostEqual(rb.comp_ratio([10, 20]), 10 / 15.0)

    def test_drawdown_is_non_negative(self):
        self.assertEqual(rb.drawdown([100, 50, 80]), 50)
        self.assertEqual(rb.drawdown([10, 20, 30]), 0)

    def test_safety_discount(self):
        self.assertAlmostEqual(rb.safety_discount([100, 80, 100]), 0.2)
        self.assertEqual(rb.safety_discount([]), 0.0)

    def test_compute_constants(self):
        per_op = {'login': [1000, 1010, 1020], 'qr': [500, 500, 500]}
        idle = [0, 4]
        available = [150000000, 149999000, 150000000]
        constants = rb.compute_constants(per_op, idle, available)
        self.assertEqual(constants['comp_margin'], 4)
        self.assertEqual(constants['drawdown'], 1000)
        self.assertEqual(constants['comp_reserve_margin'], 1004)
        self.assertAlmostEqual(constants['comp_ratio'], 20 / 1010.0)

    def test_op_budget_never_underestimates(self):
        constants = {'comp_ratio': 0.0, 'comp_margin': 0}
        self.assertGreaterEqual(rb.op_budget([100, 100, 100, 100, 100], constants), 100)
        self.assertEqual(rb.op_budget([100, 100, 100, 100, 100], constants), 100)

    def test_available_floor_scales_minimum(self):
        self.assertEqual(rb.available_floor([100, 80], 0.2), 64)
        with self.assertRaises(rb.BenchmarkError):
            rb.available_floor([], 0.2)

    def test_feasibility_worst_case(self):
        profiles = dict((op, 1000) for op in rb.ALL_OPS)
        profiles['login'] = 2000
        profiles['qr'] = 5000
        result = rb.feasibility(profiles, 3000, 100000)
        self.assertEqual(result['required'], 3000 + 5000 + 2000)
        self.assertTrue(result['feasible'])

    def test_rejection_thresholds(self):
        self.assertEqual(rb.rejection_reasons({'comp_ratio': 0.5, 'safety_discount': 0.2}), [])
        reasons = rb.rejection_reasons({'comp_ratio': 2.0, 'safety_discount': 0.9})
        self.assertEqual(len(reasons), 2)

    def test_real_high_peak_remains_a_valid_conservative_sample(self):
        env = synthetic_env()
        records = [local_result('login', value, env) for value in (10, 10, 10, 10, 1000)]
        summary = rb.summarize_operation(records)
        self.assertEqual(summary['status'], rb.STATUS_OK)
        self.assertEqual(summary['samples'], [10, 10, 10, 10, 1000])
        self.assertEqual(summary['filtered'], summary['samples'])
        self.assertEqual(summary['rejected'], [])
        self.assertIn(1000, summary['outliers'])


class AvailableSamplingTests(BenchBase):
    def test_available_uses_real_cgroup_headroom_without_subtracting_ram_limit(self):
        tree = self.tree()
        env = rb.capture_environment(tree.source(), service_path=rb.DEFAULT_SERVICE)
        sample = rb.available_sampler(env['cgroup'], tree.source())()
        # The service leaf has 200 MB max and 1 MB current.  The application
        # limit is only a cap; it is not reduced by the root cgroup current.
        self.assertEqual(sample, 199000000)

    def test_fresh_host_and_ancestor_margins_compete_at_each_boundary(self):
        tree = self.tree()
        base = '/sys/fs/cgroup/system.slice'
        tree.put(base + '/memory.max', '90000000')
        src = tree.source()
        sample = rb.available_sampler(rb.read_envelope(src), src)
        self.assertEqual(sample(), 85000000)
        tree.put(base + '/memory.current', '60000000')
        self.assertEqual(sample(), 30000000)
        tree.put('/proc/meminfo', 'MemTotal: 2000000 kB\nMemAvailable: 8192 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n')
        self.assertEqual(sample(), 8192 * 1024)

    def test_unlimited_levels_do_not_consume_the_application_cap(self):
        tree = self.tree()
        tree.put('/sys/fs/cgroup' + rb.DEFAULT_SERVICE + '/memory.max', 'max')
        tree.put('/sys/fs/cgroup/memory.current', str(2 * rb.RAM_LIMIT))
        src = tree.source()
        self.assertEqual(rb.available_sampler(rb.read_envelope(src), src)(), rb.RAM_LIMIT)

    def test_exhaustion_unreadable_input_or_changed_limits_yield_no_sample(self):
        leaf = '/sys/fs/cgroup' + rb.DEFAULT_SERVICE
        for path, value in ((leaf + '/memory.current', '200000000'), (leaf + '/memory.current', '200000001'),
                            (leaf + '/memory.current', 'bad'), ('/proc/meminfo', ''),
                            ('/sys/fs/cgroup/system.slice/memory.max', '300000000')):
            with self.subTest(path=path, value=value):
                tree = self.tree()
                src = tree.source()
                sample = rb.available_sampler(rb.read_envelope(src), src)
                tree.put(path, value)
                self.assertIsNone(sample())


# -------------------------------------------------------- cgroup envelopes ---

class EnvelopeTests(BenchBase):
    def test_envelope_shape(self):
        tree = self.tree()
        env = rb.read_envelope(tree.source(), '/system.slice/node-panel.service')
        self.assertTrue(env['valid'])
        self.assertEqual(env['mount_root'], '/')
        self.assertEqual(env['mount_point'], '/sys/fs/cgroup')
        self.assertEqual(len(env['levels']), 3)
        leaf = env['levels'][0]
        self.assertEqual(leaf['max'], 200000000)
        self.assertEqual(leaf['high'], 0)
        self.assertEqual(leaf['swap_max'], 0)
        self.assertEqual(env['controllers']['controllers_status'], 'ok')
        self.assertIn('memory', env['controllers']['controllers'])

    def test_envelope_rejects_escape(self):
        tree = self.tree()
        with self.assertRaises(rp.ProbeError):
            rb.read_envelope(tree.source(), '/../../etc')

    def test_equivalent_when_limits_match(self):
        tree = self.tree()
        tree.scope()
        service = rb.read_envelope(tree.source(), '/system.slice/node-panel.service')
        scope = rb.read_envelope(tree.source(), '/system.slice/run-abc.scope')
        self.assertEqual(rb.compare_environments(service, scope)['state'], rb.EQUIVALENT)

    def test_not_equivalent_when_limit_differs(self):
        tree = self.tree()
        tree.scope(maximum=100000000)
        service = rb.read_envelope(tree.source(), '/system.slice/node-panel.service')
        scope = rb.read_envelope(tree.source(), '/system.slice/run-abc.scope')
        verdict = rb.compare_environments(service, scope)
        self.assertEqual(verdict['state'], rb.NOT_EQUIVALENT)
        self.assertTrue(any('limits differ' in r for r in verdict['reasons']))

    def test_not_equivalent_when_depth_differs(self):
        tree = self.tree()
        tree.scope(path='/run-abc.scope')
        service = rb.read_envelope(tree.source(), '/system.slice/node-panel.service')
        scope = rb.read_envelope(tree.source(), '/run-abc.scope')
        verdict = rb.compare_environments(service, scope)
        self.assertEqual(verdict['state'], rb.NOT_EQUIVALENT)
        self.assertTrue(any('depth' in r for r in verdict['reasons']))

    def test_indeterminate_when_controllers_unreadable(self):
        tree = self.tree(controllers=False)
        tree.scope()
        service = rb.read_envelope(tree.source(), '/system.slice/node-panel.service')
        scope = rb.read_envelope(tree.source(), '/system.slice/run-abc.scope')
        self.assertEqual(rb.compare_environments(service, scope)['state'], rb.INDETERMINATE)

    def test_indeterminate_when_limit_interface_unreadable(self):
        tree = Tree(self.dir).standard()
        # Remove memory.high at the leaf: unreadable is never "unlimited".
        os.remove(str(Path(self.dir) / 'sys/fs/cgroup/system.slice/node-panel.service/memory.high'))
        tree.scope()
        os.remove(str(Path(self.dir) / 'sys/fs/cgroup/system.slice/run-abc.scope/memory.high'))
        service = rb.read_envelope(tree.source(), '/system.slice/node-panel.service')
        scope = rb.read_envelope(tree.source(), '/system.slice/run-abc.scope')
        self.assertEqual(rb.compare_environments(service, scope)['state'], rb.INDETERMINATE)

    def test_controller_chain_flags_missing_controller(self):
        tree = self.tree()
        env = rb.read_envelope(tree.source(), '/system.slice/node-panel.service')
        env['controllers']['controllers'] = ['cpuset', 'cpu']
        indeterminate, reasons = rb._controller_chain(env)
        self.assertFalse(indeterminate)
        self.assertTrue(any('not available' in r for r in reasons))

    def test_overall_equivalence_worst_case(self):
        tree = self.tree()
        tree.scope()
        tree.scope(path='/system.slice/run-ok.scope')
        service = rb.read_envelope(tree.source(), '/system.slice/node-panel.service')
        ok = rb.read_envelope(tree.source(), '/system.slice/run-abc.scope')
        ok2 = rb.read_envelope(tree.source(), '/system.slice/run-ok.scope')
        self.assertEqual(rb.overall_equivalence(service, [ok, ok2])['state'], rb.EQUIVALENT)
        self.assertEqual(rb.overall_equivalence(service, [])['state'], rb.INDETERMINATE)
        self.assertEqual(rb.overall_equivalence(None, [ok])['state'], rb.INDETERMINATE)

    def test_overall_equivalence_one_bad_scope(self):
        tree = self.tree()
        tree.scope()
        tree.scope(path='/system.slice/run-bad.scope', maximum=100000000)
        service = rb.read_envelope(tree.source(), '/system.slice/node-panel.service')
        good = rb.read_envelope(tree.source(), '/system.slice/run-abc.scope')
        bad = rb.read_envelope(tree.source(), '/system.slice/run-bad.scope')
        self.assertEqual(rb.overall_equivalence(service, [good, bad])['state'], rb.NOT_EQUIVALENT)


class ScopePropertyTests(BenchBase):
    def test_scope_properties_from_leaf(self):
        tree = self.tree()
        env = rb.read_envelope(tree.source(), '/system.slice/node-panel.service')
        self.assertEqual(rb.scope_properties(env),
                         ['MemoryMax=200000000', 'MemoryHigh=0', 'MemorySwapMax=0'])

    def test_scope_properties_unlimited(self):
        tree = self.tree()
        env = rb.read_envelope(tree.source(), '/system.slice/node-panel.service')
        env['levels'][0]['max_unlimited'] = True
        env['levels'][0]['high_status'] = 'unlimited'
        env['levels'][0]['swap_max_status'] = 'unlimited'
        self.assertEqual(rb.scope_properties(env),
                         ['MemoryMax=infinity', 'MemoryHigh=infinity', 'MemorySwapMax=infinity'])

    def test_scope_properties_refuses_unreadable(self):
        tree = self.tree()
        env = rb.read_envelope(tree.source(), '/system.slice/node-panel.service')
        env['levels'][0]['high_status'] = 'absent'
        with self.assertRaises(rb.BenchmarkError):
            rb.scope_properties(env)


# --------------------------------------------------------------- fixtures ----

class FixtureTests(BenchBase):
    def test_auth_fixture_isolates_samples(self):
        fixture = rb.AuthFixture('login')
        first = fixture.prepare()
        second = fixture.prepare()
        try:
            self.assertNotEqual(first['root'], second['root'])
            self.assertTrue(first['root'].is_dir())
            self.assertTrue(second['root'].is_dir())
        finally:
            fixture.cleanup(first)
            fixture.cleanup(second)
            self.assertFalse(first['root'].exists())

    def test_capability_spec_never_names_a_command(self):
        # An operator may only *enable* an operation; every command-bearing field
        # is refused so a capability file cannot smuggle in an executable, an
        # interpreter or a result to print.
        for spec in ({'argv': ['/bin/true']},
                     {'entrypoint': 'function.PanelBackend.qr'},
                     {'command': 'true'},
                     {'exec': '/bin/true'},
                     {'program': 'true'},
                     {'shell': 'true'},
                     {'interpreter': '/bin/sh'},
                     {'result': {'ok': True}},
                     {'timeout': 5}):
            self.assertIsNotNone(rb._capability_spec_problem('qr', spec), spec)
        self.assertIsNone(rb._capability_spec_problem('qr', True))
        self.assertIsNone(rb._capability_spec_problem('qr', {}))
        self.assertIsNotNone(rb._capability_spec_problem('qr', False))

    def test_disabled_capability_is_blocked(self):
        with self.assertRaises(rb.Blocked):
            rb.CapabilityRunner('qr', False).prepare()
        with self.assertRaises(rb.Blocked):
            rb.CapabilityRunner('qr', {}, xray_config=Path(self.dir) / 'absent').prepare()

    def test_non_capability_operation_has_no_bound_entry(self):
        with self.assertRaises(rb.Blocked):
            rb.CapabilityRunner('login', True).prepare()

    def test_xray_test_is_blocked_without_a_real_launcher(self):
        with mock.patch.object(rp, 'read_self_cgroup', return_value='/not-a-scope'), self.assertRaises(rb.Blocked):
            rb.CapabilityRunner('xray-test', True).prepare()

    def test_default_capabilities_are_empty(self):
        self.assertEqual(rb.default_capabilities(), {})

    def test_load_capabilities(self):
        self.assertEqual(rb.load_capabilities(None), {})
        path = os.path.join(self.dir, 'caps.json')
        Path(path).write_text(json.dumps({'qr': True}))
        self.assertEqual(rb.load_capabilities(path), {'qr': True})
        Path(path).write_text(json.dumps({'qr': {'argv': ['/bin/true']}}))
        with self.assertRaises(rb.BenchmarkError):
            rb.load_capabilities(path)
        Path(path).write_text('not json')
        with self.assertRaises(rb.BenchmarkError):
            rb.load_capabilities(path)

    def test_installer_ops_never_fixtured_locally(self):
        for op in rb.EXTERNAL_OPS:
            with self.assertRaises(rb.Blocked):
                rb.build_fixture(op, {})


# ------------------------------------------------------------- external I/O --

class ExternalDocumentTests(BenchBase):
    def envelope(self, **kwargs):
        tree = self.tree(**kwargs)
        return tree.source(), rb.capture_environment(tree.source(), service_path=rb.DEFAULT_SERVICE)

    def make_doc(self, envelope, op='install-panel', samples=(1000, 1010, 1020, 1005, 1015)):
        return make_doc(envelope, op=op, samples=samples)

    def test_valid_document_verifies(self):
        _src, envelope = self.envelope()
        doc = self.make_doc(envelope)
        verdict = rb.validate_external_document(doc, envelope, expected_op='install-panel')
        self.assertTrue(verdict['verified'], verdict['issues'])
        self.assertEqual(verdict['increments'], [1000, 1010, 1020, 1005, 1015])

    def test_schema_mismatch(self):
        _src, envelope = self.envelope()
        doc = self.make_doc(envelope)
        doc['schema'] = 'wrong'
        self.assertFalse(rb.validate_external_document(doc, envelope)['verified'])

    def test_too_few_samples(self):
        _src, envelope = self.envelope()
        doc = self.make_doc(envelope, samples=(1, 2, 3, 4))
        verdict = rb.validate_external_document(doc, envelope)
        self.assertFalse(verdict['verified'])
        self.assertTrue(any('N_MIN' in i for i in verdict['issues']))

    def test_fingerprint_mismatch(self):
        _src, envelope = self.envelope()
        doc = self.make_doc(envelope)
        doc['fingerprint'] = '0' * 64
        self.assertFalse(rb.validate_external_document(doc, envelope)['verified'])

    def test_integrity_mismatch(self):
        _src, envelope = self.envelope()
        doc = self.make_doc(envelope)
        doc['integrity']['digest'] = '0' * 64
        verdict = rb.validate_external_document(doc, envelope)
        self.assertFalse(verdict['verified'])
        self.assertTrue(any('integrity' in i for i in verdict['issues']))

    def test_non_equivalent_environment_rejected(self):
        _src, envelope = self.envelope()
        tampered = copy.deepcopy(envelope)
        tampered['cgroup']['levels'][0]['max'] = 100000000
        tampered['cgroup']['levels'][0]['max_unlimited'] = False
        doc = self.make_doc(tampered)
        verdict = rb.validate_external_document(doc, envelope)
        self.assertFalse(verdict['verified'])
        self.assertTrue(any('EQUIVALENT' in i for i in verdict['issues']))

    def test_expected_op_mismatch(self):
        _src, envelope = self.envelope()
        doc = self.make_doc(envelope, op='install-panel')
        verdict = rb.validate_external_document(doc, envelope, expected_op='install-xray')
        self.assertFalse(verdict['verified'])

    def test_load_external_operations_blocks_when_missing(self):
        records = rb.load_external_operations({}, None)
        for op in rb.EXTERNAL_OPS:
            self.assertEqual(records[op]['status'], rb.STATUS_BLOCKED)
            self.assertFalse(records[op].get('samples'))

    def test_load_external_operations_accepts_valid_file(self):
        _src, envelope = self.envelope()
        doc = self.make_doc(envelope)
        path = os.path.join(self.dir, 'install-panel.json')
        Path(path).write_text(json.dumps(doc))
        records = rb.load_external_operations({'install-panel': path}, envelope)
        self.assertEqual(records['install-panel']['status'], rb.STATUS_OK)
        self.assertEqual(records['install-xray']['status'], rb.STATUS_BLOCKED)

    def test_parse_external_specs(self):
        self.assertEqual(rb.parse_external_specs(['install-panel=/a.json']),
                         {'install-panel': '/a.json'})
        with self.assertRaises(rb.BenchmarkError):
            rb.parse_external_specs(['login=/a.json'])
        with self.assertRaises(rb.BenchmarkError):
            rb.parse_external_specs(['install-panel'])


# --------------------------------------------------------------- profiles ----

def _constants(drawdown=1024, margin=0, discount=0.0):
    return {'comp_ratio': 0.0, 'comp_margin': margin, 'comp_reserve_margin': drawdown + margin,
            'safety_discount': discount, 'drawdown': drawdown, 'per_op_ratio': {}}


def complete_profile(reserve=1024, floor=50000000, generated_at='2026-01-01T00:00:00+00:00',
                     samples=None):
    env = synthetic_env()
    values = list(samples) if samples is not None else [4096] * rb.N_MIN
    valid = all(type(x) is int and x >= 0 for x in values)
    profiles = dict((op, max(1, max(values)) if valid else 4096) for op in rb.ALL_OPS)
    operations = {}
    for op in rb.ALL_OPS:
        record = {'status': rb.STATUS_OK, 'samples': list(values), 'filtered': list(values), 'rejected': []}
        data = values if valid else [4096] * len(values)
        if op in rb.EXTERNAL_OPS:
            record.update(source='external', document=make_doc(env, op, data))
        else:
            record.update(source='local', summary=rb.sample_summary(data), readings=[reading(op, v, env) for v in data])
        operations[op] = record
    available = [floor] * (2 * (rb.N_MIN + len(values) * len(rb.LOCAL_OPS)))
    available[0] += reserve
    constants = _constants(reserve)
    constants['per_op_ratio'] = {op: 0.0 for op in rb.ALL_OPS}
    profile = {'schema_version': rb.PROFILE_SCHEMA_VERSION,
               'benchmark_version': rb.BENCHMARK_VERSION,
               'probe_version': rb.PROBE_VERSION_EXPECTED,
               'status': rb.STATUS_COMPLETE,
               'generated_at': generated_at,
               'cgroup_equivalence': rb.EQUIVALENT,
               'profiles': profiles,
               'reserve': reserve,
               'available_floor': floor,
               'constants': constants, 'operations': operations,
               'observations': {'method': rb.MEASUREMENT_METHOD, 'available': available,
                                'idle': [0] * rb.N_MIN,
                                'idle_readings': [reading('idle', 0, env) for _ in range(rb.N_MIN)]},
               'environment_fingerprint': env['fingerprint'], 'environment': env,
               'issues': []}
    profile['fingerprint'] = rb.profile_fingerprint(profile)
    return profile


def incomplete_profile():
    profile = complete_profile()
    profile['status'] = rb.STATUS_INCOMPLETE
    profile['profiles'] = {'login': 4096}
    profile['reserve'] = 0
    profile['available_floor'] = 0
    profile['fingerprint'] = rb.profile_fingerprint(profile)
    return profile


class ProfileValidationTests(BenchBase):
    def test_recomputed_fingerprint_cannot_hide_bad_scope_evidence(self):
        original = complete_profile()
        idle_unit = original['observations']['idle_readings'][0]['unit']
        for key, value in (('unit', idle_unit), ('op', 'initialize'), ('boundary', 'f' * 64),
                           ('reset', 'failed'), ('cleanup_issue', 'failed'), ('pre_current', True),
                           ('final_peak', 999), ('increment', 4095)):
            with self.subTest(key=key):
                profile = copy.deepcopy(original)
                profile['operations']['login']['readings'][0][key] = value
                profile['fingerprint'] = rb.profile_fingerprint(profile)
                with self.assertRaisesRegex(rb.BenchmarkError, 'login: repeated scope or inconsistent peak'):
                    rb.loads_profile(rb.dumps_profile(profile))

    def test_complete_profile_roundtrips(self):
        raw = rb.dumps_profile(complete_profile())
        profile = rb.loads_profile(raw)
        self.assertEqual(profile['status'], rb.STATUS_COMPLETE)
        self.assertEqual(set(profile['profiles']), set(rb.ALL_OPS))

    def test_incomplete_profile_roundtrips(self):
        raw = rb.dumps_profile(incomplete_profile())
        profile = rb.loads_profile(raw)
        self.assertEqual(profile['status'], rb.STATUS_INCOMPLETE)

    def test_normal_lane_budget_rejected(self):
        profile = complete_profile()
        profile['profiles']['normal'] = 4096
        profile['fingerprint'] = rb.profile_fingerprint(profile)
        with self.assertRaises(rb.BenchmarkError):
            rb.validate_profile(profile)

    def test_complete_requires_all_ops(self):
        profile = complete_profile()
        del profile['profiles']['qr']
        profile['fingerprint'] = rb.profile_fingerprint(profile)
        with self.assertRaises(rb.BenchmarkError):
            rb.validate_profile(profile)

    def test_complete_requires_equivalence(self):
        profile = complete_profile()
        profile['cgroup_equivalence'] = rb.NOT_EQUIVALENT
        profile['fingerprint'] = rb.profile_fingerprint(profile)
        with self.assertRaises(rb.BenchmarkError):
            rb.validate_profile(profile)

    def test_complete_requires_positive_reserve(self):
        profile = complete_profile(reserve=0)
        with self.assertRaises(rb.BenchmarkError):
            rb.validate_profile(profile)

    def test_fingerprint_detects_tampering(self):
        raw = rb.dumps_profile(complete_profile())
        profile = json.loads(raw)
        profile['reserve'] = 999999
        with self.assertRaises(rb.BenchmarkError):
            rb.loads_profile(json.dumps(profile).encode())

    def test_missing_field_rejected(self):
        profile = complete_profile()
        del profile['reserve']
        with self.assertRaises(rb.BenchmarkError):
            rb.validate_profile(profile)


# ----------------------------------------------------------- atomic writer ---

class AtomicWriteTests(BenchBase):
    def test_roundtrip(self):
        path = os.path.join(self.dir, 'x.json')
        rb._atomic_write(path, b'hello')
        with open(path, 'rb') as handle:
            self.assertEqual(handle.read(), b'hello')

    def test_fsync_failure_is_uncertain_but_visible(self):
        path = os.path.join(self.dir, 'x.json')
        with mock.patch.object(rb, '_fsync_dir', side_effect=OSError('boom')):
            with self.assertRaises(rb.UncertainWrite):
                rb._atomic_write(path, b'data')
        with open(path, 'rb') as handle:
            self.assertEqual(handle.read(), b'data')


class ProfileWriterTests(WriterBase):
    def writer(self):
        return rb.ProfileWriter(os.path.join(self.dir, 'resource-profile.json'))

    def test_requires_confirmation(self):
        result = self.writer().install(rb.dumps_profile(complete_profile()), confirmed=False)
        self.assertEqual(result['state'], rb.ABORTED)

    def test_incomplete_candidate_refused_even_with_force(self):
        writer = self.writer()
        result = writer.install(rb.dumps_profile(incomplete_profile()), force=True, confirmed=True)
        self.assertEqual(result['state'], rb.ABORTED)
        self.assertFalse(os.path.exists(writer.path))

    def test_incomplete_never_reaches_formal_path(self):
        writer = self.writer()
        result = writer.install(rb.dumps_profile(incomplete_profile()), confirmed=True)
        self.assertEqual(result['state'], rb.ABORTED)
        self.assertFalse(os.path.exists(writer.path))

    def test_commit_first_time(self):
        writer = self.writer()
        raw = rb.dumps_profile(complete_profile())
        result = writer.install(raw, confirmed=True)
        self.assertEqual(result['state'], rb.COMMITTED)
        with open(writer.path, 'rb') as handle:
            self.assertEqual(handle.read(), raw)
        self.assertFalse(os.path.exists(writer.backup_path))

    def test_existing_valid_requires_force(self):
        writer = self.writer()
        writer.install(rb.dumps_profile(complete_profile()), confirmed=True)
        result = writer.install(rb.dumps_profile(complete_profile(reserve=2048)), confirmed=True)
        self.assertEqual(result['state'], rb.ABORTED)

    def test_force_backs_up_and_replaces(self):
        writer = self.writer()
        first = rb.dumps_profile(complete_profile(reserve=1024))
        second = rb.dumps_profile(complete_profile(reserve=2048))
        writer.install(first, confirmed=True)
        result = writer.install(second, force=True, confirmed=True)
        self.assertEqual(result['state'], rb.COMMITTED)
        self.assertTrue(result['backup_written'])
        with open(writer.backup_path, 'rb') as handle:
            self.assertEqual(handle.read(), first)
        with open(writer.path, 'rb') as handle:
            self.assertEqual(handle.read(), second)

    def test_backup_failure_aborts_and_leaves_formal(self):
        writer = self.writer()
        first = rb.dumps_profile(complete_profile(reserve=1024))
        second = rb.dumps_profile(complete_profile(reserve=2048))
        writer.install(first, confirmed=True)
        with mock.patch.object(rb.ProfileWriter, '_write_file', side_effect=OSError('boom')):
            result = writer.install(second, force=True, confirmed=True)
        self.assertEqual(result['state'], rb.ABORTED)
        with open(writer.path, 'rb') as handle:
            self.assertEqual(handle.read(), first)

    def test_formal_fsync_failure_is_commit_uncertain_and_poisons(self):
        writer = self.writer()
        # The journal's own directory fsync must succeed first; only the formal
        # replace's directory fsync fails, so the writer enters COMMIT_UNCERTAIN.
        with mock.patch.object(rb, '_fsync_dir', side_effect=_fail_fsync_dir_on(2)):
            result = writer.install(rb.dumps_profile(complete_profile()), confirmed=True)
        self.assertEqual(result['state'], rb.COMMIT_UNCERTAIN)
        self.assertTrue(writer.uncertain)
        again = writer.install(rb.dumps_profile(complete_profile()), force=True, confirmed=True)
        self.assertEqual(again['state'], rb.COMMIT_UNCERTAIN)

    def test_recheck_reports_both_files(self):
        writer = self.writer()
        writer.install(rb.dumps_profile(complete_profile()), confirmed=True)
        state = writer.recheck()
        self.assertTrue(state['formal_valid'])
        self.assertFalse(state['backup_valid'])


# --------------------------------------------------------- orchestration -----

class _NoopFixture:
    """Structural double for orchestration composition tests only.

    It fabricates no business result: it exists so the composition harness can
    drive the meter/session contract without a deployed panel. The capability
    *trust* tests below never use it; they call the real business entry points.
    """

    def prepare(self):
        return {}

    def invoke(self, prepared):
        return 0

    def cleanup(self, prepared):
        pass


def _harness_fixture(op, capabilities=None):
    return _NoopFixture()


class _SessionHarness(BenchBase):
    def build(self, missing=None, capabilities=None, sampler=None):
        env = synthetic_env()
        counter = itertools.count()

        def measured(op):
            return local_result(op, (0, 4)[next(counter) % 2] if op == rb.IDLE_OP else 1000, env)

        results = {op: measured for op in (*rb.LOCAL_OPS, rb.IDLE_OP) if op != missing}
        meter = rb.FakeMeter(results)
        pool = itertools.cycle([150000000, 149999000])
        if sampler is None:
            sampler = lambda: next(pool)
        session = rb.MeasurementSession(meter, sampler, capabilities or {}, samples=rb.N_MIN,
                                        service_envelope=env['cgroup'])
        with mock.patch.object(rb, 'build_fixture', _harness_fixture):
            return session.run()


class MeterDegradationTests(BenchBase):
    class _RaisingMeter:
        def measure(self, op, fixture=None):
            raise rb.Blocked('no scope available')

    def test_measure_operation_absorbs_blocked_meter(self):
        results = rb.measure_operation(self._RaisingMeter(), 'login', rb.AuthFixture('login'), samples=3)
        self.assertEqual(len(results), 3)
        for record in results:
            self.assertEqual(record['status'], rb.STATUS_BLOCKED)

    def test_session_survives_blocked_meter(self):
        session = rb.MeasurementSession(self._RaisingMeter(), lambda: 100000000, {},
                                        samples=2, idle_samples=2)
        outcome = session.run(local_ops=['login'])
        self.assertEqual(outcome['idle'], [])
        self.assertEqual(outcome['operations']['login']['status'], rb.STATUS_BLOCKED)


class LocalEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.env = synthetic_env()
        self.idle = [local_result(rb.IDLE_OP, 4, self.env) for _ in range(rb.N_MIN)]
        self.login = [local_result('login', 1000, self.env) for _ in range(rb.N_MIN)]

    def session(self):
        rows = iter(self.idle + self.login)
        meter = rb.FakeMeter({op: lambda op: next(rows) for op in (rb.IDLE_OP, 'login')})
        session = rb.MeasurementSession(meter, lambda: 100000000, service_envelope=self.env['cgroup'])
        with mock.patch.object(rb, 'build_fixture', _harness_fixture):
            return session.run(local_ops=['login'])

    def test_bad_final_evidence_excluded_from_summary_and_session(self):
        original = self.login[0]
        for fault in ('missing', 'unit', 'limit', 'ancestor event', 'missing events', 'peak', 'peak status'):
            with self.subTest(fault=fault):
                row = self.login[0] = copy.deepcopy(original)
                final = row['final_scope_envelope']
                if fault == 'missing':
                    del row['final_scope_envelope']
                elif fault == 'unit':
                    row['final_scope_envelope'] = self.login[1]['final_scope_envelope']
                elif fault == 'limit':
                    final['levels'][1].update(max=50000000, max_unlimited=False)
                elif fault == 'ancestor event':
                    final['levels'][1]['events']['oom_kill'] += 1
                elif fault == 'missing events':
                    for key in ('scope_envelope', 'final_scope_envelope'):
                        row[key]['levels'][0]['events'] = {}
                elif fault == 'peak':
                    final['levels'][0]['peak'] = row['final_peak'] - 1
                else:
                    final['levels'][0]['peak_status'] = 'error'
                self.assertNotEqual(rb.summarize_operation(self.login)['status'], rb.STATUS_OK)
                outcome = self.session()
                self.assertNotIn('login', outcome['per_op'])
                self.assertEqual(outcome['operations']['login']['samples'], [1000] * (rb.N_MIN - 1))
                self.assertEqual(len(outcome['scope_envelopes']), 2 * rb.N_MIN - 1)

    def test_reused_scope_cannot_count_twice_even_across_idle_and_business(self):
        self.login[0] = self.login[1]
        self.assertNotEqual(rb.summarize_operation(self.login)['status'], rb.STATUS_OK)
        self.login[0] = local_result('login', 1000, self.env, unit=self.idle[-1]['unit'])
        self.assertNotIn('login', self.session()['per_op'])

    def test_missing_final_idle_evidence_does_not_stop_later_measurements(self):
        del self.idle[0]['final_scope_envelope']
        outcome = self.session()
        self.assertEqual(outcome['idle'], [4] * (rb.N_MIN - 1))
        self.assertIn('insufficient or failed idle measurements', outcome['issues'])
        self.assertEqual(outcome['per_op']['login'], [1000] * rb.N_MIN)


class OrchestrationTests(_SessionHarness):
    def externals(self):
        return {op: {'status': rb.STATUS_OK, 'samples': [2000] * 5, 'rejected': [],
                     'filtered': [2000] * 5, 'source': 'external',
                     'document': make_doc(synthetic_env(), op, [2000] * 5)} for op in rb.EXTERNAL_OPS}

    def test_full_session_composes_complete_profile(self):
        outcome = self.build()
        profile = rb.compose_profile(outcome, self.externals(), synthetic_env(),
                                     {'state': rb.EQUIVALENT, 'reasons': []})
        self.assertEqual(profile['status'], rb.STATUS_COMPLETE)
        self.assertEqual(set(profile['profiles']), set(rb.ALL_OPS))
        self.assertNotIn('normal', profile['profiles'])
        self.assertGreater(profile['reserve'], 0)
        self.assertGreater(profile['available_floor'], 0)
        rb.validate_profile(profile)
        rb.loads_profile(rb.dumps_profile(profile))

    def test_missing_operation_yields_incomplete(self):
        outcome = self.build(missing='qr')
        profile = rb.compose_profile(outcome, self.externals(), synthetic_env(),
                                     {'state': rb.EQUIVALENT, 'reasons': []})
        self.assertEqual(profile['status'], rb.STATUS_INCOMPLETE)
        rb.validate_profile(profile)

    def test_one_missing_available_boundary_forbids_complete(self):
        count = 2 * rb.N_MIN * (1 + len(rb.LOCAL_OPS))
        observations = [150000000] * count
        observations[2 * rb.N_MIN + 1] = None
        sampler = mock.Mock(side_effect=observations)
        outcome = self.build(sampler=sampler)
        self.assertEqual(sampler.call_count, count)
        self.assertEqual(outcome['available'], [150000000] * (count - 1))
        profile = rb.compose_profile(outcome, self.externals(), synthetic_env(), {'state': rb.EQUIVALENT})
        self.assertEqual(profile['status'], rb.STATUS_INCOMPLETE)
        self.assertIn('incomplete service available observations', profile['issues'])
        rb.validate_profile(profile)

    def test_non_equivalent_environment_forbids_complete(self):
        outcome = self.build()
        profile = rb.compose_profile(outcome, self.externals(), synthetic_env(),
                                     {'state': rb.NOT_EQUIVALENT, 'reasons': ['limits differ']})
        self.assertEqual(profile['status'], rb.STATUS_INCOMPLETE)

    def test_rejection_threshold_forbids_complete(self):
        outcome = self.build()
        outcome['operations']['login']['samples'] = [1, 2, 3, 4, 5]
        profile = rb.compose_profile(outcome, self.externals(), synthetic_env(),
                                     {'state': rb.EQUIVALENT, 'reasons': []})
        self.assertEqual(profile['status'], rb.STATUS_INCOMPLETE)
        self.assertTrue(any('RATIO_MAX' in issue for issue in profile['issues']))

    def test_oversized_budget_downgrades_to_incomplete(self):
        outcome = self.build()
        outcome['operations']['qr']['samples'] = [rb.RAM_LIMIT - 1] * 5
        profile = rb.compose_profile(outcome, self.externals(), synthetic_env(),
                                     {'state': rb.EQUIVALENT, 'reasons': []})
        self.assertEqual(profile['status'], rb.STATUS_INCOMPLETE)
        self.assertNotIn('qr', profile['profiles'])
        rb.validate_profile(profile)


# ------------------------------------------------------- capture + CLI -------

class CaptureTests(BenchBase):
    def test_capture_environment(self):
        tree = self.tree()
        env = rb.capture_environment(source=tree.source(), system={'arch': 'x86_64', 'cpu_count': 2},
                                     clock=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.assertTrue(env['valid'])
        self.assertIsNotNone(env['fingerprint'])
        self.assertEqual(env['cgroup']['mount_point'], '/sys/fs/cgroup')


class CliTests(BenchBase):
    def run_main(self, argv):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = rb.main(argv)
        return code, buffer.getvalue()

    def test_verify_cli(self):
        path = os.path.join(self.dir, 'p.json')
        Path(path).write_bytes(rb.dumps_profile(complete_profile()))
        code, _out = self.run_main(['verify', '--profile', path])
        self.assertEqual(code, 0)

    def test_install_cli_refuses_incomplete(self):
        candidate = os.path.join(self.dir, 'c.candidate.json')
        Path(candidate).write_bytes(rb.dumps_profile(incomplete_profile()))
        formal = os.path.join(self.dir, 'resource-profile.json')
        code, out = self.run_main(['install', '--candidate', candidate, '--profile', formal, '--yes'])
        self.assertEqual(code, 2)
        self.assertIn(rb.ABORTED, out)
        self.assertFalse(os.path.exists(formal))

    def test_install_cli_commits_complete(self):
        candidate = os.path.join(self.dir, 'c.candidate.json')
        Path(candidate).write_bytes(rb.dumps_profile(complete_profile()))
        formal = os.path.join(self.dir, 'resource-profile.json')
        with mock.patch.object(rb, 'capture_environment', return_value=synthetic_env()):
            code, out = self.run_main(['install', '--candidate', candidate, '--profile', formal, '--yes'])
        self.assertEqual(code, 0)
        self.assertIn(rb.COMMITTED, out)
        self.assertTrue(os.path.exists(formal))

    def test_external_cli(self):
        tree = self.tree()
        envelope = rb.capture_environment(tree.source(), service_path=rb.DEFAULT_SERVICE)
        doc = make_doc(envelope)
        path = os.path.join(self.dir, 'ext.json')
        Path(path).write_text(json.dumps(doc))
        code, out = self.run_main(['external', '--document', path, '--root', self.dir,
                                   '--service-cgroup', '/system.slice/node-panel.service'])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)['verified'])

    def test_recheck_cli(self):
        formal = os.path.join(self.dir, 'resource-profile.json')
        code, out = self.run_main(['recheck', '--profile', formal])
        self.assertEqual(code, 2)
        self.assertFalse(json.loads(out)['formal_valid'])


# --------------------------------------------------------------- safety ------

class SafetyTests(BenchBase):
    def test_import_has_no_filesystem_side_effects(self):
        code = (
            "import builtins, argparse, hashlib, json, math, os, re, subprocess, sys, tempfile, time\n"
            "import contextlib, datetime, pathlib\n"
            "import resource_probe\n"
            "def guard(*args, **kwargs):\n"
            "    raise RuntimeError('unexpected open during import')\n"
            "builtins.open = guard\n"
            "import resource_benchmark\n"
            "print('PASS')\n"
        )
        proc = subprocess.run([sys.executable, '-c', code], cwd=REPO, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('PASS', proc.stdout)

    def test_scope_control_requires_ack_and_rejects_eof(self):
        unit = 'vps-bench-' + 'a' * 32 + '.scope'
        result = {'op': 'login', 'unit': unit, 'status': rb.STATUS_BLOCKED}
        for message, expected in ((b'ACK\n', 0), (b'', 2), (b'AC', 2), (b'BAD\n', 2)):
            with self.subTest(message=message):
                reader, writer = os.pipe()
                with os.fdopen(writer, 'wb') as stream:
                    stream.write(message)
                with os.fdopen(reader) as stream, mock.patch.object(sys, 'stdin', stream), \
                        mock.patch.object(rb, 'run_scope_operation', return_value=result):
                    code, out, _err = run_cli(['_scope-control', 'login', '--unit', unit])
                self.assertEqual(code, expected)
                self.assertEqual(rb.decode_result(out), result)

    def test_installer_measure_refused_on_host(self):
        meter = rb.RealScopeMeter(systemd_run='/nonexistent/systemd-run')
        for op in rb.EXTERNAL_OPS:
            with self.assertRaises(rb.Blocked):
                meter.measure(op)

    def test_benchmark_does_not_use_psi(self):
        source = inspect.getsource(rb)
        self.assertNotIn('read_psi', source)

    def test_safety_checks_survive_optimized_mode(self):
        code = (
            "import resource_benchmark as rb\n"
            "try:\n"
            "    rb.validate_profile({})\n"
            "except rb.BenchmarkError:\n"
            "    print('PASS')\n"
            "else:\n"
            "    raise SystemExit('FAIL: empty profile accepted under -O')\n"
        )
        proc = subprocess.run([sys.executable, '-O', '-c', code], cwd=REPO, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn('PASS', proc.stdout)


def run_cli(argv):
    """Run the CLI capturing stdout and stderr (stderr carries refusal output)."""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = rb.main(argv)
    return code, out.getvalue(), err.getvalue()


# ------------------------------------------------ measurement boundary (P0-1) --

class MeasurementBoundaryTests(BenchBase):
    def _recorder(self, order):
        class Recorder:
            def prepare(self):
                order.append('prepare')
                return {'ok': True}

            def invoke(self, prepared):
                order.append('invoke')
                return 0

            def cleanup(self, prepared):
                order.append('cleanup')

        return Recorder()

    def test_preparation_precedes_pre_current_and_cleanup_follows_peak(self):
        tree = self.tree()
        order = []
        original = rb.read_self_memory

        def recording_read(source=None):
            order.append('read')
            return original(source)

        with mock.patch.object(rb, 'build_fixture', return_value=self._recorder(order)), \
                mock.patch.object(rb, 'read_self_memory', side_effect=recording_read):
            result = rb.run_scope_operation('login', source=tree.source())
        self.assertEqual(result['status'], rb.STATUS_OK)
        # probe -> prepare -> pre_current -> invoke -> peak -> cleanup
        self.assertEqual(order, ['read', 'prepare', 'read', 'invoke', 'read', 'cleanup'])

    def test_preparation_cost_is_not_charged_to_the_increment(self):
        tree = self.tree()
        leaf = 'sys/fs/cgroup' + rb.DEFAULT_SERVICE
        fixture = mock.Mock()

        def prepare():
            tree.put(leaf + '/memory.current', '1500000')
            tree.put(leaf + '/memory.peak', '1500000')

        def invoke(_prepared):
            tree.put(leaf + '/memory.peak', '1502000')

        fixture.prepare.side_effect = prepare
        fixture.invoke.side_effect = invoke
        with mock.patch.object(rb, 'build_fixture', return_value=fixture):
            result = rb.run_scope_operation('login', source=tree.source())
        self.assertEqual(result['status'], rb.STATUS_OK)
        self.assertEqual(result['pre_current'], 1500000)
        self.assertEqual(result['increment'], 2000)

    def _reset_source(self):
        unit = 'vps-bench-' + 'a' * 32 + '.scope'
        path = '/system.slice/' + unit
        tree = self.tree(self_path=path)
        tree.put('/sys/fs/cgroup' + path + '/cgroup.procs', str(os.getpid()))
        # Exercise the kernel-only reset branch, resolving every path inside the temporary tree.
        return mock.Mock(wraps=tree.source(), root=Path('/')), unit

    def test_reset_failure_invalidates_the_sample(self):
        src, unit = self._reset_source()
        for failure in (OSError(errno.EIO, 'I/O error'), PermissionError(errno.EACCES, 'denied'), 0):
            with self.subTest(failure=failure):
                order = []
                with mock.patch.object(rb, 'build_fixture', return_value=self._recorder(order)), \
                        mock.patch.object(rb.os, 'write', side_effect=[failure]) as write:
                    result = rb.run_scope_operation('login', source=src, unit=unit)
                self.assertEqual(result['status'], rb.STATUS_BLOCKED, result.get('reason'))
                self.assertIn('reset failed', result['reason'])
                self.assertEqual(order, ['prepare', 'cleanup'])
                with self.assertRaises(OSError):
                    os.fstat(write.call_args.args[0])

    def test_reset_uses_same_descriptor_peak_instead_of_lifetime_peak(self):
        src, unit = self._reset_source()
        with mock.patch.object(rb, 'build_fixture', return_value=self._recorder([])), \
                mock.patch.object(rb.os, 'write', return_value=1) as write, \
                mock.patch.object(rb.os, 'pread', return_value=b'1004096\n') as read:
            result = rb.run_scope_operation('login', source=src, unit=unit)
        self.assertEqual(result['status'], rb.STATUS_OK, result.get('reason'))
        self.assertEqual(read.call_args.args[0], write.call_args.args[0])
        self.assertEqual(result['reset'], 'applied')
        self.assertEqual(result['pre_current'], 1000000)
        self.assertEqual(result['final_peak'], 1004096)
        self.assertEqual(result['increment'], 4096)
        self.assertEqual(result['final_scope_envelope']['levels'][0]['peak'], 1200000)

    def test_explicitly_unsupported_reset_retains_conservative_peak(self):
        src, unit = self._reset_source()
        with mock.patch.object(rb, 'build_fixture', return_value=self._recorder([])), \
                mock.patch.object(rb.os, 'write', side_effect=OSError(errno.EINVAL, 'unsupported')):
            result = rb.run_scope_operation('login', source=src, unit=unit)
        self.assertEqual(result['status'], rb.STATUS_OK, result.get('reason'))
        self.assertEqual(result['reset'], 'unsupported')
        self.assertEqual(result['increment'], 200000)

    def test_read_only_fallback_never_writes_to_read_only_descriptor(self):
        src, unit = self._reset_source()
        real_open = os.open

        def readonly(path, flags):
            if flags & os.O_RDWR:
                raise OSError(errno.EROFS, 'read only')
            return real_open(path, flags)

        with mock.patch.object(rb, 'build_fixture', return_value=self._recorder([])), \
                mock.patch.object(rb.os, 'open', side_effect=readonly), mock.patch.object(rb.os, 'write') as write:
            result = rb.run_scope_operation('login', source=src, unit=unit)
        write.assert_not_called()
        self.assertEqual(result['status'], rb.STATUS_OK, result.get('reason'))
        self.assertEqual(result['reset'], 'unsupported')

    def test_descriptor_peak_must_agree_with_pre_current_and_lifetime_peak(self):
        tree = self.tree()
        for peak in (b'999999', b'1100000', b'1200001', b'bad', OSError(errno.EIO, 'I/O error')):
            with self.subTest(peak=peak), mock.patch.object(rb.os, 'pread', side_effect=[peak]), \
                    mock.patch.object(rb, 'build_fixture', return_value=self._recorder([])):
                result = rb.run_scope_operation('login', source=tree.source())
                self.assertEqual(result['status'], rb.STATUS_BLOCKED)
                self.assertNotIn('increment', result)

    def test_pressure_or_oom_during_operation_blocks_sample_and_cleans_up(self):
        for path, event in ((rb.DEFAULT_SERVICE, 'high'), ('/system.slice', 'oom_kill')):
            with self.subTest(path=path, event=event):
                tree = self.tree()
                fixture = mock.Mock()

                def pressure(_prepared):
                    tree.put('/sys/fs/cgroup' + path + '/memory.events',
                             DEFAULT_EVENTS.replace(event + ' 0', event + ' 1'))

                fixture.invoke.side_effect = pressure
                with mock.patch.object(rb, 'build_fixture', return_value=fixture):
                    result = rb.run_scope_operation('login', source=tree.source())
                self.assertEqual(result['status'], rb.STATUS_BLOCKED)
                self.assertNotIn('increment', result)
                fixture.cleanup.assert_called_once_with(fixture.prepare.return_value)


class FixtureCleanupTests(BenchBase):
    def test_cleanup_runs_even_when_the_operation_fails(self):
        tree = self.tree()
        order = []

        class Failing:
            def prepare(self):
                order.append('prepare')
                return {}

            def invoke(self, prepared):
                order.append('invoke')
                raise rb.OperationFailed('boom')

            def cleanup(self, prepared):
                order.append('cleanup')

        with mock.patch.object(rb, 'build_fixture', return_value=Failing()):
            result = rb.run_scope_operation('qr', source=tree.source(), capabilities={'qr': {}})
        self.assertEqual(result['status'], rb.STATUS_ERROR)
        self.assertEqual(order, ['prepare', 'invoke', 'cleanup'])

    def test_cleanup_failure_is_reported_not_hidden(self):
        tree = self.tree()

        class Leaky:
            def prepare(self):
                return {}

            def invoke(self, prepared):
                return 0

            def cleanup(self, prepared):
                raise OSError('cannot remove temporary vault')

        with mock.patch.object(rb, 'build_fixture', return_value=Leaky()):
            result = rb.run_scope_operation('qr', source=tree.source(), capabilities={'qr': {}})
        self.assertEqual(result['status'], rb.STATUS_ERROR)
        self.assertIn('cleanup', result['cleanup_issue'])
        self.assertEqual(rb.summarize_operation([result] * 5)['samples'], [])

    def test_cleanup_failure_does_not_mask_a_measurement_failure(self):
        tree = self.tree()

        class Broken:
            def prepare(self):
                return {}

            def invoke(self, prepared):
                raise rb.OperationFailed('invoke failed')

            def cleanup(self, prepared):
                raise OSError('cannot remove temporary vault')

        with mock.patch.object(rb, 'build_fixture', return_value=Broken()):
            result = rb.run_scope_operation('qr', source=tree.source(), capabilities={'qr': {}})
        self.assertEqual(result['status'], rb.STATUS_ERROR)
        self.assertIn('invoke failed', result['reason'])
        self.assertIn('cleanup', result['cleanup_issue'])

    def test_auth_cleanup_removes_its_own_vault(self):
        fixture = rb.AuthFixture('login')
        prepared = fixture.prepare()
        self.assertTrue((prepared['root'] / 'master/master.key').exists())
        fixture.cleanup(prepared)
        self.assertFalse(prepared['root'].exists())

    def test_auth_cleanup_reports_a_removal_failure(self):
        fixture = rb.AuthFixture('login')
        prepared = fixture.prepare()
        root = prepared['root']
        try:
            with mock.patch.object(shutil, 'rmtree', side_effect=OSError('busy')):
                with self.assertRaises(OSError) as caught:
                    fixture.cleanup(prepared)
            self.assertIn('busy', str(caught.exception))
        finally:
            shutil.rmtree(str(root), ignore_errors=True)

    def test_auth_cleanup_tolerates_an_absent_vault(self):
        fixture = rb.AuthFixture('login')
        missing = Path(os.path.join(self.dir, 'rpb-auth-missing'))
        fixture.cleanup({'auth': _closable(), 'root': missing})  # must not raise

    def test_auth_cleanup_never_removes_a_foreign_directory(self):
        fixture = rb.AuthFixture('login')
        foreign = Path(tempfile.mkdtemp(prefix='rpb-auth-'))
        try:
            fixture.cleanup({'auth': _closable(), 'root': foreign})
            self.assertTrue(foreign.exists())
        finally:
            shutil.rmtree(str(foreign), ignore_errors=True)

    def test_auth_cleanup_reports_a_close_failure(self):
        fixture = rb.AuthFixture('login')
        prepared = fixture.prepare()
        root = prepared['root']
        prepared['auth'].close()

        class BadClose:
            def close(self):
                raise OSError('close failed')

        try:
            with self.assertRaises(OSError) as caught:
                prepared['auth'] = BadClose()
                fixture.cleanup(prepared)
            self.assertIn('close failed', str(caught.exception))
            self.assertFalse(root.exists())  # the directory is still removed
        finally:
            shutil.rmtree(str(root), ignore_errors=True)

    def test_auth_prepare_succeeds_and_cleanup_removes_the_vault(self):
        fixture = rb.AuthFixture('login')
        prepared = fixture.prepare()
        self.assertTrue(prepared['root'].is_dir())
        fixture.cleanup(prepared)
        self.assertFalse(prepared['root'].exists())

    def test_auth_prepare_failure_keeps_the_original_error_and_still_cleans_up(self):
        import auth as auth_module
        fixture = rb.AuthFixture('login')
        roots = []
        real_mkdtemp = tempfile.mkdtemp

        def tracking_mkdtemp(*args, **kwargs):
            path = real_mkdtemp(*args, **kwargs)
            roots.append(path)
            return path

        with mock.patch.object(rb.tempfile, 'mkdtemp', side_effect=tracking_mkdtemp), \
                mock.patch.object(auth_module, 'Auth') as fake:
            fake.return_value.initialize.side_effect = RuntimeError('initialize failed')
            with self.assertRaises(RuntimeError) as caught:
                fixture.prepare()
        # The preparation error is the one raised, and cleanup still ran.
        self.assertIn('initialize failed', str(caught.exception))
        self.assertEqual(list(getattr(caught.exception, '__notes__', [])), [])
        self.assertEqual(len(roots), 1)
        self.assertFalse(os.path.exists(roots[0]))

    def test_auth_prepare_and_cleanup_failures_are_both_traceable(self):
        import auth as auth_module
        fixture = rb.AuthFixture('login')
        roots = []
        real_mkdtemp = tempfile.mkdtemp

        def tracking_mkdtemp(*args, **kwargs):
            path = real_mkdtemp(*args, **kwargs)
            roots.append(path)
            return path

        try:
            with mock.patch.object(rb.tempfile, 'mkdtemp', side_effect=tracking_mkdtemp), \
                    mock.patch.object(auth_module, 'Auth') as fake, \
                    mock.patch.object(shutil, 'rmtree', side_effect=OSError('rmtree failed')):
                fake.return_value.initialize.side_effect = RuntimeError('initialize failed')
                with self.assertRaises(RuntimeError) as caught:
                    fixture.prepare()
            # The preparation error stays the raised exception ...
            self.assertIn('initialize failed', str(caught.exception))
            # ... and the cleanup failure is preserved on it, so both are traceable.
            notes = list(getattr(caught.exception, '__notes__', []))
            self.assertTrue(any('rmtree failed' in note for note in notes), notes)
            described = rb._describe_exception(caught.exception)
            self.assertIn('initialize failed', described)
            self.assertIn('rmtree failed', described)
        finally:
            for root in roots:
                shutil.rmtree(root, ignore_errors=True)


# -------------------------------------------------- capability trust (P0-5) --

class CapabilityTrustTests(BenchBase):
    """P0-5: a capability binds to a real business entry point and proves it ran.

    The benchmark -- never the operator -- binds the call, so no operator-supplied
    command and no subprocess that merely exits zero (or prints a convincing JSON
    blob) can ever be accepted. Only the *real return value* of function.py's own
    business method is verified, and that call runs inside the measured scope.
    """

    def setUp(self):
        super().setUp()
        self.panel = panel_config_file(self.dir)
        self.xray = xray_config_file(self.dir)

    def runner(self, op, capability=True):
        return rb.CapabilityRunner(op, capability, panel_config=self.panel,
                                   xray_config=self.xray)

    # --- only a real, benchmark-bound business call can succeed ---------------

    def test_real_module_metadata_call_passes(self):
        runner = self.runner('module-metadata')
        prepared = runner.prepare()
        try:
            self.assertEqual(runner.invoke(prepared), 0)
        finally:
            runner.cleanup(prepared)

    def test_real_qr_call_returns_a_real_svg(self):
        runner = self.runner('qr')
        prepared = runner.prepare()
        try:
            self.assertEqual(runner.invoke(prepared), 0)
        finally:
            runner.cleanup(prepared)

    def test_real_diagnostics_call_checks_server_connectivity_and_egress(self):
        runner = self.runner('diagnostics')
        prepared = runner.prepare()
        try:
            self.assertEqual(runner.invoke(prepared), 0)
        finally:
            runner.cleanup(prepared)

    def test_real_business_exception_fails_the_operation(self):
        import function as function_module
        runner = self.runner('module-metadata')
        prepared = runner.prepare()
        try:
            with mock.patch.object(function_module.ModuleInstaller, 'prepare',
                                   side_effect=RuntimeError('business failed')):
                with self.assertRaises(RuntimeError):
                    runner.invoke(prepared)
        finally:
            runner.cleanup(prepared)

    def test_real_business_exception_is_not_a_valid_scope_sample(self):
        import function as function_module
        tree = self.tree()
        with mock.patch.object(rb, 'PANEL_CONFIG_PATH', self.panel), \
                mock.patch.object(function_module.ModuleInstaller, 'prepare',
                                  side_effect=RuntimeError('business failed')):
            result = rb.run_scope_operation('module-metadata', source=tree.source(),
                                            capabilities=enabled_caps('module-metadata'))
        self.assertEqual(result['status'], rb.STATUS_ERROR)
        self.assertIn('business failed', result['reason'])

    # --- an operator command can never be supplied ----------------------------

    def test_command_bearing_capability_is_blocked(self):
        # The exact anti-pattern the audit named: a command that exits zero and
        # prints {"operation": "qr", "ok": true}. There is simply no field for it.
        command = [sys.executable, '-c',
                   'import json; print(json.dumps({"operation": "qr", "ok": True}))']
        for spec in ({'argv': command},
                     {'entrypoint': 'function.PanelBackend.qr', 'argv': command},
                     {'command': command},
                     {'program': command[0], 'argv': command},
                     {'result': {'operation': 'qr', 'ok': True}},
                     {'interpreter': sys.executable, 'argv': command},
                     {'timeout': 5, 'argv': command}):
            with self.assertRaises(rb.Blocked):
                self.runner('qr', spec).prepare()

    def test_scope_operation_refuses_an_operator_command(self):
        tree = self.tree()
        caps = {'module-metadata': {'argv': [sys.executable, '-c', 'raise SystemExit(0)']}}
        result = rb.run_scope_operation('module-metadata', source=tree.source(), capabilities=caps)
        self.assertEqual(result['status'], rb.STATUS_BLOCKED)

    def test_printed_ok_json_is_never_a_business_result(self):
        # The verifiers see the real return value, never anything a process printed.
        blob = {'operation': 'qr', 'ok': True}
        self.assertIsNotNone(rb._verify_qr(blob))
        self.assertIsNotNone(rb._verify_diagnostics(blob))
        self.assertIsNotNone(rb._verify_module_metadata(self.panel, blob))
        # a path an operator points the verifier at is not a metadata result: the
        # verifier only accepts the real mapping function.PanelBackend.metadata()
        # returned, compared against the benchmark-owned panel config.
        path = _write_json(os.path.join(self.dir, 'printed.json'), blob)
        self.assertIsNotNone(rb._verify_module_metadata(self.panel, path))

    def test_wrong_business_value_is_rejected(self):
        # A result for one operation is never accepted for another.
        metadata = json.loads(Path(self.panel).read_bytes())
        self.assertIsNotNone(rb._verify_qr(metadata))           # a mapping is not an SVG payload
        self.assertIsNotNone(rb._verify_diagnostics(metadata))  # missing DNS/TCP/HTTPS checks
        import base64
        svg = base64.b64encode(b'<svg></svg>').decode('ascii')
        self.assertIsNotNone(rb._verify_diagnostics(svg))       # a string is not a diagnostics mapping
        self.assertIsNotNone(rb._verify_module_metadata(self.panel, {'operation': 'qr', 'ok': True}))

    def test_module_metadata_must_match_the_configured_metadata(self):
        # Even a "successful" mapping is refused when it is not the real config.
        runner = self.runner('module-metadata')
        prepared = runner.prepare()
        try:
            with mock.patch.object(prepared['installer'], 'prepare',
                                   return_value={'operation': 'qr', 'ok': True}):
                with self.assertRaises(rb.OperationFailed):
                    runner.invoke(prepared)
        finally:
            runner.cleanup(prepared)

    # --- the scope path enforces the same binding ------------------------------

    def test_missing_capability_is_blocked(self):
        with self.assertRaises(rb.Blocked):
            self.runner('qr', False).prepare()
        tree = self.tree()
        result = rb.run_scope_operation('qr', source=tree.source(), capabilities={})
        self.assertEqual(result['status'], rb.STATUS_BLOCKED)

    def test_real_bound_scope_operation_is_a_valid_sample(self):
        tree = self.tree()
        with mock.patch.object(rb, 'PANEL_CONFIG_PATH', self.panel):
            result = rb.run_scope_operation('module-metadata', source=tree.source(),
                                            capabilities=enabled_caps('module-metadata'))
        self.assertEqual(result['status'], rb.STATUS_OK, result)


# ------------------------------------------------------ scope timeout (P1-2) --

class ScopeTimeoutTests(BenchBase):
    def test_partial_ack_times_out_even_while_writer_is_open(self):
        # A second process bounds a regression where readline waits forever after select.
        code = (
            'import os, sys, resource_benchmark as rb\n'
            'reader, writer = os.pipe()\n'
            'sys.stdin = os.fdopen(reader)\n'
            'os.write(writer, b"AC")\n'
            'sys.exit(0 if rb._read_ack(0.05) is None else 1)\n'
        )
        python = [sys.executable] + ['-O'] * sys.flags.optimize
        proc = subprocess.run([*python, '-c', code], cwd=REPO, timeout=3, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_blocking_readline_times_out(self):
        read_end, write_end = os.pipe()
        stream = os.fdopen(read_end, 'r')
        try:
            line, failure = rb.RealScopeMeter._read_line_with_timeout(stream, 0.2)
        finally:
            os.close(write_end)
            stream.close()
        self.assertIsNone(line)
        self.assertEqual(failure, 'timeout')

    def test_measure_times_out_and_reaps_the_scope(self):
        reader, writer = os.pipe()
        with os.fdopen(reader) as stream, os.fdopen(writer, 'wb', buffering=0) as sender:
            sender.write(b'RESULT {')
            proc = mock.Mock(stdin=io.StringIO(), stdout=stream)
            proc.poll.return_value = None
            proc.kill.side_effect = sender.close
            meter = rb.RealScopeMeter(timeout=0.05, popen=mock.Mock(return_value=proc))
            with self.assertRaisesRegex(rb.Blocked, 'timeout'):
                meter.measure('login')
            proc.kill.assert_called_once()
            proc.wait.assert_called_once()
            self.assertTrue(stream.closed)

    def test_scope_argv_uses_unique_systemd_scope_units(self):
        first = rb.build_scope_argv('/usr/bin/systemd-run', 'login')
        second = rb.build_scope_argv('/usr/bin/systemd-run', 'login')
        first_unit = next(arg.split('=', 1)[1] for arg in first if arg.startswith('--unit='))
        second_unit = next(arg.split('=', 1)[1] for arg in second if arg.startswith('--unit='))
        self.assertNotEqual(first_unit, second_unit)
        self.assertIn('--scope', first)
        self.assertIn('--scope', second)
        self.assertTrue(rb.SCOPE_NAME.fullmatch(first_unit))
        self.assertTrue(rb.SCOPE_NAME.fullmatch(second_unit))

    def test_scope_state_waits_for_inactive_before_releasing(self):
        meter = rb.RealScopeMeter(popen=lambda *args, **kwargs: None)
        states = iter(({'LoadState': 'loaded', 'ActiveState': 'deactivating'},
                       {'LoadState': 'loaded', 'ActiveState': 'inactive'}))
        with mock.patch.object(meter, '_systemd_state', side_effect=lambda unit: next(states)), \
                mock.patch.object(rb.time, 'sleep'):
            meter._confirm_scope_stopped('vps-bench-' + 'a' * 32 + '.scope', timeout=1)
        self.assertEqual(list(states), [])

    def test_unknown_or_contradictory_state_is_not_shutdown_proof(self):
        meter = rb.RealScopeMeter()
        for state in ({'LoadState': 'loaded'}, {'LoadState': 'loaded', 'ActiveState': 'active'},
                      {'LoadState': 'loaded', 'ActiveState': 'reloading'},
                      {'LoadState': 'loaded', 'ActiveState': 'unknown'},
                      {'LoadState': 'not-found', 'ActiveState': 'active'},
                      {'LoadState': 'loaded', 'ActiveState': 'inactive', 'MainPID': '42'}):
            with self.subTest(state=state), mock.patch.object(meter, '_systemd_state', return_value=state):
                with self.assertRaises(rb.Blocked):
                    meter._confirm_scope_stopped('vps-bench-' + 'a' * 32 + '.scope', timeout=0)


class ScopeLifecycleTests(BenchBase):
    def setUp(self):
        super().setUp()
        self.unit = 'vps-bench-' + 'b' * 32 + '.scope'
        self.path = '/system.slice/' + self.unit
        self.tree_data = self.tree(self_path=self.path)
        self.tree_data.put('/sys/fs/cgroup' + self.path + '/cgroup.procs', str(os.getpid()))
        self.tree_data.put('/proc/%d/cgroup' % os.getpid(), '0::' + self.path + '\n')
        src = self.tree_data.source()
        self.tree_data.scope(rb.DEFAULT_SERVICE)
        self.meter = rb.RealScopeMeter(service_envelope=rb.read_envelope(src, rb.DEFAULT_SERVICE))
        with mock.patch.object(rb, 'build_fixture', _harness_fixture):
            self.result = rb.run_scope_operation('login', source=src, unit=self.unit)
        self.assertEqual(self.result['status'], rb.STATUS_OK, self.result.get('reason'))
        self.proc = mock.Mock(stdout=self.enterContext(tempfile.TemporaryFile(mode='w+')))
        self.proc.poll.return_value = None
        self.proc.wait.return_value = 0
        self.enterContext(mock.patch.object(rp, 'Source', return_value=src))
        self.enterContext(mock.patch.object(rb.secrets, 'token_hex', return_value='b' * 32))
        self.enterContext(mock.patch.object(rb.os, 'access', return_value=True))
        self.launch = self.enterContext(mock.patch.object(subprocess, 'Popen', return_value=self.proc))
        self.systemctl = self.enterContext(mock.patch.object(subprocess, 'run'))
        self.systemctl.return_value = subprocess.CompletedProcess([], 0, b'LoadState=not-found\n')

    def measure(self):
        self.proc.stdout.write(rb.encode_result(self.result))
        self.proc.stdout.seek(0)
        return self.meter.measure('login')

    def actions(self):
        return [call.args[0][:3] for call in self.systemctl.call_args_list]

    def test_ack_and_shutdown_confirmation_required_for_success(self):
        self.assertEqual(self.measure(), self.result)
        self.assertIn('--unit=' + self.unit, self.launch.call_args.args[0])
        self.proc.stdin.write.assert_called_once_with('ACK\n')
        self.proc.stdin.flush.assert_called_once()
        self.proc.wait.assert_called_once()
        self.assertEqual(self.actions(), [[rb.SYSTEMCTL, 'show', self.unit]])

    def test_bad_final_scope_is_stopped_without_ack(self):
        self.result['final_scope_envelope']['levels'][1]['events']['high'] += 1
        with self.assertRaises(rb.Blocked):
            self.measure()
        self.proc.stdin.write.assert_not_called()
        self.proc.kill.assert_called_once()
        self.assertEqual(self.actions(), [[rb.SYSTEMCTL, command, self.unit] for command in ('stop', 'show')])

    def test_kernel_evidence_rechecked_before_ack(self):
        leaf = '/sys/fs/cgroup' + self.path
        for path, data in ((leaf + '/cgroup.procs', '%d\n42' % os.getpid()),
                           ('/proc/%d/cgroup' % os.getpid(), '0::/other'),
                           (leaf + '/memory.peak', '1100000'),
                           ('/sys/fs/cgroup/system.slice/memory.events', DEFAULT_EVENTS.replace('oom 0', 'oom 1'))):
            with self.subTest(path=path):
                target = self.tree_data.root / path.lstrip('/')
                original = target.read_text()
                target.write_text(data)
                try:
                    with self.assertRaises(rb.Blocked):
                        self.meter._confirm_result(self.result, self.unit, 'login')
                finally:
                    target.write_text(original)

    def test_failed_shutdown_check_discards_result_stops_then_rechecks(self):
        self.proc.poll.return_value = 0
        self.systemctl.side_effect = [subprocess.CompletedProcess([], 1), subprocess.CompletedProcess([], 0),
                                      subprocess.CompletedProcess([], 0, b'LoadState=loaded\nActiveState=inactive\n')]
        with self.assertRaisesRegex(rb.Blocked, 'cannot inspect'):
            self.measure()
        self.assertEqual(self.actions(), [[rb.SYSTEMCTL, cmd, self.unit] for cmd in ('show', 'stop', 'show')])

    def test_stop_timeout_still_checks_remaining_scope_state(self):
        self.proc.wait.return_value = 2
        self.systemctl.side_effect = [subprocess.TimeoutExpired('stop', 15),
                                      subprocess.CompletedProcess([], 0, b'LoadState=not-found\n')]
        with self.assertRaises(rb.Blocked):
            self.measure()
        self.assertEqual(self.actions(), [[rb.SYSTEMCTL, cmd, self.unit] for cmd in ('stop', 'show')])


# ------------------------------------------- controller chain leaf/ancestor ---

class ControllerChainTests(BenchBase):
    def test_middle_ancestor_without_subtree_control_is_indeterminate(self):
        tree = Tree(self.dir).standard()
        os.remove(str(Path(self.dir) / 'sys/fs/cgroup/system.slice/cgroup.subtree_control'))
        tree.scope()
        service = rb.read_envelope(tree.source(), '/system.slice/node-panel.service')
        scope = rb.read_envelope(tree.source(), '/system.slice/run-abc.scope')
        self.assertEqual(rb.compare_environments(service, scope)['state'], rb.INDETERMINATE)

    def test_middle_ancestor_absent_subtree_is_indeterminate_directly(self):
        tree = Tree(self.dir).standard()
        os.remove(str(Path(self.dir) / 'sys/fs/cgroup/system.slice/cgroup.subtree_control'))
        service = rb.read_envelope(tree.source(), '/system.slice/node-panel.service')
        indeterminate, _reasons = rb._controller_chain(service)
        self.assertTrue(indeterminate)

    def test_leaf_without_subtree_control_is_still_equivalent(self):
        tree = self.tree()
        tree.scope()
        service = rb.read_envelope(tree.source(), '/system.slice/node-panel.service')
        scope = rb.read_envelope(tree.source(), '/system.slice/run-abc.scope')
        self.assertEqual(rb.compare_environments(service, scope)['state'], rb.EQUIVALENT)


# --------------------------------------- external local-envelope gate (P1-4) --

class ExternalLocalEnvelopeTests(BenchBase):
    def test_missing_local_envelope_is_not_verified(self):
        tree = Tree(self.dir).standard()
        envelope = rb.capture_environment(tree.source(), service_path=rb.DEFAULT_SERVICE)
        doc = make_doc(envelope)
        verdict = rb.validate_external_document(doc, None)
        self.assertFalse(verdict['verified'])
        self.assertTrue(any('equivalence' in i for i in verdict['issues']))

    def test_external_cli_reports_not_verified_without_local_environment(self):
        tree = Tree(self.dir).standard()
        envelope = rb.capture_environment(tree.source(), service_path=rb.DEFAULT_SERVICE)
        doc = make_doc(envelope)
        path = os.path.join(self.dir, 'ext.json')
        Path(path).write_text(json.dumps(doc))
        code, out, _err = run_cli(['external', '--document', path, '--root', self.dir])
        self.assertEqual(code, 2)
        self.assertFalse(json.loads(out)['verified'])


# ----------------------------------------- profile fingerprint integrity -----

class FingerprintIntegrityTests(BenchBase):
    def test_fingerprint_covers_operations(self):
        profile = complete_profile()
        profile['operations']['qr']['samples'] = [9999]
        with self.assertRaises(rb.BenchmarkError):
            rb.validate_profile(profile)

    def test_fingerprint_covers_generated_at(self):
        profile = complete_profile()
        profile['generated_at'] = '2099-01-01T00:00:00+00:00'
        with self.assertRaises(rb.BenchmarkError):
            rb.validate_profile(profile)

    def test_fingerprint_covers_environment(self):
        profile = complete_profile()
        profile['environment'] = {'injected': True}
        with self.assertRaises(rb.BenchmarkError):
            rb.validate_profile(profile)

    def test_non_hex_fingerprint_is_rejected(self):
        profile = complete_profile()
        profile['fingerprint'] = 'not-a-real-digest'
        with self.assertRaises(rb.BenchmarkError):
            rb.validate_profile(profile)

    def test_loads_profile_validates_fully(self):
        raw = rb.dumps_profile(complete_profile())
        tampered = json.loads(raw)
        tampered['profiles']['qr'] = 1
        with self.assertRaises(rb.BenchmarkError):
            rb.loads_profile(json.dumps(tampered).encode())


# ------------------------------------------------ feasibility gate (P0-2) -----

class FeasibilityGateTests(BenchBase):
    def _operations(self):
        return dict((op, {'status': rb.STATUS_OK, 'samples': [4096] * rb.N_MIN}) for op in rb.ALL_OPS)

    def _profiles(self):
        return dict((op, 4096) for op in rb.ALL_OPS)

    def test_infeasible_profile_is_downgraded_to_incomplete(self):
        profile = rb.build_profile(self._operations(), _constants(), self._profiles(),
                                   1024, 5000, None, rb.EQUIVALENT)
        self.assertEqual(profile['status'], rb.STATUS_INCOMPLETE)
        self.assertTrue(any('feasibility' in r for r in profile['issues']))

    def test_feasible_summary_without_evidence_is_incomplete(self):
        profile = rb.build_profile(self._operations(), _constants(), self._profiles(),
                                   1024, 50000000, None, rb.EQUIVALENT)
        self.assertEqual(profile['status'], rb.STATUS_INCOMPLETE)

    def test_complete_profile_never_adds_a_normal_lane(self):
        profile = rb.build_profile(self._operations(), _constants(), self._profiles(),
                                   1024, 50000000, None, rb.EQUIVALENT)
        self.assertNotIn('normal', profile['profiles'])

    def test_validate_rejects_infeasible_complete(self):
        profile = complete_profile()
        profile['available_floor'] = 100
        profile['fingerprint'] = rb.profile_fingerprint(profile)
        with self.assertRaises(rb.BenchmarkError):
            rb.validate_profile(profile)


# ------------------------------------------- formal sample count (P0-6) ------

class FormalSampleCountTests(BenchBase):
    """A formal (complete) profile needs at least N_MIN valid samples per op."""

    def complete(self, samples):
        return complete_profile(samples=samples)

    def test_fewer_than_min_samples_is_rejected(self):
        for count in (1, 2, 4):
            with self.assertRaises(rb.BenchmarkError):
                rb.validate_profile(self.complete([4096] * count))

    def test_min_and_more_samples_are_accepted(self):
        rb.validate_profile(self.complete([4096] * rb.N_MIN))
        rb.validate_profile(self.complete([4096] * (rb.N_MIN + 3)))
        rb.validate_profile(self.complete([0] * rb.N_MIN))

    def test_invalid_sample_values_are_rejected(self):
        for bad in (True, False, -1, 1.5, '10', None):
            with self.assertRaises(rb.BenchmarkError):
                rb.validate_profile(self.complete([4096] * rb.N_MIN + [bad]))

    def test_load_entry_point_rejects_a_single_sample_profile(self):
        raw = rb.dumps_profile(self.complete([4096]))
        with self.assertRaises(rb.BenchmarkError):
            rb.loads_profile(raw)

    def test_load_entry_point_rejects_an_invalid_sample_value(self):
        raw = rb.dumps_profile(self.complete([4096] * rb.N_MIN + [True]))
        with self.assertRaises(rb.BenchmarkError):
            rb.loads_profile(raw)

    def test_write_entry_point_cannot_bypass_the_sample_minimum(self):
        writer = rb.ProfileWriter(os.path.join(self.dir, 'resource-profile.json'))
        raw = rb.dumps_profile(self.complete([4096]))
        result = writer.install(raw, confirmed=True)
        self.assertEqual(result['state'], rb.ABORTED)
        self.assertFalse(os.path.exists(writer.path))

    def test_build_profile_downgrades_too_few_samples_to_incomplete(self):
        operations = dict((op, {'status': rb.STATUS_OK, 'samples': [4096]}) for op in rb.ALL_OPS)
        profiles = dict((op, 4096) for op in rb.ALL_OPS)
        profile = rb.build_profile(operations, _constants(), profiles, 1024, 50000000, None, rb.EQUIVALENT)
        self.assertEqual(profile['status'], rb.STATUS_INCOMPLETE)
        self.assertTrue(any('valid samples' in issue for issue in profile['issues']))

    def test_incomplete_cannot_masquerade_as_complete(self):
        profile = self.complete([4096])
        profile['status'] = rb.STATUS_INCOMPLETE
        profile['fingerprint'] = rb.profile_fingerprint(profile)
        rb.validate_profile(profile)  # an incomplete candidate with one sample is legal
        profile['status'] = rb.STATUS_COMPLETE
        profile['fingerprint'] = rb.profile_fingerprint(profile)
        with self.assertRaises(rb.BenchmarkError):
            rb.validate_profile(profile)


# ------------------------------------------------- candidate path safety -----

class CandidatePathTests(BenchBase):
    def writer(self):
        return rb.ProfileWriter(os.path.join(self.dir, 'resource-profile.json'))

    def test_default_candidate_is_distinct(self):
        writer = self.writer()
        self.assertIsNone(writer.candidate_conflict(writer.candidate_path()))

    def test_candidate_on_formal_is_rejected(self):
        writer = self.writer()
        self.assertIsNotNone(writer.candidate_conflict(writer.path))

    def test_candidate_on_backup_is_rejected(self):
        writer = self.writer()
        self.assertIsNotNone(writer.candidate_conflict(writer.backup_path))

    def test_candidate_alias_is_rejected(self):
        writer = self.writer()
        alias = os.path.join(self.dir, '.', 'resource-profile.json')
        self.assertIsNotNone(writer.candidate_conflict(alias))

    def test_candidate_symlink_to_formal_is_rejected(self):
        writer = self.writer()
        Path(writer.path).write_bytes(rb.dumps_profile(complete_profile()))
        link = os.path.join(self.dir, 'sneaky.json')
        os.symlink(writer.path, link)
        self.assertIsNotNone(writer.candidate_conflict(link))

    def test_benchmark_cli_refuses_candidate_on_formal(self):
        formal = os.path.join(self.dir, 'resource-profile.json')
        code, _out, _err = run_cli(['benchmark', '--profile', formal, '--candidate', formal,
                                    '--root', self.dir])
        self.assertEqual(code, 1)
        self.assertFalse(os.path.exists(formal))

    def test_benchmark_cli_refuses_candidate_on_backup(self):
        formal = os.path.join(self.dir, 'resource-profile.json')
        code, _out, _err = run_cli(['benchmark', '--profile', formal,
                                    '--candidate', formal + '.bak', '--root', self.dir])
        self.assertEqual(code, 1)
        self.assertFalse(os.path.exists(formal + '.bak'))


# ------------------------------ commit-uncertain write-ahead log (P0-4) ------

def _interrupt_profile_install(path, stage):
    """Child process only: exit inside a real install, without unwinding the writer."""
    writer = rb.ProfileWriter(path)
    candidate = Path(writer.candidate_path()).read_bytes()
    replace = os.replace
    stop_at = {'guard': writer.guard_path, 'backup': writer.backup_path, 'formal': writer.path}.get(stage)

    def interrupt_rename(src, dst):
        replace(src, dst)
        if dst == stop_at:
            os._exit(17)  # rename visible, before the directory fsync

    if stage == 'journal':
        # The backup is the first write after WAL sync and read-back.
        writer._write_file = lambda *args: os._exit(17)
    with mock.patch.object(rb, 'capture_environment', return_value=synthetic_env()), \
            mock.patch.object(rb.os, 'replace', side_effect=interrupt_rename):
        result = writer.install(candidate, force=True, confirmed=True)
    raise RuntimeError('interruption point not reached: ' + str(result['reasons']))


class CommitRecoveryTests(WriterBase):
    """The write-ahead journal must be durable before the formal file changes.

    Crash-safety, not visibility, is the bar: the journal is written, file
    fsynced and directory fsynced before a single byte of the formal profile
    changes, and only a *durably cleared* journal releases the block. Every
    failure below is fail-closed and survives the process.
    """

    def writer(self):
        return rb.ProfileWriter(os.path.join(self.dir, 'resource-profile.json'))

    def complete(self, reserve=1024):
        return rb.dumps_profile(complete_profile(reserve=reserve))

    # --- the journal is durable before the formal change ----------------------

    def test_journal_write_is_durable_and_carries_the_transaction(self):
        writer = self.writer()
        payload = writer._journal_payload('commit in progress', transaction='deadbeef' * 8)
        persisted, detail = writer._persist_journal(payload, exclusive=True)
        self.assertTrue(persisted, detail)
        doc = json.loads(Path(writer.journal_path).read_bytes())
        self.assertEqual(doc['transaction'], 'deadbeef' * 8)
        self.assertIn('formal', doc)
        self.assertIn('backup', doc)
        # A second exclusive persist refuses: the transaction is unfinished.
        again, reason = writer._persist_journal(payload, exclusive=True)
        self.assertFalse(again)
        self.assertIn('already exists', reason)
        self.assertTrue(writer.recheck()['released'])
        self.assertFalse(os.path.exists(writer.journal_path))

    def test_journal_creation_failure_stops_before_the_formal_change(self):
        writer = self.writer()
        with mock.patch.object(rb.os, 'open', side_effect=_fail_open_for(writer.journal_temp_path)):
            result = writer.install(self.complete(), confirmed=True)
        self.assertEqual(result['state'], rb.COMMIT_UNCERTAIN)
        self.assertEqual(self.writer()._journal_status(), 'missing journal')
        self.assertFalse(os.path.exists(writer.path))

    def test_guard_file_fsync_failure_stops_before_the_formal_change(self):
        writer = self.writer()
        with mock.patch.object(rb, '_fsync_fd', side_effect=OSError('fsync failed')):
            result = writer.install(self.complete(), confirmed=True)
        self.assertEqual(result['state'], rb.ABORTED)
        self.assertFalse(os.path.exists(writer.path))
        self.assertIn('journal', result['reasons'][0])

    def test_journal_directory_fsync_failure_stops_before_the_formal_change(self):
        writer = self.writer()
        with mock.patch.object(rb, '_fsync_dir', side_effect=OSError('fsync failed')):
            result = writer.install(self.complete(), confirmed=True)
        self.assertEqual(result['state'], rb.COMMIT_UNCERTAIN)
        self.assertFalse(os.path.exists(writer.path))
        self.assertTrue(writer.uncertain)  # clearing the journal is not proven either

    def test_guard_write_failure_stops_before_any_marker_or_formal(self):
        writer = self.writer()
        with mock.patch.object(rb.os, 'write', side_effect=OSError('write refused')):
            result = writer.install(self.complete(), confirmed=True)
        self.assertEqual(result['state'], rb.ABORTED)
        self.assertFalse(os.path.exists(writer.path))
        self.assertFalse(os.path.exists(writer.journal_path))
        self.assertFalse(os.path.exists(writer.guard_path))

    def test_journal_write_and_fsync_failures_keep_the_guard(self):
        for operation in ('write', 'fsync'):
            with self.subTest(operation=operation):
                writer = rb.ProfileWriter(os.path.join(self.dir, operation + '.json'))
                real = getattr(os, operation)

                def fail_journal(fd, *args):
                    if os.path.exists(writer.journal_temp_path):
                        self.assertTrue(os.path.samestat(os.stat(writer.journal_temp_path), os.fstat(fd)))
                        raise OSError('journal ' + operation + ' refused')
                    return real(fd, *args)

                with mock.patch.object(rb.os, operation, side_effect=fail_journal):
                    result = writer.install(self.complete(), confirmed=True)
                self.assertEqual(result['state'], rb.COMMIT_UNCERTAIN)
                self.assertIn('journal ' + operation + ' refused', result['reasons'][0])
                self.assertFalse(os.path.exists(writer.path))
                self.assertFalse(os.path.exists(writer.journal_temp_path))
                state = rb.ProfileWriter(writer.path).recheck()
                self.assertEqual(state['marker'], 'missing journal')
                self.assertTrue(state['uncertain'])
                self.assertFalse(state['released'])

    def test_journal_replace_failure_is_uncertain_and_formal_untouched(self):
        writer = self.writer()
        old = self.complete()
        Path(writer.path).write_bytes(old)
        with mock.patch.object(rb.os, 'replace', side_effect=_fail_replace_for(writer.journal_path)):
            result = writer.install(self.complete(), force=True, confirmed=True)
        self.assertEqual(result['state'], rb.COMMIT_UNCERTAIN)
        self.assertEqual(Path(writer.path).read_bytes(), old)
        self.assertFalse(os.path.exists(writer.backup_path))
        self.assertEqual(self.writer()._journal_status(), 'missing journal')

    def test_formal_write_failure_clears_a_known_old_transaction(self):
        writer = self.writer()
        raw = self.complete()
        with mock.patch.object(rb.os, 'fdopen') as opened:
            handle = opened.return_value.__enter__.return_value
            handle.write.side_effect = OSError('formal write refused')
            result = writer.install(raw, confirmed=True)
        handle.write.assert_called_once_with(raw)
        self.assertEqual(result['state'], rb.ABORTED)
        self.assertEqual(os.listdir(self.dir), [])

    def test_formal_file_fsync_failure_aborts_before_rename(self):
        writer = self.writer()
        raw = self.complete()
        fsync = os.fsync

        def fail_formal(fd):
            if stat.S_ISREG(os.fstat(fd).st_mode) and os.path.exists(writer.journal_path):
                self.assertEqual(os.fstat(fd).st_size, len(raw))
                self.assertEqual(writer._journal_status(), 'ok')
                raise OSError('formal file fsync refused')
            return fsync(fd)

        with mock.patch.object(rb.os, 'fsync', side_effect=fail_formal):
            result = writer.install(raw, confirmed=True)
        self.assertEqual(result['state'], rb.ABORTED)
        self.assertIn('formal write failed', result['reasons'][0])
        self.assertEqual(os.listdir(self.dir), [])

    # --- a formal replace that cannot be proven enters COMMIT_UNCERTAIN --------

    def test_formal_replace_failure_aborts_and_clears_the_journal(self):
        writer = self.writer()
        old = self.complete()
        Path(writer.path).write_bytes(old)
        with mock.patch.object(rb.os, 'replace', side_effect=_fail_replace_for(writer.path)):
            result = writer.install(self.complete(), force=True, confirmed=True)
        self.assertEqual(result['state'], rb.ABORTED)
        self.assertIn('formal write failed', result['reasons'][0])
        self.assertEqual(Path(writer.path).read_bytes(), old)
        self.assertEqual(Path(writer.backup_path).read_bytes(), old)
        self.assertFalse(self.writer().uncertain)

    def test_formal_directory_fsync_failure_is_commit_uncertain(self):
        writer = self.writer()
        raw = self.complete()
        with mock.patch.object(rb, '_fsync_dir', side_effect=_fail_fsync_dir_on(2)):
            result = writer.install(raw, confirmed=True)
        self.assertEqual(result['state'], rb.COMMIT_UNCERTAIN)
        self.assertEqual(Path(writer.path).read_bytes(), raw)
        self.assertTrue(os.path.exists(writer.journal_path))
        self.assertTrue(writer.uncertain)

    def test_journal_that_cannot_be_cleared_is_commit_uncertain(self):
        writer = self.writer()
        with mock.patch.object(rb.os, 'unlink', side_effect=_fail_unlink_for(rb.UNCERTAIN_SUFFIX)):
            result = writer.install(self.complete(), confirmed=True)
        self.assertEqual(result['state'], rb.COMMIT_UNCERTAIN)
        self.assertTrue(os.path.exists(writer.path))  # the durable formal profile exists
        self.assertTrue(writer.uncertain)

    # --- journal safety: symlink, type and content ----------------------------

    def test_journal_symlink_keeps_the_block(self):
        writer = self.writer()
        target = os.path.join(self.dir, 'elsewhere.json')
        Path(target).write_bytes(b'{}')
        os.symlink(target, writer.journal_path)
        blocked = writer.install(self.complete(), force=True, confirmed=True)
        self.assertEqual(blocked['state'], rb.COMMIT_UNCERTAIN)
        state = writer.recheck()
        self.assertEqual(state['marker'], 'symbolic link')
        self.assertFalse(state['released'])
        self.assertEqual(Path(target).read_bytes(), b'{}')  # the link target is untouched

    def test_journal_persist_refuses_a_symlink(self):
        writer = self.writer()
        target = os.path.join(self.dir, 'elsewhere.json')
        Path(target).write_bytes(b'keep')
        os.symlink(target, writer.journal_path)
        persisted, _detail = writer._persist_journal(writer._journal_payload('x'), exclusive=False)
        self.assertFalse(persisted)
        self.assertEqual(Path(target).read_bytes(), b'keep')

    def test_non_regular_journal_keeps_the_block(self):
        writer = self.writer()
        os.mkdir(writer.journal_path)
        blocked = writer.install(self.complete(), confirmed=True)
        self.assertEqual(blocked['state'], rb.COMMIT_UNCERTAIN)
        state = writer.recheck()
        self.assertEqual(state['marker'], 'not a regular file')
        self.assertFalse(state['released'])

    def test_corrupt_journal_keeps_the_block(self):
        writer = self.writer()
        Path(writer.journal_path).write_bytes(b'{not json')
        blocked = writer.install(self.complete(), force=True, confirmed=True)
        self.assertEqual(blocked['state'], rb.COMMIT_UNCERTAIN)
        state = writer.recheck()
        self.assertEqual(state['marker'], 'corrupt')
        self.assertFalse(state['released'])
        self.assertTrue(os.path.exists(writer.journal_path))

    def test_missing_journal_with_a_guard_keeps_the_block(self):
        writer = self.writer()
        raw = self.complete()
        payload = writer._journal_payload('commit in progress', transaction=rb._sha256(raw))
        persisted, detail = writer._persist_journal(payload, exclusive=True)
        self.assertTrue(persisted, detail)
        os.unlink(writer.journal_path)
        recovered = self.writer().recheck()
        self.assertEqual(recovered['marker'], 'missing journal')
        self.assertFalse(recovered['released'])
        self.assertTrue(recovered['uncertain'])

    def test_corrupt_formal_keeps_a_valid_journal_blocked(self):
        writer = self.writer()
        candidate = self.complete()
        payload = writer._journal_payload('commit in progress', transaction=rb._sha256(candidate))
        persisted, detail = writer._persist_journal(payload, exclusive=True)
        self.assertTrue(persisted, detail)
        Path(writer.path).write_bytes(b'corrupt formal')
        state = writer.recheck()
        self.assertFalse(state['formal_valid'])
        self.assertFalse(state['released'])
        self.assertTrue(state['uncertain'])

    def test_corrupt_backup_keeps_a_valid_journal_blocked(self):
        writer = self.writer()
        old = self.complete()
        Path(writer.path).write_bytes(old)
        candidate = rb.dumps_profile(complete_profile(reserve=2048))
        payload = writer._journal_payload('commit in progress', transaction=rb._sha256(candidate),
                                          old_formal=old)
        persisted, detail = writer._persist_journal(payload, exclusive=True)
        self.assertTrue(persisted, detail)
        Path(writer.backup_path).write_bytes(b'corrupt backup')
        state = writer.recheck()
        self.assertFalse(state['backup_valid'])
        self.assertFalse(state['released'])
        self.assertTrue(state['uncertain'])

    def test_untrusted_formal_and_backup_cannot_release_recovery(self):
        writer = self.writer()
        candidate = self.complete()
        payload = writer._journal_payload('commit in progress', transaction=rb._sha256(candidate))
        persisted, detail = writer._persist_journal(payload, exclusive=True)
        self.assertTrue(persisted, detail)
        target = os.path.join(self.dir, 'outside')
        Path(target).write_bytes(b'outside')
        os.symlink(target, writer.path)
        os.symlink(target, writer.backup_path)
        state = writer.recheck()
        self.assertFalse(state['released'])
        self.assertTrue(state['uncertain'])

    def test_external_formal_change_does_not_match_the_transaction(self):
        writer = self.writer()
        candidate = self.complete()
        payload = writer._journal_payload('commit in progress', transaction=rb._sha256(candidate))
        persisted, detail = writer._persist_journal(payload, exclusive=True)
        self.assertTrue(persisted, detail)
        Path(writer.path).write_bytes(rb.dumps_profile(complete_profile(reserve=2048)))
        state = writer.recheck()
        self.assertTrue(state['formal_valid'])
        self.assertFalse(state['released'])
        self.assertTrue(state['uncertain'])

    def test_external_change_during_temp_file_fsync_is_not_overwritten(self):
        old, external = self.complete(2048), self.complete(4096)
        fsync = os.fsync
        for target in ('backup_path', 'path'):
            with self.subTest(target=target):
                writer = rb.ProfileWriter(os.path.join(self.dir, target + '.json'))
                if target == 'backup_path':
                    Path(writer.path).write_bytes(old)
                changed = Path(getattr(writer, target))

                def sync_then_change(fd):
                    fsync(fd)
                    # First staged data file after the WAL, just before rename.
                    if (stat.S_ISREG(os.fstat(fd).st_mode) and os.path.exists(writer.journal_path)
                            and not changed.exists()):
                        changed.write_bytes(external)

                with mock.patch.object(rb.os, 'fsync', side_effect=sync_then_change):
                    result = writer.install(self.complete(), force=True, confirmed=True)
                self.assertEqual(result['state'], rb.COMMIT_UNCERTAIN)
                self.assertEqual(changed.read_bytes(), external)
                self.assertFalse(rb.ProfileWriter(writer.path).recheck()['released'])
                if target == 'backup_path':
                    self.assertEqual(Path(writer.path).read_bytes(), old)

    def test_failed_replace_with_external_change_retains_the_transaction(self):
        external = self.complete(4096)
        replace = os.replace
        for target in ('backup_path', 'path'):
            with self.subTest(target=target):
                writer = rb.ProfileWriter(os.path.join(self.dir, target + '.json'))
                Path(writer.path).write_bytes(self.complete(2048))
                changed = getattr(writer, target)

                def fail_replace(src, dst):
                    if dst == changed:
                        Path(changed).write_bytes(external)
                        raise OSError('replace failed after external change')
                    return replace(src, dst)

                with mock.patch.object(rb.os, 'replace', side_effect=fail_replace):
                    result = writer.install(self.complete(), force=True, confirmed=True)
                self.assertEqual(result['state'], rb.COMMIT_UNCERTAIN)
                fresh = rb.ProfileWriter(writer.path)
                state = fresh.recheck()
                self.assertEqual(state['marker'], 'ok')
                self.assertTrue(state['pair_valid'])
                self.assertFalse(state['released'])
                blocked = fresh.install(self.complete(), force=True, confirmed=True)
                self.assertEqual(blocked['state'], rb.COMMIT_UNCERTAIN)
                self.assertEqual(Path(changed).read_bytes(), external)

    def test_recheck_detects_backup_change_during_directory_fsync(self):
        writer = self.writer()
        old, candidate, external = self.complete(2048), self.complete(), self.complete(4096)
        Path(writer.path).write_bytes(candidate)
        Path(writer.backup_path).write_bytes(old)
        intent = writer._journal_payload('commit in progress', rb._sha256(candidate), old)
        persisted, detail = writer._persist_journal(intent, exclusive=True)
        self.assertTrue(persisted, detail)
        fsync = rb._fsync_dir

        def sync_then_change(directory):
            fsync(directory)
            Path(writer.backup_path).write_bytes(external)

        with mock.patch.object(rb, '_fsync_dir', side_effect=sync_then_change):
            state = writer.recheck()
        self.assertFalse(state['released'])
        self.assertTrue(state['uncertain'])
        self.assertNotIn('outcome', state)
        self.assertEqual(Path(writer.backup_path).read_bytes(), external)
        self.assertFalse(self.writer().recheck()['released'])

    def test_unreadable_journal_is_fail_closed(self):
        writer = self.writer()
        Path(writer.journal_path).write_bytes(b'{}')
        with mock.patch.object(rb.os, 'lstat', side_effect=OSError('io error')):
            self.assertTrue(writer._journal_present())
            status = writer._journal_status()
            state = writer.recheck()
        self.assertNotEqual(status, 'ok')
        self.assertFalse(state['released'])

    # --- cross-process recovery -----------------------------------------------

    def run_child(self, *args, expected=0):
        python = [sys.executable] + ['-O'] * sys.flags.optimize
        proc = subprocess.run(python + list(args), cwd=REPO, capture_output=True,
                              text=True, timeout=20)
        self.assertEqual(proc.returncode, expected, proc.stderr or proc.stdout[:500])
        return json.loads(proc.stdout) if proc.stdout else None

    def test_interrupted_install_and_recovery_in_independent_processes(self):
        old, backup, candidate = self.complete(2048), self.complete(4096), self.complete()
        interrupt = ('import sys; from tests.test_resource_benchmark import _interrupt_profile_install; '
                     '_interrupt_profile_install(*sys.argv[1:])')
        for stage, outcome, formal_bytes, backup_bytes in (
                ('guard', None, old, backup),
                ('journal', rb.ABORTED, old, backup),
                ('backup', rb.ABORTED, old, old),
                ('formal', rb.COMMITTED, candidate, old)):
            with self.subTest(stage=stage):
                writer = rb.ProfileWriter(os.path.join(self.dir, stage + '.json'))
                formal, saved = Path(writer.path), Path(writer.backup_path)
                guard, journal = Path(writer.guard_path), Path(writer.journal_path)
                formal.write_bytes(old)
                saved.write_bytes(backup)
                Path(writer.candidate_path()).write_bytes(candidate)
                self.run_child('-c', interrupt, writer.path, stage, expected=17)
                self.assertEqual((formal.read_bytes(), saved.read_bytes()), (formal_bytes, backup_bytes))
                self.assertTrue(guard.exists())
                self.assertEqual(journal.exists(), outcome is not None)

                # No environment mocks in any subsequent process. The gate must
                # reject --force before it even attempts live environment checks.
                blocked = self.run_child('-m', 'resource_benchmark', 'install', '--profile', writer.path,
                                         '--candidate', writer.candidate_path(), '--force', '--yes', expected=2)
                self.assertEqual(blocked['state'], rb.COMMIT_UNCERTAIN)
                recheck = ('-m', 'resource_benchmark', 'recheck', '--profile', writer.path)
                if outcome is None:
                    state = self.run_child(*recheck, expected=2)
                    self.assertEqual(state['marker'], 'missing journal')
                    self.assertFalse(state['released'])
                    self.assertTrue(state['uncertain'])
                    self.assertTrue(guard.exists())
                else:
                    state = self.run_child(*recheck)
                    self.assertEqual(state['outcome'], outcome)
                    self.assertTrue(state['released'])
                    self.assertFalse(state['uncertain'])
                    self.assertFalse(guard.exists())
                    self.assertFalse(journal.exists())
                    again = self.run_child(*recheck)
                    self.assertFalse(again['released'])
                    self.assertFalse(again['uncertain'])
                    self.assertEqual(again['marker'], 'absent')
                self.assertEqual((formal.read_bytes(), saved.read_bytes()), (formal_bytes, backup_bytes))

    def test_uncertain_state_survives_writer_recreation(self):
        first = self.writer()
        with mock.patch.object(rb, '_fsync_dir', side_effect=_fail_fsync_dir_on(2)):
            result = first.install(self.complete(), confirmed=True)
        self.assertEqual(result['state'], rb.COMMIT_UNCERTAIN)
        self.assertTrue(os.path.exists(first.journal_path))
        del first
        second = self.writer()
        self.assertTrue(second.uncertain)
        blocked = second.install(self.complete(), force=True, confirmed=True)
        self.assertEqual(blocked['state'], rb.COMMIT_UNCERTAIN)
        state = second.recheck()
        self.assertTrue(state['formal_valid'])
        self.assertTrue(state['released'])
        self.assertFalse(os.path.exists(second.journal_path))
        committed = second.install(self.complete(), force=True, confirmed=True)
        self.assertEqual(committed['state'], rb.COMMITTED)

    def test_recovery_runs_in_a_fresh_process(self):
        writer = self.writer()
        raw = self.complete()
        Path(writer.path).write_bytes(raw)
        payload = writer._journal_payload('commit in progress', transaction=rb._sha256(raw))
        persisted, detail = writer._persist_journal(payload, exclusive=True)
        self.assertTrue(persisted, detail)
        state = self.run_child('-m', 'resource_benchmark', 'recheck', '--profile', writer.path)
        self.assertTrue(state['released'])
        self.assertFalse(state['uncertain'])
        self.assertFalse(os.path.exists(writer.journal_path))

    def test_process_exit_after_journal_persistence_remains_uncertain(self):
        writer = self.writer()
        code = (
            'import os, sys; from resource_benchmark import ProfileWriter; '
            'w = ProfileWriter(sys.argv[1]); '
            "p = w._journal_payload('commit in progress', transaction='" + 'a' * 64 + "'); "
            'ok, _ = w._persist_journal(p, exclusive=True); os._exit(17 if ok else 18)'
        )
        self.run_child('-c', code, writer.path, expected=17)
        state = self.run_child('-m', 'resource_benchmark', 'recheck', '--profile', writer.path)
        self.assertEqual(state['marker'], 'ok')
        self.assertTrue(state['released'])
        self.assertEqual(state.get('outcome'), rb.ABORTED)
        self.assertFalse(state['uncertain'])

    def test_recovery_is_idempotent_after_durable_release(self):
        writer = self.writer()
        raw = self.complete()
        Path(writer.path).write_bytes(raw)
        payload = writer._journal_payload('commit in progress', transaction=rb._sha256(raw))
        persisted, detail = writer._persist_journal(payload, exclusive=True)
        self.assertTrue(persisted, detail)
        first = writer.recheck()
        second = writer.recheck()
        self.assertTrue(first['released'])
        self.assertFalse(second['released'])
        self.assertFalse(second['uncertain'])
        self.assertTrue(second['formal_valid'])

    def test_force_does_not_bypass_recovery(self):
        first = self.writer()
        with mock.patch.object(rb, '_fsync_dir', side_effect=_fail_fsync_dir_on(2)):
            first.install(self.complete(), confirmed=True)
        second = self.writer()
        blocked = second.install(self.complete(), force=True, confirmed=True)
        self.assertEqual(blocked['state'], rb.COMMIT_UNCERTAIN)

    def test_recheck_keeps_the_block_when_state_is_unconfirmable(self):
        writer = self.writer()
        writer.mark_uncertain('simulated crash before any durable state')
        self.assertEqual(writer._journal_status(), 'ok')
        state = writer.recheck()
        self.assertFalse(state['recoverable'])
        self.assertFalse(state['released'])
        self.assertTrue(state['uncertain'])
        self.assertTrue(os.path.exists(writer.journal_path))

    def test_mark_uncertain_journal_failure_is_fail_closed(self):
        writer = self.writer()
        with mock.patch.object(rb.os, 'open', side_effect=_fail_open_for(writer.journal_temp_path)):
            result = writer.mark_uncertain('journal could not be created')
        self.assertEqual(result['state'], rb.COMMIT_UNCERTAIN)
        self.assertFalse(result['marker_persisted'])
        self.assertTrue(writer.uncertain)
        blocked = writer.install(self.complete(), force=True, confirmed=True)
        self.assertEqual(blocked['state'], rb.COMMIT_UNCERTAIN)

    def test_mark_uncertain_journal_fsync_failure_is_fail_closed(self):
        writer = self.writer()
        with mock.patch.object(rb, '_fsync_fd', side_effect=OSError('fsync failed')):
            result = writer.mark_uncertain('journal fsync failed')
        self.assertEqual(result['state'], rb.COMMIT_UNCERTAIN)
        self.assertFalse(result['marker_persisted'])
        self.assertTrue(writer.uncertain)


# ------------------------------------------ protected-file safety (P1-6) ------

class ProtectedFileSafetyTests(WriterBase):
    def writer(self, name='resource-profile.json'):
        return rb.ProfileWriter(os.path.join(self.dir, name))

    def test_new_formal_is_created_with_strict_permissions(self):
        writer = self.writer()
        writer.install(rb.dumps_profile(complete_profile()), confirmed=True)
        self.assertEqual(os.stat(writer.path).st_mode & 0o777, 0o600)

    def test_read_refuses_to_follow_a_symlink(self):
        target = os.path.join(self.dir, 'real.json')
        Path(target).write_bytes(rb.dumps_profile(complete_profile()))
        link = os.path.join(self.dir, 'link.json')
        os.symlink(target, link)
        raw, reason = rb.ProfileWriter._read_file(link)
        self.assertIsNone(raw)
        self.assertIn('symbolic', reason)

    def test_install_aborts_on_a_symlinked_formal(self):
        target = os.path.join(self.dir, 'real.json')
        keep = rb.dumps_profile(complete_profile(reserve=2048))
        Path(target).write_bytes(keep)
        writer = self.writer()
        os.symlink(target, writer.path)
        result = writer.install(rb.dumps_profile(complete_profile()), force=True, confirmed=True)
        self.assertEqual(result['state'], rb.ABORTED)
        with open(target, 'rb') as handle:
            self.assertEqual(handle.read(), keep)

    def test_install_aborts_on_a_symlinked_backup(self):
        writer = self.writer()
        writer.install(rb.dumps_profile(complete_profile(reserve=1024)), confirmed=True)
        os.symlink(os.path.join(self.dir, 'elsewhere.json'), writer.backup_path)
        result = writer.install(rb.dumps_profile(complete_profile(reserve=2048)), force=True, confirmed=True)
        self.assertEqual(result['state'], rb.ABORTED)

    def test_world_writable_parent_directory_is_rejected(self):
        unsafe = os.path.join(self.dir, 'open')
        os.mkdir(unsafe)
        os.chmod(unsafe, 0o777)
        writer = rb.ProfileWriter(os.path.join(unsafe, 'resource-profile.json'))
        result = writer.install(rb.dumps_profile(complete_profile()), confirmed=True)
        self.assertEqual(result['state'], rb.ABORTED)

    def test_invalid_formal_is_not_reused_as_backup(self):
        writer = self.writer()
        Path(writer.path).write_bytes(b'not a profile')
        result = writer.install(rb.dumps_profile(complete_profile()), confirmed=True)
        self.assertEqual(result['state'], rb.ABORTED)
        self.assertEqual(Path(writer.path).read_bytes(), b'not a profile')
        self.assertFalse(os.path.exists(writer.backup_path))

    def test_recheck_treats_an_invalid_formal_as_invalid(self):
        writer = self.writer()
        Path(writer.path).write_bytes(b'not a profile')
        state = writer.recheck()
        self.assertFalse(state['formal_valid'])
        self.assertFalse(state['backup_valid'])

    # --- descriptor-level (TOCTOU) verification -----------------------------

    def test_read_detects_a_descriptor_that_is_not_the_named_file(self):
        target = os.path.join(self.dir, 'f.json')
        Path(target).write_bytes(b'{}')
        real_fstat = os.fstat

        def fake_fstat(fd):
            return _mutate_stat(real_fstat(fd), ino=real_fstat(fd).st_ino + 1)

        with mock.patch.object(rb.os, 'fstat', side_effect=fake_fstat):
            raw, reason = rb.ProfileWriter._read_file(target)
        self.assertIsNone(raw)
        self.assertIn('changed during open', reason)

    def test_read_detects_a_replacement_after_open(self):
        target = os.path.join(self.dir, 'f.json')
        Path(target).write_bytes(b'{}')
        real_lstat = os.lstat
        calls = itertools.count()

        def fake_lstat(path, *args, **kwargs):
            st = real_lstat(path, *args, **kwargs)
            if os.fspath(path) == target and next(calls) >= 1:
                return _mutate_stat(st, ino=st.st_ino + 7)
            return st

        with mock.patch.object(rb.os, 'lstat', side_effect=fake_lstat):
            raw, reason = rb.ProfileWriter._read_file(target)
        self.assertIsNone(raw)
        self.assertIn('changed during read', reason)

    def test_read_rejects_a_non_regular_file(self):
        target = os.path.join(self.dir, 'adir')
        os.mkdir(target)
        raw, reason = rb.ProfileWriter._read_file(target)
        self.assertIsNone(raw)
        self.assertIn('not a regular file', reason)

    def test_read_rejects_a_group_or_world_writable_file(self):
        target = os.path.join(self.dir, 'f.json')
        Path(target).write_bytes(b'{}')
        os.chmod(target, 0o666)
        raw, reason = rb.ProfileWriter._read_file(target)
        self.assertIsNone(raw)
        self.assertIn('writable', reason)

    def test_read_rejects_an_untrusted_file_owner(self):
        target = os.path.join(self.dir, 'f.json')
        Path(target).write_bytes(b'{}')
        real_fstat = os.fstat

        def fake_fstat(fd):
            return _mutate_stat(real_fstat(fd), uid=424242)

        with mock.patch.object(rb.os, 'fstat', side_effect=fake_fstat):
            raw, reason = rb.ProfileWriter._read_file(target)
        self.assertIsNone(raw)
        self.assertIn('uid', reason)

    def test_read_rejects_an_untrusted_parent_directory_owner(self):
        target_dir = os.path.abspath(self.dir)
        real_stat = os.stat

        def fake_stat(path, *args, **kwargs):
            st = real_stat(path, *args, **kwargs)
            if os.fspath(path) == target_dir:
                return _mutate_stat(st, uid=424242)
            return st

        with mock.patch.object(rb.os, 'stat', side_effect=fake_stat):
            raw, reason = rb.ProfileWriter._read_file(os.path.join(self.dir, 'p.json'))
        self.assertIsNone(raw)
        self.assertIn('owned by uid', reason)

    def test_group_writable_parent_directory_is_rejected(self):
        unsafe = os.path.join(self.dir, 'grp')
        os.mkdir(unsafe)
        os.chmod(unsafe, 0o770)
        raw, reason = rb.ProfileWriter._read_file(os.path.join(unsafe, 'p.json'))
        self.assertIsNone(raw)
        self.assertIn('group-writable', reason)

    def test_parent_that_is_not_a_directory_is_rejected(self):
        plain = os.path.join(self.dir, 'plain')
        Path(plain).write_bytes(b'x')
        raw, reason = rb.ProfileWriter._read_file(os.path.join(plain, 'p.json'))
        self.assertIsNone(raw)
        self.assertIn('not a directory', reason)

    def test_descriptor_is_closed_on_a_read_error(self):
        target = os.path.join(self.dir, 'f.json')
        Path(target).write_bytes(b'{}')
        seen = {}
        real_open, real_close = os.open, os.close

        def tracking_open(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            seen['fd'] = fd
            return fd

        def tracking_close(fd):
            if seen.get('fd') == fd:
                seen['closed'] = True
            return real_close(fd)

        with mock.patch.object(rb.os, 'open', side_effect=tracking_open), \
                mock.patch.object(rb.os, 'close', side_effect=tracking_close), \
                mock.patch.object(rb, '_read_fd', side_effect=OSError('boom')):
            raw, reason = rb.ProfileWriter._read_file(target)
        self.assertIsNone(raw)
        self.assertIn('unreadable', reason)
        self.assertTrue(seen.get('closed', False))

    def test_descriptor_is_closed_on_success(self):
        target = os.path.join(self.dir, 'f.json')
        Path(target).write_bytes(b'{}')
        seen = {}
        real_open, real_close = os.open, os.close

        def tracking_open(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            seen['fd'] = fd
            return fd

        def tracking_close(fd):
            if seen.get('fd') == fd:
                seen['closed'] = True
            return real_close(fd)

        with mock.patch.object(rb.os, 'open', side_effect=tracking_open), \
                mock.patch.object(rb.os, 'close', side_effect=tracking_close):
            raw, reason = rb.ProfileWriter._read_file(target)
        self.assertEqual(raw, b'{}')
        self.assertIsNone(reason)
        self.assertTrue(seen.get('closed', False))


# ------------------------------------------- optimized-mode safety (-O) -------

class OptimizedModeSafetyTests(BenchBase):
    def test_writer_safety_survives_optimized_mode(self):
        code = (
            "import os, tempfile\n"
            "import resource_benchmark as rb\n"
            "d = tempfile.mkdtemp()\n"
            "p = os.path.join(d, 'resource-profile.json')\n"
            "w = rb.ProfileWriter(p)\n"
            "if w.candidate_conflict(p) is None:\n"
            "    raise SystemExit('FAIL: candidate conflict not detected')\n"
            "result = w.install(b'{}', confirmed=True)\n"
            "if result['state'] != rb.ABORTED:\n"
            "    raise SystemExit('FAIL: incomplete candidate accepted')\n"
            "print('PASS')\n"
        )
        proc = subprocess.run([sys.executable, '-O', '-c', code], cwd=REPO,
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn('PASS', proc.stdout)


if __name__ == '__main__':
    unittest.main()
