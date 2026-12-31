import contextlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from active import Active, ServiceError
from auth import Busy
from function import Memory, RAM_LIMIT, ResourceGate


class FakeMemory:
    def __init__(self): self.available = 100000000; self.pressure = False
    def sample(self): return {'available': self.available, 'pressure': self.pressure}


class MemoryAdmissionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        proc = Path(tmp.name) / 'proc'
        (proc / 'self').mkdir(parents=True)
        (proc / 'self/cgroup').write_text('0::/panel\n')
        (proc / 'meminfo').write_text('MemAvailable: 220000 kB\n')
        self.root = Path(tmp.name) / 'cgroup'
        self.leaf = self.root / 'panel'
        self.leaf.mkdir(parents=True)
        for path, current, limit in [(self.root, 105000000, 'max'), (self.leaf, 22000000, '134217728')]:
            (path / 'memory.current').write_text(str(current))
            (path / 'memory.max').write_text(limit)
            (path / 'memory.peak').write_text(str(current + 65536))
            (path / 'memory.events').write_text('high 0\nmax 0\noom 0\noom_kill 0\n')
        self.memory = Memory(proc, self.root)
        self.gate = ResourceGate(self.memory, {'login': 29000000, 'diagnostics': 38000000}, 19000000)

    def test_growth_with_headroom_allows_login_and_diagnostics(self):
        with mock.patch('function.time.monotonic', return_value=1):
            with self.gate('login'):
                (self.root / 'memory.current').write_text(str(105000000 + 12288))
                (self.leaf / 'memory.current').write_text(str(22000000 + 12288))
                with self.gate('diagnostics'):
                    self.assertEqual(self.gate.checkpoint()['available'], 95000000 - 12288)

    def test_pressure_event_at_either_level_denies_even_with_headroom(self):
        self.memory.sample()
        for path in (self.leaf, self.root):
            for key in ('high', 'max', 'oom', 'oom_kill'):
                with self.subTest(level=path.name, key=key):
                    events = path / 'memory.events'
                    events.write_text(events.read_text().replace(key + ' 0', key + ' 1'))
                    with self.assertRaisesRegex(Busy, 'memory pressure'):
                        with self.gate('diagnostics'):
                            self.fail('kernel pressure ignored')

    def test_current_still_limits_available_bytes(self):
        (self.root / 'memory.current').write_text(str(RAM_LIMIT - 85999999))
        with self.assertRaisesRegex(Busy, 'memory pressure'):
            with self.gate('diagnostics'):
                self.fail('missing one byte of required headroom')

    def test_recheck_keeps_login_and_concurrent_reservations(self):
        for active, requested in [(None, 'diagnostics'), ('login', 'diagnostics'), ('diagnostics', 'login')]:
            with self.subTest(active=active, requested=requested):
                with self.gate(active) if active else contextlib.nullcontext():
                    samples = [{'available': n, 'pressure': False} for n in (86000000, 85999999)]
                    with mock.patch.object(self.memory, 'sample', side_effect=samples):
                        with self.assertRaisesRegex(Busy, 'memory pressure'):
                            with self.gate(requested):
                                self.fail('second check dropped the other lane budget')
                with self.gate(requested):
                    pass  # A failed recheck must release its lane.


class ControlTests(unittest.TestCase):
    def test_missing_profile_denies(self):
        gate = ResourceGate(FakeMemory())
        with self.assertRaises(Busy):
            with gate('login'): pass

    def test_pressure_denies(self):
        mem = FakeMemory(); gate = ResourceGate(mem, {'login': 20, 'backup': 40}, 10)
        mem.pressure = True
        with self.assertRaises(Busy):
            with gate('login'): pass
        mem.pressure = False; mem.available = 5
        with self.assertRaises(Busy):
            with gate('backup'): pass

    def test_gate_releases_on_failure(self):
        gate = ResourceGate(FakeMemory(), {'login': 20}, 10)
        with self.assertRaises(ValueError):
            with gate('login'): raise ValueError()
        with gate('login'): self.assertTrue(gate.active['login'])
        self.assertFalse(gate.active['login'])

    def fixture(self):
        calls=[]; running={'value': False}; now=[0]
        def run(*args):
            calls.append(args)
            if args[0]=='show':
                return 0, 'LoadState=loaded\nActiveState='+('active' if running['value'] else 'inactive')+'\nSubState=dead\nRestart=no\n'
            if args[0]=='start': running['value']=True
            if args[0]=='stop': running['value']=False
            return 0, ''
        return Active(run, lambda: now[0], readiness=lambda name: None), calls, running, now

    def test_heartbeat_off_no_service_calls(self):
        a,c,r,n=self.fixture(); a.desired['xray']=True
        a.set_heartbeat(False); a.tick()
        self.assertEqual(c, [])

    def test_two_failures_before_restart(self):
        a,c,r,n=self.fixture(); a.desired['xray']=True; a.set_heartbeat(True)
        a.tick(); self.assertFalse(r['value'])
        n[0]=60; a.tick(); self.assertTrue(r['value'])
        self.assertEqual(sum(x[0]=='start' for x in c),1)

    def test_manual_stop_does_not_self_heal(self):
        a,c,r,n=self.fixture(); r['value']=True
        a.set_service('xray',False); a.set_heartbeat(True); a.tick(); a.tick()
        self.assertFalse(r['value'])
        self.assertFalse(any(x[0]=='start' for x in c))

    def test_unknown_service_denied(self):
        a,c,r,n=self.fixture()
        with self.assertRaises(ServiceError): a.set_service('arbitrary.service',True)
        self.assertEqual(c,[])


if __name__=='__main__': unittest.main()
