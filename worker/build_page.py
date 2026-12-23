#!/usr/bin/env python3
"""Build worker/public/index.html from wp_web.py PAGE for the Worker version."""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import wp_web  # noqa: E402

html = wp_web.PAGE

REPLACEMENTS = [
    (
        '<div class="hint">비워 두면 <code>local/credentials.json</code>의 토큰을 사용합니다.</div>',
        '<div class="hint">비워 두면 Worker에 설정한 <code>CF_API_TOKEN</code> 비밀 값을 사용합니다.</div>',
    ),
    (
        """async function loadSettings() {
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
}""",
        """async function loadSettings() {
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
  try {
    const local = JSON.parse(localStorage.getItem('wpCacheSettings') || '{}');
    if (local.token) $('token').value = local.token;
    if (local.zone) $('zone').value = local.zone;
    if (local.ttl) $('ttl').value = local.ttl;
    if (local.sitemap !== undefined) $('sitemap').value = local.sitemap;
    if (local.limit !== undefined && local.limit !== null && local.limit !== '') $('limit').value = local.limit;
    if (local.zone) addLog('브라우저에 저장된 설정을 불러왔습니다.');
  } catch (e) {}
}""",
    ),
    (
        """    const data = await res.json();
    addLog(data.ok ? '설정을 저장했습니다. (local/web_settings.json)' : '설정 저장 실패: ' + (data.error || '알 수 없는 오류'));""",
        """    const data = await res.json();
    if (data.local) {
      localStorage.setItem('wpCacheSettings', JSON.stringify(payload));
      addLog('브라우저에 설정을 저장했습니다. (Worker 모드)');
    } else {
      addLog(data.ok ? '설정을 저장했습니다. (local/web_settings.json)' : '설정 저장 실패: ' + (data.error || '알 수 없는 오류'));
    }""",
    ),
]

for old, new in REPLACEMENTS:
    if old not in html:
        raise SystemExit("pattern not found: " + old[:60])
    html = html.replace(old, new, 1)

out_path = os.path.join(HERE, "public", "index.html")
os.makedirs(os.path.dirname(out_path), exist_ok=True)
with open(out_path, "w", encoding="utf-8", newline="\n") as fh:
    fh.write(html)
print("wrote", out_path, len(html), "chars")
