#!/usr/bin/python3
import os, re, json, time, hmac, hashlib, secrets, socket
import subprocess
import ipaddress
import shutil
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, parse_qs, urlencode, quote
from io import BytesIO

XRAY_CONFIG = Path("/usr/local/etc/xray/config.json")
PANEL_CONFIG = Path("/etc/node-panel/panel-config.json")
ALLOWED = re.compile(r"(?i)^/(?:usage|u|admin|ad|a)/?$")

def load_panel_config():
    if not PANEL_CONFIG.exists():
        raise RuntimeError("缺少 /etc/node-panel/panel-config.json")

    cfg = json.loads(PANEL_CONFIG.read_text())

    ws = cfg.get("ws") or {}
    reality = cfg.get("reality") or {}

    reality_enabled = cfg.get("reality_enabled", bool(reality))
    cfg["reality_enabled"] = bool(reality_enabled)

    required = {
        "ws.listen_port": ws.get("listen_port"),
        "ws.host": ws.get("host"),
        "ws.port": ws.get("port")
    }

    if reality_enabled:
        required.update({
            "reality.listen_port": reality.get("listen_port"),
            "reality.address": reality.get("address"),
            "reality.port": reality.get("port"),
            "reality.server_name": reality.get("server_name"),
            "reality.public_key": reality.get("public_key"),
            "reality.short_id": reality.get("short_id")
        })

    for name, value in required.items():
        if value is None or str(value).strip() == "":
            raise RuntimeError("panel-config.json 缺少配置项：" + name)

    ports = [
        ("ws.listen_port", ws["listen_port"]),
        ("ws.port", ws["port"])
    ]

    if reality_enabled:
        ports.extend([
            ("reality.listen_port", reality["listen_port"]),
            ("reality.port", reality["port"])
        ])

    for name, value in ports:
        if not str(value).isdigit() or not 1 <= int(value) <= 65535:
            raise RuntimeError("无效端口：" + name)

    if not str(ws.get("path", "/")).startswith("/"):
        raise RuntimeError("ws.path 必须以 / 开头")

    return cfg

# Loaded only by explicit compatibility helpers, never at import/startup.
panel_config = {}

def authorize(coordinator, token):
    """Detailed panel uses the same auth.py Session/epoch authority as main."""
    return coordinator.auth.validate(token)



# 网络诊断缓存：只存于进程内存，不写入磁盘
diag_lock = __import__("threading").Lock()
server_diag_cache = {"at": 0, "data": None}

PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#11152c">
<title>Node Monitor</title>
<style>
/* The shared page supplies the palette through the shadow host. */
*{box-sizing:border-box}
.panel{display:grid;grid-template-columns:minmax(0,1fr);gap:20px;overflow-wrap:anywhere}
.top,.brand,.actions{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.top{justify-content:space-between;margin-bottom:8px}.brand{gap:16px}
.brand svg{width:52px;height:52px;padding:12px;border-radius:16px;fill:none;stroke:currentColor;stroke-width:1.7;stroke-linejoin:round;stroke-linecap:round;background:linear-gradient(135deg,#46c1ff,#406ffb 47%,#8b4bf1);box-shadow:var(--shine)}
h1,h2,h3{margin:0;line-height:1.35}h1{font-size:27px;letter-spacing:-.8px}h2{font-size:19px;display:flex;align-items:center;gap:10px}h3{font-size:17px}
h2::before{content:'';width:4px;height:18px;border-radius:4px;background:linear-gradient(#6be4ff,#9462ff);box-shadow:0 0 12px #5f81ff77}
.sub,small,.diag-note{display:block;color:var(--muted);font-size:13px;line-height:1.65}
.sub{margin-top:4px}.diag-note{margin-top:14px}.diag-note:empty,.hidden{display:none}
button,.btn{font:550 14px/1.5 system-ui,sans-serif;cursor:pointer;color:inherit;text-decoration:none;display:inline-flex;align-items:center;justify-content:center;min-height:44px;padding:10px 15px;border-radius:12px;background:var(--tile);border:1px solid var(--edge);transition:background-color .2s,border-color .2s,transform .2s}
button:disabled{opacity:.55;cursor:not-allowed}button:active:enabled,.btn:active{transform:scale(.98)}
:focus-visible{outline:2px solid var(--focus);outline-offset:3px}
#switchMain,#detailAll,.qr-cover button{background:var(--accent);box-shadow:var(--shine);border-color:transparent}
@media(hover:hover){button:hover:enabled,.btn:hover{background-color:#c2ceff22;border-color:#c2ceff66;filter:brightness(1.1)}}
.glass,.summary>.tile{padding:24px;border-radius:22px;background:var(--glass);border:1px solid var(--edge);box-shadow:var(--shadow);-webkit-backdrop-filter:var(--frost);backdrop-filter:var(--frost)}
.grid,.summary,.controls{display:grid;gap:12px;grid-template-columns:repeat(3,minmax(0,1fr))}
.grid,.glass>.actions{margin-top:18px}
.tile{min-width:0;border-radius:15px;border:1px solid #d2ddff21;padding:15px 17px;background:var(--tile)}
.tile small{margin-bottom:7px}
.value{font-size:16px;font-weight:600;font-variant-numeric:tabular-nums}
.ok{color:#80f0cc}.bad{color:#ffabab}
.summary{grid-template-columns:repeat(auto-fit,minmax(155px,1fr));gap:14px}
.summary>.tile{padding:18px 20px}.summary .value{font-size:18px}
.summary .value:not(#memory)::before{content:'';display:inline-block;width:8px;height:8px;margin:0 9px 2px 0;border-radius:50%;background:currentColor;box-shadow:0 0 10px currentColor}
.summary .value:not(.ok,.bad,#memory)::before{color:var(--muted);box-shadow:none}
#memory{font-size:13px;line-height:1.6}
progress{display:block;width:100%;height:6px;margin-top:8px;appearance:none;border:none;border-radius:8px;overflow:hidden;background:#ffffff24}
progress::-webkit-progress-bar{background:transparent}progress::-webkit-progress-value{background:var(--accent)}progress::-moz-progress-bar{background:var(--accent)}
.controls{grid-template-columns:repeat(2,minmax(0,1fr));gap:20px}
.actions{gap:10px}
#portList,#detailServices{margin:12px 0}
:is(#portList,#detailServices) .actions{min-height:58px;justify-content:space-between;flex-wrap:nowrap;border-bottom:1px solid #d7ddff1f;padding:7px 0;font-size:14px}
:is(#portList,#detailServices) button{flex:none;min-width:70px;padding:8px 12px}
#detailServices small{padding:10px 0}
#browserChecks{grid-template-columns:repeat(4,minmax(0,1fr))}
#nodeCards{grid-template-columns:repeat(auto-fit,minmax(min(290px,100%),1fr))}
#nodeCards .tile{text-align:center}#nodeCards .actions{justify-content:center}
#nodeCards p{color:var(--muted);font-size:14px}
.qr-cover{position:relative;width:min(100%,228px);min-height:228px;margin:16px auto;background:repeating-conic-gradient(#393451 0% 25%,#24283d 0% 50%) 50%/18px 18px;border-radius:14px;display:grid;place-items:center}
.qr-cover button{position:absolute}.qr-cover .qr{visibility:hidden;filter:blur(16px)}.qr-cover.revealed .qr{visibility:visible;filter:none}.qr-cover.revealed{padding-bottom:52px}.qr-cover.revealed button{bottom:4px}
.qr{width:min(100%,210px);aspect-ratio:1;object-fit:contain;background:white;padding:9px;border-radius:12px}
.bottom{display:flex;align-items:center;justify-content:space-between;gap:16px}.bottom button{flex:none}
@media(max-width:930px){
 .summary,#browserChecks{grid-template-columns:repeat(2,minmax(0,1fr))}
 #nodeBTile:not([hidden])+.tile{grid-column:1/-1}
 .controls{grid-template-columns:minmax(0,1fr)}
}
@media(max-width:760px){
 .panel,.controls{gap:16px}.top{margin:0}.top .actions{width:100%}.top button{flex:1}.brand{gap:12px}h1{font-size:23px}h2{font-size:17px}
 .glass{padding:16px;border-radius:20px}.grid,.summary{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
 .tile,.summary>.tile{padding:12px;border-radius:15px}.value{font-size:14px}.summary .value{font-size:16px}
 .actions{gap:8px}.glass>.actions>*{flex:auto}.glass>.actions>button{padding-inline:10px}small,.diag-note{font-size:12px}
}
@media(prefers-reduced-motion:reduce){*{transition:none}}
</style>
</head>
<body><main>
<section class="panel" id="dashboard">
<div class="top">
 <div class="brand"><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="2" y="3" width="20" height="8" rx="2"/><rect x="2" y="13" width="20" height="8" rx="2"/><path d="M6 7h.5M6 17h.5M11 7h7m-7 10h7"/></svg>
  <div><h1>Node Monitor</h1><div class="sub">服务状态与节点配置</div></div>
 </div>
 <div class="actions"><button id="refresh">刷新状态</button><button id="switchMain" title="关闭详细面板并返回主面板">返回主面板</button></div>
</div>
<div class="summary">
<div class="tile"><small>Xray 服务</small><div class="value" id="xray">读取中</div></div>
<div class="tile"><small>Cloudflare Tunnel 服务</small><div class="value" id="tunnel">读取中</div></div>
<div class="tile"><small>入口 A · 本地监听</small><div class="value" id="nodeA">读取中</div></div>
<div class="tile" id="nodeBTile"><small>入口 B · 本地监听</small><div class="value" id="nodeB">读取中</div></div>
<div class="tile"><small>内存使用</small><div class="value" id="memory">读取中</div><progress id="memoryBar" max="100" aria-label="内存使用率"></progress></div>
</div>
<div class="controls">
 <section class="glass" id="unifiedServices"><h2>服务控制</h2><div id="detailServices"></div>
  <div class="actions"><button id="detailAll" disabled>一键开关</button><button id="detailModules">模块管理</button><button id="defaultPanel"><span id="detailOperation" aria-live="polite">设为默认面板</span></button></div>
 </section>
 <section class="glass"><h2>服务端口管理</h2><div id="portList"></div><small>仅列出真实配置；修改必须经过候选验证及绑定事务的重启确认。</small></section>
</div>
<section class="glass">
  <h2>浏览器网络检测</h2>
  <div class="sub">从当前设备直接向目标网站发起网络请求</div>
  <div class="grid" id="browserChecks"></div>
  <div class="diag-note">可达表示请求已完成，但浏览器无法读取跨站 HTTP 状态码；失败也可能是网站策略或浏览器限制，不代表网站一定无法打开。</div>

</section>
<section class="glass">
  <h2>VPS 出站网络检测</h2>
  <div class="sub">由 VPS 自身执行 DNS、TCP 和 HTTPS 检测</div>
  <div class="grid">
  <div class="tile"><small>DNS 解析</small><div class="value" id="serverDns">读取中</div></div>
  <div class="tile"><small>TCP 443</small><div class="value" id="serverTcp">读取中</div></div>
  <div class="tile"><small>HTTPS 出站</small><div class="value" id="serverHttps">读取中</div></div>
  <div class="tile"><small>VPS 出口 IP</small><div class="value" id="serverEgress">读取中</div></div>
  <div class="tile"><small>VPS 出口运营商</small><div class="value" id="serverISP">读取中</div></div>
  <div class="tile"><small>VPS 出口 ASN</small><div class="value" id="serverASN">读取中</div></div>
  </div>
  <div class="actions">
  <button class="secondary" id="refreshNetwork">刷新网络诊断</button>
  <a class="btn secondary" href="https://speed.cloudflare.com/" target="_blank" rel="noopener noreferrer">Cloudflare 测速</a>
  <a class="btn secondary" href="https://www.speedtest.net/" target="_blank" rel="noopener noreferrer">Ookla 测速</a>
  </div>
  <div class="diag-note" id="networkStatus">登录后自动执行一次网络诊断。</div>
</section>
<section id="nodesSection" class="glass hidden"><h2>NekoBox 节点配置</h2><div class="sub">仅展示真实、完整的节点配置；二维码需点击眼睛后才从服务端获取。</div><div class="grid" id="nodeCards"></div></section>
<div class="bottom"><small>节点状态仅反映服务器进程和本地监听情况，不代表客户端端到端连通性。</small>
<button id="logout">退出登录</button></div>
</section>
</main>
<script>
const $=id=>root.getElementById(id);
const actionButton=bridge.button;
const request=action=>bridge.call('/detail',{action});
function setStatus(id,v){
   const el=$(id);if(!el)return;
  if(typeof v!=='boolean'){
   el.textContent='状态未知';el.className='value';return;
  }
  el.textContent=v?'运行中':'未运行';el.className='value '+(v?'ok':'bad');
}
async function refresh(){
  const s=await request('status');
  setStatus('nodeA',s.node_a);
  $('nodeBTile').hidden=!s.reality_enabled;
  if(s.reality_enabled)setStatus('nodeB',s.node_b);
  $('memory').textContent=s.memory_used+' / '+s.memory_total+' ('+s.memory_percent+'%)';
  $('memoryBar').value=s.memory_percent;
 await bridge.readModules(); await ports();
}
function serviceBlock(state){
 setStatus('xray',state?.services.xray);setStatus('tunnel',state?.services.cloudflared);
 const services=$('detailServices');
 if(!state){
  $('detailAll').disabled=true;
  services.textContent='状态未知，请在「模块管理」中重新检查。';
  return;
 }
 const available=state.modules.filter(m=>m.visible&&m.id!=='panel');
 services.replaceChildren();$('detailAll').disabled=!available.some(m=>m.controllable);
 if(!available.length){
  const hint=document.createElement('small');hint.textContent='暂无可控制的服务，请在「模块管理」中查看安装和配置状态';services.append(hint);
 }
 function addRow(title,action,toggle,enabled=true){
  const row=document.createElement('div'),label=document.createElement('span');
  row.className='actions';label.textContent=title;
  const control=actionButton(action,async()=>{await toggle();await refresh()});
  control.disabled=!enabled;row.append(label,control);services.append(row);
 }
 for(const m of available)addRow(m.name+' · '+m.state,m.controllable?(m.active?'关闭':'开启'):'只读',()=>bridge.toggle(m),m.controllable);
 addRow('测活 · '+(state.heartbeat?'已开启':'已关闭'),state.heartbeat?'关闭':'开启',()=>bridge.call('/heartbeat',{enabled:!state.heartbeat}));
}
async function ports(){let d=await bridge.call('/ports',{});$('portList').replaceChildren();for(let p of d.ports){let row=document.createElement('div');row.className='actions';let text=document.createElement('span');text.textContent=p.name+' · '+p.port;row.append(text,actionButton('修改端口',()=>bridge.port(p)));$('portList').append(row)}}
async function loadConfig(){let d=await bridge.call('/nodes',{});$('nodeCards').replaceChildren();$('nodesSection').classList.toggle('hidden',d.nodes.length===0);for(let node of d.nodes){let card=document.createElement('section');card.className='tile';let title=document.createElement('h3');title.textContent=node.name;let info=document.createElement('p');info.textContent=node.type+' · '+node.address+':'+node.port;card.append(title,info,actionButton('修改名称',async()=>{let name=prompt('节点显示名称',node.name);if(name===null)return;await bridge.call('/node/name',{id:node.id,name});await loadConfig()}));let cover=document.createElement('div');cover.className='qr-cover';let image=document.createElement('img');image.className='qr';image.alt='隐藏的节点二维码';let eye=actionButton('◉ 显示二维码',async()=>{if(image.hasAttribute('src')){image.removeAttribute('src');cover.classList.remove('revealed');eye.textContent='◉ 显示二维码';return}let qr=await bridge.call('/node/qr',{id:node.id});image.src='data:image/svg+xml;base64,'+qr.image;cover.classList.add('revealed');eye.textContent='◉ 隐藏二维码'});cover.append(image,eye);card.append(cover);let actions=document.createElement('div');actions.className='actions';actions.append(actionButton('复制分享链接',async()=>{let d=await bridge.call('/node/share',{id:node.id});await navigator.clipboard.writeText(d.uri)}),actionButton('下载节点配置',async()=>{let d=await bridge.call('/node/share',{id:node.id});let url=URL.createObjectURL(new Blob([d.uri+'\n'],{type:'text/plain'}));let a=document.createElement('a');a.href=url;a.download='node-'+node.id+'.txt';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000)}));card.append(actions);$('nodeCards').append(card)}}
const browserTargets=[
 {name:'百度',url:'https://www.baidu.com/'},
 {name:'淘宝',url:'https://www.taobao.com/'},
 {name:'Google',url:'https://www.google.com/'},
 {name:'YouTube',url:'https://www.youtube.com/'},
 {name:'GitHub',url:'https://github.com/'},
 {name:'OpenAI',url:'https://chatgpt.com/'},
 {name:'Claude',url:'https://claude.ai/'},
 {name:'Gemini',url:'https://gemini.google.com/'}
];

async function loadServerDiagnostics(){
 try{
  const d=await request('serverdiag');
  const fields=[
   ['serverDns',d.dns],
   ['serverTcp',d.tcp],
   ['serverHttps',d.https]
  ];
  fields.forEach(([id,value])=>{
   const el=$(id);
   el.textContent=value||'不可用';
   el.className='value '+(/^正常|^已连接/.test(value||'')?'ok':'bad');
  });
  const put=(id,v)=>$(id).textContent=v||'未获取';
  put('serverEgress',d.egress_ip);
  put('serverISP',d.egress_isp);
  put('serverASN',d.egress_asn);
 }catch(e){
  $('serverHttps').textContent='检测失败';
  $('serverHttps').className='value bad';
  throw e;
 }
}

async function runBrowserChecks(){
 const root=$('browserChecks');
 root.textContent='';
 const cards=browserTargets.map(t=>{
  const tile=document.createElement('div');
  tile.className='tile';
  const label=document.createElement('small');
  label.textContent=t.name;
  const value=document.createElement('div');
  value.className='value';
  value.textContent='等待检测';
  tile.appendChild(label);
  tile.appendChild(value);
  root.appendChild(tile);
  return value;
 });

 for(let i=0;i<browserTargets.length;i+=3){
  await Promise.all(browserTargets.slice(i,i+3).map(async(t,j)=>{
   const value=cards[i+j];
   const controller=new AbortController();
   const started=performance.now();
   const timer=setTimeout(()=>controller.abort(),4500);
   try{
    const separator=t.url.includes('?')?'&':'?';
    await fetch(t.url+separator+'_node_monitor='+Date.now(),{
     method:'GET',
     mode:'no-cors',
     cache:'no-store',
     signal:controller.signal
    });
    value.textContent='可达 · '+Math.round(performance.now()-started)+' ms';
    value.className='value ok';
   }catch(e){
    value.textContent=e.name==='AbortError'?'超时':'失败 / 浏览器限制';
    value.className='value bad';
   }finally{
    clearTimeout(timer);
   }
  }));
 }
}

async function refreshNetwork(){
 $('networkStatus').textContent='正在执行网络诊断……';
 try{
  await Promise.all([loadServerDiagnostics(),runBrowserChecks()]);
  $('networkStatus').textContent='网络诊断完成 · '+new Date().toLocaleTimeString();
 }catch(e){
  $('networkStatus').textContent='部分诊断未完成，请稍后刷新网络诊断。';
  throw e;
 }
}

const refreshAll=()=>Promise.all([refresh(),loadConfig()]);
$('refresh').onclick=bridge.action(refreshAll);
$('refreshNetwork').onclick=bridge.action(refreshNetwork);
$('logout').onclick=bridge.action(bridge.logout);
$('switchMain').onclick=bridge.action(()=>bridge.switch('main'));
bridge.bindDefault('panel',$('defaultPanel'));
$('detailModules').onclick=bridge.action(bridge.modules);
$('detailAll').onclick=bridge.action(bridge.all);
// Only mount once; parallel failures during startup share one alert.
Promise.all([refreshAll(),refreshNetwork()]).catch(bridge.showError);
return serviceBlock;
</script></body></html>"""

def service_active(name):
    try:
        result = subprocess.run(
            ["/bin/systemctl", "is-active", "--quiet", name],
            timeout=2
        )
        return result.returncode == 0
    except Exception:
        return False

def port_active(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False

def get_status():
    mem = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        k, v = line.split(":", 1)
        mem[k] = int(v.strip().split()[0])
    total = mem.get("MemTotal", 0)
    available = mem.get("MemAvailable", 0)
    used = max(0, total - available)
    return {
        "xray": service_active("xray"),
        "tunnel": service_active("cloudflared"),
        "node_a": port_active(int(panel_config["ws"]["listen_port"])),
        "node_b": (
            port_active(int(panel_config["reality"]["listen_port"]))
            if panel_config["reality_enabled"] else False
        ),
        "reality_enabled": panel_config["reality_enabled"],
        "memory_used": str(round(used / 1024)) + " MB",
        "memory_total": str(round(total / 1024)) + " MB",
        "memory_percent": round(used * 100 / total) if total else 0
    }


def find_vless_inbound(port):
    data = json.loads(XRAY_CONFIG.read_text())
    for inbound in data.get("inbounds", []):
        if inbound.get("port") == int(port) and inbound.get("protocol") == "vless":
            return inbound
    raise RuntimeError("未找到端口为 " + str(port) + " 的 VLESS 入站")


def get_uris():
    ws_cfg = panel_config["ws"]
    ws_inbound = find_vless_inbound(ws_cfg["listen_port"])
    ws_clients = ws_inbound.get("settings", {}).get("clients", [])
    ws_stream = ws_inbound.get("streamSettings", {})
    ws_settings = ws_stream.get("wsSettings", {})
    ws_uid = ws_clients[0].get("id") if ws_clients else None
    ws_path = ws_settings.get("path") or ws_cfg.get("path")

    if not ws_uid or not ws_path or ws_stream.get("network") != "ws":
        raise RuntimeError("WS 入站配置不完整或传输类型不是 ws")

    ws_host, ws_port = str(ws_cfg["host"]).strip(), int(ws_cfg["port"])
    ws_query = urlencode({
        "encryption": "none", "security": "tls", "sni": ws_host,
        "fp": "chrome", "type": "ws", "host": ws_host, "path": ws_path
    }, quote_via=quote)
    ws_uri = f"vless://{ws_uid}@{ws_host}:{ws_port}?{ws_query}#Node-A-WS"

    result = {"ws": ws_uri}

    if panel_config["reality_enabled"]:
        reality_cfg = panel_config["reality"]
        reality_inbound = find_vless_inbound(reality_cfg["listen_port"])
        reality_clients = reality_inbound.get("settings", {}).get("clients", [])
        reality_stream = reality_inbound.get("streamSettings", {})
        reality_uid = reality_clients[0].get("id") if reality_clients else None

        if not reality_uid or reality_stream.get("security") != "reality":
            raise RuntimeError("REALITY 入站配置不完整或安全类型不是 reality")

        reality_host = str(reality_cfg["address"]).strip()
        reality_port = int(reality_cfg["port"])
        reality_query = urlencode({
            "encryption": "none", "security": "reality",
            "sni": str(reality_cfg["server_name"]),
            "fp": str(reality_cfg.get("fingerprint", "chrome")),
            "pbk": str(reality_cfg["public_key"]),
            "sid": str(reality_cfg["short_id"]),
            "type": str(reality_cfg.get("network", "tcp")),
            "flow": str(reality_cfg.get("flow", "xtls-rprx-vision"))
        }, quote_via=quote)

        result["reality"] = (
            f"vless://{reality_uid}@{reality_host}:{reality_port}"
            f"?{reality_query}#Node-B-REALITY"
        )

    return result


def get_server_diagnostics():
    now = time.monotonic()
    with diag_lock:
        cached = server_diag_cache.get("data")
        if cached and now - server_diag_cache.get("at", 0) < 60:
            return dict(cached)

    result = {
        "dns": "未检测",
        "tcp": "未检测",
        "https": "未检测",
        "egress_ip": "",
        "egress_isp": "",
        "egress_asn": ""
    }

    # DNS 查询：使用 getent 并设置硬超时
    # getent 会为同一地址列出多种套接字类型。按解析顺序每个地址族只试一次。
    addresses = {}
    try:
        getent = shutil.which("getent")
        if not getent:
            raise FileNotFoundError("getent unavailable")

        proc = subprocess.run(
            [getent, "ahosts", "www.cloudflare.com"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
            check=False
        )

        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                parts = line.split()
                if len(parts) < 2 or parts[1] != "STREAM":
                    continue
                try:
                    address = ipaddress.ip_address(parts[0])
                except ValueError:
                    continue
                addresses.setdefault(address.version, str(address))

        result["dns"] = (
            "正常 · " + " / ".join(addresses.values()) if addresses
            else "失败 · 未取得解析结果"
        )
    except subprocess.TimeoutExpired:
        result["dns"] = "失败 · DNS 超时"
    except Exception:
        result["dns"] = "失败 · DNS 检测工具不可用"

    # 首选地址族不可用时给另一族留出时间，共享原有 2.5 秒总时限。
    if addresses:
        deadline = time.monotonic() + 2.5
        for i, (version, ip) in enumerate(addresses.items()):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                result["tcp"] = "失败 · TimeoutError"
                break
            try:
                with socket.create_connection((ip, 443), timeout=remaining / (len(addresses) - i)):
                    result["tcp"] = f"正常 · TCP 443 · IPv{version}"
                break
            except OSError as exc:
                result["tcp"] = "失败 · " + type(exc).__name__
    else:
        result["tcp"] = "跳过 · DNS 未成功"

    # HTTPS 测试：Cloudflare trace
    try:
        req = urllib.request.Request(
            "https://www.cloudflare.com/cdn-cgi/trace",
            headers={"User-Agent": "NodeMonitor/1.0"}
        )
        with urllib.request.urlopen(req, timeout=4) as response:
            response.read(2048)
            result["https"] = "正常 · HTTP " + str(response.status)
    except Exception as exc:
        result["https"] = "失败 · " + type(exc).__name__

    # VPS 出口 IP、ISP 和 ASN 查询
    try:
        req = urllib.request.Request(
            "https://ipwho.is/",
            headers={"User-Agent": "NodeMonitor/1.0", "Accept": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=3) as response:
            payload = json.loads(response.read(32768).decode("utf-8", "replace"))

        if payload.get("success"):
            conn = payload.get("connection") or {}
            if not isinstance(conn, dict):
                conn = {}

            result["egress_ip"] = str(payload.get("ip") or "")[:100]
            result["egress_isp"] = str(conn.get("isp") or "")[:120]

            asn = conn.get("asn") or conn.get("asn_number") or ""
            org = conn.get("org") or conn.get("asn_org") or ""
            asn_text = ("AS" + str(asn)) if asn else ""
            if org:
                asn_text += (" · " if asn_text else "") + str(org)
            result["egress_asn"] = asn_text[:160]
    except Exception:
        pass

    with diag_lock:
        server_diag_cache["at"] = time.monotonic()
        server_diag_cache["data"] = dict(result)

    return result



def render_components():
    """Independent detailed-page markup/script, hosted in one DOM ShadowRoot.

    Preserves diagnostics, browser checks, share/download and status areas. No
    iframe, main-page import, independent listener or legacy authentication.
    """
    import re
    page = PAGE
    style = re.search(r'<style>(.*?)</style>', page, re.S).group(1)
    markup = re.search(r'<body>(.*?)<script>', page, re.S).group(1)
    script = re.search(r'<script>(.*?)</script>', page, re.S).group(1)
    return style, markup, script

if __name__ == '__main__':
    raise SystemExit('Detailed panel is a unified-service module. Start main.py; no second listener is opened.')
