"""Development-only browser harness, mocks services and uses a temporary vault."""
import contextlib, json, os, tempfile, threading, sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from auth import Auth
from function import Coordinator,XrayTransaction,PanelBackend
from main import Server,Handler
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


def check_detail_errors(page):
    # Target-site probe failures are diagnostic results; the panel itself is up.
    expect(page.locator('#networkStatus')).to_contain_text('网络诊断完成')
    expect(page.get_by_role('alertdialog')).to_be_hidden()
    page.route('**/detail', lambda r: r.abort('internetdisconnected'), times=2)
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
    page.locator('#portList').get_by_role('button', name='修改端口').last.click()
    close_error(page, '当前不支持在线修改')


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
 config=root/'xray.json'; config.write_text(json.dumps({'inbounds':[{'tag':'user-ws','port':10000,'protocol':'vless','settings':{'clients':[{'id':'11111111-1111-4111-8111-111111111111'}]},'streamSettings':{'network':'ws','wsSettings':{'path':'/test'}}}]}))
 meta=root/'panel.json';meta.write_text(json.dumps({'ws':{'host':'example.test','port':443,'listen_port':10000}}))
 c=Coordinator(a,Service(),Gate());c.xray=XrayTransaction(a.store,config,Gate(),lambda x:None,c.active,a.validate)
 server=Server(('127.0.0.1',0),Handler,c,'https://example.test');server.panel_backend=PanelBackend(c,meta,server.server_port)
 # Avoid external network diagnostics; preserve real UI and HTTP authentication.
 real=server.panel_backend.detail
 server.panel_backend.detail=lambda t,action,headers: {'dns':'未测试','tcp':'未测试','https':'未测试'} if action=='serverdiag' else {'ip':'test','note':'browser harness'} if action=='visitor' else real(t,action,headers)
 threading.Thread(target=server.serve_forever,daemon=True).start()
 errors=[];requests=[]
 with sync_playwright() as p:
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
  phone.context.close()
  page=new_page(1280,800)
  check_login(page)
  check_main_errors(page)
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
  page.get_by_role('button',name='设为默认面板',exact=True).last.click()
  expect(page.locator('#detailOperation')).to_contain_text('详细面板已设为默认')
  page.get_by_role('button',name='切换面板',exact=True).click()
  expect(page.locator('#app')).to_be_visible();assert page.url=='https://example.test/'
  page.reload();expect(page.locator('#detailHost')).to_be_visible()
  expect(page.locator('#networkStatus')).to_contain_text('网络诊断完成')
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
 print('PASS desktop and mobile login; theme, password visibility, Enter, touch and loading; logout; silent initial 401; wrong password; 503; offline; dialog stacking, close, Escape and focus; same URL; QR on demand; default persists; bidirectional switch; no JS exceptions')
