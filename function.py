"""Coordination only. No import-time services or guessed Xray protocol settings."""
from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from auth import Auth, AuthError, Busy

RAM_LIMIT = 200_000_000


class Memory:
    """Measure MemAvailable and every visible cgroup-v2 ancestor.

    A hidden ancestor/unsupported layout cannot be proven safe: deny admission.
    Measurements are snapshots, not kernel reservations or OOM guarantees.
    """
    def __init__(self, proc=Path('/proc'), cgroup=Path('/sys/fs/cgroup')):
        self.proc, self.cgroup = Path(proc), Path(cgroup)
        self.previous_events = None
        self.lock = threading.Lock()

    def sample(self):
        with self.lock:
            available = None
            for line in (self.proc / 'meminfo').read_text().splitlines():
                if line.startswith('MemAvailable:'):
                    available = int(line.split()[1]) * 1024
            if available is None:
                raise Busy('MemAvailable unavailable')
            rel = None
            for line in (self.proc / 'self/cgroup').read_text().splitlines():
                if line.startswith('0::'):
                    rel = line[3:]
            if rel is None or '..' in Path(rel).parts:
                raise Busy('cgroup-v2 memory boundary unavailable')
            cur = self.cgroup / rel.lstrip('/')
            if not cur.is_dir():
                raise Busy('cgroup namespace mapping unavailable')
            margins, readings, events = [available], [], []
            while True:
                current = int((cur / 'memory.current').read_text())
                maximum = (cur / 'memory.max').read_text().strip()
                peak = int((cur / 'memory.peak').read_text())
                ev = dict(line.split() for line in (cur / 'memory.events').read_text().splitlines())
                events.append((str(cur), tuple((k, int(ev.get(k, 0))) for k in ('high','max','oom','oom_kill'))))
                readings.append((str(cur), current, peak))
                if maximum != 'max':
                    margins.append(max(0, int(maximum) - current))
                if cur == self.cgroup:
                    # Apply decimal hardware ceiling to the top visible accounting domain too.
                    margins.append(max(0, RAM_LIMIT - current))
                    break
                cur = cur.parent
                if self.cgroup not in (cur, *cur.parents):
                    raise Busy('invalid cgroup ancestry')
            # Allocations (even sampling itself) can increase memory.current.
            # They already reduce headroom above. Only a change in the kernel
            # pressure counters or the observed hierarchy is a separate veto.
            snapshot = tuple(events)
            pressure = self.previous_events is not None and snapshot != self.previous_events
            self.previous_events = snapshot
            return {'available': min(margins), 'pressure': pressure,
                    'cgroups': readings, 'events': events, 'at': time.monotonic()}


class ResourceGate:
    """One login lane and one ordinary lane, one waiter each; single KDF in auth.

    Profiles and reserves MUST be supplied from operator measurements. No profile
    means deny, not an optimistic fabricated 200 MB memory budget. No auto stop.
    """
    def __init__(self, memory, profiles=None, reserve=None, timeout=2.0):
        self.memory = memory
        self.profiles = profiles or {}
        self.reserve = reserve
        self.timeout = timeout
        self.cv = threading.Condition()
        self.active = {'login': False, 'normal': False}
        self.waiting = {'login': 0, 'normal': 0}
        self.reserved = {'login': 0, 'normal': 0}

    def checkpoint(self, extra=0):
        s = self.memory.sample()
        if self.reserve is None or s['pressure'] or s['available'] < self.reserve + extra:
            raise Busy('memory pressure; operation refused without stopping proxies')
        return s

    def _check_admission(self, lane, need, login):
        # Called with cv held. Ordinary work must always leave room for one
        # login; a login must account for any ordinary work already admitted.
        other = login if lane == 'normal' else self.reserved['normal']
        self.checkpoint(need + other)

    @contextmanager
    def __call__(self, kind):
        lane = 'login' if kind == 'login' else 'normal'
        need = self.profiles.get(kind)
        login = self.profiles.get('login')
        if type(need) is not int or need <= 0 or type(login) is not int or login <= 0 or self.reserve is None:
            raise Busy('unmeasured operation profile; admission refused')
        deadline = time.monotonic() + self.timeout
        with self.cv:
            if self.waiting[lane] >= 1:
                raise Busy('bounded operation queue full')
            self.waiting[lane] += 1
            try:
                while self.active[lane] or (lane == 'normal' and self.waiting['login']):
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise Busy('operation wait deadline exceeded')
                    self.cv.wait(left)
                self._check_admission(lane, need, login)
                self.active[lane] = True; self.reserved[lane] = need
            finally:
                self.waiting[lane] -= 1
                self.cv.notify_all()
        try:
            with self.cv:
                self._check_admission(lane, need, login)
            yield
        finally:
            with self.cv:
                self.active[lane] = False; self.reserved[lane] = 0
                self.cv.notify_all()


class Coordinator:
    def __init__(self, auth: Auth, active, gate: ResourceGate, xray=None, discovery=None, installer=None):
        self.auth, self.active, self.gate = auth, active, gate
        self.xray, self.discovery, self.installer = xray, discovery, installer

    def status(self, token):
        self.auth.validate(token)
        return self.active.snapshot()

    def switch(self, token, service, enabled):
        epoch = self.auth.validate(token)
        if self.auth.validate(token) != epoch:
            raise AuthError('authentication changed')
        if enabled is True:
            raise AuthError('start requires configuration readiness validation')
        return self.active.set_service(service, enabled)

    def api(self, token, action, **args):
        self.auth.validate(token)
        methods = {'list': self.auth.list_apis, 'create': self.auth.create_api,
                   'read': self.auth.read_api, 'delete': self.auth.delete_api}
        if action not in methods:
            raise AuthError('unsupported API operation')
        return methods[action](token, **args)

    def configure_xray(self, token, request):
        self.auth.validate(token)
        if self.xray is None: raise AuthError('Xray transaction backend not configured')
        if not isinstance(request,dict): raise AuthError('configuration request required')
        return self.xray.configure(token,request.get('confirmation'),request.get('inbounds'))

    def confirm_xray(self, token):
        self.auth.validate(token)
        if self.xray is None: raise AuthError('Xray transaction backend not configured')
        return self.xray.confirm(token)

    def discover(self, token, service):
        self.auth.validate(token)
        if self.discovery is None: raise AuthError('discovery unavailable')
        return self.discovery.inspect(service)

    def install(self, token, service, confirmation=None):
        epoch=self.auth.validate(token)
        if self.installer is None: raise AuthError('approved installer recipes unavailable')
        if confirmation is None:return self.installer.prepare(service,epoch)
        return self.installer.execute(service,epoch,confirmation)


class XrayTransaction:
    """Single-writer, crash-readable transactions over a private Store.

    Caller supplies candidate inbounds; no protocol/port/key defaults are invented.
    configure() requires a one-use confirmation tied to config hash and auth epoch.
    The frozen legacy panel must not write concurrently: fingerprint CAS is not
    atomic against a noncooperating root writer. Deployment must enforce single writer.
    """
    TERMINAL = ('COMMITTED', 'ROLLED_BACK')

    def __init__(self, store, config, gate, test, service, authorize):
        self.store, self.path, self.gate = store, Path(config), gate
        self.test, self.service, self.authorize = test, service, authorize
        self.mutex = threading.RLock()
        self.confirmations = {}

    def _read(self):
        import stat
        fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 262144:
                raise AuthError('unsafe Xray configuration')
            with os.fdopen(fd, 'rb', closefd=False) as f:
                raw = f.read(262145)
            if len(raw) > 262144:
                raise AuthError('Xray configuration size limit')
            return raw, (st.st_mode & 0o777, st.st_uid, st.st_gid)
        finally:
            os.close(fd)

    @staticmethod
    def fingerprint(raw):
        import hashlib
        return hashlib.sha256(raw).hexdigest()

    def _record(self, record):
        from auth import dumps
        self.store.write('xray-transaction.json', dumps(record))

    def pending(self):
        import re
        from auth import loads, unb64
        raw = self.store.read('xray-transaction.json', missing=True)
        if raw is None:
            return None
        r = loads(raw)
        if not isinstance(r, dict):
            raise AuthError('invalid Xray transaction journal')
        if r.get('stage') not in ('PREPARED','CONFIG_APPLIED','SERVICE_VERIFIED','COMMITTED','ROLLBACK_REQUIRED','ROLLED_BACK'):
            raise AuthError('invalid Xray transaction journal')
        for field in ('old_hash','new_hash'):
            if not re.fullmatch('[0-9a-f]{64}', r.get(field,'')):
                raise AuthError('invalid Xray transaction fingerprint')
        if type(r.get('attempts')) is not int or not 0 <= r['attempts'] <= 1:
            raise AuthError('invalid rollback attempt count')
        # Bundles, file metadata, activity flag and ownership list are replayed by
        # _rollback()/recover() as chmod/chown/restart/ownership inputs; validate each
        # against the recorded fingerprints before any privileged use.
        old, candidate = unb64(r.get('old')), unb64(r.get('candidate'))
        if self.fingerprint(old) != r['old_hash'] or self.fingerprint(candidate) != r['new_hash']:
            raise AuthError('Xray transaction journal fingerprint mismatch')
        meta = r.get('meta')
        if (not isinstance(meta, list) or len(meta) != 3 or any(type(v) is not int for v in meta)
                or not 0 <= meta[0] <= 0o777 or meta[1] < 0 or meta[2] < 0):
            raise AuthError('invalid Xray transaction metadata')
        if type(r.get('was_active')) is not bool:
            raise AuthError('invalid Xray transaction activity flag')
        owned = r.get('owned')
        allowed = ('vps-monitor-ws','vps-monitor-xhttp','vps-monitor-reality')
        if (not isinstance(owned, list) or any(o not in allowed for o in owned)
                or owned != sorted(set(owned))):
            raise AuthError('invalid Xray transaction ownership list')
        return r

    def confirm(self, token):
        epoch = self.authorize(token)
        with self.mutex, self.store.transaction():
            pending = self.pending()
            if pending and pending['stage'] not in self.TERMINAL:
                raise AuthError('unfinished Xray transaction requires recovery')
            raw, _ = self._read()
            ident = __import__('secrets').token_hex(32)
            now = time.monotonic()
            self.confirmations = {k:v for k,v in self.confirmations.items() if v['expires'] > now}
            if len(self.confirmations) >= 16:
                raise Busy('confirmation capacity reached')
            self.confirmations[ident] = {'epoch': epoch, 'token': __import__('hashlib').sha256(token.encode()).hexdigest(),
                                        'hash': self.fingerprint(raw), 'expires': now + 120}
            return {'confirmation': ident, 'config_hash': self.fingerprint(raw),
                    'warning': 'Applying configuration may restart Xray and disconnect existing clients', 'expires_in': 120}

    def _replace(self, raw, meta, expected):
        import tempfile
        current, _ = self._read()
        if self.fingerprint(current) != expected:
            raise AuthError('external configuration change; refusing overwrite')
        fd, tmp = tempfile.mkstemp(prefix='.vps-config-', dir=self.path.parent)
        try:
            os.fchmod(fd, meta[0])
            current_stat = os.fstat(fd)
            if (current_stat.st_uid, current_stat.st_gid) != (meta[1], meta[2]):
                os.fchown(fd, meta[1], meta[2])
            with os.fdopen(fd, 'wb', closefd=False) as f:
                f.write(raw); f.flush(); os.fsync(fd)
            again, _ = self._read()
            if self.fingerprint(again) != expected:
                raise AuthError('external configuration change before replacement')
            os.replace(tmp, self.path)
            d = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try: os.fsync(d)
            finally: os.close(d)
            if self.fingerprint(self._read()[0]) != self.fingerprint(raw):
                raise AuthError('external modification after configuration replacement')
        finally:
            os.close(fd)
            try: os.unlink(tmp)
            except FileNotFoundError: pass

    def configure(self, token, confirmation, replacements):
        from auth import dumps, loads, b64
        epoch = self.authorize(token)
        if not isinstance(replacements, dict) or not replacements or len(replacements) > 3:
            raise AuthError('bounded inbound mapping required')
        allowed = ('vps-monitor-ws', 'vps-monitor-xhttp', 'vps-monitor-reality')
        for tag, inbound in replacements.items():
            if tag not in allowed or (inbound is not None and (not isinstance(inbound,dict) or inbound.get('tag') != tag)):
                raise AuthError('only explicitly owned inbound tags can be changed')
        with self.gate('xray-test'), self.mutex, self.store.transaction():
            permit = self.confirmations.pop(confirmation, None)
            if (not permit or permit['expires'] <= time.monotonic() or permit['epoch'] != epoch or
                permit['token'] != __import__('hashlib').sha256(token.encode()).hexdigest()):
                raise AuthError('valid restart confirmation required')
            old, meta = self._read()
            if self.fingerprint(old) != permit['hash']:
                raise AuthError('configuration changed since confirmation')
            config = loads(old)
            if not isinstance(config, dict) or not isinstance(config.get('inbounds'), list):
                raise AuthError('single JSON config with inbounds required; JSONC not rewritten')
            owned_raw = self.store.read('xray-owned.json', missing=True)
            owned = loads(owned_raw) if owned_raw else []
            # Newly added owned tags must not collide with existing user tags.
            existing = [i.get('tag') for i in config['inbounds'] if isinstance(i,dict)]
            if len([t for t in existing if t is not None]) != len(set(t for t in existing if t is not None)):
                raise AuthError('duplicate inbound tags')
            for tag in replacements:
                if tag in existing and tag not in owned:
                    raise AuthError('existing inbound is not owned by this project')
            inbounds=[]
            for inbound in config['inbounds']:
                if not isinstance(inbound,dict): raise AuthError('invalid inbound')
                tag=inbound.get('tag')
                if tag in replacements:
                    if replacements[tag] is not None: inbounds.append(replacements[tag])
                else: inbounds.append(inbound)
            for tag,inbound in replacements.items():
                if tag not in existing and inbound is not None: inbounds.append(inbound)
            config['inbounds']=inbounds
            candidate=dumps(config)
            self.gate.checkpoint()
            self.test(candidate)  # injected bounded Xray self-test, never shell text
            if self.authorize(token) != epoch: raise AuthError('Session epoch changed')
            if self.fingerprint(self._read()[0]) != permit['hash']: raise AuthError('external configuration change during test')
            before = self.service.inspect('xray')
            if not before['installed']: raise AuthError('Xray unit not installed')
            record={'stage':'PREPARED','old_hash':permit['hash'],'new_hash':self.fingerprint(candidate),
                    'old':b64(old),'candidate':b64(candidate),'meta':list(meta),'attempts':0,
                    'was_active':before['active'], 'owned': sorted(set(owned) | set(replacements))}
            self._record(record)
            try:
                self._replace(candidate,meta,permit['hash'])
                record['stage']='CONFIG_APPLIED'; self._record(record)
                # Restart authorized for this exact transaction, not future requests.
                self.service.apply_xray(before['active'])
                if self.fingerprint(self._read()[0]) != record['new_hash']: raise AuthError('external configuration change during service verification')
                record['stage']='SERVICE_VERIFIED'; self._record(record)
                self.store.write('xray-owned.json',dumps(record['owned']))
                record['stage']='COMMITTED'; self._record(record)
                return {'stage':'COMMITTED','config_hash':record['new_hash']}
            except Exception:
                record['stage']='ROLLBACK_REQUIRED'; self._record(record)
                self._rollback(record)
                raise

    def _rollback(self, r):
        from auth import unb64
        current=self.fingerprint(self._read()[0])
        if current not in (r['old_hash'],r['new_hash']):
            raise AuthError('external modification; rollback refuses overwrite')
        if r['attempts'] >= 1:
            raise AuthError('rollback already attempted; manual recovery required')
        r['attempts']=1; r['stage']='ROLLBACK_REQUIRED'; self._record(r)
        old=unb64(r['old'])
        if self.fingerprint(old)!=r['old_hash']: raise AuthError('backup fingerprint mismatch')
        if current!=r['old_hash']: self._replace(old,r['meta'],r['new_hash'])
        self.service.apply_xray(r['was_active'], rollback=True)
        r['stage']='ROLLED_BACK'; self._record(r)

    def recover(self, token, restart_confirmed=False):
        from auth import dumps
        self.authorize(token)
        with self.gate('xray-test'), self.mutex, self.store.transaction():
            r=self.pending()
            if r is None or r['stage'] in self.TERMINAL: return r
            current=self.fingerprint(self._read()[0])
            if current not in (r['old_hash'],r['new_hash']): raise AuthError('external change; manual recovery required')
            if r['stage']=='PREPARED' and current==r['old_hash']:
                r['stage']='ROLLED_BACK';self._record(r);return r
            # Active alone cannot prove which configuration is loaded. Never restart
            # a healthy proxy merely because management restarted.
            if restart_confirmed is not True:
                return {'stage':r['stage'],'requires_confirmation':True}
            self._rollback(r)
            return {'stage':r['stage']}


class Discovery:
    """Read-only local discovery; absent program != missing config.

    No guesses for Cloudflared credentials/command line. Explicit config paths
    are deployment inputs. No legacy panel import and no port auto-allocation.
    """
    def __init__(self, active, xray_config=Path('/usr/local/etc/xray/config.json'), cloud_config=None, program_dir=None):
        self.active=active;self.xray_config=Path(xray_config)
        self.cloud_config=Path(cloud_config) if cloud_config else None
        self.program_dir=Path(program_dir) if program_dir is not None else None

    def program(self, name):
        import shutil
        if name not in ('xray','cloudflared'):raise AuthError('unsupported service')
        if self.program_dir is not None and not self.program_dir.is_symlink():
            path = self.program_dir / name
            if not path.is_symlink() and path.is_file() and os.access(path, os.X_OK):
                return str(path)
        return shutil.which(name)

    def inspect(self, name):
        from auth import loads
        program=self.program(name)
        unit=self.active.inspect(name)
        path=self.xray_config if name=='xray' else self.cloud_config
        missing=[]
        if not program:missing.append('program')
        if not unit['installed']:missing.append('systemd unit')
        if missing:return dict(unit,readiness='not_installed',missing=missing)
        if path is None or not path.is_file() or path.is_symlink():
            return dict(unit,readiness='not_configured',missing=['verified config path'])
        if name=='xray':
            if path.stat().st_size>262144:raise AuthError('configuration size limit')
            try:
                data=loads(path.read_bytes())
                if not isinstance(data,dict) or not isinstance(data.get('inbounds'),list):raise ValueError()
            except (ValueError,AuthError):return dict(unit,readiness='config_error',missing=[])
        # JSON syntax/file existence alone never substitutes for executable test.
        return dict(unit,readiness='requires_validation',config=str(path),program=program,missing=[])


class BoundedCommand:
    """Trusted argv only; bounded stdout/stderr, timeout and pressure checkpoints.

    A task requiring cgroup isolation is refused unless a measured task launcher
    is explicitly injected. The launcher returns ``(argv, cancel)`` where ``cancel``
    stops and waits for the unique transient unit: killing the systemd-run client
    process group is not proof that the systemd-owned task cgroup has stopped.
    Never accepts shell strings from HTTP.
    """
    def __init__(self, gate, launcher=None):
        self.gate,self.launcher=gate,launcher

    def run(self, argv, timeout=30, isolated=True):
        import subprocess,selectors
        if not isinstance(argv,(list,tuple)) or not argv or any(not isinstance(a,str) for a in argv):
            raise AuthError('trusted argv required')
        cancel=None
        if isolated:
            if self.launcher is None:raise Busy('measured transient task cgroup is not configured')
            argv,cancel=self.launcher(tuple(argv))
        self.gate.checkpoint()
        p=subprocess.Popen(argv,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                           env={'PATH':'/usr/sbin:/usr/bin:/sbin:/bin','LC_ALL':'C'},start_new_session=True)
        sel=selectors.DefaultSelector();output=bytearray();deadline=time.monotonic()+timeout
        for stream in (p.stdout,p.stderr):sel.register(stream,selectors.EVENT_READ)
        try:
            while sel.get_map():
                if time.monotonic()>deadline:raise Busy('task timeout')
                self.gate.checkpoint()
                for key,_ in sel.select(.25):
                    raw=os.read(key.fileobj.fileno(),4096)
                    if not raw:sel.unregister(key.fileobj);continue
                    output.extend(raw)
                    if len(output)>65536:raise Busy('task output limit')
            returncode=p.wait(timeout=max(.01,deadline-time.monotonic()))
            if returncode:raise AuthError('task failed; inspect protected operation log')
            return bytes(output)
        finally:
            if p.poll() is None:
                import signal
                os.killpg(p.pid,signal.SIGKILL)
            p.wait()
            if cancel is not None:
                # The client is a separate process from the systemd-owned unit
                # cgroup; stop the unit explicitly instead of assuming the client
                # exit stopped it. Bounded best-effort, never masks the real error.
                try: cancel()
                except Exception: pass
            sel.close();p.stdout.close();p.stderr.close()


class XraySelfTest:
    def __init__(self, runner, executable):
        self.runner,self.executable=runner,executable
    def __call__(self, raw):
        import tempfile
        if not Path(self.executable).is_file():raise AuthError('Xray executable missing')
        fd,path=tempfile.mkstemp(prefix='vps-xray-test-',suffix='.json')
        try:
            os.fchmod(fd,0o600)
            with os.fdopen(fd,'wb',closefd=False) as f:f.write(raw);f.flush();os.fsync(fd)
            self.runner.run([self.executable,'run','-test','-config',path],timeout=30)
        finally:
            os.close(fd);os.unlink(path)


class ConfirmedInstaller:
    """Admin-provisioned fixed recipes, digest checked; no guessed installers.

    This runner is for bounded tasks safe to terminate. General package managers
    are refused: cancelling them under pressure can leave the OS inconsistent.
    """
    def __init__(self, gate, runner, discovery, recipes=None):
        self.gate,self.runner,self.discovery=gate,runner,discovery
        self.recipes=recipes or {};self.permits={};self.lock=threading.Lock()
    def prepare(self, name, epoch):
        import secrets
        info=self.discovery.inspect(name)
        if info['readiness']!='not_installed':return {'installation_needed':False,'discovery':info}
        with self.lock:
            now=time.monotonic();self.permits={k:v for k,v in self.permits.items() if v[2]>now}
            if len(self.permits)>=8:raise Busy('confirmation queue full')
            token=secrets.token_hex(32);self.permits[token]=(name,epoch,now+120)
        return {'installation_needed':True,'missing':info['missing'],'confirmation':token}
    def execute(self, name, epoch, confirmation):
        with self.lock:permit=self.permits.pop(confirmation,None)
        if not permit or permit[0]!=name or permit[1]!=epoch or permit[2]<=time.monotonic():
            raise AuthError('installation confirmation expired or mismatched')
        recipe=self.recipes.get(name)
        if not recipe or recipe.get('safe_to_terminate') is not True:
            raise AuthError('bounded installation recipe unavailable; no automatic package-manager invocation')
        import hashlib,stat
        path=Path(recipe['path']);st=path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_mode&0o022 or st.st_size>262144:
            raise AuthError('unsafe installer recipe')
        if hashlib.sha256(path.read_bytes()).hexdigest()!=recipe['sha256']:
            raise AuthError('installer recipe digest mismatch')
        with self.gate('install-'+name):
            self.runner.run([str(path)],timeout=recipe.get('timeout',120))
            after=self.discovery.inspect(name)
            if after['readiness']=='not_installed':raise AuthError('post-install verification failed')
            return after


class PanelBackend:
    """Authenticated shared state for both independent page implementations.

    No listener. All configuration mutations delegate to XrayTransaction. Node
    names/preferences are separate from protocol settings and contain no secrets.
    """
    def __init__(self, coordinator, panel_config=Path('/etc/node-panel/panel-config.json'), port=None):
        self.c=coordinator;self.store=coordinator.auth.store
        self.panel_config=Path(panel_config);self.port=port
        self.permits={};self.permit_lock=threading.Lock()

    def preferences(self, token, default=None):
        from auth import loads,dumps
        self.c.auth.validate(token)
        with self.store.transaction():
            raw=self.store.read('panel-preferences.json',missing=True)
            p=loads(raw) if raw else {'default_panel':'main','names':{}}
            if default is not None:
                if default not in ('main','panel'):raise AuthError('invalid default panel')
                p['default_panel']=default;self.store.write('panel-preferences.json',dumps(p))
            return p

    def _configuration(self):
        from auth import loads
        if self.c.xray is None:raise AuthError('Xray backend unavailable')
        raw,_=self.c.xray._read();data=loads(raw)
        if not isinstance(data,dict) or not isinstance(data.get('inbounds'),list):raise AuthError('invalid Xray configuration')
        return data

    def metadata(self):
        from auth import loads
        try:
            if self.panel_config.is_symlink() or self.panel_config.stat().st_size>65536:raise AuthError('unsafe panel config')
            return loads(self.panel_config.read_bytes())
        except FileNotFoundError:return {}

    @staticmethod
    def node_id(inbound):
        import hashlib
        # Stable across port/name changes for tagged nodes; untagged uses client
        # identity rather than position, and ambiguity is rejected by enumeration.
        identity=inbound.get('tag') or str((inbound.get('settings') or {}).get('clients'))
        return hashlib.sha256(str(identity).encode()).hexdigest()[:24]

    def nodes(self, token, secrets_allowed=False):
        self.c.auth.validate(token)
        try:data=self._configuration()
        except (OSError,AuthError):return []
        return self._nodes_from_config(data, self.preferences(token), secrets_allowed)

    def _nodes_from_config(self, data, prefs, secrets_allowed=False):
        import uuid
        from urllib.parse import urlencode,quote
        cfg=self.metadata()
        cfg.update(prefs.get('node_metadata',{}))
        names=prefs['names'];out=[];seen=set()
        for inbound in data['inbounds']:
            if not isinstance(inbound,dict) or inbound.get('protocol')!='vless':continue
            stream=inbound.get('streamSettings') or {};net=stream.get('network');security=stream.get('security','none')
            kind='ws' if net=='ws' and security in ('none','tls') else 'reality' if net in ('tcp','raw') and security=='reality' else 'xhttp' if net=='xhttp' and security in ('none','tls') else None
            if kind is None:continue
            ident=self.node_id(inbound)
            if ident in seen:continue
            seen.add(ident)
            clients=(inbound.get('settings') or {}).get('clients') or []
            try:
                uid=str(uuid.UUID(clients[0]['id']));listen=int(inbound['port'])
                if not 1<=listen<=65535:continue
                if kind=='ws':
                    meta=cfg.get('ws') or {};host=meta.get('host');port=int(meta.get('port',0));path=(stream.get('wsSettings') or {}).get('path')
                    if not host or not path or not path.startswith('/') or not 1<=port<=65535:continue
                    query={'encryption':'none','security':'tls','sni':host,'fp':'chrome','type':'ws','host':host,'path':path}
                elif kind=='reality':
                    meta=cfg.get('reality') or {};rs=stream.get('realitySettings') or {};host=meta.get('address');port=int(meta.get('port',0));public=meta.get('public_key')
                    snis=rs.get('serverNames') or [];shorts=rs.get('shortIds') or []
                    if not host or not public or not snis or not shorts or not 1<=port<=65535:continue
                    query={'encryption':'none','security':'reality','sni':snis[0],'fp':meta.get('fingerprint','chrome'),'pbk':public,'sid':shorts[0],'type':'tcp'}
                    if clients[0].get('flow'):query['flow']=clients[0]['flow']
                else:
                    meta=cfg.get('xhttp') or {};host=meta.get('host');port=int(meta.get('port',0));xs=stream.get('xhttpSettings') or {}
                    if not host or not xs.get('path') or not 1<=port<=65535:continue
                    query={'encryption':'none','security':security,'type':'xhttp','path':xs['path']}
                    if security=='tls':query['sni']=(stream.get('tlsSettings') or {}).get('serverName',host)
                    if xs.get('mode'):query['mode']=xs['mode']
                import ipaddress
                try:address=str(ipaddress.ip_address(host))
                except ValueError:
                    if not __import__('re').fullmatch(r'[A-Za-z0-9.-]{1,253}',host):continue
                    address=host
                name=names.get(ident,{'ws':'VLESS · WS + TLS','reality':'VLESS · REALITY','xhttp':'VLESS · XHTTP'}[kind])
                node={'id':ident,'name':name,'type':kind,'address':host,'port':port,'listen_port':listen,'tag':inbound.get('tag')}
                if secrets_allowed:
                    if ':' in address:address='['+address+']'
                    node['uri']='vless://'+uid+'@'+address+':'+str(port)+'?'+urlencode(query,quote_via=quote)+'#'+quote(name)
                out.append(node)
            except (KeyError,TypeError,ValueError,IndexError):continue
        return out

    def rename(self, token, ident, name):
        from auth import dumps
        self.c.auth.validate(token)
        if not isinstance(name,str) or not 1<=len(name.strip())<=80 or any(ord(c)<32 for c in name):raise AuthError('invalid display name')
        if ident not in {n['id'] for n in self.nodes(token)}:raise AuthError('node not found')
        with self.store.transaction():
            p=self.preferences(token);p['names'][ident]=name.strip()
            if len(p['names'])>128:raise AuthError('name capacity reached')
            self.store.write('panel-preferences.json',dumps(p))
        return {'ok':True}

    def share(self, token, ident):
        for n in self.nodes(token,True):
            if n['id']==ident:return n['uri']
        raise AuthError('valid node not found')

    def qr(self, token, ident):
        # No precomputed image/cache, no QR import until explicit authenticated reveal.
        import qrcode
        import qrcode.image.svg
        import io,base64
        uri=self.share(token,ident)
        if len(uri)>4096:raise AuthError('share link exceeds QR limit')
        with self.c.gate('qr'):
            image=qrcode.make(uri,image_factory=qrcode.image.svg.SvgPathImage)
            buf=io.BytesIO();image.save(buf)
        return base64.b64encode(buf.getvalue()).decode('ascii')

    def ports(self, token):
        self.c.auth.validate(token)
        out=[]
        try:data=self._configuration()
        except (OSError,AuthError):data={'inbounds':[]}
        for i in data['inbounds']:
            if isinstance(i,dict) and type(i.get('port')) is int and 1<=i['port']<=65535:
                out.append({'id':self.node_id(i),'name':i.get('tag') or '用户入站','port':i['port'],
                            'editable':bool(i.get('tag') in self.owned()),'service':'xray'})
        if self.port is not None:out.append({'id':'management','name':'统一管理面板','port':self.port,'editable':False,'service':'management','reason':'统一监听端口变更需部署事务，当前不支持在线修改'})
        return out

    def owned(self):
        from auth import loads
        raw=self.store.read('xray-owned.json',missing=True)
        return loads(raw) if raw else []

    @staticmethod
    def _unit_active(unit):
        # Keep evidence of a running service even if its unit is now masked.
        # Never turn an incomplete or transitional state into a stopped service.
        if unit.get('error') or unit.get('state') not in (None, 'active', 'inactive', 'failed'):
            return None
        if unit.get('installed') is None and unit.get('active') is not True:return None
        return unit.get('active')

    def _xray_module_config(self, token):
        """Use one read for both inbound discovery and shareable-node validation."""
        if self.c.xray is None:
            return set(), [], '未启用配置后端，请管理员核对 PATH 和 --single-writer'
        try:
            data = self._configuration()
        except FileNotFoundError:
            return set(), [], '找不到指定的 Xray 配置文件'
        except (OSError, AuthError):
            return set(), [], 'Xray 配置不可读或格式错误'
        kinds = set()
        for inbound in data['inbounds']:
            if not isinstance(inbound, dict):continue
            stream = inbound.get('streamSettings') or {}
            if not isinstance(stream, dict):continue
            net = stream.get('network')
            if stream.get('security') == 'reality':
                if net in ('raw', 'tcp'):kinds.add('reality')
            elif net in ('ws', 'xhttp'):
                kinds.add(net)
        prefs = self.preferences(token)
        try:
            nodes = self._nodes_from_config(data, prefs)
        except (OSError, AuthError, AttributeError, TypeError, ValueError):
            return kinds, [], '入站或节点元数据无法读取，请管理员检查配置'
        return kinds, nodes, ''

    def _cloud_config_status(self):
        path = self.c.discovery.cloud_config if self.c.discovery else None
        if path is None:return False, '未识别配置 · 未指定 --cloud-config'
        try:
            if path.is_file() and not path.is_symlink() and path.stat().st_size > 0 and os.access(path, os.R_OK):
                return True, '已识别配置文件，未验证内容'
        except OSError:
            pass
        return False, '未识别配置 · 文件缺失、为空或不可读'

    def _control_blocker(self, name, unit, running, configured, saved, managed, config_issue):
        """Explain read-only findings without launching a test or issuing a permit."""
        service = name + '.service'
        if unit.get('error'):
            return '查询失败，请管理员检查 systemd 和面板账号的查询权限。'
        if unit.get('installed') is False:
            return '请管理员准备 '+service+'，核对程序与配置路径并重载 systemd 后重新检查。'
        if unit.get('installed') is not True:
            return '请管理员核对 '+service+' 的加载状态和权限，恢复后重新检查。'
        if running is None:
            return '运行状态未确认，请稍后重新检查；持续异常请管理员核对 ActiveState。'
        if unit.get('state') == 'failed':
            return '服务失败，请管理员查看日志：journalctl -u '+service+' -n 50'
        if name == 'cloudflared':
            if not configured:return '请查看 Cloudflare 配置指导，由管理员核对 Tunnel、DNS 和 --cloud-config。'
            if not running:return '面板暂无法验证 Cloudflared 启动条件，请管理员验证配置并启动后重新检查。'
            return ''
        if config_issue:
            return '请管理员先核对 Xray 配置后端、文件和读取权限。'
        if not configured and not saved:
            return '请核对配置和节点信息，使用配置向导前先确认入站归属。'
        if not managed:
            return '此入站不由面板管理，请管理员核对原配置；面板不会接管。'
        if configured and not running:
            return '入站已存在，切换入站不能启动已停止的 Xray。请管理员验证配置并启动服务后重新检查。'
        x = self.c.xray
        if x is None or getattr(x, 'single_writer', False) is not True:
            return '请管理员确认 Xray 配置的唯一写入者及 --single-writer 设置。'
        if isinstance(self.c.gate, ResourceGate):
            missing = [k for k in ('login','xray-test') if not self.c.gate.profiles.get(k)]
            if not self.c.gate.reserve:missing.append('reserve')
            if missing:return '请管理员补齐 '+ '、'.join(missing)+' 实测预算后再验证配置。'
        if isinstance(x.test, XraySelfTest) and x.test.runner.launcher is None:
            return '请管理员配置隔离自检所需的 --task-slice 和 --task-memory-max。'
        return ''

    def modules(self, token, installer=None):
        self.c.auth.validate(token)
        state=self.c.active.snapshot();mods=[]
        kinds,nodes,config_issue = self._xray_module_config(token)
        valid_kinds={n['type'] for n in nodes}
        owned = self.owned()
        from auth import loads
        disabled_raw=self.store.read('disabled-inbounds.json',missing=True)
        disabled=loads(disabled_raw) if disabled_raw else {}
        programs = {}
        if self.c.discovery:
            programs = {name: bool(self.c.discovery.program(name)) for name in ('xray','cloudflared')}

        install_issues = {}
        services = {name:self._unit_active(state['services'].get(name, {})) for name in ('xray','cloudflared')}

        def add_module(kind, label, configured, config_text, saved=False, invalid=False, managed=False):
            name = 'cloudflared' if kind=='cloudflared' else 'xray'
            unit = state['services'].get(name, {})
            running = services[name]
            loaded = unit.get('installed')
            available = loaded is True and running is not None
            program = programs.get(name, loaded is True)
            # A running unit may use an absolute executable outside our search paths.
            installed = program or running is True
            if loaded is False and program:
                status = '程序已安装，缺少 systemd 服务单元'
            elif running is None:
                status = ('程序已安装，' if program else '未检测到程序，') + 'systemd 服务状态未知'
            elif not installed:
                status = '已有 systemd 服务，未检测到程序' if loaded else '未安装'
            elif unit.get('state') == 'failed':
                status = '服务失败'
            elif saved and not configured:
                status = '已停止'
            elif invalid:
                status = '配置错误'
            elif name=='cloudflared' and running and not configured:
                status = '正在运行，未识别配置'
            elif name=='xray' and config_issue:
                status = '未识别配置'
            elif not configured:
                status = '已安装但未配置'
            elif running:
                status = '正在运行'
            else:
                status = '已配置但未启动'
            if program and not available:
                if configured:
                    status += ' · 已识别配置'
                elif saved:
                    status += ' · 已保存停用配置'
                elif invalid:
                    status += ' · 配置错误'
                else:
                    status += ' · 未识别配置'
            unit_text = {True:'已加载', False:'未找到', None:'状态未知'}[loaded]
            if unit.get('error'):unit_text = '查询失败'
            elif unit.get('load_state') == 'masked':unit_text = '已屏蔽'
            run_text = {True:'运行中', False:'未运行', None:'状态未知'}[running]
            if unit.get('state') == 'failed':run_text = '服务失败'
            if not installed:
                if name not in install_issues:
                    install_issues[name] = installer.installation_issue(name) if installer else ''
                blocker = install_issues[name] or '确认管理员已预置程序包和实测预算后，点击「安装」。仅发布程序文件。'
            elif not program:
                blocker = '服务正在运行，请管理员核对服务使用的程序路径，无需重复安装。'
            else:
                blocker = self._control_blocker(name, unit, running, configured, saved, managed, config_issue)
            action = '关闭此服务' if name=='cloudflared' else ('恢复此入站' if saved else '关闭此入站')
            checks = {'program':('Xray' if name=='xray' else 'Cloudflared') + (' · 已安装' if program else ' · 未检测到'),
                      'unit':name+'.service · '+unit_text, 'config':config_text, 'service':run_text}
            mods.append({'id':kind, 'name':label, 'state':status, 'installed':installed,
                          'program_installed':program, 'unit_installed':loaded,
                          'configured':configured, 'active':running and (configured or name=='cloudflared'),
                          'checks':checks, 'next':blocker or '可在「服务控制」中'+action+'。',
                          'install_blocked':bool(install_issues.get(name)), 'controllable':not blocker,
                          'visible':installed and available and (configured or saved)})

        for kind,label in [('ws','WS + TLS'),('xhttp','XHTTP'),('reality','REALITY (RAW/TCP)')]:
            tag='vps-monitor-'+kind
            configured=kind in valid_kinds
            saved=tag in disabled and kind not in kinds and not config_issue
            invalid=kind in kinds and not configured
            managed=tag in owned and (saved or any(n['tag']==tag and n['type']==kind for n in nodes))
            if config_issue:config_text='未识别配置 · '+config_issue
            elif invalid:config_text='配置错误 · 请核对入站和节点元数据'
            elif saved:config_text='已保存停用配置'
            elif configured:config_text='已识别配置' if managed else '已识别配置 · 用户管理'
            else:config_text='未识别配置 · 未找到此类入站'
            add_module(kind,label,configured,config_text,saved,invalid,managed)
        add_module('cloudflared','Cloudflared',*self._cloud_config_status())
        installed=(Path(__file__).with_name('panel.py')).is_file()
        mods.append({'id':'panel','name':'详细面板','installed':installed,'configured':installed,'visible':installed,'active':installed,'state':'正在运行' if installed else '未安装'})
        return {'modules':mods,'heartbeat':state['heartbeat'],'services':services}

    def guide(self, token):
        self.c.auth.validate(token)
        cfg=self.metadata();cfg.update(self.preferences(token).get('node_metadata',{}));ws=cfg.get('ws') or {}
        return {'title':'Cloudflare Tunnel 需要你自行配置',
                'ws_rule':str(ws.get('host') or '$WS_HOST')+' -> HTTP -> 127.0.0.1:'+str(ws.get('listen_port') or '$WS_PORT'),
                'panel_rule':'面板域名 -> HTTP -> 127.0.0.1:'+str(self.port or '$PANEL_PORT'),
                'note':'请在 Cloudflare Zero Trust 控制台自行配置；程序不会修改 Tunnel、DNS 或账户。'}

    def detail(self, token, action):
        import panel
        panel.authorize(self.c,token)
        if action=='serverdiag':
            with self.c.gate('diagnostics'):return panel.get_server_diagnostics()
        if action=='status':
            state=self.c.active.snapshot();nodes=self.nodes(token)
            mem={}
            for line in Path('/proc/meminfo').read_text().splitlines():
                k,v=line.split(':',1);mem[k]=int(v.split()[0])
            total=mem.get('MemTotal',0);used=max(0,total-mem.get('MemAvailable',0))
            return {'xray':self._unit_active(state['services'].get('xray',{})),
                    'tunnel':self._unit_active(state['services'].get('cloudflared',{})),
                    'node_a':any(n['type']=='ws' and panel.port_active(n['listen_port']) for n in nodes),
                    'node_b':any(n['type']=='reality' and panel.port_active(n['listen_port']) for n in nodes),
                    'reality_enabled':any(n['type']=='reality' for n in nodes),
                    'memory_used':str(round(used/1024))+' MiB','memory_total':str(round(total/1024))+' MiB','memory_percent':round(used*100/total) if total else 0}
        raise AuthError('unknown detailed operation')

    def _permits(self):
        if not hasattr(self,'permits'):self.permits={};self.permit_lock=threading.Lock()
        return self.permits

    def _permit(self, token, payload):
        import secrets,hashlib
        self._permits()
        with self.permit_lock:
            now=time.monotonic();self.permits={k:v for k,v in self.permits.items() if v['expires']>now}
            if len(self.permits)>=16:raise Busy('confirmation capacity reached')
            ident=secrets.token_hex(32);payload.update(epoch=self.c.auth.validate(token),session=hashlib.sha256(token.encode()).hexdigest(),expires=now+120)
            import copy
            self.permits[ident]=copy.deepcopy(payload);return ident

    def _consume(self, token, ident):
        import hashlib
        self._permits()
        with self.permit_lock:r=self.permits.pop(ident,None)
        if not r or r['expires']<=time.monotonic() or r['epoch']!=self.c.auth.validate(token) or r['session']!=hashlib.sha256(token.encode()).hexdigest():raise AuthError('expired or mismatched confirmation')
        return r

    def prepare_service(self, token, ident, enabled):
        from auth import loads
        if type(enabled) is not bool:raise AuthError('invalid switch value')
        modules=self.modules(token)['modules']
        selected=[m for m in modules if (m['id']==ident or ident=='all') and m.get('controllable') and m['active']!=enabled]
        if not selected:raise AuthError('no configured services selected')
        xray_selected=[m for m in selected if m['id'] in ('ws','xhttp','reality')]
        cloud_selected=[m for m in selected if m['id']=='cloudflared']
        if xray_selected:
            saved_raw=self.store.read('disabled-inbounds.json',missing=True)
            saved=loads(saved_raw) if saved_raw else {}
            data=self._configuration();bytag={i.get('tag'):i for i in data['inbounds'] if i.get('tag')}
            replacements={};new_saved=dict(saved)
            for m in xray_selected:
                tag={'ws':'vps-monitor-ws','xhttp':'vps-monitor-xhttp','reality':'vps-monitor-reality'}[m['id']]
                if tag not in self.owned():raise AuthError('该入站为用户配置，不能自动接管或停止共享 Xray')
                if enabled:
                    if tag in bytag:continue
                    if tag not in saved:raise AuthError('没有已验证的停用入站配置')
                    replacements[tag]=saved[tag];new_saved.pop(tag,None)
                elif tag in bytag:
                    replacements[tag]=None;new_saved[tag]=bytag[tag]
            if replacements:
                # Save definitions before disabling; they are inert, never written
                # into Xray without a separately validated confirmed transaction.
                preview=self.preview_mapping(token,replacements)
                with self.permit_lock:
                    self.permits[preview['confirmation']]['cloud_after']=enabled if cloud_selected else None
                    self.permits[preview['confirmation']]['disabled_after']=new_saved
                return preview
        permit=self._permit(token,{'op':'service','services':[m['id'] for m in cloud_selected],'enabled':enabled})
        return {'confirmation':permit,'warning':'确认'+('启动' if enabled else '停止')+' '+', '.join(m['name'] for m in selected)+'？停止会中断相应连接。未选择的用户入站保持不变。'}

    def apply_service(self, token, ident):
        r=self._consume(token,ident)
        if r['op']=='config':
            result=self._apply_record(token,r)
            if r.get('cloud_after') is not None:
                try:self.c.active.set_service('cloudflared',r['cloud_after'])
                except Exception as exc:
                    raise AuthError('Xray 已提交，但 Cloudflared 切换失败；请刷新查看真实状态，不要盲目重试') from exc
            return result
        if r['op']!='service':raise AuthError('confirmation type mismatch')
        return {'results':[self.c.active.set_service(name,r['enabled']) for name in r['services']]}

    def schema(self, token, kind):
        self.c.auth.validate(token)
        if kind not in ('ws','xhttp','reality'):raise AuthError('unsupported protocol')
        fields=[{'name':'port','label':'监听端口','required':True,'help':'1–65535，由你指定，无默认值'},
                {'name':'listen','label':'监听地址','required':True,'help':'填写明确的 IPv4/IPv6 地址'},
                {'name':'uuid','label':'客户端 UUID','required':True,'help':'填写现有或自行生成的有效 UUID'}]
        if kind in ('ws','xhttp'):
            fields.extend([{'name':'path','label':'传输路径','required':True,'help':'以 / 开头，禁止空白'},
                           {'name':'security','label':'源站安全类型','required':True,'help':'none 或 tls；Cloudflare 边缘 TLS 不等于源站 TLS'},
                           {'name':'certificate','label':'TLS 证书文件','required':False,'help':'tls 时必填，服务器现有文件路径'},
                           {'name':'keyfile','label':'TLS 私钥文件','required':False,'help':'tls 时必填，不上传文件内容'}])
        if kind=='xhttp':fields.append({'name':'mode','label':'XHTTP mode','required':True,'help':'auto / packet-up / stream-up / stream-one；由当前 Xray 自测验证'})
        if kind=='reality':
            fields.extend([{'name':'target','label':'REALITY target','required':True,'help':'明确的 host:port'},
                           {'name':'sni','label':'serverName','required':True,'help':'与你的 target 相容的域名'},
                           {'name':'private_key','label':'REALITY 私钥','required':True,'secret':True,'help':'当前 Xray 支持的 X25519 私钥，仅用于候选配置'},
                           {'name':'short_id','label':'Short ID','required':True,'help':'偶数长度十六进制，最多16字符'}])
        fields.extend([{'name':'public_host','label':'客户端连接地址','required':True,'help':'真实公网域名/IP，不从监听地址推断'},
                       {'name':'public_port','label':'客户端连接端口','required':True,'help':'真实入口端口，不从源站端口推断'}])
        if kind=='reality':fields.append({'name':'public_key','label':'REALITY 公钥','required':True,'help':'必须与填写私钥匹配，客户端使用；不会猜测公钥'})
        for f in fields:f.setdefault('value','')
        return {'title':{'ws':'VLESS + WebSocket','xhttp':'VLESS + XHTTP','reality':'VLESS + REALITY（RAW/TCP）'}[kind],
                'description':'不支持 WS + REALITY 组合。参数无自动猜测；必须在当前 Xray 版本自测成功后才可确认应用。现有非本项目入站不会接管。','fields':fields}

    def _inbound(self, kind, v):
        import ipaddress,uuid,re
        if not isinstance(v,dict):raise AuthError('parameter object required')
        try:
            port=int(v['port']);listen=str(ipaddress.ip_address(v['listen']));uid=str(uuid.UUID(v['uuid']))
        except (ValueError,TypeError,KeyError):raise AuthError('invalid port/listen/UUID') from None
        if not 1<=port<=65535:raise AuthError('port outside 1..65535')
        tag={'ws':'vps-monitor-ws','xhttp':'vps-monitor-xhttp','reality':'vps-monitor-reality'}.get(kind)
        if not tag:raise AuthError('unsupported protocol')
        stream={'network':'ws' if kind=='ws' else 'xhttp' if kind=='xhttp' else 'raw'}
        if kind in ('ws','xhttp'):
            path=v.get('path','');security=v.get('security')
            if not path.startswith('/') or len(path)>512 or any(c.isspace() for c in path):raise AuthError('invalid transport path')
            if security not in ('none','tls'):raise AuthError('unsupported security; WS/XHTTP REALITY combinations not generated')
            stream['security']=security
            settings={'path':path}
            if kind=='xhttp':
                if v.get('mode') not in ('auto','packet-up','stream-up','stream-one'):raise AuthError('invalid XHTTP mode')
                settings['mode']=v['mode']
            stream['wsSettings' if kind=='ws' else 'xhttpSettings']=settings
            if security=='tls':
                for f in ('certificate','keyfile'):
                    p=Path(v.get(f,''))
                    if not p.is_absolute() or p.is_symlink() or not p.is_file():raise AuthError('existing regular TLS files required')
                stream['tlsSettings']={'certificates':[{'certificateFile':v['certificate'],'keyFile':v['keyfile']}]}
        else:
            if not re.fullmatch(r'[A-Za-z0-9.-]+:[0-9]{1,5}',v.get('target','')):raise AuthError('explicit host:port target required')
            if not 1<=int(v['target'].rsplit(':',1)[1])<=65535:raise AuthError('invalid target port')
            if not re.fullmatch(r'[A-Za-z0-9.-]{1,253}',v.get('sni','')):raise AuthError('serverName required')
            key=v.get('private_key','');short=v.get('short_id','')
            if not re.fullmatch(r'[A-Za-z0-9_-]{43}',key) or not re.fullmatch(r'(?:[0-9a-fA-F]{2}){1,8}',short):raise AuthError('invalid REALITY key or short ID')
            stream.update(security='reality',realitySettings={'target':v['target'],'serverNames':[v['sni']],'privateKey':key,'shortIds':[short]})
        return {'tag':tag,'listen':listen,'port':port,'protocol':'vless','settings':{'clients':[{'id':uid}],'decryption':'none'},'streamSettings':stream}

    def preview(self, token, kind, values):
        import re,ipaddress
        inbound=self._inbound(kind,values)
        host=values.get('public_host','')
        try:ipaddress.ip_address(host)
        except ValueError:
            if not re.fullmatch(r'[A-Za-z0-9.-]{1,253}',host):raise AuthError('真实客户端连接域名/IP 必填')
        try:port=int(values.get('public_port',''))
        except (ValueError,TypeError):raise AuthError('客户端连接端口必填') from None
        if not 1<=port<=65535:raise AuthError('客户端端口范围错误')
        metadata={'host':host,'port':port,'listen_port':inbound['port']}
        if kind=='reality':
            if not re.fullmatch(r'[A-Za-z0-9_-]{43}',values.get('public_key','')):raise AuthError('REALITY 公钥格式错误')
            # Derive the public key locally using already-required cryptography,
            # never spawn xray x25519 with private key argv.
            import base64
            from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
            from cryptography.hazmat.primitives import serialization
            raw=base64.urlsafe_b64decode(values['private_key']+'=')
            derived=X25519PrivateKey.from_private_bytes(raw).public_key().public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw)
            expected=base64.urlsafe_b64encode(derived).decode().rstrip('=')
            if expected!=values['public_key']:raise AuthError('REALITY 公私钥不匹配')
            metadata.update(address=host,public_key=expected)
        preview=self.preview_mapping(token,{inbound['tag']:inbound})
        with self.permit_lock:self.permits[preview['confirmation']]['node_metadata']={kind:metadata}
        return preview

    def preview_mapping(self, token, replacements):
        from auth import dumps
        import copy,hashlib
        self.c.auth.validate(token)
        x=self.c.xray
        if x is None:raise AuthError('Xray task isolation/test backend not configured')
        if getattr(x,'single_writer',False) is not True:raise AuthError('single-writer authority not explicitly configured')
        with x.mutex,self.store.transaction():
            old,_=x._read();data=__import__('auth').loads(old);owned=self.owned()
            pending=x.pending()
            if pending and pending['stage'] not in x.TERMINAL:raise AuthError('unfinished transaction blocks new candidate')
            present={i.get('tag'):i for i in data['inbounds'] if isinstance(i,dict) and i.get('tag')}
            for tag in replacements:
                if tag in present and tag not in owned:raise AuthError('existing inbound is not project-owned')
            candidate=copy.deepcopy(data)
            candidate['inbounds']=[replacements.get(i.get('tag'),i) for i in data['inbounds'] if i.get('tag') not in replacements or replacements[i.get('tag')] is not None]
            candidate['inbounds'].extend(v for k,v in replacements.items() if k not in present and v is not None)
            ports=[i.get('port') for i in candidate['inbounds']]
            if len(ports)!=len(set(ports)):raise AuthError('inbound port conflict')
            for tag,inbound in replacements.items():
                if inbound and (tag not in present or inbound['port']!=present[tag]['port']):self.check_port(inbound['port'],inbound.get('listen','127.0.0.1'))
            raw=dumps(candidate)
            with self.c.gate('xray-test'):x.test(raw)
            if x.fingerprint(x._read()[0])!=x.fingerprint(old):raise AuthError('external change during preview')
            summary=[]
            for tag,new in replacements.items():
                before=present.get(tag)
                summary.append(tag+': '+str(before.get('port') if before else '不存在')+' -> '+str(new.get('port') if new else '关闭'))
            # Candidate bytes remain server-side; UI diff never prints private keys.
            permit=self._permit(token,{'op':'config','hash':x.fingerprint(old),'candidate_hash':x.fingerprint(raw),'replacements':replacements})
            return {'confirmation':permit,'diff':'\n'.join(summary),'candidate_hash':x.fingerprint(raw),'warning':'候选已通过 Xray 自测。应用会启动/重启 Xray，可能中断现有连接；此确认仅用于本候选，120秒有效。'}

    @staticmethod
    def check_port(port,listen):
        import socket,ipaddress
        if type(port) is not int or not 1<=port<=65535:raise AuthError('invalid port')
        ip=ipaddress.ip_address(listen)
        s=socket.socket(socket.AF_INET6 if ip.version==6 else socket.AF_INET,socket.SOCK_STREAM)
        try:s.bind((str(ip),port))
        except OSError:raise AuthError('port is occupied or bind address unavailable') from None
        finally:s.close()

    def port_preview(self, token, ident, value):
        import copy
        try:port=int(value)
        except (ValueError,TypeError):raise AuthError('invalid port') from None
        data=self._configuration()
        for inbound in data['inbounds']:
            if self.node_id(inbound)==ident:
                tag=inbound.get('tag')
                if tag not in self.owned():raise AuthError('user-owned inbound cannot be changed')
                updated=copy.deepcopy(inbound);updated['port']=port
                return self.preview_mapping(token,{tag:updated})
        raise AuthError('port not found')

    def apply_candidate(self, token, ident):
        r=self._consume(token,ident)
        if r['op']!='config':raise AuthError('confirmation type mismatch')
        return self._apply_record(token,r)

    def _apply_record(self, token, r):
        x=self.c.xray
        if x is None or getattr(x,'single_writer',False) is not True:raise AuthError('single-writer Xray backend unavailable')
        if x.fingerprint(x._read()[0])!=r['hash']:raise AuthError('config changed after preview')
        permit=x.confirm(token)
        result=x.configure(token,permit['confirmation'],r['replacements'])
        if hasattr(self.c.active,'desired'):
            with self.c.active.lock:self.c.active.desired['xray']=True
        if 'node_metadata' in r:
            from auth import dumps
            prefs=self.preferences(token);prefs.setdefault('node_metadata',{}).update(r['node_metadata'])
            self.store.write('panel-preferences.json',dumps(prefs))
        if 'disabled_after' in r:
            from auth import dumps
            self.store.write('disabled-inbounds.json',dumps(r['disabled_after']))
        return result


class InstallUnavailable(AuthError):
    """An operator prerequisite is missing; retrying the same request cannot fix it."""


class ModuleInstaller:
    """Built-in official release sources; no remotely downloaded shell execution.

    Release asset must have GitHub's sha256 digest; releases lacking it are refused.
    Programs install without rewriting existing files, unit or user configuration.
    Missing unit/config remains visible as incomplete, never reported ready.
    """
    SOURCES={'xray':('XTLS/Xray-core','Xray-linux-64.zip','Xray-linux-arm64-v8a.zip'),
             'cloudflared':('cloudflare/cloudflared','cloudflared-linux-amd64','cloudflared-linux-arm64')}
    PANEL_SHA256='214fcbc66f104aa7fbe6caea2f4e3c7ff6f9ee5c00134dcf9eb447daaebba771'
    LIMIT=50*1024*1024
    STORE_UID = 0

    @staticmethod
    def store_bin(store):
        if (not isinstance(store, dict) or not isinstance(store.get('directory'), str)
                or '\0' in store['directory'] or not isinstance(store.get('releases'), dict)):
            raise InstallUnavailable('模块暂存清单格式错误。')
        root = Path(store['directory'])
        if not root.is_absolute() or '..' in root.parts or root == root.parent:
            raise InstallUnavailable('模块暂存目录必须是独立的绝对路径。')
        return root / 'bin'

    def __init__(self, backend, runner, program_dir=Path('/usr/local/bin'), *, store=None):
        self.backend,self.c,self.runner=backend,backend.c,runner
        self.store = store
        self.program_dir = self.store_bin(store) if store is not None else Path(program_dir)

    @classmethod
    def _name(cls, service):
        if service in ('ws','xhttp','reality'):
            return 'xray'
        if service not in (*cls.SOURCES,'panel'):
            raise AuthError('unsupported module')
        return service

    @classmethod
    def _asset(cls, name):
        import platform
        arch = platform.machine()
        if arch not in ('x86_64','aarch64'):
            raise InstallUnavailable('当前 CPU 架构没有可用的模块包。')
        return cls.SOURCES[name][1 if arch=='x86_64' else 2]

    @contextmanager
    def _package(self, name):
        """Validate the admin's pinned release against the actual opened file."""
        import re, stat
        asset = self._asset(name)
        root = self.program_dir.parent
        rec = self.store['releases'].get(name, {})
        if (not isinstance(rec, dict) or rec.get('asset') != asset
                or not isinstance(rec.get('version'), str)
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}',rec['version'])
                or any(not isinstance(rec.get(k), str) or not re.fullmatch('[0-9a-f]{64}',rec[k])
                       for k in ('sha256','binary_sha256'))
                or type(rec.get('size')) is not int or not 0 < rec['size'] <= self.LIMIT
                or (name == 'cloudflared' and rec['sha256'] != rec['binary_sha256'])):
            raise InstallUnavailable('当前架构缺少经过隔离验证的模块版本。')
        try:
            parent = root.lstat()
            dest = self.program_dir.lstat()
            if (root.resolve(strict=True) != root or not stat.S_ISDIR(parent.st_mode)
                    or parent.st_uid != self.STORE_UID or parent.st_mode & 0o022
                    or not stat.S_ISDIR(dest.st_mode) or dest.st_uid != os.geteuid()
                    or stat.S_IMODE(dest.st_mode) != 0o700):
                raise InstallUnavailable('模块暂存目录须由管理员维护，bin 须由面板用户独占（0700）。')
            fd = os.open(root / (name+'.pkg'), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except (OSError, RuntimeError):
            raise InstallUnavailable('无法打开固定暂存目录或模块包，请管理员核对。') from None
        with os.fdopen(fd, 'rb') as source:
            st = os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != self.STORE_UID
                    or stat.S_IMODE(st.st_mode) != 0o444 or st.st_size != rec['size']):
                raise InstallUnavailable('暂存包须为管理员持有的只读普通文件（0444），大小与清单一致。')
            url = 'https://github.com/'+self.SOURCES[name][0]+'/releases/download/'+rec['version']+'/'+asset
            yield source, {'name':name, 'asset':asset, 'version':rec['version'], 'url':url,
                           'digest':rec['sha256'], 'size':rec['size'], 'binary_sha256':rec['binary_sha256']}

    def _check_target(self, name):
        import shutil
        directory = Path(__file__).parent if name=='panel' else self.program_dir
        target = directory / ('panel.py' if name=='panel' else name)
        if os.path.lexists(target) or (name!='panel' and shutil.which(name)):
            raise InstallUnavailable('模块程序已存在，不会重复安装或覆盖。')
        if not os.access(directory,os.W_OK|os.X_OK):
            raise InstallUnavailable('模块安装目录不可写。')
        if shutil.disk_usage(directory).free < self.LIMIT*3:
            raise InstallUnavailable('安装目录可用空间不足 150 MiB。')
        return target

    def _publish_package(self, token, record):
        """Copy and hash the measured bytes before publishing a non-overwriting link."""
        import tempfile
        release = record['release']
        name = release['name']
        with self._package(name) as (inp, current):
            if current != release or record['directory'] != self.program_dir:
                raise InstallUnavailable('模块版本或安装位置已改变，请重新确认。')
            target = self._check_target(name)
            with tempfile.NamedTemporaryFile(dir=self.program_dir,prefix='.install-') as out:
                self._copy_verified(inp, out, release)
                os.fchmod(out.fileno(),0o700)
                os.fsync(out.fileno())
                self.c.gate.checkpoint()
                if self.c.auth.validate(token)!=record['epoch'] or time.monotonic()>=record['expires']:
                    raise AuthError('安装确认已失效，请重新确认。')
                try:
                    os.link(out.name,target,follow_symlinks=False)
                except FileExistsError:
                    raise InstallUnavailable('程序路径已存在，拒绝覆盖。') from None
            directory = os.open(self.program_dir,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            try:os.fsync(directory)
            finally:os.close(directory)
        label = 'Xray' if name=='xray' else 'Cloudflared'
        return {'program_installed':True,'version':release['version'],'ready':False,
                'next':'已安装 '+label+' '+release['version']+' 程序。请核对 systemd 服务及配置，未自动启动。'}

    def _copy_verified(self, inp, out, release):
        import hashlib
        digest = hashlib.sha256()
        size = release['size']
        os.posix_fadvise(inp.fileno(),0,0,os.POSIX_FADV_RANDOM)
        while out.tell() < size:
            self.c.gate.checkpoint()
            block = inp.read(min(131072,size-out.tell()))
            if not block:break
            out.write(block)
            digest.update(block)
            # Both the source and destination page cache count towards the VPS limit.
            if out.tell() % 2097152 == 0 or out.tell() == size:
                out.flush()
                os.fsync(out.fileno())
                for stream in (inp,out):
                    os.posix_fadvise(stream.fileno(),0,0,os.POSIX_FADV_DONTNEED)
        if out.tell()!=size or inp.read(1) or digest.hexdigest()!=release['binary_sha256']:
            raise InstallUnavailable('模块程序摘要校验失败，未安装。')

    def _download(self,url,destination,limit):
        import urllib.request,urllib.parse
        parsed=urllib.parse.urlsplit(url)
        if parsed.scheme!='https' or parsed.hostname not in ('api.github.com','github.com','raw.githubusercontent.com'):
            raise AuthError('untrusted module source')
        req=urllib.request.Request(url,headers={'User-Agent':'vps-monitor-lite/1.0','Accept':'application/vnd.github+json'})
        # urllib redirect targets must also be HTTPS; GitHub release assets use
        # release-assets.githubusercontent.com, never arbitrary redirect origins.
        class Redirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self,req,fp,code,msg,headers,newurl):
                target=urllib.parse.urlsplit(newurl)
                if target.scheme!='https' or target.hostname not in ('github.com','api.github.com','raw.githubusercontent.com','release-assets.githubusercontent.com','objects.githubusercontent.com'):
                    raise AuthError('untrusted download redirect')
                return super().redirect_request(req,fp,code,msg,headers,newurl)
        opener=urllib.request.build_opener(Redirect())
        total=0;deadline=time.monotonic()+90
        with opener.open(req,timeout=10) as response,open(destination,'xb') as output:
            os.chmod(destination,0o600)
            while True:
                self.c.gate.checkpoint()
                if time.monotonic()>deadline:raise Busy('module download timeout')
                raw=response.read(min(65536,limit-total+1))
                if not raw:break
                total+=len(raw)
                if total>limit:raise AuthError('module download size limit')
                output.write(raw)
            output.flush();os.fsync(output.fileno())
        if total==0:raise AuthError('empty module download')

    def prepare(self,token,service):
        import tempfile
        from auth import loads
        self.c.auth.validate(token)
        name = self._name(service)
        if name=='panel':
            # Match the reviewed integration revision, never fetch mutable main.
            release={'name':name,'url':'https://raw.githubusercontent.com/universeglitch/vps-monitor-lite/b090bc233945d7c436c1e692b72265b139488478/panel.py',
                     'digest':self.PANEL_SHA256,'asset':'panel.py'}
        elif self.store is not None:
            with self.c.gate('module-metadata'), self._package(name) as (_, release):
                return self._offer(token, service, release)
        else:
            # The metadata benchmark still queries the official upstream sources.
            repo,asset=self.SOURCES[name][0],self._asset(name)
            with self.c.gate('module-metadata'),tempfile.TemporaryDirectory(prefix='vps-module-meta-') as tmp:
                path=Path(tmp)/'release.json';self._download('https://api.github.com/repos/'+repo+'/releases/latest',path,262144)
                metadata=loads(path.read_bytes())
            matches=[a for a in metadata.get('assets',[]) if a.get('name')==asset]
            if len(matches)!=1:raise AuthError('official release asset missing')
            a=matches[0];digest=a.get('digest','')
            if not __import__('re').fullmatch('sha256:[0-9a-f]{64}',digest):raise AuthError('official release lacks verifiable SHA256 digest')
            if type(a.get('size')) is not int or not 0<a['size']<=self.LIMIT:raise AuthError('release size unsupported')
            release={'name':name,'url':a['browser_download_url'],'digest':digest[7:],'asset':asset,'version':metadata.get('tag_name')}
        return self._offer(token,service,release)

    def _offer(self, token, service, release):
        name = release['name']
        missing = [{'xray':'Xray 程序','cloudflared':'Cloudflared 程序','panel':'详细面板文件'}[name]]
        if self.store is not None and name != 'panel':
            modules = [m for m in self.backend.modules(token)['modules']
                       if m['id']==service or (service=='xray' and self._name(m['id'])=='xray')]
            if any(m['installed'] for m in modules):
                raise InstallUnavailable('模块程序已存在，不会重复安装或覆盖。')
            unit = modules[0]['unit_installed']
            if unit is not True:
                missing.append('systemd 服务单元' if unit is False else 'systemd 服务状态待核对')
            if not any(m['configured'] for m in modules):
                missing.append(('Xray' if service=='xray' else modules[0]['name'])+' 配置（未识别）')
        permit = self.backend._permit(token, {'op':'install', 'service':service, 'release':release,
                                              'directory':self.program_dir})
        return {'confirmation':permit,'missing':missing,'source':release['url'],'version':release.get('version'),
                'sha256':release['digest'], 'binary_sha256':release.get('binary_sha256'),
                'warning':'只安装程序文件，不创建服务、不改写配置，也不会自动启动代理。'}

    def preflight(self, service):
        """Check HTTP installation prerequisites before issuing any confirmation."""
        name = self._name(service)
        required = ['install-'+name] if name=='panel' else ['module-metadata','install-'+name]
        missing = [key for key in [*required,'login'] if not self.c.gate.profiles.get(key)]
        if not self.c.gate.reserve:missing.append('reserve')
        if missing:raise InstallUnavailable('缺少实测安装预算：'+ '、'.join(missing)+'。请管理员完成测量后再安装。')
        if name!='panel' and self.store is None:
            raise InstallUnavailable('请管理员先配置经过隔离验证的模块暂存清单。')
        self._check_target(name)

    def installation_issue(self, name):
        """Read-only prerequisites for a missing program. Never calls prepare()."""
        try:
            self.preflight(name)
            with self._package(name):
                return ''
        except InstallUnavailable as exc:
            return str(exc)
        except OSError:
            return '无法检查暂存目录，请管理员核对路径和权限。'

    def _consume(self, token, confirmation, service):
        if not isinstance(confirmation, str):raise AuthError('invalid confirmation')
        record = self.backend._consume(token, confirmation)
        if record['op']!='install':raise AuthError('confirmation type mismatch')
        if service is not None and record['service']!=service:
            raise AuthError('module confirmation mismatch')
        return record

    def cancel(self, token, confirmation, service):
        self._consume(token, confirmation, service)
        return {'cancelled':True}

    def execute(self,token,confirmation,service=None):
        r = self._consume(token,confirmation,service)
        release=r['release'];name=release['name']
        if 'binary_sha256' in release and self.store is None:
            raise InstallUnavailable('模块暂存清单不可用，请重新确认。')
        if name!='panel' and self.store is not None:
            with self.c.gate('install-'+name):
                return self._publish_package(token,r)
        import tempfile,hashlib,zipfile,shutil,stat
        with self.c.gate('install-'+name),tempfile.TemporaryDirectory(prefix='vps-module-') as tmp:
            if shutil.disk_usage(self.program_dir if name!='panel' else Path(__file__).parent).free < self.LIMIT*3:
                raise Busy('insufficient staging/rollback disk margin')
            archive=Path(tmp)/'asset';self._download(release['url'],archive,self.LIMIT if name!='panel' else 262144)
            with open(archive,'rb') as downloaded:
                digest=hashlib.file_digest(downloaded,'sha256').hexdigest()
            if digest!=release['digest']:raise AuthError('module SHA256 mismatch')
            source=archive
            if name=='xray':
                with zipfile.ZipFile(archive) as z:
                    entries=[i for i in z.infolist() if i.filename=='xray']
                    if len(entries)!=1 or not 0<entries[0].file_size<=self.LIMIT:raise AuthError('invalid Xray archive')
                    item=entries[0]
                    if stat.S_ISLNK(item.external_attr>>16):raise AuthError('archive link rejected')
                    source=Path(tmp)/'binary'
                    with z.open(item) as inp,open(source,'xb') as out:
                        size=0
                        while True:
                            raw=inp.read(65536)
                            if not raw:break
                            size+=len(raw)
                            if size>self.LIMIT:raise AuthError('extracted size limit')
                            self.c.gate.checkpoint();out.write(raw)
                        out.flush();os.fsync(out.fileno())
            if name=='panel':
                compile(source.read_text(), 'downloaded-panel.py','exec')
                target=Path(__file__).with_name('panel.py')
            else:
                os.chmod(source,0o700)
                self.runner.run([str(source),'version' if name=='xray' else '--version'],timeout=15)
                target=self.program_dir/name
            # Never clobber an existing binary, config or currently imported module.
            if target.exists() or target.is_symlink():raise AuthError('module path exists; refusing overwrite')
            fd,staged=tempfile.mkstemp(prefix='.vps-module-',dir=target.parent)
            try:
                with os.fdopen(fd,'wb',closefd=False) as out,open(source,'rb') as inp:
                    shutil.copyfileobj(inp,out,65536);out.flush();os.fchmod(fd,0o644 if name=='panel' else 0o755);os.fsync(fd)
                os.link(staged,target,follow_symlinks=False)
                d=os.open(target.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
                try:os.fsync(d)
                finally:os.close(d)
            finally:
                os.close(fd);os.unlink(staged)
            if name=='panel':return {'program_installed':True,'restart_management_required':True,'ready':False}
            # Actual version test + presence checks; missing units/config are not success.
            check=self.c.discovery.inspect(name)
            return {'program_installed':True,'ready':False,'discovery':check,'next':'配置/unit 就绪及启动验证后才可出现在正常服务列表'}
