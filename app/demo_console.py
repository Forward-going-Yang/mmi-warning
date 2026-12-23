"""预警大屏（无鉴权）：三栏 = 犯人/监室 · 实时转写 · 预警推送与确认。

用法（中心机）：
    python -m uvicorn app.demo_console:app --host 0.0.0.0 --port 8600
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.middleware.gzip import GZipMiddleware

from app.config import get_config
from app.db import Database

logger = logging.getLogger(__name__)

HTML = """<!doctype html>
<html lang="zh"><head><meta charset="utf-8"><title>监所预警大屏</title>
<style>
:root{--bg:#0a0e16;--panel:#131b28;--panel2:#182333;--line:#243247;--text:#e9eff8;--muted:#8ea0b8;--red:#ff5d5d;--amber:#f5b83d;--green:#3ddc97;--blue:#4da3ff}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;background:radial-gradient(1200px 700px at 15% -10%,#16233a 0%,transparent 55%),radial-gradient(900px 600px at 95% 0%,#1a2438 0%,transparent 50%),var(--bg);color:var(--text);font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
header{height:64px;padding:0 26px;display:flex;align-items:center;justify-content:space-between;background:rgba(19,27,40,.86);backdrop-filter:blur(10px);border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5}
header .brand{display:flex;align-items:center;gap:12px}
header .dot{width:9px;height:9px;border-radius:50%;background:var(--green);box-shadow:0 0 12px var(--green);animation:pulse 2s infinite}
header h1{font-size:18px;margin:0;font-weight:700;letter-spacing:.5px}
header .sub{color:var(--muted);font-size:12px;letter-spacing:1px}
#clock{color:var(--muted);font-size:13px;font-variant-numeric:tabular-nums}
.grid{display:grid;grid-template-columns:1fr 1fr 1fr;min-height:calc(100vh - 64px)}
.col{padding:22px 22px 40px;overflow-y:auto}
.col+.col{border-left:2px solid var(--line)}
.col h2{display:flex;align-items:center;gap:8px;font-size:13px;color:var(--muted);margin:0 0 16px;letter-spacing:2px;font-weight:600;text-transform:uppercase}
.col h2::before{content:"";width:6px;height:6px;border-radius:2px;background:var(--blue)}
.card{background:linear-gradient(180deg,var(--panel2),var(--panel));border:1px solid var(--line);border-radius:14px;padding:16px;margin-bottom:12px;box-shadow:0 6px 20px rgba(0,0,0,.18);transition:transform .15s,border-color .15s}
.card:hover{transform:translateY(-2px);border-color:#33507a}
.node{display:flex;gap:14px;align-items:center}
.avatar{width:46px;height:46px;border-radius:14px;display:flex;align-items:center;justify-content:center;font-size:20px;font-weight:700;color:#0a0e16;background:linear-gradient(135deg,#7fd4ff,#4da3ff);flex:0 0 auto}
.big{font-size:21px;font-weight:700;letter-spacing:.5px}
.muted{color:var(--muted);font-size:12px;line-height:1.7}
.chip{display:inline-flex;align-items:center;gap:5px;padding:2px 9px;border-radius:999px;background:#1e2c42;color:#9fc4f5;font-size:11px;margin-left:6px;border:1px solid #2a3f5e}
.transcript{background:linear-gradient(180deg,#0f1828,#0c1420);border:1px solid #22344c;border-radius:12px;padding:12px 14px;margin-bottom:10px;font-size:15px;line-height:1.7;animation:fadeIn .25s ease}
.transcript .meta{display:flex;justify-content:space-between;margin-bottom:6px}
.alert{border-left:4px solid var(--red);background:linear-gradient(90deg,rgba(255,93,93,.09),var(--panel))}
.alert .head{display:flex;align-items:center;gap:8px;margin-bottom:8px}
.alert .summary{font-size:13px;color:#c9d6e8;line-height:1.6}
details{margin-top:8px}
summary{cursor:pointer;color:var(--muted);font-size:12px}
.badge{display:inline-block;padding:3px 10px;border-radius:999px;font-size:11px;font-weight:800;letter-spacing:.5px}
.b1{background:rgba(255,93,93,.18);color:var(--red);border:1px solid rgba(255,93,93,.4)}
.b2{background:rgba(245,184,61,.16);color:var(--amber);border:1px solid rgba(245,184,61,.35)}
.b3{background:#1d2a3d;color:var(--muted);border:1px solid var(--line)}
.ok{color:var(--green);font-size:12px;margin-top:8px}
button{width:100%;margin-top:10px;background:linear-gradient(135deg,#2ea86a,#3ddc97);color:#04140c;border:0;border-radius:9px;padding:9px 12px;cursor:pointer;font-size:13px;font-weight:700;letter-spacing:.5px}
button:hover{filter:brightness(1.08)}
button.ghost{background:#1d2939;color:var(--text);border:1px solid var(--line)}
pre{white-space:pre-wrap;word-break:break-all;font-size:12px;color:#b9c7da;margin:8px 0 0;background:#0b1220;padding:10px;border-radius:8px;border:1px solid #1c2a3d}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}
@keyframes fadeIn{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:none}}
/* ---- C 栏：节点切换 / 分类筛选 / 预警卡片 / 详情弹层 ---- */
.cbar{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px}
.cbar button{width:auto;margin:0;padding:6px 10px;border-radius:10px;background:#1a2637;color:var(--muted);border:1px solid var(--line);font-size:12px;font-weight:600;letter-spacing:0;text-align:left;line-height:1.4}
.cbar button.active{background:#20344f;color:var(--text);border-color:#33507a}
.cbar .nb-name{display:block}
.cbar .nb-counts{display:block;font-size:11px;color:var(--muted);margin-top:2px;font-variant-numeric:tabular-nums}
.cbar button.active .nb-counts{color:#9fc4f5}
.chiprow{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:8px}
.chiprow .lbl{color:var(--muted);font-size:11px;line-height:24px;letter-spacing:1px;margin-right:2px}
.chiprow button{width:auto;margin:0;padding:3px 10px;border-radius:999px;background:#152032;color:var(--muted);border:1px solid var(--line);font-size:11px;font-weight:600;letter-spacing:0}
.chiprow button.active{background:#1e2c42;color:#9fc4f5;border-color:#33507a}
.alert-card{background:linear-gradient(90deg,rgba(255,93,93,.07),var(--panel));border:1px solid var(--line);border-left:4px solid var(--red);border-radius:12px;padding:12px 14px;margin-bottom:10px;animation:fadeIn .2s ease}
.alert-card.ac-l2{border-left-color:var(--amber);background:linear-gradient(90deg,rgba(245,184,61,.07),var(--panel))}
.alert-card.ac-l3{border-left-color:rgba(77,163,255,.55);background:linear-gradient(90deg,rgba(77,163,255,.06),var(--panel))}
.alert-top{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:6px}
.alert-top .time{margin-left:auto;font-variant-numeric:tabular-nums}
.catchip{display:inline-flex;align-items:center;padding:2px 8px;border-radius:999px;background:#1b2941;color:#a9c8ee;font-size:11px;border:1px solid #2a3f5e}
.alert-summary{font-size:13px;color:#c9d6e8;line-height:1.6;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.chip.slang{background:rgba(168,120,255,.18);color:#c9a6ff;border-color:rgba(168,120,255,.45);font-weight:700}
.alert-slang{margin-top:6px;font-size:12px;line-height:1.6;color:#a9b6c9;border-left:3px solid rgba(168,120,255,.55);padding:1px 0 1px 8px;word-break:break-word}
.alert-slang b{color:#c9a6ff;font-weight:600}
.alert-actions{display:flex;justify-content:flex-end;align-items:center;gap:8px;margin-top:10px}
.alert-actions button{width:auto;margin:0;padding:5px 14px;font-size:12px;border-radius:8px}
.alert-actions .ok{margin:0}
.empty{color:var(--muted);font-size:12px;padding:12px 0}
.fold{width:100%;margin:0 0 12px;padding:7px 10px;background:#101a29;border:1px dashed #2a3f5e;border-radius:8px;color:#9fc4f5;font-size:12px;font-weight:600;letter-spacing:0}
.fold:hover{background:#16233a}
.grp{margin:0 0 16px}
.grp:last-child{margin-bottom:0}
.grp-h{display:flex;align-items:center;justify-content:space-between;gap:8px;width:100%;margin:0 0 8px;padding:7px 10px;border-radius:9px;background:#101a29;border:1px solid #22344c;color:#9fc4f5;font-size:12px;font-weight:700;letter-spacing:.5px;text-align:left;line-height:1.4;cursor:default}
.grp-h.tap{cursor:pointer}
.grp-h.tap:hover{background:#16233a}
.grp-h .caret{color:var(--muted);font-size:11px;font-weight:600}
.grp .alert-card{margin-bottom:8px}
.grp .alert-card:last-of-type{margin-bottom:10px}
#err{background:rgba(255,93,93,.14);border-bottom:1px solid rgba(255,93,93,.35);color:#ffb3b3;font-size:12px;padding:7px 26px}
#err[hidden]{display:none}
.modal{position:fixed;inset:0;z-index:50;display:flex;align-items:center;justify-content:center;padding:24px}
.modal[hidden]{display:none}
.modal-mask{position:absolute;inset:0;background:rgba(4,7,12,.72);backdrop-filter:blur(3px)}
.modal-panel{position:relative;width:min(640px,100%);max-height:82vh;display:flex;flex-direction:column;background:linear-gradient(180deg,var(--panel2),var(--panel));border:1px solid #2c405d;border-radius:16px;box-shadow:0 24px 70px rgba(0,0,0,.55);animation:fadeIn .18s ease}
.modal-head{display:flex;align-items:center;gap:10px;padding:16px 18px;border-bottom:1px solid var(--line);font-size:14px;font-weight:700}
.modal-head .title{flex:1;line-height:1.5}
.xbtn{width:auto;margin:0;padding:2px 8px;background:transparent;color:var(--muted);font-size:18px;font-weight:400;border:0}
.xbtn:hover{color:var(--text)}
.modal-body{padding:16px 18px;overflow-y:auto}
.m-summary{font-size:14px;line-height:1.75;color:#dbe6f4;background:#0f1828;border:1px solid #22344c;border-radius:10px;padding:12px;white-space:pre-wrap;word-break:break-word}
.m-slang{margin-top:10px;background:#121a2a;border:1px solid #2a3f5e;border-radius:10px;padding:4px 12px}
.m-slang[hidden]{display:none}
.m-slang .m-sub{margin:6px 0 2px}
.m-slang .srow{display:flex;gap:8px;padding:7px 0;border-bottom:1px dashed #22344c;font-size:13px;line-height:1.6;color:#c9d6e8}
.m-slang .srow:last-child{border-bottom:0}
.m-slang .sterm{flex:0 0 auto;color:#c9a6ff;font-weight:700}
.m-slang .smean{flex:1;word-break:break-word;color:#b9c7da}
.m-sub{color:var(--muted);font-size:11px;letter-spacing:2px;margin:16px 0 8px}
.evrow{display:flex;gap:10px;padding:8px 0;border-bottom:1px dashed #22344c;font-size:13px;line-height:1.6;color:#c9d6e8}
.evrow:last-child{border-bottom:0}
.evtag{flex:0 0 auto;height:20px;padding:1px 8px;border-radius:6px;background:#1b2941;color:#9fc4f5;font-size:11px;border:1px solid #2a3f5e;white-space:nowrap}
.evprop{flex:1;word-break:break-word}
.modal-foot{display:flex;justify-content:flex-end;gap:10px;padding:14px 18px;border-top:1px solid var(--line)}
.modal-foot button{width:auto;margin:0;padding:8px 20px}
@media(max-width:1100px){.grid{grid-template-columns:1fr}.col+.col{border-left:0;border-top:2px solid var(--line)}}
</style></head>
<body>
<header><div class="brand"><span class="dot"></span><div><h1>监所多模态预警中心</h1><div class="sub">REAL-TIME RISK MONITOR</div></div></div><div id="clock"></div></header>
<div id="err" hidden></div>
<div class="grid">
  <section class="col"><h2>犯人 · 监室</h2><div id="a"></div></section>
  <section class="col"><h2>实时转写</h2><div id="b"></div></section>
  <section class="col"><h2>预警 · 确认</h2>
    <div id="nodebar" class="cbar"></div>
    <div id="rangebar" class="chiprow"></div>
    <div id="filters"></div>
    <div id="c"></div>
  </section>
</div>
<div id="modal" class="modal" hidden>
  <div class="modal-mask" data-act="close"></div>
  <div class="modal-panel" role="dialog" aria-modal="true" aria-label="预警详情">
    <div class="modal-head"><div class="title" id="m-title"></div><button class="xbtn" type="button" data-act="close" aria-label="关闭">×</button></div>
    <div class="modal-body">
      <div class="m-summary" id="m-summary"></div>
      <div class="m-slang" id="m-slang" hidden></div>
      <div class="m-sub">证据</div>
      <div id="m-evidence"></div>
    </div>
    <div class="modal-foot">
      <button id="m-ack" type="button" data-act="ack">确认</button>
      <button class="ghost" type="button" data-act="close">关闭</button>
    </div>
  </div>
</div>
<script>
const CAT_ORDER = [['suicide','自杀风险'],['assault','暴力冲突'],['self_harm','自伤风险'],['emotion','情绪异动'],['keyword','言语关键词'],['context','语境留档'],['other','其他']];
const LEVELS = [{v:0,t:'全部'},{v:1,t:'L1'},{v:2,t:'L2'},{v:3,t:'L3'}];
const RANGES = [{v:6,t:'近 6 小时'},{v:24,t:'近 24 小时'}];
const L3_COLLAPSED = 5;
let DATA = { nodes: [], alerts: [] };
// hours：C 栏时间窗口，只能是 6/24；切节点时归零级别/类别筛选，切范围时保留
let CUR = { hours: 6, node: null, level: 0, cat: 'all' };
let EXPANDED = {};
// 「L1 已确认」分组的展开状态：默认收起；按节点记录，轮询重渲染不会丢
let ACK_OPEN = {};
let MODAL_CLUE = null;

function esc(s){ return String(s == null ? '' : s).replace(/[&<>"']/g, function(c){ return { '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;' }[c]; }); }
function setError(msg){
  var el = document.getElementById('err');
  if(!el) return;
  if(msg){ el.hidden = false; el.textContent = msg; }
  else { el.hidden = true; el.textContent = ''; }
}
function isAcked(status){ return ['acked','closed','dismissed'].indexOf(String(status || '')) >= 0; }
function nodeAlerts(nodeId){ return (DATA.alerts || []).filter(function(a){ return a.node_id === nodeId; }); }
function findAlert(clueId){
  var all = DATA.alerts || [];
  for(var i = 0; i < all.length; i++){ if(all[i].clue_id === clueId) return all[i]; }
  return null;
}
function defaultNode(){
  var best = null;
  (DATA.alerts || []).forEach(function(a){ if(!best || Number(a.ts || 0) > Number(best.ts || 0)) best = a; });
  if(best) return best.node_id;
  var nodes = DATA.nodes || [];
  return nodes.length ? nodes[0].node_id : null;
}
function renderRange(){
  var bar = document.getElementById('rangebar');
  if(!bar) return;
  bar.innerHTML = '<span class="lbl">范围</span>' + RANGES.map(function(item){
    return '<button type="button" class="' + (Number(CUR.hours) === item.v ? 'active' : '') + '" data-act="hours" data-hours="' + item.v + '">' + item.t + '</button>';
  }).join('');
}
function setHours(h){
  h = Number(h) === 24 ? 24 : 6;
  if(h === Number(CUR.hours)) return;
  CUR.hours = h;
  EXPANDED = {};
  renderRange();  // 先高亮，取数失败也能看到切换已生效
  refresh();      // 立即按新窗口拉数据并重渲染；CUR.node / CUR.level / CUR.cat 保留
}
function renderNodebar(){
  var bar = document.getElementById('nodebar');
  var nodes = DATA.nodes || [];
  if(nodes.length <= 1){ bar.hidden = true; bar.innerHTML = ''; return; }
  bar.hidden = false;
  bar.innerHTML = nodes.map(function(n){
    var c = n.counts || {};
    var parts = [];
    [1,2,3].forEach(function(k){ var v = Number(c['l'+k]) || 0; if(v > 0) parts.push('L' + k + ' ' + v); });
    return '<button type="button" class="' + (CUR.node === n.node_id ? 'active' : '') + '" data-act="node" data-node="' + esc(n.node_id) + '">' +
      '<span class="nb-name">' + esc(n.inmate) + ' · ' + esc(n.room) + '</span>' +
      (parts.length ? '<span class="nb-counts">' + esc(parts.join(' · ')) + '</span>' : '') +
      '</button>';
  }).join('');
}
function renderFilters(){
  var alerts = nodeAlerts(CUR.node);
  var present = {};
  alerts.forEach(function(a){ present[a.category || 'other'] = true; });
  var html = '<div class="chiprow"><span class="lbl">级别</span>';
  html += LEVELS.map(function(item){
    return '<button type="button" class="' + (CUR.level === item.v ? 'active' : '') + '" data-act="level" data-level="' + item.v + '">' + item.t + '</button>';
  }).join('');
  html += '</div><div class="chiprow"><span class="lbl">类别</span>';
  html += '<button type="button" class="' + (CUR.cat === 'all' ? 'active' : '') + '" data-act="cat" data-cat="all">全部</button>';
  html += CAT_ORDER.filter(function(pair){ return present[pair[0]]; }).map(function(pair){
    return '<button type="button" class="' + (CUR.cat === pair[0] ? 'active' : '') + '" data-act="cat" data-cat="' + esc(pair[0]) + '">' + esc(pair[1]) + '</button>';
  }).join('');
  html += '</div>';
  document.getElementById('filters').innerHTML = html;
}
function isAckedAlert(a){ return a.acked === true || isAcked(a.status); }
function byTsDesc(x, y){ return Number(y.ts || 0) - Number(x.ts || 0); }
function slangList(a){ return (a && Array.isArray(a.slang)) ? a.slang.filter(function(s){ return s && s.term; }) : []; }
// 命中黑话时在 meta 行追加「黑话」小徽标（无命中不渲染）
function slangChipHtml(a){
  return slangList(a).length ? '<span class="chip slang">黑话</span>' : '';
}
// 命中黑话时在 summary 下方加释义注释行：黑话「词」：含义；多个用 ； 连接；超过 2 条只列前 2 条 + 等 N 条
function slangNoteHtml(a){
  var list = slangList(a);
  if(!list.length) return '';
  var parts = list.slice(0, 2).map(function(s){
    return '<b>黑话「' + esc(s.term) + '」</b>' + (s.meaning ? '：' + esc(s.meaning) : '');
  });
  var more = list.length > 2 ? '；等 ' + (list.length - 2) + ' 条' : '';
  return '<div class="alert-slang">' + parts.join('；') + more + '</div>';
}
// 详情弹层：完整列出该线索的黑话命中（词 + 含义），放在摘要下方
function renderModalSlang(a){
  var box = document.getElementById('m-slang');
  if(!box) return;
  var list = slangList(a);
  if(!list.length){ box.hidden = true; box.innerHTML = ''; return; }
  box.hidden = false;
  box.innerHTML = '<div class="m-sub">黑话释义</div>' + list.map(function(s){
    return '<div class="srow"><span class="sterm">「' + esc(s.term) + '」</span>' +
      '<span class="smean">' + esc(s.meaning || '未标注含义，需人工复核') + '</span></div>';
  }).join('');
}
// allowAck：只有「L1 待确认」组的卡片给确认按钮；L2/L3 留档与已确认卡只给查看
function cardHtml(a, allowAck){
  var lv = Number(a.level) || 3;
  var acked = isAckedAlert(a);
  var action = acked
    ? '<span class="ok">已确认</span>'
    : (allowAck ? '<button type="button" data-act="ack" data-clue="' + esc(a.clue_id) + '">确认</button>' : '');
  return '<div class="alert-card' + (lv === 2 ? ' ac-l2' : (lv === 3 ? ' ac-l3' : '')) + '">' +
    '<div class="alert-top"><span class="badge b' + (lv === 1 ? 1 : (lv === 2 ? 2 : 3)) + '">L' + lv + '</span>' +
    '<span class="catchip">' + esc(a.category_zh || '其他') + '</span>' +
    slangChipHtml(a) +
    '<span class="muted time">' + esc(a.ts_text || '') + '</span></div>' +
    '<div class="alert-summary">' + esc(a.summary || '（无摘要）') + '</div>' +
    slangNoteHtml(a) +
    '<div class="alert-actions">' +
    '<button type="button" class="ghost" data-act="view" data-clue="' + esc(a.clue_id) + '">查看</button>' +
    action +
    '</div></div>';
}
// 组标题；open === null 表示不可折叠（展开状态由 JS 变量 ACK_OPEN / EXPANDED 保存）
function groupHead(title, count, open){
  var inner = '<span>' + esc(title) + '（' + count + '）</span>';
  if(open === null) return '<div class="grp-h">' + inner + '</div>';
  return '<button type="button" class="grp-h tap" data-act="fold-ack" data-node="' + esc(CUR.node) + '">' +
    inner + '<span class="caret">' + (open ? '收起 ▴' : '展开 ▾') + '</span></button>';
}
function renderList(){
  var wrap = document.getElementById('c');
  if(!CUR.node){ wrap.innerHTML = '<div class="empty">暂无预警节点</div>'; return; }
  var list = nodeAlerts(CUR.node).filter(function(a){
    return (CUR.level === 0 || Number(a.level) === CUR.level) && (CUR.cat === 'all' || (a.category || 'other') === CUR.cat);
  });
  if(!list.length){ wrap.innerHTML = '<div class="empty">该节点暂无预警</div>'; return; }
  // 三个组：L1 待确认 / L1 已确认（默认收起）/ L2·L3 留档；组内一律按时间倒序
  var l1 = [], archive = [];
  list.forEach(function(a){ if(Number(a.level) === 1) l1.push(a); else archive.push(a); });
  var pending = l1.filter(function(a){ return !isAckedAlert(a); }).sort(byTsDesc);
  var ackedL1 = l1.filter(isAckedAlert).sort(byTsDesc);
  archive.sort(byTsDesc);
  var html = '';
  if(pending.length){
    html += '<div class="grp">' + groupHead('L1 待确认', pending.length, null) +
      pending.map(function(a){ return cardHtml(a, true); }).join('') + '</div>';
  }
  if(ackedL1.length){
    var open = !!ACK_OPEN[CUR.node];
    html += '<div class="grp">' + groupHead('L1 已确认', ackedL1.length, open) +
      (open ? ackedL1.map(function(a){ return cardHtml(a, false); }).join('') : '') + '</div>';
  }
  if(archive.length){
    // L3 折叠独立于组折叠：只看最近 5 条 L3，其余点击展开
    var hiddenL3 = 0;
    var shown = archive;
    if(!EXPANDED[CUR.node]){
      var l3 = archive.filter(function(a){ return Number(a.level) === 3; });
      if(l3.length > L3_COLLAPSED){
        hiddenL3 = l3.length - L3_COLLAPSED;
        var keep = {};
        l3.slice(0, L3_COLLAPSED).forEach(function(a){ keep[a.clue_id] = true; });
        shown = archive.filter(function(a){ return Number(a.level) !== 3 || keep[a.clue_id]; });
      }
    }
    html += '<div class="grp">' + groupHead('L2 / L3 留档', archive.length, null) +
      shown.map(function(a){ return cardHtml(a, false); }).join('');
    if(hiddenL3 > 0){
      html += '<button type="button" class="fold" data-act="expand" data-node="' + esc(CUR.node) + '">还有 ' + hiddenL3 + ' 条 L3（点击展开）</button>';
    }
    html += '</div>';
  }
  wrap.innerHTML = html;
}
function renderC(){
  renderRange();
  var nodes = DATA.nodes || [];
  var bar = document.getElementById('nodebar');
  if(!nodes.length){
    bar.hidden = true;
    bar.innerHTML = '';
    document.getElementById('filters').innerHTML = '';
    document.getElementById('c').innerHTML = '<div class="empty">暂无预警节点</div>';
    return;
  }
  var ids = nodes.map(function(n){ return n.node_id; });
  if(!CUR.node || ids.indexOf(CUR.node) < 0) CUR.node = defaultNode();
  var cats = {};
  nodeAlerts(CUR.node).forEach(function(a){ cats[a.category || 'other'] = true; });
  if(CUR.cat !== 'all' && !cats[CUR.cat]) CUR.cat = 'all';
  bar.hidden = false;
  renderNodebar();
  renderFilters();
  renderList();
}
function renderEvidence(box, evidence){
  box.innerHTML = '';
  if(!evidence || !evidence.length){ box.innerHTML = '<div class="muted">无证据明细</div>'; return; }
  evidence.forEach(function(e){
    var row = document.createElement('div'); row.className = 'evrow';
    var tag = document.createElement('span'); tag.className = 'evtag';
    tag.textContent = (e.modality || '-') + '/' + (e.etype || '-');
    var prop = document.createElement('div'); prop.className = 'evprop';
    prop.textContent = e.proposition || '';
    row.appendChild(tag); row.appendChild(prop); box.appendChild(row);
  });
}
function updateModalHead(d){
  document.getElementById('m-title').textContent = 'L' + (Number(d.level) || '?') + ' · ' + (d.category_zh || '其他') + ' · ' + (d.inmate || '未知') + ' · ' + (d.room || '-') + ' · ' + (d.ts_text || '');
}
async function openModal(clueId){
  var a = findAlert(clueId);
  if(!a) return;
  MODAL_CLUE = clueId;
  updateModalHead(a);
  document.getElementById('m-summary').textContent = a.summary || '（无摘要）';
  renderModalSlang(a);
  var evBox = document.getElementById('m-evidence');
  evBox.innerHTML = '<div class="muted">证据加载中…</div>';
  var ackBtn = document.getElementById('m-ack');
  ackBtn.dataset.clue = a.clue_id;
  ackBtn.hidden = isAckedAlert(a);
  document.getElementById('modal').hidden = false;
  try {
    var r = await fetch('api/clues/' + encodeURIComponent(clueId));
    if(!r.ok) throw new Error('HTTP ' + r.status);
    var d = await r.json();
    if(MODAL_CLUE !== clueId) return;
    updateModalHead(d);
    document.getElementById('m-summary').textContent = d.summary || a.summary || '（无摘要）';
    ackBtn.hidden = isAcked(d.status);
    renderEvidence(evBox, d.evidence || []);
  } catch(e) {
    if(MODAL_CLUE !== clueId) return;
    evBox.innerHTML = '<div class="muted">详情加载失败：' + esc(e && e.message ? e.message : e) + '</div>';
  }
}
function closeModal(){
  document.getElementById('modal').hidden = true;
  MODAL_CLUE = null;
}
async function ackClue(clueId){
  if(!clueId) return;
  try {
    var r = await fetch('api/clues/' + encodeURIComponent(clueId) + '/ack', { method: 'POST' });
    if(!r.ok) throw new Error('HTTP ' + r.status);
  } catch(e) {
    setError('确认失败：' + (e && e.message ? e.message : e));
    return;
  }
  if(MODAL_CLUE === clueId) closeModal();
  await refresh(true);  // 强制：绕过"内容相同不重绘"，确认结果立即上屏
}
var LAST_RAW = null;          // 上一次 /api/state 原始文本：内容相同就不重绘（保住折叠状态、不重播 fadeIn）
var POLL_MS = 2000;           // 页面可见时的轮询间隔
var POLL_HIDDEN_MS = 10000;   // 页面隐藏（切标签/最小化）时降频；单定时器递归，不叠加
var pollTimer = null;

function setClock(){ document.getElementById('clock').textContent = new Date().toLocaleString('zh-CN'); }
// force=true：跳过"内容相同不重绘"（确认之后用，保证状态立刻反映）
async function refresh(force, noStore){
  try {
    var r = await fetch('api/state?hours=' + CUR.hours, noStore ? { cache: 'no-store' } : undefined);
    if(r.status === 304){
      // 极端情况：页面首次就命中协商缓存（代理/浏览器缓存异常）→ 没有 LAST_RAW 可对照，绕缓存重取一次
      if(!LAST_RAW && !noStore) return refresh(force, true);
      setError(''); setClock(); return;  // ETag 协商命中：内容未变
    }
    var raw = await r.text();
    if(!r.ok) throw new Error('HTTP ' + r.status);
    setError('');
    if(!raw) return;
    if(!force && raw === LAST_RAW){ setClock(); return; }       // 数据没变：不重绘，保留当前 UI 状态
    var d = JSON.parse(raw);
    LAST_RAW = raw;
    DATA = { nodes: d.nodes || [], alerts: d.alerts || [] };
    setClock();
    // A 栏：保持原样式（按 demo_nodes.json 生成节点卡片）
    document.getElementById('a').innerHTML = DATA.nodes.map(function(n){
      return '<div class="card"><div class="node"><div class="avatar">' + esc((n.inmate || '?').slice(0, 1)) + '</div><div><div class="big">' + esc(n.inmate) + '</div><div class="muted">节点 ' + esc(n.node_id) + ' · 监室 ' + esc(n.room) + '</div><div class="muted">最近活动 ' + esc(n.last_seen) + '</div></div></div></div>';
    }).join('') || '<div class="muted">暂无节点</div>';
    // B 栏：保持原样式（每条只显示 节点 · 时间 + 文本，不再渲染情绪标签；payload 仍保留 emotion 字段以兼容）
    document.getElementById('b').innerHTML = (d.transcripts || []).map(function(t){
      var slangNote = (t.slang && t.slang.length)
        ? '<div class="alert-slang">' + t.slang.map(function(s){
            return '黑话<b>「' + esc(s.term) + '」</b>：' + esc(s.meaning);
          }).join('；') + '</div>'
        : '';
      return '<div class="transcript"><div class="meta"><span class="muted">' + esc(t.node_id) + ' · ' + esc(t.ts) + '</span></div><div>' + esc(t.text) + '</div>' + slangNote + '</div>';
    }).join('') || '<div class="muted">等待语音…</div>';
    renderC();
  } catch(e) {
    // 不要静默吞错：整页空白时至少让人看到"是取数失败"，而不是以为没有数据
    setError('数据加载失败：' + (e && e.message ? e.message : e));
    console.error(e);
  }
}

document.addEventListener('click', function(e){
  var el = (e.target && e.target.closest) ? e.target.closest('[data-act]') : null;
  if(!el) return;
  var act = el.getAttribute('data-act');
  if(act === 'node'){
    CUR.node = el.getAttribute('data-node');
    CUR.level = 0;
    CUR.cat = 'all';
    EXPANDED = {};
    renderC();
  } else if(act === 'hours'){
    setHours(el.getAttribute('data-hours'));
  } else if(act === 'level'){
    CUR.level = parseInt(el.getAttribute('data-level'), 10) || 0;
    renderC();
  } else if(act === 'cat'){
    CUR.cat = el.getAttribute('data-cat') || 'all';
    renderC();
  } else if(act === 'view'){
    openModal(el.getAttribute('data-clue'));
  } else if(act === 'ack'){
    ackClue(el.getAttribute('data-clue'));
  } else if(act === 'fold-ack'){
    var foldNode = el.getAttribute('data-node') || CUR.node;
    ACK_OPEN[foldNode] = !ACK_OPEN[foldNode];
    renderList();
  } else if(act === 'expand'){
    EXPANDED[el.getAttribute('data-node')] = true;
    renderList();
  } else if(act === 'close'){
    closeModal();
  }
});
document.addEventListener('keydown', function(e){
  if(e.key === 'Escape') closeModal();
});
// 单定时器递归轮询：隐藏时 10s，恢复可见时立刻回到 2s 并强制刷新一次
function nextPoll(){
  if(pollTimer) clearTimeout(pollTimer);
  pollTimer = setTimeout(poll, document.hidden ? POLL_HIDDEN_MS : POLL_MS);
}
async function poll(){
  await refresh();
  nextPoll();
}
document.addEventListener('visibilitychange', function(){
  if(!document.hidden) refresh(true);
  nextPoll();
});
poll();
</script></body></html>"""

router = APIRouter()
NODES_FILE = Path(os.environ.get("WSCF_DEMO_NODES", "config/demo_nodes.json"))
# 节点映射短缓存：2 秒轮询不必每次读盘；TTL 5 秒，改 demo_nodes.json 最迟 5 秒生效
_NODE_CACHE: Dict[str, Any] = {"at": 0.0, "data": None}
_NODE_CACHE_TTL_S = 5.0


def _node_map() -> Dict[str, Dict[str, Any]]:
    cached = _NODE_CACHE.get("data")
    if cached is not None and (
        time.monotonic() - float(_NODE_CACHE.get("at") or 0.0) < _NODE_CACHE_TTL_S
    ):
        return cached
    try:
        data = json.loads(NODES_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}  # 读失败不写缓存，修好文件后下一轮轮询立即生效
    if not isinstance(data, dict):
        return {}
    _NODE_CACHE["at"] = time.monotonic()
    _NODE_CACHE["data"] = data
    return data


# Database 单例：Database() 构造会跑建表 DDL + users 回填（每请求 2 次写事务，实测约 0.43ms）；
# Database 内部用线程局部连接（多线程安全），因此按 db.path 复用对象即可；
# 配置仍每请求 get_config()（配置可能变），只缓存 Database 实例；不同 path 各存一份。
_DB_LOCK = threading.Lock()
_DB_CACHE: Dict[str, Database] = {}


def _demo_db(path: str) -> Database:
    """按 db.path 复用一个 Database（线程安全）；避免 2 秒轮询每请求都建库 + 回填。"""
    key = str(path)
    db = _DB_CACHE.get(key)
    if db is not None:
        return db
    with _DB_LOCK:
        db = _DB_CACHE.get(key)  # 双检：并发首请求只构造一次
        if db is None:
            db = Database(key)
            _DB_CACHE[key] = db
        return db


def _fmt(ts: Any) -> str:
    try:
        import datetime as _dt
        return _dt.datetime.fromtimestamp(int(ts) / 1000).strftime("%m-%d %H:%M:%S")
    except Exception:
        return "-"


@router.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    # 页面 HTML/JS 每次都要最新：加 no-store，避免浏览器拿旧版页面继续轮询旧逻辑。
    # （API /api/state 仍用 ETag + no-cache，两者不冲突）
    return HTMLResponse(content=HTML, headers={"Cache-Control": "no-store, must-revalidate"})


# 时间窗口与入选限额：hours=6 保持原有口径；hours=24 放宽（24h 视图里 6h 的 L1 上限会把节点截断）
DEFAULT_HOURS = 6
RANGE_LIMITS: Dict[int, Dict[str, Any]] = {
    6: {
        "window_ms": 6 * 3600 * 1000,
        "fetch": 400,                        # 轮询只拉最近 400 条线索，窗口/级别/节点在 Python 里过滤
        "per_node": {1: 30, 2: 15, 3: 20},   # 单节点各级上限（L3 只回最近 20 条，前端默认折叠）
        "per_level": {1: 60, 2: 20, 3: 20},  # 全页各级上限，合计 ≤ 100
        "total": 100,
    },
    24: {
        "window_ms": 24 * 3600 * 1000,
        "fetch": 2500,                       # 24h 窗口线索更多（实测约 2.1k 条），多拉但仍为固定条数
        "per_node": {1: 40, 2: 20, 3: 20},
        "per_level": {1: 80, 2: 30, 3: 30},  # 全页各级上限，合计 ≤ 150
        "total": 150,
    },
}
# A 栏"最近活动"的 SQL 下界：至少覆盖 24h（两档窗口都在其内），窗口外的活动也照旧显示
LAST_SEEN_FLOOR_MS = 24 * 3600 * 1000
MAX_EVIDENCE = 5

LEVEL_ZH = {1: "一级", 2: "二级", 3: "三级"}
CATEGORY_ZH = {
    "suicide": "自杀风险",
    "assault": "暴力冲突",
    "self_harm": "自伤风险",
    "emotion": "情绪异动",
    "keyword": "言语关键词",

    "context": "语境留档",
    "other": "其他",
}


def _classify(
    risk_dir: str,
    has_emotion: bool,
    has_keyword: bool,
    has_context: bool,
    ctx_marker: bool = False,
    ctx_phrase: bool = False,
) -> str:
    """C 栏分类（自上而下命中即止）：按 risk_dir / 证据类型归类。

    说明：影视/短语这类"特殊处理"只在后端判定时生效，**不在大屏上单独成类**，
    因此 ctx_marker / ctx_phrase 两个参数保留兼容但不再参与分类。
    不再使用 demo_score 相关字段：展示口径已去掉分数。
    """
    if risk_dir in ("suicide", "assault", "self_harm"):
        return risk_dir
    if has_emotion:
        return "emotion"
    if has_keyword:
        return "keyword"
    if has_context:
        return "context"
    return "other"


def _evidence_flags(evidence: List[Dict[str, Any]]) -> Dict[str, bool]:
    flags = {
        "emotion": False,
        "keyword": False,
        "context": False,
        "ctx_marker": False,
        "ctx_phrase": False,
    }
    for item in evidence:
        modality = str(item.get("modality") or "")
        etype = str(item.get("etype") or "")
        if (modality == "emotion" and etype == "burst") or (
            modality == "acoustic" and etype == "emotion"
        ):
            flags["emotion"] = True
        if modality == "text" and etype == "keyword":
            flags["keyword"] = True
        if modality == "context":
            flags["context"] = True
            if etype == "nonlive":
                flags["ctx_marker"] = True
            elif etype == "phrase":
                flags["ctx_phrase"] = True
    return flags


# 黑话证据 proposition 形如：命中疑似黑话「开饭」，含义为「疑似集合动手或越狱行动暗语」，语境存在歧义…
# C 栏只展示「」里的两段：第一段是黑话词，第二段是含义；每条线索最多 3 条、按词去重。
SLANG_MAX = 3
_SLANG_TERM_FALLBACK = 40
_SLANG_QUOTE_RE = re.compile(r"「([^」]+)」")


def _parse_slang(proposition: Any) -> Dict[str, str]:
    """把一条 etype=slang 证据的 proposition 解析成 {term, meaning}。

    取「…」里的前两段：第一个是黑话词，第二个是含义。
    解析失败（没有「」）时 term 用整段截断、meaning 留空，前端只显示词、不显示释义。
    """
    text = str(proposition or "").strip()
    if not text:
        return {"term": "", "meaning": ""}
    quoted = _SLANG_QUOTE_RE.findall(text)
    term = quoted[0].strip() if quoted else ""
    meaning = quoted[1].strip() if len(quoted) > 1 else ""
    if not term:
        term = text[:_SLANG_TERM_FALLBACK]
        meaning = ""
    return {"term": term, "meaning": meaning}


# B 栏黑话注释：对转写文本做词库子串匹配（term + 别名），命中即附含义；
# 词库来自 rules 表（kind=slang，可热更新），缓存 5 秒，2 秒轮询不反复读表/解析 JSON。
# 与 C 栏的区别：C 栏用 evidence 里语义检索命中的 proposition 展示；B 栏用词库原词/别名子串匹配，
# 覆盖"黑话命中了但语义正常、线索被跳过留存"的转写，让警员在实时转写里也能一眼看到含义。
_SLANG_LEXICON_CACHE: Dict[str, Any] = {"at": 0.0, "data": None}
_SLANG_LEXICON_TTL_S = 5.0


def _slang_lexicon(db: Database) -> List[Dict[str, Any]]:
    """返回生效中的黑话词库 [{term, meaning, aliases}]（5 秒缓存，读失败不缓存）。"""
    cached = _SLANG_LEXICON_CACHE.get("data")
    if cached is not None and (
        time.monotonic() - float(_SLANG_LEXICON_CACHE.get("at") or 0.0) < _SLANG_LEXICON_TTL_S
    ):
        return cached
    entries: List[Dict[str, Any]] = []
    try:
        for rule in db.list_rules():
            if str(rule.get("kind")) != "slang" or not rule.get("active"):
                continue
            content = rule.get("content") or {}
            if not isinstance(content, dict):
                continue
            for item in content.get("entries") or []:
                if isinstance(item, dict) and item.get("term"):
                    entries.append({
                        "term": str(item.get("term") or ""),
                        "meaning": str(item.get("meaning") or ""),
                        "aliases": [str(a) for a in (item.get("aliases") or []) if a],
                    })
            break  # 只取最新一条生效的 slang 规则
    except Exception as exc:
        logger.warning("黑话词库读取失败（B 栏不展示注释）: %s", exc)
        return []
    _SLANG_LEXICON_CACHE["at"] = time.monotonic()
    _SLANG_LEXICON_CACHE["data"] = entries
    return entries


def _slang_annotations(text: Any, lexicon: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """对转写文本做黑话子串匹配（term + 别名），返回最多 SLANG_MAX 条 {term, meaning}。"""
    src = str(text or "")
    if not src or not lexicon:
        return []
    hits: List[Dict[str, str]] = []
    for item in lexicon:
        term = str(item.get("term") or "")
        if not term:
            continue
        needles = [term] + [str(a) for a in item.get("aliases", []) if a]
        if any(n and n in src for n in needles):
            hits.append({"term": term, "meaning": str(item.get("meaning") or "")})
            if len(hits) >= SLANG_MAX:
                break
    return hits


def _enrich(db: Database, clue_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    """一条固定成本 SQL 取入选线索的摘要/证据类型（替代逐条 get_clue）。

    list_clues 的 SELECT 不含 chair_summary，而分类又依赖证据类型；
    这里按入选 clue_id 批量 JOIN 一次，2 秒轮询不会随线索条数线性变慢。
    同一批里顺带取 e.proposition，用于把黑话证据解析成 term/meaning（不额外查询）。
    """
    if not clue_ids:
        return {}
    marks = ",".join("?" for _ in clue_ids)
    sql = (
        "SELECT c.clue_id, c.chair_summary, e.modality, e.etype, e.proposition "
        "FROM clues c LEFT JOIN evidence e ON e.clue_id = c.clue_id "
        "WHERE c.clue_id IN (%s) "
        "ORDER BY c.clue_id, e.created_at, e.eid" % marks
    )
    try:
        rows = db._conn().execute(sql, clue_ids).fetchall()
    except Exception:
        return {}
    result: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        clue_id = str(row["clue_id"])
        item = result.get(clue_id)
        if item is None:
            item = {
                "summary": str(row["chair_summary"] or ""),
                "emotion": False,
                "keyword": False,
                "context": False,
                "ctx_marker": False,
                "ctx_phrase": False,
                "slang": [],
            }
            result[clue_id] = item
        modality = str(row["modality"] or "")
        etype = str(row["etype"] or "")
        if (modality == "emotion" and etype == "burst") or (
            modality == "acoustic" and etype == "emotion"
        ):
            item["emotion"] = True
        if modality == "text" and etype == "keyword":
            item["keyword"] = True
        if modality == "context":
            item["context"] = True
            # 影视/短语这类特殊处理不在大屏单独成类（仅后端判定使用）
            if etype == "nonlive":
                item["ctx_marker"] = True
            elif etype == "phrase":
                item["ctx_phrase"] = True
        if etype == "slang" and len(item["slang"]) < SLANG_MAX:
            parsed = _parse_slang(row["proposition"])
            if parsed["term"] and all(
                existing["term"] != parsed["term"] for existing in item["slang"]
            ):
                item["slang"].append(parsed)
    return result


def _normalize_hours(hours: Any) -> int:
    """时间窗口只允许 6/24；缺省与非法值（含非整数、0/12/25…）一律按 6 处理。"""
    try:
        value = int(hours)
    except (TypeError, ValueError):
        return DEFAULT_HOURS
    return value if value in RANGE_LIMITS else DEFAULT_HOURS


# 已确认口径与前端一致：ack 接口写 closed；acked/dismissed 也视为已确认
ACKED_STATUSES = ("closed", "acked", "dismissed")


def _is_acked(status: Any) -> bool:
    return str(status or "") in ACKED_STATUSES


@router.get("/api/state")
def state(request: Request, hours: int = 6) -> Response:
    """C 栏数据：?hours=6|24（默认 6），窗口与入选限额随 hours 切换；带 ETag，内容未变回 304。"""
    hours = _normalize_hours(hours)
    limits = RANGE_LIMITS[hours]
    cfg = get_config()
    db = _demo_db(cfg.db.path)  # Database 单例：不再每请求建库（省构造 + 2 次写事务）
    nodes_map = _node_map()
    now_ms = int(time.time() * 1000)
    since = now_ms - int(limits["window_ms"])
    # 轮询只查一次线索表：窗口内最近 N 条的 7 个必要列（ts 下界在 SQL 侧裁剪，走 idx_clues_ts）；
    # 窗口/级别/节点在 Python 里过滤；证据不内联（点“查看”走 /api/clues/{clue_id}）。
    clues = db.list_clues_slim(since, limit=int(limits["fetch"]))
    # B 区：直接读全量转写（普通片段不出线索，转写仍保留）
    transcript_rows = db.list_recent_transcripts(limit=12)
    slang_lexicon = _slang_lexicon(db)
    transcripts = [
        {
            "node_id": row.get("node_id"),
            "ts": _fmt(row.get("ts")),
            "text": str(row.get("text") or ""),
            "emotion": str(row.get("emotion_label") or ""),
            # B 栏黑话注释：词库原词/别名命中即附 on 义，前端在转写下方渲染
            "slang": _slang_annotations(row.get("text"), slang_lexicon),
        }
        for row in transcript_rows
    ]
    # A 区（规格：犯人姓名 / 节点编号 / 监室 / 最近活动）以 config/demo_nodes.json 为节点清单底稿：
    # 没有线索的节点也要显示（否则"人还在、只是没说话"会整栏消失），
    # 不在映射表里的测试节点不渲染（否则 api-test/score-test* 会占满 A 栏并显示"未知"）。
    nodes: Dict[str, Dict[str, Any]] = {}
    for node_id, meta in nodes_map.items():
        item = meta if isinstance(meta, dict) else {}
        nodes[str(node_id)] = {
            "node_id": str(node_id),
            "inmate": item.get("inmate") or "未知",
            "room": item.get("room") or "-",
            "last_seen": "-",
            "_seen_ms": 0,
        }
    # A 栏最近活动：一次 GROUP BY MAX(ts) 取各节点最近线索时间（旧实现逐条扫 400/2500 行比较）；
    # 下界取 max(窗口, 24h)：窗口外的活动也照旧显示，但查询规模有上界。
    for node_id, seen in db.last_seen_by_node(
        now_ms - max(int(limits["window_ms"]), LAST_SEEN_FLOOR_MS)
    ).items():
        node = nodes.get(str(node_id))
        if node is not None:
            node["_seen_ms"] = int(seen or 0)
    # C 区入选：近 hours 小时、level ∈ {1,2,3}、节点在映射表内；
    # L1 优先；同级内未确认优先（0/1），再按 ts 倒序
    candidates: List[Any] = []
    for clue in clues:
        node_id = str(clue.get("node_id") or "")
        if not node_id or node_id not in nodes:
            continue
        try:
            level = int(clue.get("level"))
            ts = int(clue.get("ts") or 0)
        except (TypeError, ValueError):
            continue
        if level not in (1, 2, 3) or ts < since:
            continue
        candidates.append((level, ts, clue))
    candidates.sort(
        key=lambda item: (
            item[0],
            0 if not _is_acked(item[2].get("status")) else 1,
            -item[1],
        )
    )
    # 限额：L3 洪泛（6 小时内 97% 是 L3），不能全塞给 2 秒轮询的页面
    per_node_cap: Dict[int, int] = limits["per_node"]
    per_level_cap: Dict[int, int] = limits["per_level"]
    per_node: Dict[str, Dict[int, int]] = {node_id: {1: 0, 2: 0, 3: 0} for node_id in nodes}
    per_level: Dict[int, int] = {1: 0, 2: 0, 3: 0}
    selected: List[Any] = []
    for level, ts, clue in candidates:
        if len(selected) >= int(limits["total"]):
            break
        node_id = str(clue.get("node_id") or "")
        if per_node[node_id][level] >= per_node_cap[level]:
            continue
        if per_level[level] >= per_level_cap[level]:
            continue
        per_node[node_id][level] += 1
        per_level[level] += 1
        selected.append((level, ts, clue))
    # L1 未确认保护（兜底）：排序已让未确认先入选；若某节点 L1 名额仍混进已确认、
    # 且该节点还有未确认 L1 落选，则用落选里最近的未确认替换该节点最早的已确认。
    # 只在同节点同级别内替换，各级/每节点/总限额与计数都不变，也不新增任何查询。
    selected_ids = {str(clue.get("clue_id") or "") for _, _, clue in selected}
    for node_id in nodes:
        node_acked_l1 = [
            item
            for item in selected
            if item[0] == 1
            and str(item[2].get("node_id") or "") == node_id
            and _is_acked(item[2].get("status"))
        ]
        if not node_acked_l1:
            continue
        pending_l1 = [
            item
            for item in candidates
            if item[0] == 1
            and str(item[2].get("node_id") or "") == node_id
            and not _is_acked(item[2].get("status"))
            and str(item[2].get("clue_id") or "") not in selected_ids
        ]
        if not pending_l1:
            continue
        pending_l1.sort(key=lambda item: -item[1])
        node_acked_l1.sort(key=lambda item: item[1])
        for loser, winner in zip(node_acked_l1, pending_l1, strict=False):
            selected.remove(loser)
            selected.append(winner)
            selected_ids.discard(str(loser[2].get("clue_id") or ""))
            selected_ids.add(str(winner[2].get("clue_id") or ""))
    # 入选线索的摘要/证据类型：一次批量取（轮询不再逐条 get_clue）
    detail = _enrich(db, [str(clue.get("clue_id") or "") for _, _, clue in selected])
    counts: Dict[str, Dict[str, int]] = {node_id: {"l1": 0, "l2": 0, "l3": 0} for node_id in nodes}
    alerts: List[Dict[str, Any]] = []
    for level, ts, clue in selected:
        node_id = str(clue.get("node_id") or "")
        meta = nodes.get(node_id) or {}
        counts[node_id]["l%d" % level] += 1
        clue_id = str(clue.get("clue_id") or "")
        info = detail.get(clue_id) or {}
        category = _classify(
            str(clue.get("risk_dir") or ""),
            bool(info.get("emotion")),
            bool(info.get("keyword")),
            bool(info.get("context")),
            bool(info.get("ctx_marker")),
            bool(info.get("ctx_phrase")),
        )
        alerts.append({
            "clue_id": clue_id,
            "node_id": node_id,
            "inmate": meta.get("inmate") or "未知",
            "room": clue.get("room") or meta.get("room") or "-",
            "level": level,
            "level_zh": LEVEL_ZH.get(level, ""),
            "category": category,
            "category_zh": CATEGORY_ZH.get(category, "其他"),
            "ts": ts,
            "ts_text": _fmt(ts),
            "summary": str(info.get("summary") or ""),
            # 黑话命中：供前端加「黑话」徽标 + 含义注释行；无命中一律空数组
            "slang": list(info.get("slang") or []),
            "status": clue.get("status") or "new",
            "acked": _is_acked(clue.get("status")),
        })
    # 对外顺序（前端分组依赖）：L1 在前；同级内未确认在前，再按时间倒序
    alerts.sort(key=lambda a: (a["level"], 0 if not a["acked"] else 1, -a["ts"]))
    # 最近活动也参考转写（普通片段不出线索，但确实说明节点在活动）
    for row in transcript_rows:
        node_id = str(row.get("node_id") or "")
        if node_id in nodes:
            seen = int(row.get("ts") or 0)
            if seen > int(nodes[node_id].get("_seen_ms") or 0):
                nodes[node_id]["_seen_ms"] = seen
    ordered_nodes = sorted(nodes.values(), key=lambda n: -int(n.get("_seen_ms") or 0))
    for node in ordered_nodes:
        seen = int(node.pop("_seen_ms", 0) or 0)
        node["last_seen"] = _fmt(seen) if seen else "-"
        node["counts"] = counts.get(str(node.get("node_id")), {"l1": 0, "l2": 0, "l3": 0})
    payload = {
        "hours": hours,
        "nodes": ordered_nodes,
        "transcripts": transcripts,
        "alerts": alerts,
    }
    # ETag 每次按 body 现算（不缓存 body、不加 TTL）：确认/新线索要能立刻生效；
    # 命中 If-None-Match 回 304 + 空 body，前端拿不到新内容也就自然不重绘。
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type="application/json", headers=headers)


@router.get("/api/clues/{clue_id}")
def clue_detail(clue_id: str) -> JSONResponse:
    """C 栏详情弹层按需取：证据 + 摘要（列表轮询不再内联 evidence）。"""
    cfg = get_config()
    db = _demo_db(cfg.db.path)
    clue = db.get_clue(clue_id)
    if clue is None:
        return JSONResponse({"ok": False, "error": "clue not found"}, status_code=404)
    node_id = str(clue.get("node_id") or "")
    map_item = _node_map().get(node_id)
    meta = map_item if isinstance(map_item, dict) else {}
    evidence_rows = clue.get("evidence") or []
    flags = _evidence_flags(evidence_rows)
    category = _classify(
        str(clue.get("risk_dir") or ""),
        bool(flags.get("emotion")),
        bool(flags.get("keyword")),
        bool(flags.get("context")),
        bool(flags.get("ctx_marker")),
        bool(flags.get("ctx_phrase")),
    )
    level = int(clue.get("level") or 3)
    evidence = [
        {
            "modality": str(e.get("modality") or ""),
            "etype": str(e.get("etype") or ""),
            "proposition": str(e.get("proposition") or ""),
        }
        for e in evidence_rows[:MAX_EVIDENCE]
    ]
    return JSONResponse({
        "clue_id": clue_id,
        "node_id": node_id,
        "inmate": meta.get("inmate") or "未知",
        "room": clue.get("room") or meta.get("room") or "-",
        "level": level,
        "level_zh": LEVEL_ZH.get(level, ""),
        "category": category,
        "category_zh": CATEGORY_ZH.get(category, "其他"),
        "ts": int(clue.get("ts") or 0),
        "ts_text": _fmt(clue.get("ts")),
        "summary": str(clue.get("chair_summary") or ""),
        "status": clue.get("status") or "new",
        "evidence": evidence,
    })


@router.post("/api/clues/{clue_id}/ack")
def ack(clue_id: str) -> JSONResponse:
    """预警大屏确认：同步收敛推送状态（否则手机端仍显示待签收、且可能触发升级）。"""
    cfg = get_config()
    db = _demo_db(cfg.db.path)
    clue = db.get_clue(clue_id)
    if clue is None:
        return JSONResponse({"ok": False, "error": "clue not found"}, status_code=404)
    push_acked = False
    staff_id = ""
    try:
        pending = [
            p for p in db.list_pushes(clue_id=clue_id)
            if str(p.get("status")) == "pending"
        ]
        if pending:
            target = str(pending[0].get("target") or "")
            staff_id = target
            on_duty = db.list_staff(role=target, on_duty=True) if target else []
            if on_duty:
                staff_id = str(on_duty[0].get("staff_id") or target)
            db.ack_push(
                str(pending[0].get("push_id")), staff_id=staff_id,
                action="accept", note="大屏确认",
            )
            push_acked = True
    except Exception as exc:  # 签收失败不阻塞线索关闭，但写审计供排查
        db.add_audit("demo", "clue.ack_push_failed", clue_id, {"error": str(exc)[:200]})
    db.review_clue(clue_id, result="大屏确认", reviewed_by="demo-console", status="closed", note="")
    db.add_audit("demo", "clue.ack", clue_id, {"push_acked": push_acked, "staff_id": staff_id})
    return JSONResponse({"ok": True, "push_acked": push_acked})


app = FastAPI(title="WSCF 预警大屏", docs_url=None, redoc_url=None)
# gzip 只加在 8600 这个独立 app 上（8080 的 /demo 由 app/main.py 的中间件压缩）：
# /api/state 实测 20~40KB，压缩后约 1/9~1/10；HTML 首页也一起压。
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)
app.include_router(router)
