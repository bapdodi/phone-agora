"""Built-in Timetable Calendar Web Dashboard and JSON REST API for phone-agora."""

from __future__ import annotations

import json
import time
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from .adb import list_adb_devices, probe_device_health
from .store import AgoraStore

DASHBOARD_HTML = """<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>phone-agora · 에이전트 폰 시간표 & 소통 보드</title>
<style>
  :root {
    --bg: #0a0e17;
    --surface: #111827;
    --surface-2: #182235;
    --surface-3: #1f2b42;
    --border: #27354f;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --blue: #3b82f6;
    --green: #22c55e;
    --amber: #f59e0b;
    --red: #f43f5e;
    --purple: #a855f7;
    --shadow: 0 12px 32px rgba(0, 0, 0, .35);
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: "Pretendard", ui-sans-serif, system-ui, -apple-system, sans-serif;
    background: radial-gradient(circle at top right, rgba(56,189,248,.08), transparent 36%), var(--bg);
    color: var(--text);
    padding: 20px 24px 40px;
    line-height: 1.45;
  }
  .container { max-width: 1420px; margin: 0 auto; }
  header {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    gap: 14px; margin-bottom: 18px;
  }
  .brand { display: flex; align-items: center; gap: 12px; }
  .logo {
    width: 38px; height: 38px; border-radius: 11px;
    background: linear-gradient(135deg, #38bdf8, #6366f1);
    display: grid; place-items: center; font-weight: 800; font-size: 18px; color: #fff;
    box-shadow: 0 6px 18px rgba(56,189,248,.28);
  }
  h1 { margin: 0; font-size: 20px; font-weight: 700; letter-spacing: -0.02em; }
  .sub { color: var(--muted); font-size: 13px; }
  .stats-bar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .pill {
    background: var(--surface); border: 1px solid var(--border); border-radius: 999px;
    padding: 5px 12px; font-size: 12px; color: var(--muted); display: inline-flex; align-items: center; gap: 6px;
  }
  .pill b { color: var(--text); }
  .dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
  .toolbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }

  button, input, select {
    background: var(--surface-2); color: var(--text); border: 1px solid var(--border);
    border-radius: 9px; padding: 7px 12px; font-size: 13px; font-family: inherit;
  }
  button { cursor: pointer; font-weight: 600; transition: .15s ease; }
  button:hover { border-color: var(--accent); background: var(--surface-3); }
  .btn-primary {
    background: linear-gradient(135deg, #2563eb, #4f46e5);
    border-color: transparent; color: #fff;
  }
  .btn-primary:hover { filter: brightness(1.1); }
  .btn-danger { background: rgba(244,63,94,.14); border-color: rgba(244,63,94,.45); color: #fda4af; }
  .btn-ghost { background: transparent; border-color: var(--border); color: var(--muted); }
  .seg { display: inline-flex; background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 3px; }
  .seg button { border: none; background: transparent; color: var(--muted); padding: 5px 10px; border-radius: 7px; font-size: 12px; }
  .seg button.active { background: var(--surface-3); color: var(--text); }

  .panel {
    background: rgba(17, 24, 39, .9); backdrop-filter: blur(8px);
    border: 1px solid var(--border); border-radius: 16px; box-shadow: var(--shadow);
  }

  .timetable-panel { padding: 16px 18px; margin-bottom: 18px; overflow: hidden; }
  .panel-head {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    gap: 10px; margin-bottom: 14px;
  }
  .panel-title { font-size: 15px; font-weight: 700; display: flex; align-items: center; gap: 8px; }
  .legend { display: flex; flex-wrap: wrap; gap: 12px; font-size: 12px; color: var(--muted); }
  .legend span { display: inline-flex; align-items: center; gap: 5px; }
  .swatch { width: 10px; height: 10px; border-radius: 3px; display: inline-block; }

  .tt-scroll { overflow-x: auto; padding-bottom: 4px; }
  .tt-grid { min-width: 860px; position: relative; }
  .tt-header {
    display: grid; grid-template-columns: 230px 1fr; align-items: end;
    border-bottom: 1px solid var(--border); padding-bottom: 8px; margin-bottom: 6px;
  }
  .tt-axis { position: relative; height: 22px; }
  .tt-tick {
    position: absolute; top: 0; transform: translateX(-50%);
    font-size: 11px; color: var(--muted); white-space: nowrap;
  }
  .tt-row {
    display: grid; grid-template-columns: 230px 1fr; align-items: stretch;
    min-height: 70px; border-bottom: 1px solid rgba(39,53,79,.65);
  }
  .tt-row:last-child { border-bottom: none; }
  .tt-dev {
    padding: 10px 12px 10px 4px; display: flex; flex-direction: column; justify-content: center;
    border-right: 1px solid var(--border);
  }
  .tt-dev-name { font-weight: 700; font-size: 13.5px; display: flex; align-items: center; gap: 6px; }
  .tt-dev-meta { font-size: 11.5px; color: var(--muted); margin-top: 2px; }
  .tt-tags { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 5px; }
  .tag {
    font-size: 10.5px; color: #93c5fd; background: rgba(59,130,246,.12);
    border: 1px solid rgba(59,130,246,.25); padding: 1px 6px; border-radius: 5px;
  }

  .tt-track {
    position: relative; cursor: crosshair;
    background: repeating-linear-gradient(
      90deg,
      transparent,
      transparent calc(var(--step-pct) - 1px),
      rgba(39,53,79,.4) calc(var(--step-pct) - 1px),
      rgba(39,53,79,.4) var(--step-pct)
    );
  }
  .tt-track:hover { background-color: rgba(56,189,248,.03); }

  .now-line {
    position: absolute; top: 0; bottom: 0; width: 2px;
    background: var(--red); z-index: 15; pointer-events: none;
    box-shadow: 0 0 10px rgba(244,63,94,.7);
  }
  .now-tag {
    position: absolute; top: -20px; transform: translateX(-50%);
    background: var(--red); color: #fff; font-size: 10px; font-weight: 700;
    padding: 1px 5px; border-radius: 4px; white-space: nowrap;
  }

  .block {
    position: absolute; top: 10px; bottom: 10px; border-radius: 9px;
    padding: 5px 8px; overflow: hidden; cursor: pointer;
    display: flex; flex-direction: column; justify-content: center;
    font-size: 11.5px; transition: transform .12s ease, box-shadow .12s ease;
    border: 1px solid transparent; z-index: 5;
  }
  .block:hover { transform: translateY(-1px); z-index: 20; box-shadow: 0 6px 18px rgba(0,0,0,.45); }
  .block-title { font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .block-sub { font-size: 10.5px; opacity: .88; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .blk-past { background: rgba(100,116,139,.22); border-color: rgba(148,163,184,.3); color: #cbd5e1; }
  .blk-active {
    background: linear-gradient(135deg, rgba(245,158,11,.28), rgba(249,115,22,.22));
    border-color: rgba(245,158,11,.75); color: #fef3c7;
    box-shadow: inset 3px 0 0 var(--amber);
  }
  .blk-res {
    background: linear-gradient(135deg, rgba(59,130,246,.28), rgba(99,102,241,.24));
    border-color: rgba(96,165,250,.7); color: #dbeafe;
    box-shadow: inset 3px 0 0 var(--blue);
  }
  .blk-res.urgent {
    background: linear-gradient(135deg, rgba(244,63,94,.28), rgba(168,85,247,.25));
    border-color: rgba(244,63,94,.75); color: #ffe4e6;
    box-shadow: inset 3px 0 0 var(--red);
  }

  .lower-grid { display: grid; grid-template-columns: 1.05fr 1fr; gap: 18px; }
  @media (max-width: 980px) { .lower-grid { grid-template-columns: 1fr; } }
  .card-panel { padding: 16px 18px; display: flex; flex-direction: column; gap: 12px; }

  .device-mini-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 10px; }
  .mini-card {
    background: var(--surface-2); border: 1px solid var(--border); border-radius: 12px; padding: 12px;
  }
  .badge {
    font-size: 10.5px; font-weight: 700; padding: 2px 8px; border-radius: 999px; text-transform: uppercase;
  }
  .idle { background: rgba(34,197,94,.16); color: #4ade80; }
  .busy { background: rgba(245,158,11,.18); color: #fbbf24; }
  .handoff-note {
    margin-top: 8px; font-size: 11.5px; padding: 6px 8px; border-radius: 7px;
    background: rgba(168,85,247,.12); border-left: 3px solid var(--purple); color: #e9d5ff;
  }

  .queue-item {
    display: flex; justify-content: space-between; align-items: center; gap: 10px;
    background: var(--surface-2); border: 1px solid var(--border); border-radius: 10px; padding: 9px 12px;
    font-size: 12.5px;
  }

  .chat-feed {
    display: flex; flex-direction: column; gap: 8px; max-height: 410px; overflow-y: auto; padding-right: 4px;
  }
  .chat-msg {
    background: var(--surface-2); border: 1px solid var(--border); border-radius: 12px; padding: 9px 12px;
    font-size: 13px;
  }
  .chat-msg.kind-request_yield { border-left: 3px solid var(--amber); }
  .chat-msg.kind-handoff { border-left: 3px solid var(--purple); }
  .chat-msg.kind-eta { border-left: 3px solid var(--accent); }
  .chat-msg.kind-alert { border-left: 3px solid var(--red); }
  .chat-head { display: flex; justify-content: space-between; align-items: center; font-size: 11.5px; margin-bottom: 4px; }
  .sender-chip { font-weight: 700; padding: 1px 7px; border-radius: 999px; font-size: 11px; }
  .chat-compose { display: flex; flex-wrap: wrap; gap: 8px; padding-top: 8px; border-top: 1px solid var(--border); }

  .modal-bg {
    position: fixed; inset: 0; background: rgba(2,6,23,.72); backdrop-filter: blur(4px);
    display: none; place-items: center; z-index: 50; padding: 16px;
  }
  .modal-bg.open { display: grid; }
  .modal {
    width: 100%; max-width: 460px; background: var(--surface); border: 1px solid var(--border);
    border-radius: 16px; padding: 20px; box-shadow: var(--shadow);
  }
  .modal h3 { margin: 0 0 12px; font-size: 16px; }
  .field { display: flex; flex-direction: column; gap: 5px; margin-bottom: 11px; }
  .field label { font-size: 12px; color: var(--muted); }
  .row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .toast {
    position: fixed; right: 18px; bottom: 18px; z-index: 60;
    background: var(--surface-2); border: 1px solid var(--accent);
    padding: 10px 15px; border-radius: 10px; font-size: 13px; display: none; box-shadow: var(--shadow);
  }
</style>
</head>
<body>
<div class="container">
  <header>
    <div class="brand">
      <div class="logo">A</div>
      <div>
        <h1>phone-agora</h1>
        <div class="sub">에이전트 공용 폰 시간표 · 예약 캘린더 · 실시간 소통 보드</div>
      </div>
    </div>

    <div class="stats-bar" id="stats-bar"></div>

    <div class="toolbar">
      <div class="seg">
        <button id="view-live" class="active" onclick="setView('live')">실시간 6시간</button>
        <button id="view-day" onclick="setView('day')">오늘 시간표 (24h)</button>
      </div>
      <button onclick="openReserveModal()">+ 시간표 예약</button>
      <button onclick="syncAdb()">ADB 동기화</button>
      <button class="btn-primary" onclick="loadBoard()">새로고침</button>
    </div>
  </header>

  <section class="panel timetable-panel">
    <div class="panel-head">
      <div class="panel-title">
        <span>기기별 시간표 (Timetable)</span>
        <span class="sub" style="font-weight:400">— 빈 시간 칸을 클릭하면 해당 기기/시각으로 바로 예약할 수 있습니다</span>
      </div>
      <div class="legend">
        <span><i class="swatch" style="background:rgba(148,163,184,.45)"></i>완료된 사용</span>
        <span><i class="swatch" style="background:var(--amber)"></i>현재 사용 중</span>
        <span><i class="swatch" style="background:var(--blue)"></i>예정된 예약</span>
        <span><i class="swatch" style="background:var(--red)"></i>긴급 / 현재 시각</span>
      </div>
    </div>
    <div class="tt-scroll">
      <div class="tt-grid" id="timetable"></div>
    </div>
  </section>

  <section class="lower-grid">
    <div class="panel card-panel">
      <div class="panel-head" style="margin-bottom:2px">
        <div class="panel-title">기기 상세 & 다음 턴 대기열</div>
        <span class="sub" id="queue-count"></span>
      </div>
      <div class="device-mini-grid" id="device-cards"></div>
      <div class="panel-title" style="margin-top:4px;font-size:14px">예약 대기열 (Next-Turn / Scheduled / ASAP)</div>
      <div id="queue-list" style="display:flex;flex-direction:column;gap:8px"></div>
    </div>

    <div class="panel card-panel">
      <div class="panel-head" style="margin-bottom:2px">
        <div class="panel-title">에이전트 소통 보드</div>
        <select id="chat-filter" onchange="renderChat()" style="padding:4px 8px;font-size:12px">
          <option value="">전체 기기</option>
        </select>
      </div>
      <div class="chat-feed" id="chat-feed"></div>
      <div class="chat-compose">
        <input id="msg-sender" placeholder="보낸이" value="human" style="width:96px" />
        <select id="msg-dev" style="width:120px"></select>
        <select id="msg-kind" style="width:130px">
          <option value="chat">chat (대화)</option>
          <option value="request_yield">request_yield (양보요청)</option>
          <option value="eta">eta (완료예고)</option>
          <option value="alert">alert (공지)</option>
        </select>
        <input id="msg-body" placeholder="예: 이번 건 끝나면 카톡 인증 1분만 양보 부탁해요" style="flex:1;min-width:170px" onkeydown="if(event.key==='Enter')sendMessage()" />
        <button class="btn-primary" onclick="sendMessage()">전송</button>
      </div>
    </div>
  </section>
</div>

<div class="modal-bg" id="res-modal" onclick="if(event.target===this)closeModal('res-modal')">
  <div class="modal">
    <h3>기기 예약 추가</h3>
    <div class="field">
      <label>요청자 (에이전트 이름 또는 human)</label>
      <input id="m-who" value="human" />
    </div>
    <div class="row">
      <div class="field" style="flex:1">
        <label>대상 기기</label>
        <select id="m-dev"></select>
      </div>
      <div class="field" style="flex:1">
        <label>또는 필요 태그 (기기 미지정 시)</label>
        <input id="m-tags" placeholder="예: kakao, insta:wiek.da" />
      </div>
    </div>
    <div class="row">
      <div class="field" style="flex:1">
        <label>예약 방식</label>
        <select id="m-mode" onchange="toggleScheduleFields()">
          <option value="scheduled">지정 시각 (시간표 등록)</option>
          <option value="next_turn">다음 턴 (끝나자마자)</option>
          <option value="asap">아무 빈 기기 (ASAP)</option>
        </select>
      </div>
      <div class="field" style="width:120px">
        <label>우선순위</label>
        <select id="m-prio">
          <option value="normal">normal</option>
          <option value="high">high</option>
          <option value="urgent">urgent</option>
        </select>
      </div>
    </div>
    <div class="row" id="m-sched-row">
      <div class="field" style="flex:1">
        <label>시작 시각</label>
        <input id="m-start" type="datetime-local" />
      </div>
      <div class="field" style="width:120px">
        <label>사용 시간(분)</label>
        <input id="m-dur-min" type="number" min="1" value="10" />
      </div>
    </div>
    <div class="field">
      <label>사용 목적</label>
      <input id="m-purpose" placeholder="예: 카카오 로그인 승인 / 당근 채팅 확인" />
    </div>
    <div class="row" style="justify-content:flex-end;margin-top:14px">
      <button class="btn-ghost" onclick="closeModal('res-modal')">취소</button>
      <button class="btn-primary" onclick="submitReservation()">예약 등록</button>
    </div>
  </div>
</div>

<div class="modal-bg" id="inspect-modal" onclick="if(event.target===this)closeModal('inspect-modal')">
  <div class="modal">
    <h3 id="ins-title">상세 정보</h3>
    <div id="ins-body" class="sub" style="margin-bottom:16px;font-size:13px;color:var(--text)"></div>
    <div class="row" id="ins-actions" style="justify-content:flex-end"></div>
  </div>
</div>

<div id="toast" class="toast"></div>

<script>
let boardData = null;
let viewMode = 'live';

function agentColor(name) {
  const palette = ['#38bdf8', '#a78bfa', '#34d399', '#fbbf24', '#fb7185', '#60a5fa', '#f472b6'];
  let h = 0;
  for (let i = 0; i < (name || '').length; i++) h = (h * 31 + name.charCodeAt(i)) >>> 0;
  return palette[h % palette.length];
}
function fmtHM(ts) {
  return new Date(ts * 1000).toLocaleTimeString('ko-KR', {hour: '2-digit', minute: '2-digit', hour12: false});
}
function fmtHMS(ts) {
  return new Date(ts * 1000).toLocaleTimeString('ko-KR', {hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false});
}
function toLocalInputValue(ts) {
  const d = new Date(ts * 1000);
  const pad = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg; el.style.display = 'block';
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => el.style.display = 'none', 2800);
}
async function api(path, body) {
  const res = await fetch(path, body !== undefined ? {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
  } : undefined);
  return await res.json();
}
function setView(mode) {
  viewMode = mode;
  document.getElementById('view-live').classList.toggle('active', mode === 'live');
  document.getElementById('view-day').classList.toggle('active', mode === 'day');
  if (boardData) renderTimetable(boardData);
}
function closeModal(id) { document.getElementById(id).classList.remove('open'); }
function toggleScheduleFields() {
  const m = document.getElementById('m-mode').value;
  document.getElementById('m-sched-row').style.display = m === 'scheduled' ? 'flex' : 'none';
}
function openReserveModal(deviceId = '', startTs = null) {
  document.getElementById('m-dev').value = deviceId || '';
  document.getElementById('m-mode').value = 'scheduled';
  const baseTs = startTs || (Math.ceil(Date.now() / 300000) * 300);
  document.getElementById('m-start').value = toLocalInputValue(baseTs);
  toggleScheduleFields();
  document.getElementById('res-modal').classList.add('open');
}

function getWindow(nowSec) {
  if (viewMode === 'day') {
    const d = new Date(nowSec * 1000);
    d.setHours(0, 0, 0, 0);
    const start = d.getTime() / 1000;
    return { start, end: start + 86400, stepSec: 7200 };
  }
  const start = Math.floor((nowSec - 1800) / 1800) * 1800;
  return { start, end: start + 6 * 3600, stepSec: 1800 };
}

function renderTimetable(board) {
  const wrap = document.getElementById('timetable');
  const now = board.timestamp || (Date.now() / 1000);
  const { start, end, stepSec } = getWindow(now);
  const span = end - start;
  const stepPct = (stepSec / span) * 100;

  let ticksHtml = '';
  for (let t = start; t <= end; t += stepSec) {
    const pct = ((t - start) / span) * 100;
    if (pct > 97) continue;
    ticksHtml += `<div class="tt-tick" style="left:${pct}%">${fmtHM(t)}</div>`;
  }

  const nowPct = ((now - start) / span) * 100;
  const nowLine = (nowPct >= 0 && nowPct <= 100)
    ? `<div class="now-line" style="left:${nowPct}%"><div class="now-tag">NOW ${fmtHM(now)}</div></div>`
    : '';

  const devices = board.devices || [];
  if (!devices.length) {
    wrap.innerHTML = '<div class="sub" style="padding:20px">등록된 기기가 없습니다. 우측 상단의 <b>ADB 동기화</b>를 눌러 연결된 폰/태블릿을 불러오세요.</div>';
    return;
  }

  const leases = board.timeline_leases || [];
  const reservations = board.pending_reservations || [];

  const rowsHtml = devices.map(d => {
    const h = d.health || {};
    const dotColor = h.adb_online === false ? 'var(--red)' : (d.state === 'busy' ? 'var(--amber)' : 'var(--green)');
    const tagsHtml = (d.tags || []).map(t => `<span class="tag">${esc(t)}</span>`).join('');
    const hTxt = [
      h.battery_pct != null ? `${h.battery_pct}%` : '',
      h.temp_c != null ? `${h.temp_c}°C` : '',
      h.screen_state || ''
    ].filter(Boolean).join(' · ');

    const devLeases = leases.filter(l => l.device_id === d.id);
    const devRes = reservations.filter(r => r.device_id === d.id && r.mode === 'scheduled' && r.start_at && r.end_at);

    let blocksHtml = '';
    for (const l of devLeases) {
      const bStart = l.acquired_at;
      const bEnd = l.status === 'active'
        ? Math.max(now + 120, l.eta_seconds ? (now + l.eta_seconds) : (l.acquired_at + 600))
        : (l.released_at || l.expires_at);
      if (bEnd < start || bStart > end) continue;
      const cStart = Math.max(start, bStart);
      const cEnd = Math.min(end, bEnd);
      const left = ((cStart - start) / span) * 100;
      const width = Math.max(2.2, ((cEnd - cStart) / span) * 100);
      const cls = l.status === 'active' ? 'blk-active' : 'blk-past';
      const sub = l.status === 'active'
        ? `${l.purpose || '사용 중'}${l.eta_seconds != null ? ' · ETA ' + l.eta_seconds + 's' : ''}`
        : `${fmtHM(bStart)}~${fmtHM(bEnd)} · ${l.purpose || '완료'}`;
      blocksHtml += `<div class="block ${cls}" style="left:${left}%;width:${width}%"
        onclick="event.stopPropagation();inspectLease('${esc(d.id)}', ${l.id})"
        title="${esc(l.owner)}: ${esc(l.purpose)}">
        <div class="block-title">${esc(l.owner)}</div>
        <div class="block-sub">${esc(sub)}</div>
      </div>`;
    }

    for (const r of devRes) {
      if (r.end_at < start || r.start_at > end) continue;
      const cStart = Math.max(start, r.start_at);
      const cEnd = Math.min(end, r.end_at);
      const left = ((cStart - start) / span) * 100;
      const width = Math.max(2.4, ((cEnd - cStart) / span) * 100);
      const prioCls = r.priority === 'urgent' ? 'urgent' : '';
      blocksHtml += `<div class="block blk-res ${prioCls}" style="left:${left}%;width:${width}%"
        onclick="event.stopPropagation();inspectReservation(${r.id})"
        title="[예약 #${r.id}] ${esc(r.requester)}: ${esc(r.purpose)}">
        <div class="block-title">예약 · ${esc(r.requester)}</div>
        <div class="block-sub">${fmtHM(r.start_at)}~${fmtHM(r.end_at)} · ${esc(r.purpose || r.priority)}</div>
      </div>`;
    }

    return `<div class="tt-row">
      <div class="tt-dev">
        <div class="tt-dev-name"><span class="dot" style="background:${dotColor}"></span>${esc(d.id)}</div>
        <div class="tt-dev-meta">${esc(d.label)} · ${esc(d.serial)}${hTxt ? ' · ' + esc(hTxt) : ''}</div>
        <div class="tt-tags">${tagsHtml}</div>
      </div>
      <div class="tt-track" style="--step-pct:${stepPct}%"
        onclick="trackClick(event, '${esc(d.id)}', ${start}, ${span})">
        ${nowLine}
        ${blocksHtml}
      </div>
    </div>`;
  }).join('');

  wrap.innerHTML = `
    <div class="tt-header">
      <div class="sub" style="font-size:11.5px;padding-left:4px">기기 / 시간 (${viewMode === 'live' ? '6h' : '24h'})</div>
      <div class="tt-axis">${ticksHtml}</div>
    </div>
    ${rowsHtml}
  `;
}

function trackClick(ev, deviceId, winStart, winSpan) {
  const rect = ev.currentTarget.getBoundingClientRect();
  const ratio = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
  const clickedTs = Math.round((winStart + ratio * winSpan) / 300) * 300;
  openReserveModal(deviceId, clickedTs);
}

function renderSummaryAndLists(board) {
  const devices = board.devices || [];
  const busyCnt = devices.filter(d => d.state === 'busy').length;
  const idleCnt = devices.length - busyCnt;
  const resList = board.pending_reservations || [];
  document.getElementById('stats-bar').innerHTML = `
    <span class="pill"><span class="dot" style="background:var(--accent)"></span>기기 <b>${devices.length}</b></span>
    <span class="pill"><span class="dot" style="background:var(--green)"></span>비어 있음 <b>${idleCnt}</b></span>
    <span class="pill"><span class="dot" style="background:var(--amber)"></span>사용 중 <b>${busyCnt}</b></span>
    <span class="pill"><span class="dot" style="background:var(--blue)"></span>예약 <b>${resList.length}</b></span>
    <span class="pill">갱신 <b>${fmtHMS(board.timestamp)}</b></span>
  `;

  const syncSelect = (id, includeEmpty, emptyLabel) => {
    const sel = document.getElementById(id);
    const prev = sel.value;
    sel.innerHTML = (includeEmpty ? `<option value="${id === 'm-dev' ? '' : 'global'}">${emptyLabel}</option>` : '')
      + devices.map(d => `<option value="${esc(d.id)}">${esc(d.id)} (${esc(d.label)})</option>`).join('');
    if (prev) sel.value = prev;
  };
  syncSelect('m-dev', true, '(태그/자동 배정)');
  syncSelect('msg-dev', true, 'global');
  syncSelect('chat-filter', true, '전체 기기');

  document.getElementById('device-cards').innerHTML = devices.map(d => {
    const l = d.active_lease;
    const ho = d.last_handoff;
    return `<div class="mini-card">
      <div class="row" style="justify-content:space-between">
        <b>${esc(d.id)}</b>
        <span class="badge ${d.state}">${d.state}</span>
      </div>
      <div class="sub" style="font-size:11.5px;margin-top:3px">${esc(d.serial)}</div>
      ${l ? `<div style="margin-top:8px;font-size:12.5px">
        <b style="color:${agentColor(l.owner)}">${esc(l.owner)}</b>: ${esc(l.purpose || '-')}
        <div class="sub" style="font-size:11.5px">남은 TTL ${l.remaining_ttl_sec}s ${l.eta_seconds != null ? '· ETA ' + l.eta_seconds + 's' : ''}</div>
        <div class="row" style="margin-top:7px"><button class="btn-danger" style="padding:4px 9px;font-size:11.5px" onclick="forceRelease('${esc(d.id)}')">강제 반납</button></div>
      </div>` : `<div class="sub" style="margin-top:8px;font-size:12px">지금 바로 사용 가능</div>`}
      ${ho ? `<div class="handoff-note"><b>${esc(ho.owner)}</b> 인수인계: ${esc(ho.note)}</div>` : ''}
    </div>`;
  }).join('');

  document.getElementById('queue-count').textContent = `대기 ${resList.length}건`;
  const qEl = document.getElementById('queue-list');
  qEl.innerHTML = resList.length ? resList.map(r => {
    const target = r.device_id || ('tags:' + (r.required_tags || []).join(',')) || 'any';
    const when = r.mode === 'scheduled' ? `${fmtHM(r.start_at)}~${fmtHM(r.end_at)}` : r.mode;
    return `<div class="queue-item">
      <div>
        <b style="color:${agentColor(r.requester)}">#${r.id} ${esc(r.requester)}</b>
        <span class="tag">${esc(r.priority)}</span>
        <span class="tag">${esc(when)}</span>
        → <code>${esc(target)}</code>
        <div class="sub" style="font-size:12px;margin-top:2px">${esc(r.purpose || '-')} (${Math.round(r.duration_sec/60)}분)</div>
      </div>
      <button class="btn-ghost" style="padding:4px 9px;font-size:11.5px" onclick="cancelRes(${r.id})">취소</button>
    </div>`;
  }).join('') : '<div class="sub">예약 대기열이 비어 있습니다.</div>';
}

function renderChat() {
  if (!boardData) return;
  const filterDev = document.getElementById('chat-filter').value;
  const msgs = (boardData.messages || []).filter(m => !filterDev || m.device_id === filterDev || m.device_id === 'global');
  const el = document.getElementById('chat-feed');
  el.innerHTML = msgs.length ? msgs.map(m => {
    const col = agentColor(m.sender);
    return `<div class="chat-msg kind-${esc(m.kind)}">
      <div class="chat-head">
        <div>
          <span class="sender-chip" style="background:${col}22;color:${col}">${esc(m.sender)}</span>
          <span class="sub"> → ${esc(m.recipient)} · <code>${esc(m.device_id)}</code></span>
        </div>
        <span class="sub">${esc(m.kind)} · ${fmtHMS(m.created_at)}</span>
      </div>
      <div>${esc(m.body)}</div>
    </div>`;
  }).join('') : '<div class="sub">아직 에이전트 메시지가 없습니다.</div>';
}

function inspectLease(deviceId, leaseId) {
  const l = (boardData?.timeline_leases || []).find(x => x.id === leaseId);
  if (!l) return;
  document.getElementById('ins-title').textContent = `${deviceId} · ${l.owner}`;
  document.getElementById('ins-body').innerHTML = `
    <div>상태: <b>${l.status}</b></div>
    <div>용도: ${esc(l.purpose || '-')}</div>
    <div>시작: ${fmtHMS(l.acquired_at)}</div>
    ${l.eta_seconds != null ? `<div>예상 남은 시간(ETA): ${l.eta_seconds}초</div>` : ''}
    ${l.progress_note ? `<div>진행 메모: ${esc(l.progress_note)}</div>` : ''}
    ${l.handoff_note ? `<div>인수인계: ${esc(l.handoff_note)}</div>` : ''}
  `;
  const acts = document.getElementById('ins-actions');
  acts.innerHTML = l.status === 'active'
    ? `<button class="btn-ghost" onclick="closeModal('inspect-modal')">닫기</button>
       <button class="btn-danger" onclick="forceRelease('${esc(deviceId)}');closeModal('inspect-modal')">강제 반납</button>`
    : `<button class="btn-primary" onclick="closeModal('inspect-modal')">확인</button>`;
  document.getElementById('inspect-modal').classList.add('open');
}

function inspectReservation(resId) {
  const r = (boardData?.pending_reservations || []).find(x => x.id === resId);
  if (!r) return;
  document.getElementById('ins-title').textContent = `예약 #${r.id} · ${r.requester}`;
  document.getElementById('ins-body').innerHTML = `
    <div>대상: <b>${esc(r.device_id || (r.required_tags || []).join(','))}</b></div>
    <div>방식: ${esc(r.mode)} (${esc(r.priority)})</div>
    ${r.start_at ? `<div>시간: ${fmtHM(r.start_at)} ~ ${fmtHM(r.end_at)}</div>` : ''}
    <div>목적: ${esc(r.purpose || '-')}</div>
  `;
  document.getElementById('ins-actions').innerHTML = `
    <button class="btn-ghost" onclick="closeModal('inspect-modal')">닫기</button>
    <button class="btn-danger" onclick="cancelRes(${r.id});closeModal('inspect-modal')">예약 취소</button>
  `;
  document.getElementById('inspect-modal').classList.add('open');
}

async function loadBoard() {
  boardData = await api('/api/board');
  renderTimetable(boardData);
  renderSummaryAndLists(boardData);
  renderChat();
}
async function syncAdb() {
  const r = await api('/api/sync-adb', {});
  toast(`ADB 동기화 완료 (${r.synced_count || 0}대)`);
  loadBoard();
}
async function forceRelease(devId) {
  await api('/api/release', {device_id: devId, owner: 'human-ui', force: true, handoff_note: '시간표 웹에서 강제 반납'});
  toast(`${devId} 반납 완료`);
  loadBoard();
}
async function cancelRes(id) {
  await api('/api/cancel', {reservation_id: id});
  toast(`예약 #${id} 취소됨`);
  loadBoard();
}
async function submitReservation() {
  const mode = document.getElementById('m-mode').value;
  const startVal = document.getElementById('m-start').value;
  const tagsRaw = document.getElementById('m-tags').value.trim();
  const payload = {
    requester: document.getElementById('m-who').value.trim() || 'human',
    device_id: document.getElementById('m-dev').value || null,
    required_tags: tagsRaw ? tagsRaw.split(',').map(s => s.trim()).filter(Boolean) : [],
    mode,
    priority: document.getElementById('m-prio').value,
    start_at: (mode === 'scheduled' && startVal) ? startVal : null,
    duration_sec: Math.max(60, Number(document.getElementById('m-dur-min').value || 10) * 60),
    purpose: document.getElementById('m-purpose').value.trim() || '시간표 예약'
  };
  const r = await api('/api/reserve', payload);
  if (r.ok) {
    closeModal('res-modal');
    toast(`예약 #${r.reservation.id} 등록 완료`);
    loadBoard();
  } else {
    toast(`예약 실패: ${r.reason}`);
  }
}
async function sendMessage() {
  const body = document.getElementById('msg-body').value.trim();
  if (!body) return;
  await api('/api/messages', {
    sender: document.getElementById('msg-sender').value.trim() || 'human',
    device_id: document.getElementById('msg-dev').value || 'global',
    kind: document.getElementById('msg-kind').value,
    body
  });
  document.getElementById('msg-body').value = '';
  loadBoard();
}

loadBoard();
setInterval(loadBoard, 3000);
</script>
</body>
</html>
"""


def make_handler(store: AgoraStore) -> type[BaseHTTPRequestHandler]:
    class AgoraHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8")
            return json.loads(raw) if raw.strip() else {}

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                body = DASHBOARD_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/board":
                self._send_json(store.get_board())
                return
            if path == "/api/devices":
                self._send_json({"devices": store.list_devices()})
                return
            if path == "/api/messages":
                self._send_json({"messages": store.list_messages()})
                return
            if path == "/healthz":
                self._send_json({"ok": True, "ts": time.time()})
                return
            self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            try:
                data = self._read_json()
            except json.JSONDecodeError as exc:
                self._send_json({"ok": False, "error": f"invalid_json: {exc}"}, HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/claim":
                res = store.claim_device(
                    owner=data["owner"],
                    purpose=data.get("purpose", ""),
                    device_ref=data.get("device_id"),
                    required_tags=data.get("required_tags"),
                    ttl_sec=int(data.get("ttl_sec", 1500)),
                    pid=int(data.get("pid", 0)),
                    eta_sec=data.get("eta_sec"),
                    reservation_id=data.get("reservation_id"),
                )
                self._send_json(res, HTTPStatus.OK if res["ok"] else HTTPStatus.CONFLICT)
                return

            if path == "/api/heartbeat":
                res = store.heartbeat(
                    device_ref=data["device_id"],
                    owner=data["owner"],
                    eta_sec=data.get("eta_sec"),
                    progress_note=data.get("progress_note"),
                    extend_ttl_sec=data.get("extend_ttl_sec"),
                    token=data.get("token"),
                )
                self._send_json(res, HTTPStatus.OK if res["ok"] else HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/release":
                res = store.release_device(
                    device_ref=data["device_id"],
                    owner=data["owner"],
                    handoff_note=data.get("handoff_note", ""),
                    token=data.get("token"),
                    force=bool(data.get("force", False)),
                )
                self._send_json(res, HTTPStatus.OK if res["ok"] else HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/reserve":
                start_raw = data.get("start_at")
                start_ts = float(start_raw) if isinstance(start_raw, (int, float)) else (
                    datetime.fromisoformat(start_raw).timestamp() if isinstance(start_raw, str) and start_raw else None
                )
                res = store.reserve_device(
                    requester=data["requester"],
                    purpose=data.get("purpose", ""),
                    device_ref=data.get("device_id"),
                    required_tags=data.get("required_tags"),
                    mode=data.get("mode", "next_turn"),
                    priority=data.get("priority", "normal"),
                    start_at=start_ts,
                    duration_sec=int(data.get("duration_sec", 300)),
                )
                self._send_json(res, HTTPStatus.OK if res["ok"] else HTTPStatus.CONFLICT)
                return

            if path == "/api/cancel":
                res = store.cancel_reservation(
                    reservation_id=int(data["reservation_id"]),
                    requester=data.get("requester"),
                )
                self._send_json(res)
                return

            if path == "/api/yield-check":
                res = store.check_yield(
                    device_ref=data["device_id"],
                    owner=data["owner"],
                    lookahead_sec=int(data.get("lookahead_sec", 300)),
                )
                self._send_json(res)
                return

            if path == "/api/messages":
                res = store.post_message(
                    sender=data["sender"],
                    body=data["body"],
                    device_ref=data.get("device_id", "global"),
                    recipient=data.get("recipient", "all"),
                    kind=data.get("kind", "chat"),
                )
                self._send_json(res)
                return

            if path == "/api/devices":
                dev = store.register_device(
                    serial=data["serial"],
                    device_id=data.get("device_id"),
                    label=data.get("label"),
                    kind=data.get("kind", "phone"),
                    tags=data.get("tags"),
                    notes=data.get("notes"),
                )
                self._send_json({"ok": True, "device": dev})
                return

            if path == "/api/sync-adb":
                existing = {d["serial"]: d for d in store.list_devices()}
                synced = []
                for item in list_adb_devices():
                    if item["adb_state"] != "device":
                        continue
                    serial = item["serial"]
                    prev = existing.get(serial)
                    health = probe_device_health(serial)
                    synced.append(
                        store.register_device(
                            serial=serial,
                            device_id=prev["id"] if prev else serial,
                            label=prev["label"] if prev else (item["model"] or serial),
                            kind=prev["kind"] if prev else ("emulator" if serial.startswith("emulator-") else "phone"),
                            health=health,
                        )
                    )
                self._send_json({"ok": True, "synced_count": len(synced), "devices": synced})
                return

            self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)

    return AgoraHandler


def serve_http(store: AgoraStore, host: str = "127.0.0.1", port: int = 7788) -> None:
    server = ThreadingHTTPServer((host, port), make_handler(store))
    print(f"phone-agora dashboard listening on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
