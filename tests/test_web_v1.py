import contextlib
import http.client
import json
import os
import tempfile
import threading
import unittest
from auth import Auth
from active import Active
from function import Coordinator
from main import Server, Handler
from tests.module_store_fixture import staged_modules

class WebTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.a=Auth(os.path.join(self.tmp.name,'vault'),gate=lambda k:contextlib.nullcontext())
        self.a.initialize('synthetic-test-password-123','synthetic-test-password-123',local_authority=True)
        self.s=Server(('127.0.0.1',0),Handler,Coordinator(self.a,Active(run=lambda *a:(0,'LoadState=not-found\n')),None),'https://example.test')
        self.thread=threading.Thread(target=self.s.serve_forever,daemon=True);self.thread.start()
    def tearDown(self):
        self.s.shutdown();self.s.server_close();self.a.close();self.tmp.cleanup()
    def request(self,path,data=None,headers=None):
        c=http.client.HTTPConnection('127.0.0.1',self.s.server_port,timeout=3)
        h={'Host':'example.test','Origin':'https://example.test','Content-Type':'application/json'}
        h.update(headers or {})
        raw=json.dumps(data) if data is not None else None
        c.request('POST' if data is not None else 'GET',path,body=raw,headers=h)
        r=c.getresponse();body=r.read();out=(r.status,dict(r.getheaders()),body);c.close();return out
    def test_unauthenticated_direct_status_denied(self):
        self.assertEqual(self.request('/status')[0],401)
    def test_origin_rejected(self):
        self.assertEqual(self.request('/login',{'password':'synthetic-test-password-123'},{'Origin':'https://attacker.test'})[0],403)
    def test_session_and_csrf(self):
        status,h,b=self.request('/login',{'password':'synthetic-test-password-123'})
        self.assertEqual(status,200)
        cookie=h['Set-Cookie'];self.assertIn('HttpOnly; Secure; SameSite=Strict',cookie)
        cookie=cookie.split(';')[0]
        status,h,b=self.request('/session',headers={'Cookie':cookie});self.assertEqual(status,200)
        csrf=json.loads(b)['csrf']
        self.assertEqual(self.request('/api/create',{'name':'test'},{'Cookie':cookie})[0],403)
        status,h,b=self.request('/api/create',{'name':'test'},{'Cookie':cookie,'X-CSRF-Token':csrf})
        self.assertEqual(status,200);self.assertIn('key',json.loads(b));self.assertEqual(h['Cache-Control'],'no-store')
    def test_bootstrap_not_exposed(self):
        self.assertEqual(self.request('/initialize',{})[0],403)

class DualEntryTests(WebTests):
    def authenticated(self):
        _,h,_=self.request('/login',{'password':'synthetic-test-password-123'})
        cookie=h['Set-Cookie'].split(';')[0]
        _,_,b=self.request('/session',headers={'Cookie':cookie})
        return {'Cookie':cookie,'X-CSRF-Token':json.loads(b)['csrf']}
    def test_same_entry_no_panel_route(self):
        status,h,b=self.request('/')
        self.assertEqual(status,200);self.assertIn(b'mountDetailed',b)
        self.assertNotIn(b'<iframe',b)
        self.assertEqual(self.request('/panel')[0],401)
        self.assertEqual(self.request('/view',{'view':'panel'})[0],403)
        headers=self.authenticated()
        status,h,b=self.request('/view',{'view':'panel'},headers)
        self.assertEqual(status,200);self.assertIn('markup',json.loads(b))
        self.assertEqual(self.request('/preferences',{'default_panel':'panel'},headers)[0],200)
        status,h,b=self.request('/preferences',{},headers)
        self.assertEqual(json.loads(b)['default_panel'],'panel')
    def test_removed_visitor_action_is_rejected(self):
        status,_,body=self.request('/detail',{'action':'visitor'},self.authenticated())
        self.assertEqual(status,403)
        self.assertEqual(json.loads(body)['error'],'unknown detailed operation')

    def test_missing_config_hides_nodes(self):
        h=self.authenticated();status,_,b=self.request('/nodes',{},h)
        self.assertEqual(status,200);self.assertEqual(json.loads(b)['nodes'],[])

    def test_module_recheck_is_read_only_and_recovers_in_same_session(self):
        from unittest import mock
        headers = self.authenticated()
        with staged_modules(self.s.panel_backend,self.tmp.name) as installer:
            self.s.module_installer = installer
            run = mock.Mock(return_value=(1,''))
            self.s.coordinator.active.run = run
            self.assertEqual(self.request('/modules',{})[0],403)
            run.assert_not_called()
            def read():
                status,h,b = self.request('/modules',{},headers)
                self.assertEqual(status,200)
                self.assertEqual(h['Cache-Control'],'no-store')
                return json.loads(b)
            installer.c.gate.profiles.pop('install-cloudflared')
            (installer.program_dir/'xray').touch(mode=0o700)
            before = installer.program_dir.parent/'xray.pkg'
            with (mock.patch.object(installer,'prepare',side_effect=AssertionError),
                  mock.patch.object(installer.backend.store,'write',side_effect=AssertionError)):
                unknown = read()
                self.assertIsNone(unknown['services']['xray'])
                self.assertTrue(unknown['modules'][3]['install_blocked'])
                self.assertIn('install-cloudflared',unknown['modules'][3]['next'])
                run.return_value = (0,'LoadState=not-found\nActiveState=inactive\n')
                for item in read()['modules'][:3]:
                    self.assertTrue(item['program_installed'])
                    self.assertIn('xray.service',item['next'])
                    self.assertFalse(item['visible'])
                run.return_value = (0,'LoadState=loaded\nActiveState=active\n')
                recovered = read()
                self.assertTrue(recovered['services']['xray'])
                self.assertEqual(recovered['modules'][0]['checks']['service'],'运行中')
            self.assertEqual([call.args[0] for call in run.call_args_list],['show']*6)
            self.assertFalse(installer.backend.permits)
            self.assertEqual([p.name for p in installer.program_dir.iterdir()],['xray'])
            self.assertEqual(before.read_bytes(),b'xray'*8000)

    def test_module_install_requires_explicit_one_use_confirmation(self):
        headers = self.authenticated()
        with staged_modules(self.s.panel_backend, self.tmp.name) as installer:
            self.s.module_installer = installer
            def post(status, **data):
                actual, _, body = self.request('/module/install',data,headers)
                self.assertEqual(actual,status)
                return json.loads(body)
            target = installer.program_dir/'xray'
            profiles = installer.c.gate.profiles
            budget = profiles.pop('install-xray')
            self.assertIn('install-xray',post(409,service='ws')['error'])
            self.assertFalse(installer.backend.permits)
            profiles['install-xray'] = budget
            post(403,service='ws',directory=self.tmp.name)
            first = post(200,service='ws')['confirmation']
            post(403,service='ws',confirmation=first,cancel=first)
            self.assertTrue(post(200,service='ws',cancel=first)['cancelled'])
            post(403,service='ws',confirmation=first)
            self.assertFalse(target.exists())
            second = post(200,service='xhttp')['confirmation']
            post(403,confirmation=second)
            result = post(200,service='xhttp',confirmation=second)
            self.assertTrue(result['program_installed'])
            self.assertFalse(result['ready'])
            self.assertEqual(target.read_bytes(),b'xray'*8000)
            post(403,service='xhttp',confirmation=second)
            post(409,service='reality')
