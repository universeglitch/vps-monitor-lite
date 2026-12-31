import contextlib
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from auth import Auth, AuthError, Store
from function import Coordinator, PanelBackend, XrayTransaction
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
        self.assertIn('访客网络信息',html);self.assertIn('browserTargets',script)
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
    def test_panel_install_confirmation_required(self):
        from function import ModuleInstaller
        installer=ModuleInstaller(self.backend,None,self.root)
        p=installer.prepare(self.token,'panel')
        self.assertIn('raw.githubusercontent.com',p['source'])
        self.assertEqual(len(p['sha256']),64)
        with self.assertRaises(AuthError):installer.execute(self.token,'not-a-permit')
    def test_download_host_rejected(self):
        from function import ModuleInstaller
        installer=ModuleInstaller(self.backend,None,self.root)
        with self.assertRaises(AuthError):installer._download('http://attacker.test/payload',self.root/'asset',10)
    def test_checksum_mismatch_no_install(self):
        from function import ModuleInstaller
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
