"""Single-process V1 management entrypoint. Legacy panel.py is never imported.

Run only behind a trusted HTTPS endpoint forwarding to loopback. Bootstrap is CLI
only. No software installation, dependency upgrade or proxy stop on startup.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import ipaddress
import json
import os
import queue
import secrets
import threading
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from active import Active, ServiceError
from auth import Auth, AuthError, BackupPending, Busy, Corrupt, loads, b64, unb64
from function import Coordinator, Memory, ResourceGate, PanelBackend, Discovery, XrayTransaction, XraySelfTest, BoundedCommand, ModuleInstaller, InstallUnavailable


def panel_md5():
    """Label this process's code once at startup, including backend-only changes."""
    root = Path(__file__).resolve().parent
    digest = hashlib.md5(usedforsecurity=False)
    for name in ('active.py', 'auth.py', 'function.py', 'main.py', 'panel.py'):
        path = root / name
        if name == 'panel.py' and not path.is_file():  # Optional detailed view
            continue
        digest.update(path.read_bytes())
    return digest.hexdigest()


PAGE = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>VPS Monitor</title>
<meta name="theme-color" content="#0b102c">
<style>
*{box-sizing:border-box}
:root{
 color-scheme:dark;--ink:#f6f8ff;--muted:#bdc9eb;--edge:#c2d3ff38;--tile:#cad6ff0e;--focus:#a1c4ff;
 --glass:linear-gradient(125deg,#a0c7ff18,#9682ff0a 62%,#c1a0ff18),#0c12349e;
 --frost:blur(18px) saturate(135%);--shadow:inset 0 1px 0 #fff2,0 20px 58px #0305204a;
 --accent:linear-gradient(108deg,#2869e6,#5954ed 53%,#8340df);--shine:inset 0 1px 0 #ffffff4a,0 7px 22px #403add52;
 --sky:linear-gradient(128deg,#081435,#101035 52%,#210e42);--blue:#114bd3;--purple:#7025cb;--waves:.86
}
body{margin:0;min-height:100vh;color:var(--ink);font:16px/1.5 system-ui,-apple-system,'Segoe UI',sans-serif;background:#0b102c;isolation:isolate}
body:has(#login.light:not([hidden])){
 color-scheme:light;--ink:#182345;--muted:#4b5d81;--edge:#5267a445;--focus:#4264d4;--tile:#515cd50d;
 --glass:linear-gradient(130deg,#ffffffce,#ffffff91);--shadow:inset 0 1px 0 #fff,0 24px 72px #40599836;
 --sky:linear-gradient(125deg,#e2f0ff,#eee9ff 60%,#e9dcff);--blue:#67b4ff;--purple:#bd82ff;--waves:.62
}
.sky{
 position:fixed;overflow:hidden;inset:0;z-index:-1;pointer-events:none;
 background:radial-gradient(ellipse 43% 52% at 15% 43%,var(--blue),transparent),
            radial-gradient(ellipse 48% 58% at 85% 64%,var(--purple),transparent),var(--sky)
}
.sky::before,.sky::after{
 content:'';position:absolute;width:clamp(96px,11vw,150px);aspect-ratio:1;filter:blur(10px);opacity:.68;
 background:radial-gradient(closest-side,#5acfff,transparent);left:8%;top:33%
}
.sky::after{left:auto;top:auto;right:10%;bottom:29%;background:radial-gradient(closest-side,#d88aff,transparent)}
.signal{position:absolute;inset:0;width:100%;height:100%;opacity:var(--waves);z-index:1}
body:has(#login[hidden]) .signal{opacity:.45}
@media(prefers-reduced-motion:no-preference){
 .sky::before,.sky::after{animation:drift 11s ease-in-out infinite alternate}
 .sky::after{animation-duration:14s;animation-delay:-6s;animation-direction:alternate-reverse;rotate:180deg}
 @keyframes drift{to{transform:translate3d(12vw,17vh,0) scale(1.5);filter:blur(25px);opacity:.95}}
 main{transition:opacity .25s}
 .switching main{opacity:0}
 body:has(dialog[open]) .sky::before,body:has(dialog[open]) .sky::after{animation-play-state:paused}
}
@media(update:slow){.sky::before,.sky::after{animation:none}}
main{width:min(960px,100% - 48px);margin:auto;padding:clamp(40px,12vh,152px) 0 40px}
main:has(>#detailHost:not([hidden])){width:min(1110px,100% - 48px);padding:40px 0}
main:has(>#login:not([hidden])){width:100%;margin:0;padding:0}
#login:not([hidden])~header,#notice:empty{display:none}
h1,h2,p{margin:0}h1{font-size:28px;letter-spacing:-.8px;line-height:1.25}h2{font-size:19px;line-height:1.4}
small{font-size:13px;color:var(--muted)}
button,input,select{color:inherit;font:inherit;border:1px solid var(--edge);border-radius:12px}
button{font-size:14px;cursor:pointer;padding:10px 16px;font-weight:550;min-height:44px;background:var(--tile);transition:background-color .2s,transform .2s,border-color .2s,box-shadow .2s}
button:hover:enabled{background-color:#c2ceff22;border-color:#c2ceff66}
button:active:enabled{transform:scale(.98)}button:disabled{opacity:.55;cursor:not-allowed}
:focus-visible{outline:2px solid var(--focus);outline-offset:3px}
.icon,.monitor-mark,#loginForm svg{display:block;width:20px;height:20px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round;flex:none}
.monitor-mark{width:52px;height:52px;padding:10px;border-radius:16px;color:white;stroke-width:2.2;background:linear-gradient(135deg,#46c1ff,#406ffb 47%,#8b4bf1);box-shadow:inset 0 1px 2px #ffffff9c,inset 0 -2px 6px #2f26cc66,0 8px 28px #4363ff66}
header:not([hidden]),.row,.bar,.brand,button:has(>.icon){display:flex;align-items:center;gap:12px}
header,.row,.bar{justify-content:space-between}header{margin-bottom:28px}.brand{gap:16px}button:has(>.icon){justify-content:center;gap:9px}
#logout{background:#141a4266}#logout:hover{background:#342b5b}
#app:not([hidden]){display:grid;grid-template-columns:1fr 1fr;gap:22px}
.glass,#loginForm,dialog{background:var(--glass);border:1px solid var(--edge);border-radius:24px;box-shadow:var(--shadow);-webkit-backdrop-filter:var(--frost);backdrop-filter:var(--frost)}
.glass{display:flex;flex-direction:column;padding:26px;min-width:0}.bar{min-height:44px;margin-bottom:18px}
.bar h2{display:flex;align-items:center;gap:10px}.bar .icon{color:#9fcbff}.bar button{font-size:13px;padding:8px 12px}
#services{display:flex;flex:1;flex-direction:column;gap:2px}
#services .row{min-height:74px;flex:1;max-height:110px;border-top:1px solid #c4d0ff22}
#services small{display:block;margin-top:3px}#services .running{color:#7de9ce}
.empty{border:1px dashed var(--edge);padding:24px 16px;margin-bottom:20px;text-align:center;border-radius:16px;background:#060c271f;flex:1;display:grid;align-content:center}
#services .empty small{margin-top:7px}
.switch{flex:none;position:relative;min-height:44px;width:52px;border:0;padding:0}
button.switch,button.switch:hover:enabled{background:none}
.switch::before,.switch::after{content:'';position:absolute;top:8px;left:0;width:52px;height:28px;border-radius:20px;background:#808fb45c;box-shadow:inset 0 0 0 1px #dbe2ff30}
.switch::after{width:22px;height:22px;left:3px;top:11px;background:#fff;transition:transform .25s;box-shadow:0 2px 6px #11163a66}
.switch.on::before{background:var(--accent);box-shadow:var(--shine)}.switch.on::after{transform:translateX(24px)}
.tools{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));grid-template-rows:1fr 1fr auto;gap:12px;flex:1}
.tools button{flex-direction:column;min-height:86px;padding:12px 4px;border-radius:15px}
.tools .icon{color:#9bccff;width:23px;height:23px}.tools button:nth-child(even) .icon{color:#c5afff}
#detail,#errorClose{background:var(--accent);border:0;box-shadow:var(--shine);color:#fff}
#detail{grid-column:1/-1;flex-direction:row;min-height:50px;margin-top:4px}#detail .icon{color:white;width:18px}
#app footer{grid-column:1/-1;text-align:center;color:var(--muted);font:12px/1.6 ui-monospace,monospace;overflow-wrap:anywhere}
code{user-select:all}#notice{white-space:pre-wrap;font-size:14px;color:#fbe0a9;text-align:center;margin:16px 0}
dialog{width:min(92vw,480px);max-height:88dvh;padding:24px;background-color:#111735de;color:var(--ink);overflow-wrap:anywhere}
dialog::backdrop{background:#04092188;-webkit-backdrop-filter:blur(7px);backdrop-filter:blur(7px)}
#body{display:grid;grid-template-columns:minmax(0,1fr);gap:12px;margin:20px 0;color:var(--muted);font-size:14px}
#body:empty{display:none}#body button{color:var(--ink);overflow-wrap:anywhere}
#body section{border-radius:16px;padding:14px;background:var(--tile);border:1px solid var(--edge);display:flex;align-items:center;flex-wrap:wrap;gap:10px}
#body section p{flex:1 1 190px}#body section strong{display:block;color:var(--ink);font-size:16px;margin-bottom:4px}
#body section button{padding:8px 12px}#body section .install{background:var(--accent);color:#fff}
#modal:has(.module-list){width:min(94vw,680px);background-color:#101637f5}
#body:has(.module-list){margin:12px 0}
.module-tools{display:flex;align-items:center;justify-content:space-between;gap:12px}
.module-tools button{flex:none;border-color:#9abbff75;background:#608fff22}
.module-list{display:grid;grid-template-columns:minmax(0,1fr);gap:12px;max-height:56dvh;overflow:auto;overscroll-behavior:contain;padding:2px 4px 3px 0}
.module-list[inert]{opacity:.6}
#body .module-list strong{flex:1 1 150px;margin:0}
.module-list dl{width:100%;margin:0;display:grid;grid-template-columns:2fr 3fr;gap:7px 16px;font-size:13px}
.module-list dl div{display:flex;align-items:baseline;gap:9px;min-width:0}
.module-list dt{flex:none;color:var(--muted)}.module-list dd{margin:0;color:var(--ink)}
.module-list .next{width:100%;border-top:1px solid var(--edge);padding-top:9px;color:#c7dfff}
.module-list .next.ok{color:#7de9ce}
.module-list .shared{font-size:13px;padding:0 2px}
#body pre,.secret{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--tile);border-radius:12px;padding:12px}
input,select{display:block;width:100%;min-width:0;padding:12px;margin:6px 0;font-size:16px;background:#080e2b80;color:var(--ink)}
#close{width:100%;background:var(--accent);color:white;box-shadow:var(--shine);border:none}
@media(hover:hover){.tools button:hover:enabled{transform:translateY(-2px);box-shadow:0 6px 22px #090f3938}#detail:hover,#close:hover{filter:brightness(1.12)}}
@media(max-width:760px){
 main,main:has(>#detailHost:not([hidden])){width:min(540px,100% - 32px);padding:24px 0}
 #app:not([hidden]){grid-template-columns:minmax(0,1fr);gap:16px}.glass,dialog{padding:18px;border-radius:20px}
 header{margin-bottom:20px}.brand{gap:10px}.brand h1{font-size:21px}.brand small{font-size:12px}.brand .monitor-mark{width:42px;height:42px;padding:8px;border-radius:12px}
 #logout{width:44px;font-size:0;gap:0}.bar{margin-bottom:12px}.tools button{min-height:78px}#detail{min-height:48px}
 #services .row{min-height:66px}.empty{padding:15px 10px}
 .sky{background:radial-gradient(ellipse 86% 54% at 5% 15%,var(--blue),transparent),radial-gradient(ellipse 90% 60% at 95% 90%,var(--purple),transparent),var(--sky)}
 .sky::before{top:0;left:0}.sky::after{right:0;bottom:0}
 .signal{height:130%;top:-15%;width:165%;left:-32.5%;transform:rotate(-20deg)}
 .signal .points{display:none}
}
@media(max-width:500px){
 #body section p{flex-basis:100%}
 #body section button{flex:1}
 .module-list dl{grid-template-columns:minmax(0,1fr)}
 #body .module-list strong{flex-basis:100%}
 #body .module-list button{flex:1 1 auto}
 .module-tools{font-size:13px}
}
#login{
 --link:#b4d6ff;--field:#080d2e82;
 min-height:100vh;min-height:100dvh;padding:24px 16px;text-align:center
}
#login.light{--field:#ffffff99;--link:#334ec1}
#login:not([hidden]){display:grid;place-items:center;grid-template-columns:minmax(0,1fr)}
#loginForm{
 position:relative;overflow:hidden;width:min(100%,436px);padding:40px 38px 30px;border-radius:30px;
 border-color:#d6e4ff4d;box-shadow:var(--shadow),0 4px 90px #5251ff24
}
#loginForm::before{content:'';position:absolute;inset:0 5% auto;height:1px;background:linear-gradient(90deg,transparent,#abdeff,#e3d7ff,transparent)}
#loginForm .monitor-mark{width:68px;height:68px;margin:auto;padding:14px;border-radius:21px;stroke-width:2.2}
#loginForm h1{font-size:30px;letter-spacing:-1px;margin:20px 0 6px}
#loginForm p{margin:0 0 19px;color:var(--muted);font-size:15px;line-height:1.6}
#loginForm button{font:inherit;color:inherit;background:none;border:0;padding:0;min-height:44px}
#loginForm .icon-button{display:grid;place-items:center;width:44px;color:var(--muted)}
#loginForm .icon-button:hover{color:var(--ink);background:var(--edge)}
#loginForm #loginTheme{position:absolute;right:14px;top:16px;border-radius:50%;border:1px solid var(--edge)}
#login.light .sun,#login:not(.light) .moon,#password[type=password]~button .slash{display:none}
.login-label{display:flex;align-items:center;justify-content:space-between;font-size:14px;font-weight:600}
#loginForm #forgotPassword{color:var(--link);font-weight:500}
#forgotPassword:hover{text-decoration:underline;text-underline-offset:4px}
.password-field{position:relative;display:flex;align-items:center;color:var(--muted)}
#password{font:inherit;font-size:16px;color:var(--ink);background:var(--field);border:1px solid var(--edge);border-radius:12px;margin:0;padding:0 48px;height:54px;min-width:0;transition:border-color .15s,box-shadow .15s}
#password::placeholder{color:var(--muted)}
#password:focus{outline:0;border-color:var(--focus);box-shadow:0 0 0 4px #7492ff29}
.password-field>svg{position:absolute;left:16px;pointer-events:none}
#password:focus+svg{color:var(--focus)}
#passwordToggle{position:absolute;right:5px}
#loginForm #loginButton{
 display:flex;align-items:center;justify-content:center;gap:9px;width:100%;min-height:52px;margin:20px 0 26px;
 background:var(--accent);box-shadow:var(--shine);color:white;font-weight:650
}
#loginForm #loginButton:hover:enabled{transform:translateY(-2px);box-shadow:0 9px 23px #355bde66}
#loginForm #loginButton:active:enabled{transform:translateY(0)}
#loginForm #loginButton:disabled{cursor:wait;opacity:.8}
#loginForm #loginButton:disabled svg{display:none}
#loginButton:disabled::before{content:'';width:14px;height:14px;border:2px solid #ffffff66;border-top-color:white;border-radius:50%;animation:login-spin .8s linear infinite}
@keyframes login-spin{to{transform:rotate(360deg)}}
#loginForm small{display:block;border-top:1px solid var(--edge);padding-top:20px;font-size:13px;line-height:1.6;color:var(--muted)}
@media(max-width:480px),(max-height:600px){
 #login{padding:16px}
 #loginForm{padding:32px clamp(18px,6vw,26px) 24px;border-radius:20px}
 #loginForm .monitor-mark{width:56px;height:56px;padding:10px;border-radius:16px}
 #loginForm h1{font-size:25px;margin-top:14px}
 #loginForm p{margin-bottom:12px}
 #loginForm #loginButton{margin:16px 0 20px}
 #loginForm small{font-size:12px;padding-top:16px}
}
@media(prefers-reduced-motion:reduce){
 *,*::before,*::after{transition:none!important}
 #loginButton:disabled::before{display:none}
}
#errorDialog{line-height:1.6;width:min(90vw,430px)}
#errorDialog p{margin:14px 0}
#errorTitle{color:#ffb4ad;margin:0;font-size:20px}
#errorHint{color:#c2cce6;font-size:14px}
#errorClose{display:block;margin-left:auto;min-width:88px;font-size:16px}
#login.light:not([hidden])~dialog{background-color:#ffffffbf}
#login.light:not([hidden])~dialog input{background:#f6f8ff}
#login.light:not([hidden])~dialog #errorTitle{color:#b12c32}
#login.light:not([hidden])~dialog #errorHint{color:#586986}
</style>
<div class="sky" aria-hidden="true">
 <svg class="signal" viewBox="0 0 1440 900" preserveAspectRatio="none">
  <defs>
   <linearGradient id="spectrum">
    <stop stop-color="#5594ff"/><stop offset=".19" stop-color="#89e5ff"/><stop offset=".4" stop-color="#6a73ff"/>
    <stop offset=".64" stop-color="#9f70ff"/><stop offset=".85" stop-color="#efbaff"/><stop offset="1" stop-color="#a25aff"/>
   </linearGradient>
   <pattern id="dust" width="371" height="281" patternUnits="userSpaceOnUse" fill="#ddedff">
    <circle cx="76" cy="103" r="1.2"/><circle cx="221" cy="48" r="1.6"/><circle cx="153" cy="187" r=".9"/>
    <circle cx="336" cy="139" r=".8"/><circle cx="295" cy="258" r="1.1"/><circle cx="15" cy="227" r=".7"/>
   </pattern>
   <radialGradient id="glint"><stop stop-color="white"/><stop offset=".2" stop-color="#dcf5ff"/><stop offset=".22" stop-color="#cff3ff" stop-opacity=".53"/><stop offset="1" stop-color="#925cff" stop-opacity="0"/></radialGradient>
   <path id="mark" d="M6.5 5h23a4 4 0 0 1 4 4v14a4 4 0 0 1-4 4h-23a4 4 0 0 1-4-4V9a4 4 0 0 1 4-4ZM7 17h5l3-6 5 11 3-7 2 2h4M18 27v5m-6 0h12"/>
  </defs>
  <rect width="100%" height="100%" fill="url(#dust)" opacity=".54"/>
  <g id="ribbons" fill="none" stroke="url(#spectrum)" stroke-width="1.2"></g>
  <g class="points" fill="url(#glint)">
   <circle cx="176" cy="356" r="14"/><circle cx="369" cy="424" r="10"/>
   <circle cx="1124" cy="278" r="13"/><circle cx="1276" cy="498" r="17"/>
  </g>
 </svg>
</div>
<main>
<div id="login">
 <form id="loginForm" method="post" action="/login" aria-labelledby="loginTitle">
  <button id="loginTheme" type="button" class="icon-button" aria-label="切换到浅色模式">
   <svg viewBox="0 0 24 24" aria-hidden="true">
    <g class="sun"><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5"/></g>
    <path class="moon" d="M20.8 14.2A9 9 0 0 1 9.8 3.2a9 9 0 1 0 11 11Z"/>
   </svg>
  </button>
  <svg class="monitor-mark" viewBox="0 0 36 36" aria-hidden="true">
   <use href="#mark"/>
  </svg>
  <h1 id="loginTitle">VPS Monitor</h1>
  <p>登录节点管理面板</p>
  <div class="login-label">
   <label for="password">管理密码</label>
   <button type="button" id="forgotPassword">忘记密码</button>
  </div>
  <div class="password-field">
   <input id="password" name="password" type="password" autocomplete="current-password" autocapitalize="none" spellcheck="false" enterkeyhint="go" placeholder="请输入管理密码" required>
   <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="10" width="16" height="11" rx="3"/><path d="M7 10V7a5 5 0 0 1 10 0v3m-5 4v3"/></svg>
   <button id="passwordToggle" type="button" class="icon-button" aria-label="显示密码" aria-controls="password">
    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M2 12Q12 -3 22 12Q12 27 2 12Z"/><circle cx="12" cy="12" r="3"/><path class="slash" d="M3 3l18 18"/></svg>
   </button>
  </div>
  <button id="loginButton" type="submit"><span>登录</span><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 12h15m-6-6 6 6-6 6"/></svg></button>
  <small>首次使用请先在服务器终端完成初始化</small>
 </form>
</div>
<header>
 <div class="brand"><svg class="monitor-mark" viewBox="0 0 36 36" aria-hidden="true"><use href="#mark"/></svg>
  <div><h1>VPS Monitor</h1><small>统一节点管理 · plus 开发版</small></div>
 </div>
 <button id="logout" aria-label="退出当前设备" title="退出当前设备"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M10 4H5a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h5m6-13 5 5-5 5M9 12h12"/></svg>退出当前设备</button>
</header>
<div id="app" hidden>
 <section class="glass">
  <div class="bar"><h2><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M2 12h5l3-9 4 18 3-9h5"/></svg>服务控制</h2>
   <button id="all" disabled><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2v10m-6-6a9 9 0 1 0 12 0"/></svg>一键开关</button>
  </div>
  <div id="services" aria-live="polite"></div>
 </section>
 <section class="glass">
  <div class="bar"><h2><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="3" width="7" height="7" rx="2"/><rect x="14" y="3" width="7" height="7" rx="2"/><rect x="3" y="14" width="7" height="7" rx="2"/><rect x="14" y="14" width="7" height="7" rx="2"/></svg>快捷管理</h2></div>
  <div class="tools">
   <button id="api"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M14 14a6 6 0 1 0-4-4l-7 7v4h4v-3h3v-2z"/><circle cx="16" cy="8" r="1"/></svg>API 管理</button>
   <button id="manage"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2 3 6v5q0 7 9 11 9-4 9-11V6ZM8 12l3 3 5-6"/></svg>管理功能</button>
   <button id="modules"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="m12 2 9 5v10l-9 5-9-5V7ZM3 7l9 5 9-5m-9 5v10M8 4l9 5"/></svg>模块管理</button>
   <button id="defaultMain"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 10l9-8 9 8v10a1 1 0 0 1-1 1h-5v-8H9v8H4a1 1 0 0 1-1-1Z"/></svg><span aria-live="polite">设为默认面板</span></button>
   <button id="detail">切换到详细面板<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 12h15m-6-6 6 6-6 6"/></svg></button>
  </div>
 </section>
 <footer>MD5: <code>__PANEL_MD5__</code></footer>
</div>
<div id="detailHost" hidden></div><p id="notice" role="status"></p>
<dialog id="modal" aria-labelledby="title"><h2 id="title"></h2><div id="body"></div><button id="close">确认关闭</button></dialog>
<dialog id="errorDialog" role="alertdialog" aria-labelledby="errorTitle" aria-describedby="errorMessage errorHint">
 <h2 id="errorTitle"></h2><p id="errorMessage"></p><p id="errorHint"></p>
 <button id="errorClose" autofocus>关闭</button>
</dialog></main><script>
'use strict';
let csrf='';
const $=s=>document.getElementById(s);
// Draw the two families of fine lines once. Only the soft light behind them moves.
const ribbons=$('ribbons');
for(let i=0;i<=36;i++){
 const t=i/36;
 const line=document.createElementNS('http://www.w3.org/2000/svg','path');
 line.setAttribute('opacity',.1+.45*(1-t)**3);
 line.setAttribute('d',`M-10 ${340+220*t} C280 ${230+560*t} 360 ${770-510*t} 730 465 S1170 ${240+540*t} 1450 ${560-220*t}
  M-10 ${630+90*t} C320 ${635-460*t} 420 ${135+420*t} 730 455 S1200 ${655-300*t} 1450 ${250-110*t}`);
 ribbons.append(line);
}
function notice(t){$('notice').textContent=t}
class RequestError extends Error{
 constructor(path,status,data){
  super(typeof data?.error==='string'?data.error:'');
  this.path=path;this.status=status;this.committed=data?.committed===true;
 }
}
async function request(path,data){
 const options={method:data?'POST':'GET',cache:'no-store'};
 if(data){
  options.headers={'Content-Type':'application/json','X-CSRF-Token':csrf};
  options.body=JSON.stringify(data);
 }
 let response;
 try{response=await fetch(path,options)}catch{throw new RequestError(path,0)}
 // A proxy may return an HTML error page. Keep the status, never render the body.
 const result=await response.json().catch(()=>null);
 if(!response.ok||!result||typeof result!=='object'||Array.isArray(result)){
  throw new RequestError(path,response.status,result);
 }
 return result;
}
function errorDetails(e){
 const {status,message}=e;
 if(e.committed)return ['变更已提交（503）','事件备份尚未完成。','请先核对变更和备份状态，不要重复提交。'];
 if(message==='operation outcome requires verification')return ['操作结果待确认（503）','服务暂时无法确认操作结果。','请刷新并核对实际状态，不要重复提交。'];
 if(status===0)return ['网络连接失败','无法连接到面板服务。','请检查网络连接，恢复后先确认操作结果再重试。'];
 if(status===503){
  if(message==='unmeasured operation profile; admission refused')return ['服务不可用（503）','此操作尚未配置资源预算。','请联系管理员核对该操作的资源配置。'];
  const reason=message.startsWith('memory pressure')?'服务器可用内存不足，已暂停本次操作。':'服务暂时无法处理请求。';
  return ['服务繁忙（503）',reason,'请稍后重试。若已提交变更，请先核对实际状态。'];
 }
 if(e.path==='/module/install'&&status===409)return ['模块暂时无法安装',message,'请核对模块状态和安装条件后再试。'];
 if(message==='expired or mismatched confirmation')return ['确认已失效','确认已过期、已使用或与当前会话不匹配。','请刷新并核对当前状态，按需重新确认。'];
 if(message==='invalid credentials')return [e.path==='/login'?'登录失败':'验证失败','管理密码错误。','请检查大小写和输入内容后重试。'];
 if(message.startsWith('password length'))return ['密码长度不符合要求','密码须为 16 至 1024 个字符，且不超过 4096 字节。','请核对密码后重新输入。'];
 if(message==='password confirmation mismatch')return ['密码不一致','两次输入的新密码不同。','请核对新密码和确认密码。'];
 if(message==='invalid recovery input'||message==='invalid recovery key')return ['恢复密码失败','恢复密钥无效或两次密码不一致。','请核对恢复密钥和新密码后重试。'];
 if(status===401||message==='unauthorized'||message==='CSRF rejected')return ['登录状态无效','当前会话无法通过验证。','请刷新页面并重新登录。'];
 if(e.name==='NotAllowedError')return ['操作被浏览器阻止','浏览器未授予所需权限。','请检查此网站的权限设置后重试。'];
 if(status&&!message)return ['响应异常','面板未返回有效数据（HTTP '+status+'）。','请刷新页面核对操作结果，若问题持续请联系管理员。'];
 return ['操作失败',message||'未能完成本次操作。','请检查输入和当前服务状态，确认后再试。'];
}
function showError(e){
 const dialog=$('errorDialog');
 const [title,message,hint]=errorDetails(e);
 notice('');
 $('errorTitle').textContent=title;
 $('errorMessage').textContent=message;
 $('errorHint').textContent=hint;
 if(!dialog.open)dialog.showModal();
}
$('errorClose').onclick=()=>$('errorDialog').close();
function action(fn){return async()=>{try{await fn()}catch(e){showError(e)}}}
function button(t,fn){let b=document.createElement('button');b.textContent=t;b.onclick=action(fn);return b}
function show(title){if($('modal').open)$('modal').close();$('title').textContent=title;$('body').replaceChildren();$('modal').showModal();return $('body')}
$('close').onclick=()=>$('modal').close();
$('modal').onclose=()=>{if(!$('modal').open)$('body').replaceChildren()};
async function refresh(){
 const s=await request('/session');csrf=s.csrf;$('login').hidden=true;$('app').hidden=!$('detailHost').hidden;
 await readModules();
}
// One read-only snapshot drives both mounted service lists and the module dialog.
let renderDetailServices,modulesPending;
function readModules(){
 if(!modulesPending)modulesPending=request('/modules',{}).then(st=>{
  renderServices(st);
  renderDetailServices?.(st);
  return st;
 }).catch(e=>{
  $('all').disabled=true;
  $('services').textContent='状态未知，请在「模块管理」中重新检查。';
  renderDetailServices?.(null);
  throw e;
 }).finally(()=>{modulesPending=null});
 return modulesPending;
}
function renderServices(st){
 const services=$('services');
 const available=st.modules.filter(m=>m.visible&&m.id!=='panel');
 services.replaceChildren();$('all').disabled=!available.some(m=>m.controllable);
 if(!available.length){
  const empty=document.createElement('div'),hint=document.createElement('small');
  empty.className='empty';empty.textContent='暂无可控制的服务';
  hint.textContent='请在「模块管理」中查看安装和配置状态';
  empty.append(hint);services.append(empty);
 }
 function addSwitch(label,state,on,toggle,enabled=true){
  const row=document.createElement('div'),text=document.createElement('div'),status=document.createElement('small');
  row.className='row';text.textContent=label;status.textContent=state;
  if(on)status.className='running';
  text.append(status);
  const b=button('',async()=>{await toggle();await refresh()});
  b.disabled=!enabled;
  b.className='switch'+(on?' on':'');b.setAttribute('aria-label',label);b.setAttribute('aria-pressed',String(on));
  row.append(text,b);services.append(row);
 }
 for(const m of available)addSwitch(m.name,m.state+(m.controllable?'':' · 只读，见模块管理'),m.active,()=>toggleService(m),m.controllable);
 addSwitch('测活',st.heartbeat?'已开启':'已关闭',st.heartbeat,()=>request('/heartbeat',{enabled:!st.heartbeat}));
}
// Both views stay mounted. Render their buttons from the same saved preference.
const defaultButtons=new Map();
let defaultPanel='',defaultBusy=false;
function renderDefault(){
 for(const [name,button] of defaultButtons){
  const current=defaultPanel===name;
  const label=name==='main'?'主面板':'详细面板';
  button.disabled=defaultBusy||current;
  button.querySelector('span').textContent=current?label+'已设为默认':'设为默认面板';
 }
}
function bindDefault(name,button){
 defaultButtons.set(name,button);
 renderDefault();
 button.onclick=action(async()=>{
  defaultBusy=true;
  renderDefault();
  try{
   const prefs=await request('/preferences',{default_panel:name});
   defaultPanel=prefs.default_panel;
  }finally{defaultBusy=false;renderDefault()}
 });
}
async function openDefault(){
 defaultBusy=true;
 renderDefault();
 try{
  await refresh();
  const prefs=await request('/preferences',{});
  defaultPanel=prefs.default_panel;
  if(defaultPanel==='panel')await switchPanel('panel');
 }finally{defaultBusy=false;renderDefault()}
}
function loginTheme(light){
 $('login').classList.toggle('light',light);
 $('loginTheme').setAttribute('aria-label',light?'切换到深色模式':'切换到浅色模式');
}
try{loginTheme(localStorage.getItem('vps.loginTheme')==='light')}catch{}
$('loginTheme').onclick=()=>{
 const light=!$('login').classList.contains('light');
 loginTheme(light);
 try{localStorage.setItem('vps.loginTheme',light?'light':'dark')}catch{}
};
function revealPassword(visible){
 $('password').type=visible?'text':'password';
 $('passwordToggle').setAttribute('aria-label',visible?'隐藏密码':'显示密码');
}
$('passwordToggle').onclick=()=>{
 revealPassword($('password').type==='password');
 $('password').focus();
};
function loginBusy(busy){
 $('loginForm').setAttribute('aria-busy',String(busy));
 $('password').readOnly=busy;
 $('passwordToggle').disabled=$('forgotPassword').disabled=$('loginButton').disabled=busy;
 $('loginButton').querySelector('span').textContent=busy?'登录中…':'登录';
}
const signIn=action(async()=>{
 if($('loginButton').disabled)return;
 const trigger=document.activeElement;
 revealPassword(false);
 loginBusy(true);
 try{
  const pending=request('/login',{password:$('password').value});
  $('password').value='';
  await pending;
  notice('');
  await openDefault();
 }finally{
  loginBusy(false);
  if(!$('login').hidden)trigger.focus();
 }
});
$('loginForm').onsubmit=event=>{event.preventDefault();return signIn()};
async function logout(){await request('/logout',{});location.reload()}
$('logout').onclick=action(logout);
$('api').onclick=()=>{let body=show('API 管理');body.append(button('生成 API Key',async()=>{return fields('生成 API Key',[['name','API 名称','text']],async data=>{let j=await request('/api/create',data);let box=show('API Key');let p=document.createElement('p');p.className='secret';p.textContent=j.key;box.append(p,button('复制',async()=>navigator.clipboard.writeText(j.key)))});} ),button('读取 API Key',async()=>{let j=await request('/api/list');let box=show('选择 API');for(let r of j.items){let row=document.createElement('div');row.className='row';row.append(button(r.name,async()=>{let k=await request('/api/read',{ident:r.id});let b=show(r.name);let p=document.createElement('p');p.className='secret';p.textContent=k.key;b.append(p,button('复制',async()=>navigator.clipboard.writeText(k.key)))}),button('删除',async()=>{if(!confirm('确认删除 API：'+r.name+'？'))return;await request('/api/delete',{ident:r.id,confirmation_name:r.name});row.remove()}));box.append(row)}}))};
async function fields(title, items, perform){let box=show(title);let inputs={};for(let item of items){let label=document.createElement('label');label.textContent=item[1];let input=document.createElement('input');input.type=item[2]||'password';input.autocomplete='off';inputs[item[0]]=input;label.append(input);box.append(label)}box.append(button('确认执行',async()=>{let data={};for(let [k,v] of Object.entries(inputs))data[k]=v.value;await perform(data);for(let v of Object.values(inputs))v.value='' }))}
$('manage').onclick=()=>{let box=show('管理功能');box.append(
button('修改管理密码',()=>fields('修改管理密码',[['old','当前密码'],['new','新密码'],['confirmation','确认新密码']],async d=>{await request('/password',d);location.reload()})),
button('本地加密备份',async()=>{await request('/backup/local',{});notice('本地备份完成')}),
button('导出外部加密备份',()=>fields('独立备份密码',[['password','独立备份密码']],async d=>{let r=await request('/backup/export',d);let bytes=Uint8Array.from(atob(r.package),c=>c.charCodeAt(0));let url=URL.createObjectURL(new Blob([bytes],{type:'application/octet-stream'}));let a=document.createElement('a');a.href=url;a.download='vps-auth-backup.enc';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);$('modal').close();notice('导出完成，请异地保存并保管独立密码')})),
button('恢复外部备份',async()=>{let b=show('恢复外部备份（使所有旧 Session 失效）');let f=document.createElement('input');f.type='file';let pass=document.createElement('input');pass.type='password';pass.placeholder='独立备份密码';b.append(f,pass,button('确认恢复',async()=>{if(!f.files[0]||f.files[0].size>1048576)throw Error('请选择不超过 1 MiB 的加密备份');if(!confirm('确认验证并恢复认证数据？所有 Session 将失效。'))return;let raw=new Uint8Array(await f.files[0].arrayBuffer());let text='';for(let i=0;i<raw.length;i+=4096)text+=String.fromCharCode(...raw.subarray(i,i+4096));await request('/backup/restore',{package:btoa(text),password:pass.value});location.reload()}))}),
button('恢复本地备份',async()=>{let b=show('选择本地备份');for(let slot of ['latest','previous'])b.append(button(slot,async()=>{if(!confirm('确认恢复 '+slot+'？所有 Session 将失效。'))return;await request('/backup/local-restore',{slot});location.reload()}))}),
button('轮换主密钥',async()=>{if(!confirm('确认轮换 LMK/KEK/DEK，并触发加密备份？'))return;let r=await request('/keys/rotate',{});notice('密钥已轮换，版本 '+r.version)}),
button('清理无引用对象',async()=>{if(!confirm('仅清理不被当前状态和本地备份引用的对象？'))return;let r=await request('/keys/cleanup',{});notice('已清理对象 '+r.removed)}))};
$('forgotPassword').onclick=action(()=>{
 revealPassword(false);
 return fields('恢复密码',[['recovery','恢复密钥'],['new','新管理密码'],['confirmation','确认密码']],async d=>{
  const r=await request('/recover',d);
  $('password').value='';
  const b=show('新恢复密钥（仅本次展示）');
  const note=document.createElement('p');note.textContent='密码已恢复。请保存新恢复密钥，旧密钥和全部旧会话已失效。';
  const p=document.createElement('p');p.className='secret';p.textContent=r.recovery;
  b.append(note,p,button('复制',()=>navigator.clipboard.writeText(r.recovery)));
 });
});
let detailReady=false;
async function switchPanel(name){
 if(!['main','panel'].includes(name))return;
 document.body.classList.add('switching');
 try{
   if(!matchMedia('(prefers-reduced-motion:reduce)').matches)await new Promise(r=>setTimeout(r,300));
  if(name==='panel'&&!detailReady){
   const d=await request('/view',{view:'panel'});
   const host=$('detailHost');
   const shadow=host.shadowRoot||host.attachShadow({mode:'open'});
   const style=document.createElement('style');style.textContent=d.style;
   const content=document.createElement('div');content.innerHTML=d.markup;
   shadow.replaceChildren(style,content);
   renderDetailServices=mountDetailed(shadow,{
    call:request,action,button,showError,expired:()=>location.reload(),switch:switchPanel,bindDefault,
    modules:moduleWindow,readModules,all:allServices,toggle:toggleService,port:portWindow,logout
   });
   detailReady=true;
  }
  $('app').hidden=name==='panel';
   $('detailHost').hidden=name!=='panel';
   document.querySelector('header').hidden=name==='panel';
   window.scrollTo(0,0);
 }finally{document.body.classList.remove('switching')}
}
$('detail').onclick=action(()=>switchPanel('panel'));
bindDefault('main',$('defaultMain'));
async function toggleService(m){if(m.id==='panel'){return switchPanel('panel')}let p=await request('/service/prepare',{id:m.id,enabled:!m.active});if(!confirm(p.warning))return;await request('/service/apply',{confirmation:p.confirmation});}
async function allServices(){
 const d=await readModules(),eligible=d.modules.filter(m=>m.controllable);
 if(!eligible.length)return;
 const p=await request('/service/prepare',{id:'all',enabled:eligible.some(m=>!m.active)});
 if(!confirm(p.warning))return;
 await request('/service/apply',{confirmation:p.confirmation});await refresh();
}
$('all').onclick=action(allServices);
async function moduleWindow(){
 const body=show('模块管理'),tools=document.createElement('div'),status=document.createElement('span');
 const list=document.createElement('div'),recheck=button('重新检查',()=>load());
 tools.className='module-tools';list.className='module-list';status.setAttribute('role','status');
 tools.append(status,recheck);body.append(tools,list);
 const open=()=>list.isConnected&&$('modal').open;
 async function load(message=''){
  recheck.disabled=true;list.inert=true;status.textContent='正在检查模块状态…';
  try{
   const d=await readModules();
   if(!open())return;
   const note=document.createElement('div');note.className='shared';
   note.textContent='WS、XHTTP 和 REALITY 共用 Xray 程序和服务，入站配置各自独立。';
   list.replaceChildren(note,...d.modules.map(moduleRow));
   list.inert=false;
   status.textContent=message||'已检查 · '+new Date().toLocaleTimeString()+' · 仅读取状态';
  }catch(e){
   if(!open())return;
   status.textContent='检查失败，原结果可能已过期。请重新检查。';
   throw e;
  }finally{recheck.disabled=false}
 }
 function moduleRow(m){
  const row=document.createElement('section'),name=document.createElement('strong');
  const xray=['ws','xhttp','reality'].includes(m.id);
  row.dataset.module=m.id;name.textContent=m.name;row.append(name);
  if(!m.installed){
   const install=button('安装',async()=>{
    if(recheck.disabled)return;
    install.disabled=true;recheck.disabled=true;
    try{
     const p=await request('/module/install',{service:m.id});
     const program=xray?'Xray（WS、XHTTP、REALITY 共用）':m.name;
     const prompt='确认安装 '+program+(p.version?' '+p.version:'')+'？\\n缺少或待核对：'+p.missing.join('、')+'。\\n'+p.warning;
     if(!open()||!row.isConnected||!confirm(prompt)){
      await request('/module/install',{service:m.id,cancel:p.confirmation});
      return;
     }
     install.textContent='安装中…';
     const result=await request('/module/install',{service:m.id,confirmation:p.confirmation});
     const text=result.next||'详细面板已安装，请重启管理服务。';
     notice(text);
     if(open())await load(text);
    }finally{
     install.disabled=false;recheck.disabled=false;install.textContent='安装';
    }
   });
   install.className='install';install.disabled=!!m.install_blocked;row.append(install);
  }
  if(xray)row.append(button('配置向导',()=>wizard(m.id)));
  if(m.id==='cloudflared')row.append(button('Cloudflare 配置指导',cloudGuide));
  if(m.id==='panel'){
   row.append(m.installed?($('detailHost').hidden?'已安装 · 当前已关闭':'已安装 · 当前已打开'):m.state);
   return row;
  }
  const facts=document.createElement('dl');
  for(const [key,label] of [['program','程序'],['unit','单元'],['service','服务'],['config','配置']]){
   const pair=document.createElement('div'),dt=document.createElement('dt'),dd=document.createElement('dd');
   dt.textContent=label;dd.textContent=m.checks[key];pair.append(dt,dd);facts.append(pair);
  }
  const next=document.createElement('div');next.className='next'+(m.controllable?' ok':'');
  next.textContent='下一步：'+m.next;row.append(facts,next);
  return row;
 }
 await load();
}
$('modules').onclick=action(moduleWindow);
async function cloudGuide(){let d=await request('/cloud-guide',{});let b=show(d.title);for(let text of [d.ws_rule,d.panel_rule]){let p=document.createElement('p');p.textContent=text;b.append(p,button('复制',()=>navigator.clipboard.writeText(text)))}let note=document.createElement('p');note.textContent=d.note;b.append(note)}
async function wizard(kind){let schema=await request('/xray/schema',{kind});let b=show(schema.title);let note=document.createElement('p');note.textContent=schema.description;b.append(note);let inputs={};for(let f of schema.fields){let label=document.createElement('label');label.textContent=f.label+(f.required?' *':'（可选）')+' — '+f.help;let el=document.createElement('input');el.type=f.secret?'password':'text';el.autocomplete='off';el.value=f.value||'';inputs[f.name]=el;label.append(el);b.append(label)}b.append(button('验证候选配置与查看差异',async()=>{let values={};for(let [k,v] of Object.entries(inputs))values[k]=v.value;let p=await request('/xray/preview',{kind,values});let box=show('确认 Xray 配置变更');let diff=document.createElement('pre');diff.textContent=p.diff;box.append(diff);let warn=document.createElement('p');warn.textContent=p.warning;box.append(warn,button('明确同意应用并重启',async()=>{await request('/xray/apply',{confirmation:p.confirmation});$('modal').close();notice('配置已应用并验证');await refresh()}))}))}
async function portWindow(port){if(!port.editable)throw Error(port.reason||'该端口不属于本项目，禁止修改');return fields('修改端口 '+port.name+'（当前 '+port.port+'）',[['port','新端口','number']],async data=>{let p=await request('/port/preview',{id:port.id,port:data.port});let b=show('端口变更确认');let diff=document.createElement('pre');diff.textContent=p.diff;b.append(diff,button('确认应用并重启 Xray',async()=>{await request('/xray/apply',{confirmation:p.confirmation});$('modal').close();notice('端口变更完成')}))})}
openDefault().catch(e=>{
 if(e.path==='/session'&&e.status===401&&e.message==='unauthorized'){
  if(document.activeElement===document.body&&matchMedia('(pointer:fine)').matches)$('password').focus();
  return;
 }
 showError(e);
});

</script></html>'''.replace('__PANEL_MD5__', panel_md5(), 1)


class Server(HTTPServer):
    def __init__(self, address, handler, coordinator, origin):
        self.coordinator, self.origin = coordinator, origin
        self.panel_backend = PanelBackend(coordinator,port=address[1] or None)
        self.csrf_key = secrets.token_bytes(32)
        self.tasks = queue.Queue(maxsize=2)
        super().__init__(address, handler)
        self.panel_backend.port=self.server_port
        for i in range(2):
            threading.Thread(target=self.worker, name='http-'+str(i), daemon=True).start()

    def process_request(self, request, address):
        request.settimeout(5)
        try:
            self.tasks.put_nowait((request,address))
        except queue.Full:
            self.shutdown_request(request)

    def worker(self):
        while True:
            request,address=self.tasks.get()
            try:
                self.finish_request(request,address)
            except Exception:
                self.handle_error(request,address)
            finally:
                self.shutdown_request(request); self.tasks.task_done()

    def handle_error(self, request, address):
        # Never log request bodies, cookies or tracebacks containing secrets.
        pass


class Handler(BaseHTTPRequestHandler):
    server_version = 'VPSMonitor'
    sys_version = ''
    protocol_version = 'HTTP/1.0'

    def log_message(self, *args):
        pass

    def token(self):
        cookie=SimpleCookie()
        try: cookie.load(self.headers.get('Cookie',''))
        except Exception: raise AuthError('invalid cookie') from None
        return cookie['__Host-vps_session'].value if '__Host-vps_session' in cookie else ''

    def csrf(self, token):
        return hmac.new(self.server.csrf_key,token.encode(),hashlib.sha256).hexdigest()

    def reply(self, code, data, cookie=None, html=False):
        raw=data.encode() if html else json.dumps(data,ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type','text/html; charset=utf-8' if html else 'application/json; charset=utf-8')
        self.send_header('Content-Length',str(len(raw)))
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('Content-Security-Policy',"default-src 'self'; connect-src 'self' https://www.baidu.com https://www.taobao.com https://www.google.com https://www.youtube.com https://github.com https://chatgpt.com https://claude.ai https://gemini.google.com; img-src 'self' data:; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if cookie is not None: self.send_header('Set-Cookie',cookie)
        self.end_headers(); self.wfile.write(raw)

    def do_GET(self):
        try:
            if self.headers.get('Host') != urlsplit(self.server.origin).netloc:
                raise AuthError('unexpected Host')
            if self.path == '/':
                try:
                    import panel
                    script=panel.render_components()[2]
                except ImportError:
                    script="bridge.expired();throw Error('详细面板尚未安装')"
                entry=PAGE.replace('<script>', '<script>function mountDetailed(root,bridge){'+script+'}\n',1)
                return self.reply(200,entry,html=True)
            token=self.token(); self.server.coordinator.auth.validate(token)
            if self.path == '/session': return self.reply(200,{'csrf':self.csrf(token)})
            if self.path == '/status': return self.reply(200,self.server.coordinator.status(token))
            raise AuthError('route unavailable')
        except AuthError as exc:
            self.reply(401,{'error':str(exc)})
        except Exception:
            self.reply(503,{'error':'service unavailable; no operation completed'})

    def do_POST(self):
        try:
            if (self.headers.get('Origin') != self.server.origin or
                    self.headers.get('Host') != urlsplit(self.server.origin).netloc):
                raise AuthError('origin rejected')
            if self.headers.get('Transfer-Encoding') is not None:
                raise AuthError('chunked requests not accepted')
            lengths=self.headers.get_all('Content-Length',[])
            if len(lengths)!=1 or not lengths[0].isdigit() or not 0<int(lengths[0])<=1_400_000:
                raise AuthError('invalid request size')
            if self.headers.get_content_type() != 'application/json':
                raise AuthError('JSON required')
            raw=self.rfile.read(int(lengths[0]))
            if len(raw)!=int(lengths[0]): raise AuthError('incomplete request')
            data=loads(raw,1_400_000)
            if not isinstance(data,dict): raise AuthError('object required')
            c=self.server.coordinator
            if self.path == '/login':
                # Conservative single trusted-loopback source bucket. Do not trust
                # unvalidated forwarding headers for rate limit identity.
                token=c.auth.login(data.get('password'),source=self.client_address[0])
                return self.reply(200,{'ok':True},'__Host-vps_session='+token+'; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=86400')
            if self.path == '/recover':
                replacement=c.auth.recover(data.get('recovery'),data.get('new'),data.get('confirmation'),source=self.client_address[0])
                return self.reply(200,{'recovery':replacement})
            token=self.token(); c.auth.validate(token)
            if not hmac.compare_digest(self.headers.get('X-CSRF-Token',''),self.csrf(token)):
                raise AuthError('CSRF rejected')
            backend=self.server.panel_backend
            if self.path == '/view':
                if data.get('view')!='panel': raise AuthError('invalid view')
                import panel
                panel.authorize(c,token)
                style,markup,script=panel.render_components()
                return self.reply(200,{'style':style,'markup':markup})
            if self.path == '/preferences':return self.reply(200,backend.preferences(token,data.get('default_panel')))
            if self.path == '/modules':return self.reply(200,backend.modules(token,getattr(self.server,'module_installer',None)))
            if self.path == '/nodes':return self.reply(200,{'nodes':backend.nodes(token)})
            if self.path == '/node/name':return self.reply(200,backend.rename(token,data.get('id'),data.get('name')))
            if self.path == '/node/share':return self.reply(200,{'uri':backend.share(token,data.get('id'))})
            if self.path == '/node/qr':return self.reply(200,{'image':backend.qr(token,data.get('id'))})
            if self.path == '/ports':return self.reply(200,{'ports':backend.ports(token)})
            if self.path == '/cloud-guide':return self.reply(200,backend.guide(token))
            if self.path == '/detail':return self.reply(200,backend.detail(token,data.get('action')))
            if self.path == '/module/install':
                installer=getattr(self.server,'module_installer',None)
                if installer is None:raise AuthError('isolated installer runner unavailable')
                service=data.get('service')
                if not isinstance(service,str):raise AuthError('module service required')
                if set(data)=={'service','cancel'}:
                    result=installer.cancel(token,data['cancel'],service)
                elif set(data)=={'service','confirmation'}:
                    result=installer.execute(token,data['confirmation'],service)
                elif set(data)=={'service'}:
                    installer.preflight(service)
                    result=installer.prepare(token,service)
                else:
                    raise AuthError('invalid module installation request')
                return self.reply(200,result)
            if self.path == '/service/prepare':return self.reply(200,backend.prepare_service(token,data.get('id'),data.get('enabled')))
            if self.path == '/service/apply':return self.reply(200,backend.apply_service(token,data.get('confirmation')))
            if self.path == '/xray/schema':return self.reply(200,backend.schema(token,data.get('kind')))
            if self.path == '/xray/preview':return self.reply(200,backend.preview(token,data.get('kind'),data.get('values')))
            if self.path == '/port/preview':return self.reply(200,backend.port_preview(token,data.get('id'),data.get('port')))
            if self.path == '/xray/apply':return self.reply(200,backend.apply_candidate(token,data.get('confirmation')))
            if self.path == '/logout':
                c.auth.logout(token)
                return self.reply(200,{'ok':True},'__Host-vps_session=; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=0')
            if self.path == '/api/list': return self.reply(200,{'items':c.api(token,'list')})
            if self.path == '/api/create': return self.reply(200,c.api(token,'create',name=data.get('name')))
            if self.path == '/api/read': return self.reply(200,{'key':c.api(token,'read',ident=data.get('ident'))})
            if self.path == '/api/delete':
                c.api(token,'delete',ident=data.get('ident'),confirmation_name=data.get('confirmation_name'))
                return self.reply(200,{'ok':True})
            if self.path == '/password':
                c.auth.change_password(token,data.get('old'),data.get('new'),data.get('confirmation'),source=self.client_address[0])
                return self.reply(200,{'ok':True})
            if self.path == '/backup/export':
                return self.reply(200,{'package':b64(c.auth.export_backup(token,data.get('password')))})
            if self.path == '/backup/restore':
                c.auth.restore_backup(token,unb64(data.get('package')),data.get('password'))
                return self.reply(200,{'ok':True,'sessions_revoked':True})
            if self.path == '/backup/local':
                return self.reply(200,{'revision':c.auth.local_backup(token)})
            if self.path == '/backup/local-restore':
                c.auth.restore_local(token,data.get('slot'));return self.reply(200,{'ok':True,'sessions_revoked':True})
            if self.path == '/keys/rotate':
                return self.reply(200,{'version':c.auth.rotate_keys(token)})
            if self.path == '/keys/cleanup':
                return self.reply(200,{'removed':c.auth.collect_objects(token)})
            if self.path == '/heartbeat':
                c.auth.validate(token); c.active.set_heartbeat(data.get('enabled')); return self.reply(200,{'ok':True})
            raise AuthError('operation unavailable')
        except BackupPending:
            self.reply(503,{'error':'change committed; event backup pending; do not retry blindly','committed':True})
        except InstallUnavailable as exc:
            self.reply(409,{'error':str(exc)})
        except Busy as exc:
            self.reply(503,{'error':str(exc)})
        except (AuthError,ServiceError) as exc:
            self.reply(403,{'error':str(exc)})
        except (TypeError,ValueError):
            self.reply(403,{'error':'invalid request'})
        except Exception:
            self.reply(503,{'error':'operation outcome requires verification'})


def cli():
    p=argparse.ArgumentParser(description='V1 unified main/detail management service')
    p.add_argument('--data',required=True)
    p.add_argument('--resource-profile',required=True,help='private JSON of measured incremental profiles and reserve bytes')
    p.add_argument('--restore-fresh',help='encrypted external backup; trusted terminal, empty vault only')
    p.add_argument('--initialize',action='store_true',help='trusted terminal bootstrap; do not expose through HTTP')
    p.add_argument('--xray-config',default='/usr/local/etc/xray/config.json')
    p.add_argument('--cloud-config',help='existing operator-managed Cloudflared configuration; never rewritten')
    p.add_argument('--single-writer',action='store_true',help='operator attests this process is the only Xray config writer')
    p.add_argument('--task-memory-max',type=int,help='measured isolated test task cgroup cap in bytes; no invented default')
    p.add_argument('--task-slice',help='administrator-provisioned isolated management slice')
    p.add_argument('--bind',default='127.0.0.1')
    p.add_argument('--port',type=int,required=True)
    p.add_argument('--origin',required=True,help='exact public HTTPS origin')
    args=p.parse_args()
    if not ipaddress.ip_address(args.bind).is_loopback: p.error('loopback binding required')
    origin=urlsplit(args.origin)
    if origin.scheme!='https' or not origin.netloc or origin.path or origin.query or origin.fragment or origin.username:
        p.error('exact HTTPS origin required')
    with open(args.resource_profile,'rb') as f:
        profile=loads(f.read(262145))
        profile_stat=os.fstat(f.fileno())
    if (not isinstance(profile,dict) or not isinstance(profile.get('profiles'),dict) or
        type(profile.get('reserve')) is not int or not 0 < profile['reserve'] < 200_000_000 or
        any(type(v) is not int or not 0 < v < 200_000_000 for v in profile['profiles'].values())):
        p.error('positive measured byte profiles and reserve required')
    store = profile.get('module_store')
    program_dir = None
    if 'module_store' in profile:
        if profile_stat.st_uid != ModuleInstaller.STORE_UID or profile_stat.st_mode & 0o022:
            p.error('module_store requires a root-owned profile without group or other write access')
        try:program_dir = ModuleInstaller.store_bin(store)
        except InstallUnavailable as exc:p.error(str(exc))
    gate=ResourceGate(Memory(),profile['profiles'],profile['reserve'])
    auth=Auth(args.data,gate=gate); active=Active()
    try:
        if args.restore_fresh:
            if args.initialize or not os.isatty(0): p.error('fresh restore requires trusted terminal and exclusive mode')
            with open(args.restore_fresh,'rb') as backup:
                package=backup.read(1048577)
            auth.import_fresh(package,getpass.getpass('独立备份密码：'),local_authority=True)
            print('认证备份已恢复，所有旧 Session 无效')
            return
        if args.initialize:
            if not os.isatty(0): p.error('interactive trusted terminal required')
            recovery=auth.initialize(getpass.getpass('管理密码：'),getpass.getpass('确认密码：'),local_authority=True)
            print('恢复密钥仅展示一次：',recovery)
            return
        active.start_monitor()
        coordinator=Coordinator(auth,active,gate)
        coordinator.discovery=Discovery(active,args.xray_config,args.cloud_config,program_dir)
        import shutil
        launcher=None
        if args.task_memory_max is not None:
            import re
            if not 0 < args.task_memory_max < 200_000_000 or not args.task_slice or not re.fullmatch(r'[A-Za-z0-9_.-]+\.slice',args.task_slice):
                p.error('measured positive task cap and administrator-provisioned slice required')
            binary=shutil.which('systemd-run')
            if binary is None:p.error('systemd-run unavailable')
            def launcher(argv):
                # A unique unit identity is required so the transient cgroup can be
                # addressed and stopped explicitly; the systemd-run client exit alone
                # does not prove the systemd-owned task cgroup has stopped.
                unit='vps-task-'+secrets.token_hex(8)+'.service'
                def cancel():
                    import subprocess
                    systemctl=shutil.which('systemctl')
                    if systemctl is None:return
                    subprocess.run([systemctl,'--quiet','stop',unit],timeout=15,
                                   stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                   env={'PATH':'/usr/sbin:/usr/bin:/sbin:/bin','LC_ALL':'C'})
                command=[binary,'--quiet','--wait','--pipe','--collect','--unit='+unit,
                         '--slice='+args.task_slice,
                         '--property=MemoryMax='+str(args.task_memory_max),'--property=TasksMax=16',
                         '--property=RuntimeMaxSec=45','--property=KillMode=control-group',
                         '--property=Nice=10','--',*argv]
                return command, cancel
        runner=BoundedCommand(gate,launcher)
        executable=shutil.which('xray')
        if args.single_writer and executable:
            tester=XraySelfTest(runner,executable)
            x=XrayTransaction(auth.store,args.xray_config,gate,tester,active,auth.validate)
            x.single_writer=True;coordinator.xray=x
        def readiness(name):
            info=coordinator.discovery.inspect(name)
            if info['readiness']!='requires_validation':raise ServiceError('service not installed/configured')
            if name=='xray':
                if coordinator.xray is None:raise ServiceError('single-writer test backend unavailable')
                with gate('xray-test'):coordinator.xray.test(coordinator.xray._read()[0])
            else:
                # Unknown Cloudflared CLI cannot be guessed or config rewritten.
                raise ServiceError('Cloudflared executable/config validation not certified for this version')
        active.readiness=readiness
        server=Server((args.bind,args.port),Handler,coordinator,args.origin)
        server.module_installer=ModuleInstaller(server.panel_backend,runner,store=store)
        try: server.serve_forever()
        finally: server.server_close()
    finally:
        active.close(); auth.close()


if __name__=='__main__': cli()
