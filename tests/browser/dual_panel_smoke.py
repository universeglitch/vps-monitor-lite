"""Development-only browser harness, mocks services and uses a temporary vault."""
import contextlib, json, os, tempfile, threading, sys
from pathlib import Path
from unittest import mock
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from auth import Auth
from function import Coordinator,XrayTransaction,PanelBackend
from main import Server,Handler
from tests.module_store_fixture import staged_modules
from playwright.sync_api import expect, sync_playwright


def close_error(page, *messages, escape=False):
    alert = page.get_by_role('alertdialog')
    expect(alert).to_be_in_viewport(ratio=1)
    expect(alert.get_by_role('heading')).to_be_visible()
    expect(alert.locator('#errorMessage')).to_be_visible()
    expect(alert.locator('#errorHint')).to_be_visible()
    for message in messages:
        expect(alert).to_contain_text(message)
    close = alert.get_by_role('button', name='关闭', exact=True)
    expect(close).to_be_focused()
    if escape:
        page.keyboard.press('Escape')
    else:
        close.click()
    expect(alert).to_be_hidden()


def check_login(page, *, mobile=False):
    # Only the initial unauthenticated probe is silent. A proxy 503 has no JSON.
    with page.expect_response('**/session') as session:
        page.goto('https://example.test/', wait_until='networkidle')
    assert session.value.status == 401
    card = page.get_by_role('form', name='VPS Monitor')
    password = card.get_by_label('管理密码', exact=True)
    submit = card.get_by_role('button', name='登录', exact=True)
    forgot = card.get_by_role('button', name='忘记密码')
    expect(page.locator('header')).to_be_hidden()
    expect(card).to_be_in_viewport(ratio=1)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    # The animated light is decorative; the card itself must remain sharp.
    assert card.evaluate("el => getComputedStyle(el).filter === 'none' && getComputedStyle(el).backdropFilter.includes('blur(')")
    sky = page.locator('.sky')
    assert sky.evaluate("el => el.getAnimations({subtree:true}).some(a => a.effect.getKeyframes().some(k => k.filter?.includes('blur(')))")
    page.emulate_media(reduced_motion='reduce')
    assert sky.evaluate('el => !el.getAnimations({subtree:true}).length')
    page.emulate_media(reduced_motion='no-preference')
    for control in (password, submit, forgot, card.get_by_role('button', name='显示密码')):
        expect(control).to_be_in_viewport(ratio=1)
        assert control.bounding_box()['height'] >= 44
    expect(page.get_by_role('alertdialog')).to_be_hidden()
    if mobile:
        expect(password).not_to_be_focused()
        card.get_by_role('button', name='切换到浅色模式').tap()
    else:
        expect(password).to_be_focused()
    page.route('**/session', lambda r: r.fulfill(status=503, content_type='text/html',
                                               body='<h1>proxy error</h1>'), times=1)
    page.reload()
    close_error(page, '服务繁忙', '503', '稍后重试')
    if mobile:
        expect(card.get_by_role('button', name='切换到深色模式')).to_be_visible()

    password.fill('incorrect-browser-password')
    card.get_by_role('button', name='显示密码').click()
    expect(password).to_have_attribute('type', 'text')
    expect(password).to_have_value('incorrect-browser-password')
    expect(password).to_be_focused()
    with page.expect_response('**/login') as login:
        submit.click()
    assert login.value.status == 403
    close_error(page, '管理密码错误', '检查大小写', escape=True)
    expect(password).to_have_attribute('type', 'password')
    expect(password).to_have_value('')
    expect(submit).to_be_focused()

    # Keep a request pending to check the loading state and repeated Enter.
    pending = []
    page.route('**/login', pending.append)
    password.fill('synthetic-browser-password')
    with page.expect_request('**/login'):
        password.press('Enter')
    expect(card.get_by_role('button', name='登录中…')).to_be_disabled()
    expect(forgot).to_be_disabled()
    password.press('Enter')
    assert len(pending) == 1
    pending[0].fulfill(status=503, json={'error': 'memory pressure; operation refused without stopping proxies'})
    page.unroute('**/login')
    close_error(page, '服务繁忙', '503', '内存不足', '稍后重试')
    expect(password).to_be_focused()
    expect(submit).to_be_enabled()
    expect(password).to_be_editable()
    page.route('**/login', lambda r: r.abort('internetdisconnected'), times=1)
    password.fill('synthetic-browser-password')
    submit.click()
    close_error(page, '网络连接失败', '检查网络')

    forgot.click()
    form = page.locator('#modal')
    key = form.get_by_label('恢复密钥')
    key.fill('incomplete-key')
    confirm = form.get_by_role('button', name='确认执行')
    confirm.click()
    close_error(page, '恢复密码失败', '核对恢复密钥', escape=True)
    expect(form).to_be_visible()
    expect(key).to_have_value('incomplete-key')
    expect(confirm).to_be_focused()
    page.locator('#close').click()

    password.fill('synthetic-browser-password')
    if mobile:
        submit.tap()
    else:
        password.press('Enter')
    expect(page.locator('#app')).to_be_visible()
    expect(page.locator('header')).to_be_visible()
    expect(card).to_be_hidden()
    expect(page.get_by_role('alertdialog')).to_be_hidden()
    expect(page.locator('#services')).to_contain_text('WS + TLS')
    expect(page.locator('#all')).to_be_enabled()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def check_mobile_panels(page, server):
    actions = []
    def record_detail(request):
        if request.url.endswith('/detail'):
            actions.append(request.post_data_json['action'])
    page.on('request', record_detail)
    page.locator('#detail').tap()
    expect(page.locator('#networkStatus')).to_contain_text('网络诊断完成')
    assert sorted(actions) == ['serverdiag', 'status'], actions
    expect(page.locator('#browserChecks')).to_contain_text('Google')
    actions.clear()
    with page.expect_response('**/detail'):
        page.locator('#refreshNetwork').tap()
    expect(page.locator('#networkStatus')).to_contain_text('网络诊断完成')
    assert actions == ['serverdiag'], actions
    page.remove_listener('request', record_detail)
    expect(page.locator('#nodeBTile')).to_be_hidden()
    expect(page.locator('#memoryBar')).to_be_visible()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.locator('#detailModules').tap()
    modal = page.locator('#modal')
    expect(modal).to_be_in_viewport(ratio=1)
    ws = modal.locator('[data-module=ws]')
    expect(ws).to_contain_text('已识别配置')
    assert modal.evaluate('el => [el,el.querySelector(".module-list")].every(e=>e.scrollWidth<=e.clientWidth)')
    check = modal.get_by_role('button',name='重新检查')
    with mock.patch.object(server.coordinator.active,'snapshot',return_value={'services':{},'heartbeat':False}):
        check.tap()
        expect(ws).to_contain_text('状态未知')
        expect(page.locator('#xray')).to_have_text('状态未知')
        expect(page.locator('#detailAll')).to_be_disabled()
        expect(page.locator('#all')).to_be_disabled()
    check.tap()
    expect(ws).to_contain_text('xray.service · 已加载')
    expect(page.locator('#xray')).to_have_text('运行中')
    expect(page.locator('#detailAll')).to_be_enabled()
    page.locator('#close').tap()
    page.locator('#switchMain').tap()
    expect(page.locator('#app')).to_be_visible()
    expect(page.locator('#all')).to_be_enabled()
    expect(page.locator('header')).to_be_in_viewport(ratio=1)


def check_main_errors(page):
    page.locator('#api').click()
    form = page.locator('#modal')
    form.get_by_role('button', name='生成 API Key').click()
    name = form.get_by_label('API 名称')
    name.fill('browser test')
    page.route('**/api/create', lambda r: r.fulfill(status=503, json={
        'error': 'change committed; event backup pending; do not retry blindly',
        'committed': True}), times=1)
    submit = form.get_by_role('button', name='确认执行')
    submit.click()
    close_error(page, '变更已提交', '不要重复提交')
    expect(form).to_be_visible()
    expect(name).to_have_value('browser test')
    expect(submit).to_be_focused()
    page.locator('#close').click()

    page.route('**/view', lambda r: r.fulfill(status=503, body='Unavailable'), times=1)
    page.locator('#detail').click()
    close_error(page, '服务繁忙', '503')
    expect(page.locator('body')).to_have_css('opacity', '1')
    expect(page.locator('#app')).to_be_visible()
    expect(page.locator('#detailHost')).to_be_hidden()


def check_install(page, server, root):
    with staged_modules(server.panel_backend, root) as installer:
        # The detailed view also uses the temporary install fixture's resource gate.
        server.coordinator.gate.profiles['diagnostics'] = 30
        server.coordinator.gate.profiles['xray-test'] = 30
        server.module_installer = installer
        target = installer.program_dir / 'cloudflared'
        page.locator('#modules').click()
        modal = page.locator('#modal')
        row = modal.locator('section').filter(has_text='Cloudflared')
        install = row.get_by_role('button', name='安装', exact=True)
        prompts = []
        def dismiss(dialog):
            prompts.append(dialog.message)
            dialog.dismiss()
        page.once('dialog', dismiss)
        install.click()
        expect(install).to_be_enabled()
        assert len(prompts)==1 and all(s in prompts[0] for s in ('Cloudflared v1','systemd','配置','不会自动启动'))
        assert not target.exists() and not installer.backend.permits
        page.once('dialog', lambda dialog:dialog.accept())
        install.click()
        expect(modal).to_contain_text('已安装 Cloudflared v1')
        expect(row).to_contain_text('Cloudflared · 已安装')
        expect(row).to_contain_text('cloudflared.service · 未找到')
        expect(row).to_contain_text('请管理员准备 cloudflared.service')
        expect(install).to_have_count(0)
        assert target.read_bytes()==b'cloudflared'*8000
        page.locator('#close').click()

        unknown = {name:{'state':'unknown','error':'service query failed'} for name in installer.SOURCES}
        with mock.patch.object(server.coordinator.active,'snapshot',return_value={'services':unknown,'heartbeat':False}):
            page.locator('#modules').click()
            page.once('dialog', lambda dialog:dialog.accept())
            modal.locator('section').filter(has_text='XHTTP').get_by_role('button',name='安装',exact=True).click()
            expect(modal).to_contain_text('已安装 Xray v1')
            assert (installer.program_dir/'xray').read_bytes()==b'xray'*8000
            for entry in ('modules','detailModules'):
                if entry=='detailModules':
                    page.locator('#detail').click()
                    expect(page.locator('#networkStatus')).to_contain_text('网络诊断完成')
                    for key in ('xray','tunnel'):
                        expect(page.locator('#'+key)).to_have_text('状态未知')
                        expect(page.locator('#'+key)).to_have_class('value')
                    expect(page.locator('#detailAll')).to_be_disabled()
                    expect(page.locator('#detailServices')).to_contain_text('暂无可控制的服务')
                    page.locator('#detailModules').click()
                panel = modal.locator('section').filter(has_text='详细面板')
                expect(panel).to_contain_text('当前已打开' if entry=='detailModules' else '当前已关闭')
                expect(modal.locator('section').filter(has_text='· 已安装').filter(has_text='查询失败').filter(has_text='状态未知')).to_have_count(4)
                expect(modal.locator('section').filter(has_text='查询权限')).to_have_count(4)
                expect(modal.locator('section').filter(has_text='WS + TLS')).to_contain_text('已识别配置')
                for name in ('XHTTP','REALITY','Cloudflared'):
                    expect(modal.locator('section').filter(has_text=name)).to_contain_text('未识别配置')
                expect(modal.get_by_role('button',name='安装',exact=True)).to_have_count(0)
                if entry=='modules':page.locator('#close').click()
        recheck=modal.get_by_role('button',name='重新检查')
        recheck.click()
        expect(page.locator('#detailAll')).to_be_enabled()
        expect(page.locator('#all')).to_be_enabled()
        pending=[]
        page.route('**/modules',pending.append,times=1)
        with page.expect_request('**/modules'):
            recheck.click()
        expect(recheck).to_be_disabled()
        pending[0].abort('internetdisconnected')
        close_error(page,'网络连接失败')
        expect(modal).to_contain_text('检查失败')
        expect(page.locator('#detailAll')).to_be_disabled()
        expect(page.locator('#all')).to_be_disabled()
        expect(page.locator('#xray')).to_have_text('状态未知')
        expect(page.locator('#services')).to_contain_text('状态未知')
        expect(recheck).to_be_enabled()
        calls=[]
        def record(req):calls.append(req.url)
        page.on('request',record)
        recheck.click()
        expect(modal.locator('[data-module=ws]')).to_contain_text('xray.service · 已加载')
        expect(page.locator('#xray')).to_have_text('运行中')
        expect(page.locator('#tunnel')).to_have_text('未运行')
        expect(page.locator('#detailAll')).to_be_enabled()
        expect(page.locator('#all')).to_be_enabled()
        page.remove_listener('request',record)
        assert calls==['https://example.test/modules'],calls
        assert not installer.backend.permits
        page.locator('#close').click()
        page.locator('#switchMain').click()
        expect(page.locator('#app')).to_be_visible()
        page.locator('#modules').click()
        expect(modal.locator('[data-module=ws]')).to_contain_text('运行中')
        with mock.patch.object(server.coordinator.active,'snapshot',return_value={'services':unknown,'heartbeat':False}):
            recheck.click()
            expect(page.locator('#all')).to_be_disabled()
            expect(page.locator('#detailAll')).to_be_disabled()
            expect(modal.get_by_role('button',name='安装',exact=True)).to_have_count(0)
        recheck.click()
        expect(page.locator('#detailAll')).to_be_enabled()
        expect(page.locator('#all')).to_be_enabled()
        page.locator('#close').click()
        del server.module_installer


def check_detail_errors(page):
    # Target-site probe failures are diagnostic results; the panel itself is up.
    expect(page.locator('#networkStatus')).to_contain_text('网络诊断完成')
    expect(page.get_by_role('alertdialog')).to_be_hidden()
    page.route('**/detail', lambda r: r.abort('internetdisconnected'), times=1)
    page.locator('#refreshNetwork').click()
    close_error(page, '网络连接失败', '检查网络', escape=True)
    expect(page.locator('#networkStatus')).to_contain_text('部分诊断未完成')
    expect(page.locator('#refreshNetwork')).to_be_focused()

    page.route('**/nodes', lambda r: r.fulfill(status=503, json={'error': 'busy'}), times=1)
    page.locator('#refresh').click()
    close_error(page, '服务繁忙', '稍后重试')
    page.route('**/preferences', lambda r: r.fulfill(status=403, json={'error': 'unauthorized'}), times=1)
    page.locator('#defaultPanel').click()
    close_error(page, '登录状态无效', '重新登录')
    expect(page.locator('#defaultPanel')).to_be_enabled()
    expect(page.locator('#defaultPanel')).to_have_text('设为默认面板')
    expect(page.locator('#defaultMain')).to_have_text('主面板已设为默认')
    page.locator('#portList').get_by_role('button', name='修改端口').last.click()
    close_error(page, '当前不支持在线修改')


def check_default_panels(page):
    main = page.locator('#app')
    detail = page.locator('#detailHost')
    set_main = page.locator('#defaultMain')
    set_detail = page.locator('#defaultPanel')
    close = page.get_by_role('button', name='返回主面板', exact=True)
    set_detail.click()
    expect(set_detail).to_have_text('详细面板已设为默认')
    expect(set_detail).to_be_disabled()
    close.click()
    expect(main).to_be_visible()
    assert page.url == 'https://example.test/'

    # Reopen the same mounted view after changing the preference in main.
    expect(set_main).to_have_text('设为默认面板')
    set_main.click()
    expect(set_main).to_have_text('主面板已设为默认')
    page.locator('#detail').click()
    expect(detail).to_be_visible()
    expect(set_detail).to_have_text('设为默认面板')
    expect(set_detail).to_be_enabled()
    close.click()
    expect(detail).to_be_hidden()
    expect(main).to_be_visible()
    page.reload()
    expect(set_main).to_have_text('主面板已设为默认')
    expect(set_main).to_be_disabled()
    expect(main).to_be_visible()
    expect(detail).to_be_hidden()

    # Closing the detailed view must not itself change the saved preference.
    page.locator('#detail').click()
    set_detail.click()
    expect(set_detail).to_have_text('详细面板已设为默认')
    close.click()
    expect(main).to_be_visible()
    page.reload()
    expect(detail).to_be_visible()
    expect(set_detail).to_have_text('详细面板已设为默认')
    expect(page.locator('#networkStatus')).to_contain_text('网络诊断完成')


class Gate:
 def __call__(self,k):return contextlib.nullcontext()
 def checkpoint(self,*a):pass
class Service:
 readiness=lambda *a:None
 def snapshot(self):return {'services':{'xray':{'installed':True,'active':True},'cloudflared':{'installed':False,'active':False}},'heartbeat':False}
 def inspect(self,n):return {'installed':True,'active':True}
 def set_heartbeat(self,v):pass
 def apply_xray(self,*a,**kw):raise AssertionError('browser smoke must not restart')
with tempfile.TemporaryDirectory() as temp:
 root=Path(temp);a=Auth(root/'vault',gate=Gate());a.initialize('synthetic-browser-password','synthetic-browser-password',local_authority=True)
 config=root/'xray.json'; config.write_text(json.dumps({'inbounds':[{'tag':'vps-monitor-ws','port':10000,'protocol':'vless','settings':{'clients':[{'id':'11111111-1111-4111-8111-111111111111'}]},'streamSettings':{'network':'ws','wsSettings':{'path':'/test'}}}]}))
 a.store.write('xray-owned.json',b'["vps-monitor-ws"]')
 meta=root/'panel.json';meta.write_text(json.dumps({'ws':{'host':'example.test','port':443,'listen_port':10000}}))
 c=Coordinator(a,Service(),Gate());c.xray=XrayTransaction(a.store,config,Gate(),lambda x:None,c.active,a.validate)
 c.xray.single_writer=True
 server=Server(('127.0.0.1',0),Handler,c,'https://example.test');server.panel_backend=PanelBackend(c,meta,server.server_port)
 # Avoid external network diagnostics; preserve real UI and HTTP authentication.
 diagnostics={'dns':'未测试','tcp':'未测试','https':'未测试'}
 threading.Thread(target=server.serve_forever,daemon=True).start()
 errors=[];requests=[]
 with mock.patch('panel.get_server_diagnostics',return_value=diagnostics), sync_playwright() as p:
  browser=p.chromium.launch(headless=True,executable_path=os.environ.get('CHROMIUM_EXECUTABLE_PATH'))
  def proxy(route):
   req=route.request;from urllib.parse import urlsplit
   if urlsplit(req.url).netloc!='example.test':return route.abort()
   import http.client
   conn=http.client.HTTPConnection('127.0.0.1',server.server_port,timeout=5)
   h=req.all_headers();h['host']='example.test'
   if req.method=='POST':h['origin']='https://example.test'
   conn.request(req.method,urlsplit(req.url).path or '/',body=req.post_data_buffer,headers=h)
   res=conn.getresponse();body=res.read();headers={k:v for k,v in res.getheaders() if k.lower() not in ('transfer-encoding','content-length')};route.fulfill(status=res.status,headers=headers,body=body);conn.close()
  def new_page(width, height, mobile=False):
   ctx=browser.new_context(viewport={'width':width,'height':height},is_mobile=mobile,has_touch=mobile,locale='zh-CN')
   ctx.route('**/*',proxy)
   page=ctx.new_page()
   page.on('pageerror',lambda e:errors.append(str(e)))
   page.on('request',lambda r:requests.append(r.url))
   return page
  phone=new_page(375,667,mobile=True)
  check_login(phone,mobile=True)
  check_mobile_panels(phone,server)
  phone.context.close()
  page=new_page(1280,800)
  check_login(page)
  check_main_errors(page)
  check_install(page,server,root)
  page.locator('#modules').click();page.get_by_role('button',name='Cloudflare 配置指导').click();page.get_by_role('heading',name='Cloudflare Tunnel 需要你自行配置').wait_for();page.locator('#close').click()
  page.locator('#detail').click();expect(page.locator('#detailHost')).to_be_visible()
  assert page.url=='https://example.test/'
  check_detail_errors(page)
  assert not any('/node/qr' in r for r in requests), 'QR prefetched without reveal'
  page.get_by_role('button',name='◉ 显示二维码').click()
  page.wait_for_function("() => document.getElementById('detailHost').shadowRoot.querySelector('.qr').hasAttribute('src')")
  assert any('/node/qr' in r for r in requests)
  page.get_by_role('button',name='◉ 隐藏二维码').click()
  assert page.evaluate("!document.getElementById('detailHost').shadowRoot.querySelector('.qr').hasAttribute('src')")
  check_default_panels(page)
  with page.expect_response('**/session') as session:
   page.get_by_role('button',name='退出登录').click()
  assert session.value.status==401
  page.wait_for_load_state('networkidle')
  expect(page.locator('#login')).to_be_visible()
  expect(page.get_by_role('alertdialog')).to_be_hidden()
  # Screenshots intentionally optional: node connection information is sensitive.
  assert not errors,errors
  browser.close()
 server.shutdown();server.server_close();a.close()
 print('PASS desktop and mobile login; theme, password visibility, Enter, touch and loading; logout; silent initial 401; wrong password; 503; offline; dialog stacking, close, Escape and focus; staged module cancel and install; read-only recheck, failure and recovery in both views; same URL; QR on demand; default persists; bidirectional switch; no JS exceptions')
