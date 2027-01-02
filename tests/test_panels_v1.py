import contextlib
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from auth import Auth, AuthError, Busy, Store
from function import Coordinator, Discovery, InstallUnavailable, ModuleInstaller, PanelBackend, XrayTransaction
from tests.module_store_fixture import staged_modules
from active import Active
import panel

P='synthetic-test-password-123'
class Gate:
    def __call__(self,kind):return contextlib.nullcontext()
    def checkpoint(self,*a):pass
class FakeService:
    readiness=lambda *a:None
    def __init__(self):self.calls=[]
    def snapshot(self):return {'services':{'xray':{'installed':True,'active':True},'cloudflared':{'installed':False,'active':False}},'heartbeat':False}
    def inspect(self,name):return {'installed':True,'active':True}
    def apply_xray(self,was_active,rollback=False):self.calls.append(('apply',was_active,rollback))
    def set_service(self,name,enabled):self.calls.append((name,enabled));return {}


class ServerDiagnosticsTests(unittest.TestCase):
    def diagnose(self, connect):
        self.elapsed = 0.0
        records = ('2001:db8::1 STREAM example.test\n2001:db8::1 DGRAM\n'
                   '2001:db8::2 STREAM\n192.0.2.1 STREAM\n')
        with (mock.patch.object(panel, 'server_diag_cache', {}),
              mock.patch.object(panel.shutil, 'which', return_value='/usr/bin/getent'),
              mock.patch.object(panel.subprocess, 'run', return_value=mock.Mock(returncode=0, stdout=records)),
              mock.patch.object(panel.socket, 'create_connection', side_effect=connect),
              mock.patch.object(panel.urllib.request, 'urlopen', side_effect=OSError),
              mock.patch.object(panel.time, 'monotonic', side_effect=lambda: self.elapsed)):
            return panel.get_server_diagnostics()

    def test_unreachable_first_family_falls_back_within_tcp_deadline(self):
        attempts = []
        def connect(endpoint, timeout):
            attempts.append((endpoint, timeout))
            if endpoint[0] != '192.0.2.1':
                self.elapsed += timeout
                raise TimeoutError
            return contextlib.nullcontext()
        result = self.diagnose(connect)
        self.assertEqual([ep for ep, _ in attempts], [('2001:db8::1', 443), ('192.0.2.1', 443)])
        self.assertLessEqual(sum(t for _, t in attempts), 2.5)
        self.assertTrue(result['tcp'].startswith('正常'))
        self.assertIn('IPv4', result['tcp'])

    def test_neither_family_reachable_is_not_a_success(self):
        result = self.diagnose(TimeoutError)
        self.assertTrue(result['dns'].startswith('正常'))
        self.assertTrue(result['tcp'].startswith('失败'))


class PanelTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.a=Auth(self.root/'vault',gate=Gate());self.a.initialize(P,P,local_authority=True);self.token=self.a.login(P,source='test')
        self.service=FakeService();self.config=self.root/'xray.json'
        self.inbound={'tag':'vps-monitor-ws','listen':'127.0.0.1','port':19191,'protocol':'vless','settings':{'clients':[{'id':'11111111-1111-4111-8111-111111111111'}]},'streamSettings':{'network':'ws','security':'none','wsSettings':{'path':'/actual'}}}
        self.config.write_text(json.dumps({'inbounds':[self.inbound],'outbounds':[{'protocol':'freedom'}]}))
        self.metadata=self.root/'panel-config.json';self.metadata.write_text(json.dumps({'ws':{'host':'example.test','port':443,'listen_port':19191}}))
        self.x=XrayTransaction(self.a.store,self.config,Gate(),lambda raw:None,self.service,self.a.validate);self.x.single_writer=True
        self.c=Coordinator(self.a,self.service,Gate(),xray=self.x)
        self.backend=PanelBackend(self.c,self.metadata,18999)
    def tearDown(self):self.a.close();self.tmp.cleanup()
    def test_import_no_legacy_auth_files_and_no_listener(self):
        style,html,script=panel.render_components()
        self.assertNotIn('访客网络信息',html)
        self.assertIn('VPS 出站网络检测',html);self.assertIn('browserTargets',script)
        self.assertNotIn('loginForm',html);self.assertNotIn('main.PAGE',Path(panel.__file__).read_text())
        self.assertNotIn('ThreadingHTTPServer((',Path(panel.__file__).read_text())
    def test_default_persisted(self):
        self.backend.preferences(self.token,'panel')
        b=PanelBackend(self.c,self.metadata)
        self.assertEqual(b.preferences(self.token)['default_panel'],'panel')
        self.assertEqual(self.service.calls,[])
    def test_node_hidden_without_real_config(self):
        self.config.write_text('{"inbounds":[]}')
        self.assertEqual(self.backend.nodes(self.token),[])
    def test_name_changes_only_metadata(self):
        before=self.config.read_bytes();node=self.backend.nodes(self.token)[0]
        self.backend.rename(self.token,node['id'],'用户节点')
        self.assertEqual(self.backend.nodes(self.token)[0]['name'],'用户节点')
        self.assertEqual(before,self.config.read_bytes())
    def test_no_secret_or_qr_preload(self):
        nodes=self.backend.nodes(self.token);self.assertNotIn('uri',nodes[0])
        script=panel.render_components()[2]
        self.assertNotIn('?action=qr',script)
        self.assertIn("image.removeAttribute('src')",script)
        self.assertIn('二维码需点击眼睛',panel.render_components()[1])
        self.assertEqual(self.service.calls,[])
    def test_qr_on_demand_auth(self):
        node=self.backend.nodes(self.token)[0]
        qr=self.backend.qr(self.token,node['id']);self.assertTrue(qr)
        with self.assertRaises(AuthError):self.backend.qr('invalid',node['id'])
    def test_unowned_port_rejected(self):
        node=self.backend.nodes(self.token)[0]
        with self.assertRaises(AuthError):self.backend.port_preview(self.token,node['id'],19192)
    def test_preview_candidate_bound_and_cancel_no_change(self):
        from auth import dumps
        self.a.store.write('xray-owned.json',dumps(['vps-monitor-ws']))
        before=self.config.read_bytes();node=self.backend.nodes(self.token)[0]
        with mock.patch.object(self.backend,'check_port'):
            p=self.backend.port_preview(self.token,node['id'],19192)
        self.assertEqual(before,self.config.read_bytes());self.assertEqual(self.service.calls,[])
        self.backend.apply_candidate(self.token,p['confirmation'])
        self.assertEqual(json.loads(self.config.read_text())['inbounds'][0]['port'],19192)
        with self.assertRaises(AuthError):self.backend.apply_candidate(self.token,p['confirmation'])
    def test_unsupported_protocol_no_change(self):
        with self.assertRaises(AuthError):self.backend._inbound('ws+reality',{})
    def test_cloud_guide_does_not_mutate(self):
        before=self.metadata.read_bytes();d=self.backend.guide(self.token)
        self.assertIn('example.test -> HTTP -> 127.0.0.1:19191',d['ws_rule'])
        self.assertIn('18999',d['panel_rule']);self.assertEqual(before,self.metadata.read_bytes())

class InstallerTests(PanelTests):
    def prepared_installer(self):
        absent = {name:{'installed':False,'active':False} for name in ModuleInstaller.SOURCES}
        self.service.snapshot=lambda: {'services': absent, 'heartbeat': False}
        return self.enterContext(staged_modules(self.backend, self.root))

    def test_staged_program_requires_confirmation_and_is_not_a_service(self):
        installer = self.prepared_installer()
        before = self.config.read_bytes()
        for service,name in [('ws','xray'),('cloudflared','cloudflared')]:
            installer.preflight(service)
            p = installer.prepare(self.token,service)
            target = installer.program_dir / name
            self.assertFalse(target.exists())
            self.assertEqual(p['version'],'v1')
            self.assertIn('systemd 服务单元',p['missing'])
            self.assertEqual(any('配置' in item for item in p['missing']),service=='cloudflared')
            self.assertEqual(p['binary_sha256']==p['sha256'],service=='cloudflared')
            outcome = installer.execute(self.token,p['confirmation'],service)
            self.assertTrue(outcome['program_installed'])
            self.assertFalse(outcome['ready'])
            self.assertEqual(target.read_bytes(),name.encode()*8000)
            self.assertEqual(target.stat().st_mode & 0o777,0o700)
            with self.assertRaises(AuthError):installer.execute(self.token,p['confirmation'],service)
            with self.assertRaises(InstallUnavailable):installer.preflight(service)
        for m in self.backend.modules(self.token)['modules']:
            if m['id']=='panel':continue
            self.assertTrue(m['installed'])
            self.assertTrue(m['program_installed'])
            self.assertIs(m['unit_installed'],False)
            self.assertIs(m['active'],False)
            self.assertFalse(m['visible'])
            self.assertIn('systemd',m['state'])
        self.assertEqual(self.config.read_bytes(),before)
        self.assertFalse(self.service.calls)

    def test_staged_program_rejects_mismatch_pressure_and_no_clobber(self):
        installer = self.prepared_installer()
        def permit():return installer.prepare(self.token,'reality')['confirmation']
        with self.assertRaises(AuthError):installer.execute(self.token,permit(),'cloudflared')
        ident=permit()
        self.c.gate.memory.sample=lambda: {'available': 69,'pressure': False}
        with self.assertRaises(Busy):installer.execute(self.token,ident,'reality')
        self.c.gate.memory.sample=lambda: {'available': 1000,'pressure': False}
        ident=permit()
        target = installer.program_dir/'xray'
        target.write_bytes(b'existing')
        with self.assertRaises(InstallUnavailable):installer.execute(self.token,ident,'reality')
        self.assertEqual(target.read_bytes(),b'existing')
        target.unlink()
        ident=permit()
        package=target.parent.parent/'xray.pkg'
        package.unlink();package.write_bytes(b'bad!'*8000);package.chmod(0o444)
        with self.assertRaisesRegex(AuthError,'摘要'):installer.execute(self.token,ident,'reality')
        self.assertEqual(list(installer.program_dir.iterdir()),[])

    def test_install_preflight_reports_all_missing_profiles(self):
        installer=self.prepared_installer()
        self.c.gate.profiles={'login':20}
        with self.assertRaisesRegex(InstallUnavailable,'module-metadata.*install-xray'):
            installer.preflight('xhttp')
        self.assertFalse(self.backend._permits())

    def test_confirmation_bound_to_session_service_release_and_deadline(self):
        installer = self.prepared_installer()
        def permit():return installer.prepare(self.token,'ws')['confirmation']
        other = self.a.login(P,source='second')
        with self.assertRaises(AuthError):installer.execute(other,permit(),'ws')
        with self.assertRaises(AuthError):installer.execute(self.token,permit(),'xhttp')
        ident = permit()
        with mock.patch('function.time.monotonic',return_value=self.backend.permits[ident]['expires']):
            with self.assertRaises(AuthError):installer.execute(self.token,ident,'ws')
        ident = permit()
        installer.store['releases']['xray']['version']='v2'
        with self.assertRaises(InstallUnavailable):installer.execute(self.token,ident,'ws')
        with self.assertRaises(AuthError):installer.execute(self.token,ident,'ws')
        self.assertFalse(list(installer.program_dir.iterdir()))

    def test_rechecks_disk_path_and_pressure_before_publication(self):
        installer = self.prepared_installer()
        def permit():return installer.prepare(self.token,'cloudflared')['confirmation']
        ident = permit()
        with mock.patch('shutil.disk_usage',return_value=mock.Mock(free=installer.LIMIT*3-1)):
            with self.assertRaisesRegex(InstallUnavailable,'空间'):installer.execute(self.token,ident,'cloudflared')
        ident = permit()
        with mock.patch('shutil.which',return_value='/usr/bin/cloudflared'):
            with self.assertRaises(InstallUnavailable):installer.execute(self.token,ident,'cloudflared')
        ident = permit()
        def sample():
            # Trigger pressure only after the temporary copy has been written.
            written = any(p.stat().st_size for p in installer.program_dir.iterdir())
            return {'available':1000,'pressure':written}
        self.c.gate.memory.sample = sample
        with self.assertRaises(Busy):installer.execute(self.token,ident,'cloudflared')
        self.assertEqual(list(installer.program_dir.iterdir()),[])
        self.assertFalse(self.service.calls)

    def test_competing_publish_cannot_overwrite_target(self):
        installer = self.prepared_installer()
        ident = installer.prepare(self.token,'xhttp')['confirmation']
        target = installer.program_dir/'xray'
        link = os.link
        def race(*args,**kwargs):
            target.write_bytes(b'other publisher')
            return link(*args,**kwargs)
        with mock.patch('os.link',side_effect=race):
            with self.assertRaises(InstallUnavailable):installer.execute(self.token,ident,'xhttp')
        self.assertEqual(list(installer.program_dir.iterdir()),[target])
        self.assertEqual(target.read_bytes(),b'other publisher')

    def test_untrusted_store_never_falls_back_to_download(self):
        installer = self.prepared_installer()
        installer._download = mock.Mock(side_effect=AssertionError('unexpected download'))
        def refused():
            with self.assertRaises(InstallUnavailable):installer.prepare(self.token,'ws')
            self.assertFalse(self.backend.permits)
        with mock.patch.object(installer,'STORE_UID',-1):refused()
        with mock.patch('platform.machine',return_value='aarch64'):refused()
        package = installer.program_dir.parent/'xray.pkg'
        package.chmod(0o644);refused()
        package.chmod(0o444)
        package.rename(package.with_suffix('.real'))
        package.symlink_to(package.with_suffix('.real'));refused()
        package.unlink();package.with_suffix('.real').rename(package)
        installer.program_dir.chmod(0o750);refused()
        installer.program_dir.chmod(0o700)
        other = installer.program_dir.with_name('other')
        installer.program_dir.rename(other)
        installer.program_dir.symlink_to(other);refused()
        self.assertEqual(list(other.iterdir()),[])

    def test_shared_program_and_configured_running_state_are_distinct(self):
        installer = self.prepared_installer()
        units = {name:{'installed':True,'active':False} for name in installer.SOURCES}
        self.service.snapshot = lambda:{'services':units,'heartbeat':False}
        def modules():return {m['id']:m for m in self.backend.modules(self.token)['modules']}
        self.assertFalse(modules()['ws']['installed'])
        for service in ('reality','cloudflared'):
            offer = installer.prepare(self.token,service)
            self.assertNotIn('systemd 服务单元',offer['missing'])
            installer.execute(self.token,offer['confirmation'],service)
        state = modules()
        self.assertEqual(state['ws']['state'],'已配置但未启动')
        for service in ('xhttp','reality','cloudflared'):
            self.assertEqual(state[service]['state'],'已安装但未配置')
            self.assertFalse(state[service]['visible'])
        units['cloudflared']['active']=True
        cloud = modules()['cloudflared']
        self.assertTrue(cloud['active'])
        self.assertFalse(cloud['visible'])
        self.assertIn('正在运行',cloud['state'])
        self.c.discovery.cloud_config = self.root/'cloud.yml'
        self.c.discovery.cloud_config.write_text('test')
        for unit in units.values():unit['active']=True
        state = modules()
        for service in ('ws','cloudflared'):
            self.assertEqual(state[service]['state'],'正在运行')
            self.assertTrue(state[service]['visible'] and state[service]['active'])
        self.assertFalse(state['reality']['active'])
        self.assertFalse(self.service.calls)

    def test_unavailable_systemd_does_not_hide_installed_program_or_report_stopped(self):
        installer = self.prepared_installer()
        def query(action, unit, *args):
            self.assertEqual(action, 'show')
            return 1, ''
        self.c.active = Active(run=query)
        for service in ('ws','cloudflared'):
            offer = installer.prepare(self.token,service)
            self.assertIn('systemd 服务状态待核对',offer['missing'])
            installer.execute(self.token,offer['confirmation'],service)
        modules = {m['id']:m for m in self.backend.modules(self.token)['modules']}
        for kind in ('ws','xhttp','reality','cloudflared'):
            m = modules[kind]
            self.assertTrue(m['installed'] and m['program_installed'])
            self.assertIsNone(m['unit_installed'])
            self.assertIsNone(m['active'])
            self.assertFalse(m['visible'])
            self.assertIn('systemd 服务状态未知',m['state'])
            self.assertIn('已识别配置' if kind=='ws' else '未识别配置',m['state'])
        status = self.backend.detail(self.token,'status')
        self.assertIsNone(status['xray'])
        self.assertIsNone(status['tunnel'])
        self.c.active.run = lambda *args: (0,'LoadState=loaded\n')
        ws = next(m for m in self.backend.modules(self.token)['modules'] if m['id']=='ws')
        self.assertIs(ws['unit_installed'],True)
        self.assertIsNone(ws['active'])
        self.assertFalse(ws['visible'])
        self.assertIsNone(self.backend.detail(self.token,'status')['xray'])
        self.c.active.run = lambda action,unit,*args: ((0,'LoadState=loaded\nActiveState=inactive\n')
                                                     if unit=='xray.service' else (1,''))
        status = self.backend.detail(self.token,'status')
        self.assertIs(status['xray'],False)
        self.assertIsNone(status['tunnel'])
        modules = {m['id']:m for m in self.backend.modules(self.token)['modules']}
        self.assertIs(modules['ws']['active'],False)
        self.assertTrue(modules['ws']['visible'])
        self.assertIsNone(modules['cloudflared']['active'])
        self.assertFalse(self.service.calls)

    def test_saved_inbound_only_selectable_with_a_known_loaded_unit(self):
        from auth import dumps
        tag = self.inbound['tag']
        self.a.store.write('xray-owned.json',dumps([tag]))
        self.a.store.write('disabled-inbounds.json',dumps({tag:self.inbound}))
        self.config.write_bytes(dumps({'inbounds':[]}))
        (self.root/'xray').touch(mode=0o700)
        self.c.active = Active(run=mock.Mock())
        self.c.discovery = Discovery(self.c.active,program_dir=self.root)
        with mock.patch.object(self.backend,'check_port') as check:
            for response in ((1,''),(0,'LoadState=loaded\n'),(0,'LoadState=not-found\nActiveState=inactive\n')):
                self.c.active.run.return_value = response
                for ident in ('ws','all'):
                    with self.subTest(response=response,ident=ident):
                        with self.assertRaisesRegex(AuthError,'no configured services selected'):
                            self.backend.prepare_service(self.token,ident,True)
            check.assert_not_called()
            self.assertFalse(self.backend.permits)
            self.c.active.run.return_value = (0,'LoadState=loaded\nActiveState=inactive\n')
            preview = self.backend.prepare_service(self.token,'all',True)
            self.assertIn(tag,preview['diff'])
            self.assertIn('confirmation',preview)
        self.assertEqual(json.loads(self.config.read_text())['inbounds'],[])
        self.assertFalse(self.service.calls)

    def test_only_confirmed_absence_is_reported_missing(self):
        installer = self.prepared_installer()
        (installer.program_dir/'xray').touch(mode=0o700)
        self.c.active = Active(run=mock.Mock())
        for load, expected, text in [('masked',None,'已屏蔽'), ('',None,'状态未知'),
                                      ('not-found',False,'未找到'), ('loaded',True,'已加载')]:
            with self.subTest(load=load):
                self.c.active.run.return_value = (0, 'LoadState='+load+'\nActiveState=inactive\n')
                ws = self.backend.modules(self.token)['modules'][0]
                self.assertIs(ws['unit_installed'],expected)
                self.assertIn('xray.service · '+text,ws['checks']['unit'])
                self.assertEqual('缺少 systemd' in ws['state'],load=='not-found')
                self.assertFalse(ws['controllable'])
        self.c.active.run.side_effect = PermissionError('denied')
        ws = self.backend.modules(self.token)['modules'][0]
        self.assertIsNone(ws['active'])
        self.assertIn('查询权限',ws['next'])
        self.assertIn('已识别配置',ws['checks']['config'])

    def test_missing_shared_package_reports_one_read_only_check_per_program(self):
        installer = self.prepared_installer()
        (installer.program_dir.parent/'xray.pkg').unlink()
        with mock.patch.object(installer,'preflight',wraps=installer.preflight) as preflight:
            modules = self.backend.modules(self.token,installer)['modules']
        self.assertEqual(preflight.call_args_list,[mock.call('xray'),mock.call('cloudflared')])
        for m in modules[:3]:
            self.assertTrue(m['install_blocked'])
            self.assertIn('模块包',m['next'])
        self.assertFalse(modules[3]['install_blocked'])
        self.assertIn('点击「安装」',modules[3]['next'])
        self.assertFalse(self.backend.permits)
        self.assertFalse(list(installer.program_dir.iterdir()))

    def test_running_service_does_not_assert_inbound_or_configuration_readiness(self):
        self.c.discovery = Discovery(self.service,program_dir=self.root)
        (self.root/'xray').touch(mode=0o700)
        with mock.patch('shutil.which',return_value=None):
            def ws():return self.backend.modules(self.token)['modules'][0]
            self.assertIn('不会接管',ws()['next'])
            with mock.patch.object(self.c, 'xray', None):
                record = ws()
                self.assertIn('未启用配置后端',record['checks']['config'])
                self.assertIn('运行中',record['checks']['service'])
                self.assertFalse(record['controllable'])
            self.config.write_text('broken JSON')
            self.assertIn('格式错误',ws()['checks']['config'])
            self.config.unlink()
            self.assertIn('找不到指定',ws()['checks']['config'])
            with self.assertRaises(AuthError):self.backend.prepare_service(self.token,'all',True)
        self.assertFalse(self.backend.permits)
        self.assertFalse(self.service.calls)

    def test_shared_snapshot_only_offers_supported_transitions(self):
        from auth import dumps
        self.a.store.write('xray-owned.json',dumps([self.inbound['tag']]))
        installer = self.prepared_installer()
        for name in installer.SOURCES:(installer.program_dir/name).touch(mode=0o700)
        self.c.discovery.cloud_config = self.root/'cloud.yml'
        self.c.discovery.cloud_config.write_text('synthetic')
        self.c.active = Active(run=mock.Mock())
        for state, message in [('failed','journalctl'),('activating','未确认'),('inactive','已停止'),('active','xray-test')]:
            with self.subTest(state=state):
                self.c.active.run.return_value = (0, 'LoadState=loaded\nActiveState='+state+'\n')
                modules = self.backend.modules(self.token)['modules']
                self.assertIn(message, modules[0]['next'])
                self.assertFalse(modules[0]['controllable'])
                if state=='inactive':
                    self.assertIn('暂无法验证',modules[3]['next'])
                    self.assertFalse(modules[3]['controllable'])
                    with self.assertRaises(AuthError):self.backend.prepare_service(self.token,'all',True)
        self.c.gate.profiles['xray-test']=30
        data = self.backend.modules(self.token)
        self.assertEqual([m['id'] for m in data['modules'] if m.get('controllable')],['ws','cloudflared'])
        self.assertFalse(data['modules'][1]['active'])
        self.assertEqual(data['modules'][1]['checks']['service'],'运行中')
        self.assertFalse(self.backend.permits)
        self.assertTrue(all(call.args[0]=='show' for call in self.c.active.run.call_args_list))

    def test_panel_install_confirmation_required(self):
        installer=ModuleInstaller(self.backend,None,self.root)
        p=installer.prepare(self.token,'panel')
        self.assertIn('raw.githubusercontent.com',p['source'])
        self.assertEqual(len(p['sha256']),64)
        with self.assertRaises(AuthError):installer.execute(self.token,'not-a-permit')
    def test_download_host_rejected(self):
        installer=ModuleInstaller(self.backend,None,self.root)
        with self.assertRaises(AuthError):installer._download('http://attacker.test/payload',self.root/'asset',10)
    def test_checksum_mismatch_no_install(self):
        installer=ModuleInstaller(self.backend,None,self.root)
        def download(url,path,limit):path.write_bytes(b'corrupt')
        installer._download=download
        permit=self.backend._permit(self.token,{'op':'install','release':{'name':'panel','url':'https://raw.githubusercontent.com/x','digest':'0'*64,'asset':'panel.py'}})
        with self.assertRaises(AuthError):installer.execute(self.token,permit)
    def test_cancel_config_does_not_write_disabled_state(self):
        from auth import dumps
        self.a.store.write('xray-owned.json',dumps(['vps-monitor-ws']))
        before=self.config.read_bytes()
        p=self.backend.prepare_service(self.token,'ws',False)
        self.assertIn('confirmation',p)
        self.assertEqual(before,self.config.read_bytes())
        self.assertIsNone(self.a.store.read('disabled-inbounds.json',missing=True))
        self.assertEqual(self.service.calls,[])
