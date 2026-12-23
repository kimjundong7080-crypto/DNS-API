#!/usr/bin/env python3
"""Local web UI for wp_cache.py (stdlib only)."""

import argparse
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import dns_api
import wp_cache

HOST = "127.0.0.1"
DEFAULT_PORT = 8123
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ASSETS_DIR = os.path.join(BASE_DIR, "assets")
SETTINGS_PATH = os.path.join(BASE_DIR, "local", "web_settings.json")
CREDENTIALS_PATH = os.path.join(BASE_DIR, "local", "credentials.json")
SETTINGS_KEYS = ("token", "zone", "ttl", "sitemap", "limit")
STATIC_FILES = {
    "/favicon.ico": ("icon.ico", "image/x-icon"),
    "/favicon-32.png": ("favicon-32.png", "image/png"),
    "/favicon-16.png": ("favicon-16.png", "image/png"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    "/icon.png": ("icon.png", "image/png"),
}
_LOCK = threading.Lock()
_WARM_LOCK = threading.Lock()
_WARM_STATE = {"running": False, "done": False, "total": 0, "sitemap": "", "results": [], "error": None}


def normalize_zone(value):
    zone = (value or "").strip().lower()
    for prefix in ("https://", "http://"):
        if zone.startswith(prefix):
            zone = zone[len(prefix):]
    zone = zone.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if zone.endswith("."):
        zone = zone[:-1]
    return zone


def default_token():
    token = os.environ.get("CF_API_TOKEN", "").strip()
    if token:
        return token
    try:
        with open(CREDENTIALS_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return ((data.get("cloudflare") or {}).get("api_token") or "").strip()
    except (OSError, ValueError, AttributeError):
        return ""


def load_settings():
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out = {k: data.get(k) for k in SETTINGS_KEYS if k in data}
    if "zone" in out:
        out["zone"] = normalize_zone(out["zone"])
    return out


def save_settings(data):
    clean = {k: data.get(k) for k in SETTINGS_KEYS if k in data}
    if "zone" in clean:
        clean["zone"] = normalize_zone(clean["zone"])
    folder = os.path.dirname(SETTINGS_PATH)
    os.makedirs(folder, exist_ok=True)
    tmp = SETTINGS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(clean, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, SETTINGS_PATH)
    return clean


def _status(token, zone, ttl):
    logs = []
    os.environ["CF_API_TOKEN"] = token
    zone_id = dns_api.resolve_zone(zone)
    logs.append("zone id: " + zone_id)
    failed = False
    for setting_id, _ in wp_cache.SETTINGS:
        value = wp_cache.get_setting(zone_id, setting_id)
        logs.append("%s = %s" % (setting_id, value))
        if value is None:
            failed = True
    code, payload = dns_api.api("GET", wp_cache.entrypoint_url(zone_id), dns_api.cf_token())
    found = None
    if code == 200 and isinstance(payload, dict):
        for rule in (payload.get("result") or {}).get("rules") or []:
            if rule.get("description") == wp_cache.RULE_DESC:
                found = rule
                break
    if not found:
        logs.append("WordPress 캐시 규칙: 없음")
    else:
        params = found.get("action_parameters") or {}
        logs.append(
            "WordPress 캐시 규칙: 있음 (enabled=%s, cache=%s, edge_ttl=%s, browser_ttl=%s)"
            % (
                found.get("enabled"),
                params.get("cache"),
                params.get("edge_ttl"),
                params.get("browser_ttl"),
            )
        )
    return (not failed), logs


def _setup(token, zone, ttl):
    logs = []
    os.environ["CF_API_TOKEN"] = token
    zone_id = dns_api.resolve_zone(zone)
    for setting_id, value in wp_cache.SETTINGS:
        if setting_id == "browser_cache_ttl":
            value = ttl
        ok, code, payload = wp_cache.set_setting(zone_id, setting_id, value)
        logs.append("%s -> %s : %s" % (setting_id, value, "성공" if ok else "실패 (%s)" % code))
        if not ok:
            logs.append(str(payload))
            return False, logs
    ok, code, payload = wp_cache.apply_rule(zone_id, ttl)
    logs.append("캐시 규칙 적용 : %s" % ("성공" if ok else "실패 (%s)" % code))
    if not ok:
        logs.append(str(payload))
        return False, logs
    ok, code, payload = wp_cache.purge(zone_id)
    logs.append("전체 캐시 비우기 : %s" % ("성공" if ok else "실패 (%s)" % code))
    if not ok:
        logs.append(str(payload))
    return ok, logs


def _purge(token, zone, urls):
    logs = []
    os.environ["CF_API_TOKEN"] = token
    zone_id = dns_api.resolve_zone(zone)
    ok, code, payload = wp_cache.purge(zone_id, urls or None)
    label = ("URL %d개 비우기" % len(urls)) if urls else "전체 캐시 비우기"
    logs.append("%s : %s" % (label, "성공" if ok else "실패 (%s)" % code))
    if not ok:
        logs.append(str(payload))
    return ok, logs


def _set_warm_state(**fields):
    with _WARM_LOCK:
        _WARM_STATE.update(fields)


def _warm(zone, sitemap, limit):
    logs = []
    sitemap = sitemap or wp_cache.discover_sitemap_url(zone)
    logs.append("사이트맵: " + sitemap)
    _set_warm_state(running=True, done=False, total=0, sitemap=sitemap, results=[], error=None)

    def progress(index, total, row):
        with _WARM_LOCK:
            _WARM_STATE["total"] = total
            _WARM_STATE["results"].append(row)
        status = row.get("status")
        cache = row.get("cf_cache_status") or "-"
        text = "[%d/%d] %s %s %s" % (index, total, status, cache, row["url"])
        if not row.get("ok"):
            text += " (실패: %s)" % row.get("error", status)
        logs.append(text)

    try:
        maps, results = wp_cache.warm(sitemap, limit, delay=0.3, log=progress)
    except Exception as exc:
        _set_warm_state(running=False, done=True, error=str(exc))
        raise
    for item in maps:
        logs.append("사이트맵 파일: " + item)

    def count(name):
        return sum(1 for r in results if (r.get("cf_cache_status") or "").upper() == name)

    failed = sum(1 for r in results if not r.get("ok"))
    logs.append(
        "완료: %d개 요청, HIT %d, MISS %d, 실패 %d"
        % (len(results), count("HIT"), count("MISS"), failed)
    )
    _set_warm_state(running=False, done=True, total=len(results))
    return failed == 0, logs, results


def _read_sitemap(zone, sitemap, limit):
    logs = []
    sitemap = sitemap or wp_cache.discover_sitemap_url(zone)
    logs.append("사이트맵: " + sitemap)
    urls, maps = wp_cache.collect_sitemap_urls(sitemap, limit)
    for item in maps:
        logs.append("사이트맵 파일: " + item)
    logs.append("페이지 수: %d" % len(urls))
    for index, url in enumerate(urls, 1):
        logs.append("[%d] %s" % (index, url))
    return True, logs, urls


PAGE = r"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WordPress 정적 캐시 (Cloudflare)</title>
<link rel="icon" href="/favicon.ico" sizes="any">
<link rel="icon" type="image/png" sizes="32x32" href="/favicon-32.png">
<link rel="icon" type="image/png" sizes="16x16" href="/favicon-16.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>
  * { box-sizing: border-box; }
  body { margin: 0; font-family: "Segoe UI", "Malgun Gothic", sans-serif; background: #f4f6fb; color: #1c2430; }
  .wrap { max-width: 820px; margin: 0 auto; padding: 24px 16px 40px; }
  .head { display: flex; align-items: center; gap: 12px; margin-bottom: 4px; }
  .logo { width: 44px; height: 44px; border-radius: 10px; display: block; }
  h1 { font-size: 22px; margin: 0; }
  .sub { color: #667085; font-size: 13px; margin-bottom: 20px; }
  .card { background: #fff; border: 1px solid #e3e8f0; border-radius: 12px; padding: 16px; margin-bottom: 16px; box-shadow: 0 1px 2px rgba(16,24,40,.04); }
  label { display: block; font-size: 13px; font-weight: 600; margin: 0 0 6px; }
  input[type=text], input[type=password], input[type=number], textarea {
    width: 100%; padding: 9px 11px; border: 1px solid #cfd8e3; border-radius: 8px; font-size: 14px; background: #fff; outline: none;
  }
  input:focus, textarea:focus { border-color: #f38020; box-shadow: 0 0 0 3px rgba(243,128,32,.15); }
  .row { display: grid; grid-template-columns: 1fr 160px; gap: 12px; }
  .field { margin-bottom: 12px; }
  .inline { display: flex; align-items: center; gap: 6px; font-size: 13px; font-weight: 400; margin-top: 6px; }
  .btns { display: flex; flex-wrap: wrap; gap: 8px; }
  button { border: 0; border-radius: 8px; padding: 10px 14px; font-size: 14px; font-weight: 600; cursor: pointer; }
  button:disabled { opacity: .5; cursor: default; }
  .primary { background: #f38020; color: #fff; }
  .primary:hover:not(:disabled) { background: #dd6f14; }
  .secondary { background: #eef2f7; color: #1c2430; }
  .secondary:hover:not(:disabled) { background: #e1e8f0; }
  .danger { background: #fdecec; color: #b42318; }
  .danger:hover:not(:disabled) { background: #fbd9d9; }
  .status { margin-left: auto; font-size: 13px; color: #667085; align-self: center; }
  .calm { display: flex; align-items: baseline; gap: 10px; margin-bottom: 10px; flex-wrap: wrap; }
  .calm label { margin: 0; }
  .summary { font-size: 13px; color: #475467; }
  .bar { display: flex; height: 10px; border-radius: 6px; overflow: hidden; background: #eef2f7; margin-bottom: 12px; }
  .bar span { display: block; height: 100%; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(170px, 1fr)); gap: 8px; max-height: 360px; overflow: auto; }
  .tile { border: 1px solid #e3e8f0; border-left: 4px solid #cfd8e3; border-radius: 8px; padding: 8px 10px; background: #fafbfd; font-size: 12px; min-width: 0; }
  .tile .path { font-weight: 600; font-size: 12.5px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .tile .meta { margin-top: 4px; display: flex; align-items: center; gap: 6px; color: #667085; }
  .badge { font-size: 11px; font-weight: 700; padding: 1px 6px; border-radius: 5px; background: #eef2f7; color: #475467; }
  .tile.hit { border-left-color: #12b76a; background: #f0fdf4; } .tile.hit .badge { background: #d1fadf; color: #05603a; }
  .tile.miss { border-left-color: #f79009; background: #fffaeb; } .tile.miss .badge { background: #fef0c7; color: #93370d; }
  .tile.other { border-left-color: #2e90fa; background: #eff8ff; } .tile.other .badge { background: #d1e9ff; color: #175cd3; }
  .tile.fail { border-left-color: #f04438; background: #fef3f2; } .tile.fail .badge { background: #fee4e2; color: #b42318; }
  .legend { display: flex; flex-wrap: wrap; gap: 12px; font-size: 12px; color: #667085; margin-top: 10px; }
  .dot { display: inline-block; width: 10px; height: 10px; border-radius: 3px; margin-right: 4px; vertical-align: -1px; }
  #log { background: #101828; color: #d0d5dd; border-radius: 10px; padding: 14px; font: 12.5px/1.6 Consolas, monospace; height: 300px; overflow: auto; white-space: pre-wrap; word-break: break-all; }
  .hint { font-size: 12px; color: #667085; margin-top: 6px; }
</style>
</head>
<body>
<div class="wrap">
  <div class="head">
    <img class="logo" src="/icon.png" alt="">
    <h1>WordPress 정적 캐시</h1>
  </div>
  <div class="sub">Cloudflare 캐시 설정을 확인하고 적용합니다.</div>

  <div class="card">
    <div class="field">
      <label for="token">Cloudflare API 토큰</label>
      <input id="token" type="password" autocomplete="off" placeholder="토큰을 입력하거나 비워 두면 CF_API_TOKEN 환경 변수를 사용합니다">
      <div class="hint">비워 두면 <code>local/credentials.json</code>의 토큰을 사용합니다.</div>
      <label class="inline"><input id="showToken" type="checkbox"> 토큰 표시</label>
    </div>
    <div class="row">
      <div class="field">
        <label for="zone">도메인 (zone)</label>
        <input id="zone" type="text" placeholder="example.com">
      </div>
      <div class="field">
        <label for="ttl">캐시 TTL (초)</label>
        <input id="ttl" type="number" min="60" max="86400" step="60" value="3600">
      </div>
    </div>
    <div class="btns">
      <button class="secondary" onclick="run('status')">상태 확인</button>
      <button class="primary" onclick="run('setup')">정적 캐시 적용</button>
      <button class="danger" onclick="run('purge_all')">전체 캐시 비우기</button>
      <button class="secondary" onclick="saveSettings()">설정 저장</button>
      <span class="status" id="status">대기</span>
    </div>
  </div>

  <div class="card">
    <div class="field">
      <label for="urls">URL 캐시 비우기 (한 줄에 하나씩)</label>
      <textarea id="urls" rows="4" placeholder="https://example.com/글-주소/"></textarea>
      <div class="hint">비울 URL만 입력합니다. 비워 두면 전체 캐시를 비웁니다.</div>
    </div>
    <div class="btns">
      <button class="danger" onclick="run('purge_urls')">URL 캐시 비우기</button>
    </div>
  </div>

  <div class="card">
    <div class="field">
      <label for="sitemap">사이트맵 캐싱</label>
      <input id="sitemap" type="text" placeholder="비우면 자동 찾기 (wp-sitemap.xml, robots.txt, sitemap.xml)">
      <div class="hint">사이트맵 주소를 읽어 페이지 목록을 보여 줍니다. “사이트맵 읽고 캐싱”은 그 페이지를 차례로 방문해 Cloudflare 캐시에 넣습니다. 토큰은 필요 없습니다.</div>
    </div>
    <div class="row">
      <div class="field">
        <label for="limit">최대 페이지 수</label>
        <input id="limit" type="number" min="0" step="10" value="0" placeholder="0 = 전체">
      </div>
      <div class="field"></div>
    </div>
    <div class="btns">
      <button class="secondary" onclick="run('sitemap')">사이트맵 읽기</button>
      <button class="primary" onclick="run('warm')">사이트맵 읽고 캐싱</button>
    </div>
  </div>

  <div class="card">
    <div class="calm">
      <label>캐시 상태</label>
      <span class="summary" id="cacheSummary">아직 확인한 페이지가 없습니다.</span>
    </div>
    <div class="bar" id="cacheBar"></div>
    <div class="grid" id="cacheGrid"></div>
    <div class="legend">
      <span><i class="dot" style="background:#12b76a"></i>HIT (캐시에서 응답)</span>
      <span><i class="dot" style="background:#f79009"></i>MISS (캐시에 저장)</span>
      <span><i class="dot" style="background:#2e90fa"></i>기타 (BYPASS 등)</span>
      <span><i class="dot" style="background:#98a2b3"></i>캐시 헤더 없음</span>
      <span><i class="dot" style="background:#f04438"></i>실패</span>
    </div>
    <div class="hint">용량은 각 페이지 응답의 실제 크기(압축 전 본문 바이트)입니다. “캐시됨”은 Cloudflare가 캐시한 응답(HIT/MISS 등)의 합계입니다.</div>
  </div>

  <div id="log">준비됨.</div>
</div>
<script>
const $ = id => document.getElementById(id);
const logEl = $('log');
const statusEl = $('status');
const buttons = [...document.querySelectorAll('button')];
const cacheGrid = $('cacheGrid'), cacheBar = $('cacheBar'), cacheSummary = $('cacheSummary');
let logCount = 0;
let pollTimer = null;

$('showToken').addEventListener('change', e => {
  $('token').type = e.target.checked ? 'text' : 'password';
});

function addLog(text) {
  if (logCount++ === 0) logEl.textContent = '';
  logEl.textContent += (logEl.textContent ? '\n' : '') + text;
  logEl.scrollTop = logEl.scrollHeight;
}

async function loadSettings() {
  try {
    const res = await fetch('/api/settings');
    const data = await res.json();
    if (data.token) $('token').value = data.token;
    if (data.zone) $('zone').value = data.zone;
    if (data.ttl) $('ttl').value = data.ttl;
    if (data.sitemap) $('sitemap').value = data.sitemap;
    if (data.limit !== undefined && data.limit !== null) $('limit').value = data.limit;
    if (data.zone) addLog('저장된 설정을 불러왔습니다.');
  } catch (e) {
    addLog('설정 불러오기 실패: ' + e.message);
  }
}

async function saveSettings() {
  const payload = {
    token: $('token').value.trim(),
    zone: $('zone').value.trim(),
    ttl: parseInt($('ttl').value, 10) || 3600,
    sitemap: $('sitemap').value.trim(),
    limit: parseInt($('limit').value, 10) || 0
  };
  try {
    const res = await fetch('/api/save_settings', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload)
    });
    const data = await res.json();
    addLog(data.ok ? '설정을 저장했습니다. (local/web_settings.json)' : '설정 저장 실패: ' + (data.error || '알 수 없는 오류'));
  } catch (e) {
    addLog('설정 저장 실패: ' + e.message);
  }
}

function cacheKey(row) {
  if (row.ok === false) return 'fail';
  const s = (row.cf_cache_status || '').toUpperCase();
  if (s === 'HIT') return 'hit';
  if (s === 'MISS') return 'miss';
  if (s) return 'other';
  return 'none';
}

function formatSize(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
  return (n / 1024 / 1024).toFixed(2) + ' MB';
}

function shortPath(url) {
  try { const u = new URL(url); return decodeURIComponent(u.pathname + u.search) || '/'; } catch (e) { return url; }
}

function cacheLabel(key, row) {
  if (key === 'pending') return '확인 전';
  if (key === 'fail') return '실패';
  if (key === 'none') return '헤더 없음';
  return (row.cf_cache_status || '').toUpperCase();
}

function renderCache(pages, live) {
  pages = pages || [];
  cacheGrid.innerHTML = '';
  cacheBar.innerHTML = '';
  if (!pages.length) { cacheSummary.textContent = '아직 확인한 페이지가 없습니다.'; return; }
  const counts = {hit: 0, miss: 0, other: 0, none: 0, fail: 0, pending: 0};
  const frag = document.createDocumentFragment();
  pages.forEach(row => {
    const key = row.checked === false ? 'pending' : cacheKey(row);
    counts[key]++;
    const el = document.createElement('div');
    el.className = 'tile ' + (key === 'pending' ? '' : key);
    el.title = row.url + (row.error ? ' (' + row.error + ')' : '');
    const path = document.createElement('div');
    path.className = 'path';
    path.textContent = shortPath(row.url);
    const meta = document.createElement('div');
    meta.className = 'meta';
    const badge = document.createElement('span');
    badge.className = 'badge';
    badge.textContent = cacheLabel(key, row);
    meta.appendChild(badge);
    if (row.status) { const st = document.createElement('span'); st.textContent = row.status; meta.appendChild(st); }
    if (row.size !== undefined && row.size !== null) { const sz = document.createElement('span'); sz.textContent = formatSize(row.size); meta.appendChild(sz); }
    el.append(path, meta);
    frag.appendChild(el);
  });
  cacheGrid.appendChild(frag);
  const total = pages.length;
  [['hit', '#12b76a'], ['miss', '#f79009'], ['other', '#2e90fa'], ['fail', '#f04438']].forEach(([k, c]) => {
    if (!counts[k]) return;
    const seg = document.createElement('span');
    seg.style.width = (counts[k] / total * 100) + '%';
    seg.style.background = c;
    seg.title = k + ' ' + counts[k];
    cacheBar.appendChild(seg);
  });
  const parts = [['hit', 'HIT'], ['miss', 'MISS'], ['other', '기타'], ['none', '헤더 없음'], ['fail', '실패'], ['pending', '확인 전']]
    .filter(([k]) => counts[k])
    .map(([k, name]) => name + ' ' + counts[k]);
  let totalSize = 0, cachedSize = 0, sized = 0;
  pages.forEach(row => {
    if (typeof row.size === 'number') {
      sized++;
      totalSize += row.size;
      const s = (row.cf_cache_status || '').toUpperCase();
      if (row.ok !== false && s && s !== 'BYPASS' && s !== 'DYNAMIC') cachedSize += row.size;
    }
  });
  let text = (live ? '진행 중 · ' : '') + '전체 ' + total + '개 · ' + parts.join(' · ');
  if (sized) text += ' · 응답 ' + formatSize(totalSize) + ' · 캐시됨(HIT/MISS) ' + formatSize(cachedSize);
  cacheSummary.textContent = text;
}

function stopPolling() { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } }

function startPolling() {
  stopPolling();
  pollTimer = setInterval(async () => {
    try {
      const res = await fetch('/api/warm_state');
      const state = await res.json();
      renderCache(state.results, state.running);
    } catch (e) {}
  }, 500);
}

function busy(flag) {
  buttons.forEach(b => b.disabled = flag);
  statusEl.textContent = flag ? '처리 중...' : '대기';
}

async function run(action) {
  const token = $('token').value.trim();
  const zone = $('zone').value.trim();
  if (!zone) { alert('도메인(zone)을 입력하세요.'); return; }
  let ttl = parseInt($('ttl').value, 10);
  const urls = $('urls').value.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
  const sitemap = $('sitemap').value.trim();
  const limit = parseInt($('limit').value, 10) || 0;

  if (action === 'setup') {
    if (!(ttl >= 60 && ttl <= 86400)) { alert('TTL은 60~86400 사이의 초 값이어야 합니다.'); return; }
    if (!confirm('다음 설정을 적용합니다.\n\n- cache_level = aggressive\n- browser_cache_ttl = ' + ttl + '\n- development_mode = off\n- WordPress 캐시 규칙 생성/수정\n- 전체 캐시 비우기\n\n계속할까요?')) return;
  }
  if (action === 'purge_all') {
    if (!confirm('도메인 ' + zone + '의 전체 캐시를 비웁니다. 계속할까요?')) return;
  }

  addLog('── ' + {status:'상태 확인', setup:'정적 캐시 적용', purge_all:'전체 캐시 비우기', purge_urls:'URL 캐시 비우기', sitemap:'사이트맵 읽기', warm:'사이트맵 캐싱'}[action]);
  busy(true);
  if (action === 'warm') { renderCache([], true); cacheSummary.textContent = '진행 중...'; startPolling(); }
  try {
    const res = await fetch('/api/' + action, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({token, zone, ttl, urls, sitemap, limit})
    });
    const data = await res.json();
    (data.logs || []).forEach(addLog);
    if (action === 'warm') {
      stopPolling();
      renderCache(data.pages || [], false);
    } else if (action === 'sitemap') {
      renderCache((data.pages || []).map(u => ({url: u, checked: false})), false);
    }
    if (!data.ok) addLog('오류: ' + (data.error || (data.logs || []).slice(-1)[0] || '실패'));
  } catch (e) {
    stopPolling();
    addLog('오류: ' + e.message);
  }
  busy(false);
}

loadSettings();
fetch('/api/warm_state').then(r => r.json()).then(state => {
  if (state.running) { startPolling(); busy(true); }
  if ((state.results || []).length) renderCache(state.results, state.running);
}).catch(() => {});
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print("%s %s" % (self.address_string(), fmt % args), flush=True)

    def _send(self, code, body, content_type):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html")
            return
        if self.path == "/api/settings":
            self._send(200, json.dumps(load_settings(), ensure_ascii=False), "application/json")
            return
        if self.path == "/api/warm_state":
            with _WARM_LOCK:
                state = dict(_WARM_STATE)
                state["results"] = list(state["results"])
            self._send(200, json.dumps(state, ensure_ascii=False), "application/json")
            return
        if self.path in STATIC_FILES:
            name, content_type = STATIC_FILES[self.path]
            path = os.path.join(ASSETS_DIR, name)
            if os.path.exists(path):
                with open(path, "rb") as fh:
                    self._send(200, fh.read(), content_type)
                return
        self._send(404, "not found", "text/plain")

    def do_POST(self):
        if not self.path.startswith("/api/"):
            self._send(404, "not found", "text/plain")
            return
        action = self.path[len("/api/"):]
        try:
            length = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._send(400, json.dumps({"ok": False, "logs": [], "error": "잘못된 요청"}), "application/json")
            return

        token = (data.get("token") or "").strip() or default_token()
        zone = normalize_zone(data.get("zone"))
        urls = data.get("urls") or []
        sitemap = (data.get("sitemap") or "").strip()
        try:
            ttl = int(data.get("ttl") or 0)
        except (TypeError, ValueError):
            ttl = 0
        try:
            limit = int(data.get("limit") or 0)
        except (TypeError, ValueError):
            limit = 0

        if action == "save_settings":
            try:
                saved = save_settings({"token": (data.get("token") or "").strip(), "zone": zone, "ttl": ttl or 3600, "sitemap": sitemap, "limit": max(0, limit)})
            except OSError as exc:
                self._send(200, json.dumps({"ok": False, "logs": [], "error": "저장 실패: " + str(exc)}, ensure_ascii=False), "application/json")
                return
            self._send(200, json.dumps({"ok": True, "logs": [], "saved": sorted(saved)}, ensure_ascii=False), "application/json")
            return

        if action in ("sitemap", "warm"):
            if not zone and not sitemap:
                self._send(200, json.dumps({"ok": False, "logs": [], "error": "도메인(zone) 또는 사이트맵 주소가 필요합니다."}), "application/json")
                return
            pages = []
            try:
                if action == "sitemap":
                    ok, logs, pages = _read_sitemap(zone, sitemap, max(0, limit))
                else:
                    ok, logs, pages = _warm(zone, sitemap, max(0, limit))
            except Exception as exc:
                ok, logs = False, ["오류: " + str(exc)]
            self._send(200, json.dumps({"ok": ok, "logs": logs, "pages": pages}, ensure_ascii=False), "application/json")
            return

        if not token:
            self._send(200, json.dumps({"ok": False, "logs": [], "error": "Cloudflare API 토큰이 없습니다."}), "application/json")
            return
        if not zone:
            self._send(200, json.dumps({"ok": False, "logs": [], "error": "도메인(zone)이 없습니다."}), "application/json")
            return
        if action == "setup" and not 60 <= ttl <= 86400:
            self._send(200, json.dumps({"ok": False, "logs": [], "error": "TTL은 60~86400 사이여야 합니다."}), "application/json")
            return

        with _LOCK:
            try:
                if action == "status":
                    if not token:
                        ok, logs = False, ["토큰이 없습니다."]
                    else:
                        ok, logs = _status(token, zone, ttl)
                elif action == "setup":
                    ok, logs = _setup(token, zone, ttl)
                elif action == "purge_all":
                    ok, logs = _purge(token, zone, [])
                elif action == "purge_urls":
                    if not urls:
                        ok, logs = False, ["비울 URL을 입력하세요."]
                    else:
                        ok, logs = _purge(token, zone, urls)
                else:
                    ok, logs = False, ["알 수 없는 동작: " + action]
            except Exception as exc:
                ok, logs = False, ["오류: " + str(exc)]

        self._send(200, json.dumps({"ok": ok, "logs": logs}, ensure_ascii=False), "application/json")


def main():
    parser = argparse.ArgumentParser(description="Local web UI for wp_cache.py")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    server = ThreadingHTTPServer((HOST, args.port), Handler)
    print("Serving on http://%s:%d" % (HOST, args.port), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
