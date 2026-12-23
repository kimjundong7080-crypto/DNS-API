// Cloudflare Worker version of wp_web.py (WordPress static cache web UI).

const CF_BASE = "https://api.cloudflare.com/client/v4";
const USER_AGENT = "wp-cache-warmer/1.0";
const DEFAULT_SITEMAP_PATH = "/wp-sitemap.xml";
const RULE_DESC = "wp-static-cache (WordPress)";
const RULE_PHASE = "http_request_cache_settings";
const BYPASS_PATHS = [
  "/wp-admin",
  "/wp-login.php",
  "/wp-json",
  "/wp-cron.php",
  "/xmlrpc.php",
  "/wc-api",
  "/cart",
  "/checkout",
  "/my-account",
  "/wp-sitemap.xml",
];
const BYPASS_COOKIES = [
  "wordpress_logged_in",
  "wordpress_sec",
  "wp-postpass",
  "comment_author",
  "woocommerce_items_in_cart",
  "woocommerce_cart_hash",
];
const SETTINGS = [
  ["cache_level", "aggressive"],
  ["browser_cache_ttl", null],
  ["development_mode", "off"],
];

function normalizeZone(value) {
  let zone = (value || "").trim().toLowerCase();
  for (const prefix of ["https://", "http://"]) {
    if (zone.startsWith(prefix)) zone = zone.slice(prefix.length);
  }
  zone = zone.split("/")[0].split("?")[0].split("#")[0];
  if (zone.endsWith(".")) zone = zone.slice(0, -1);
  return zone;
}

function jsonResponse(obj, status = 200) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
  });
}

async function cfApi(token, method, url, body) {
  const headers = { Authorization: "Bearer " + token, Accept: "application/json", "User-Agent": "dns-api/1.0" };
  const init = { method, headers };
  if (body !== undefined && body !== null) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  try {
    const res = await fetch(url, init);
    const text = await res.text();
    let payload = text;
    try {
      payload = text ? JSON.parse(text) : null;
    } catch (e) {}
    return [res.status, payload];
  } catch (exc) {
    return [0, String(exc)];
  }
}

async function resolveZone(token, zone) {
  if (/^[0-9a-f]{32}$/.test(zone)) return zone;
  const [code, payload] = await cfApi(
    token,
    "GET",
    CF_BASE + "/zones?name=" + encodeURIComponent(zone) + "&per_page=50"
  );
  if (code !== 200 || !payload || !Array.isArray(payload.result)) {
    throw new Error("cannot resolve zone " + zone + ": " + JSON.stringify(payload));
  }
  if (!payload.result.length) throw new Error("zone not found: " + zone);
  return payload.result[0].id;
}

function entrypointUrl(zoneId) {
  return CF_BASE + "/zones/" + zoneId + "/rulesets/phases/" + RULE_PHASE + "/entrypoint";
}

async function getSetting(token, zoneId, settingId) {
  const [code, payload] = await cfApi(token, "GET", CF_BASE + "/zones/" + zoneId + "/settings/" + settingId);
  if (code !== 200 || !payload) return null;
  const result = payload.result || {};
  return result.value === undefined ? null : result.value;
}

async function setSetting(token, zoneId, settingId, value) {
  const [code, payload] = await cfApi(
    token,
    "PATCH",
    CF_BASE + "/zones/" + zoneId + "/settings/" + settingId,
    { value }
  );
  return [code === 200 && payload && payload.success, code, payload];
}

function buildRule(ttl) {
  const parts = [];
  for (const path of BYPASS_PATHS) parts.push('not starts_with(http.request.uri.path, "' + path + '")');
  for (const cookie of BYPASS_COOKIES) parts.push('not http.cookie contains "' + cookie + '"');
  return {
    description: RULE_DESC,
    expression: parts.join(" and "),
    action: "set_cache_settings",
    enabled: true,
    action_parameters: {
      cache: true,
      edge_ttl: { mode: "override_origin", default: ttl },
      browser_ttl: { mode: "override_origin", default: ttl },
    },
  };
}

async function applyRule(token, zoneId, ttl) {
  const [code, payload] = await cfApi(token, "GET", entrypointUrl(zoneId));
  let rules = [];
  if (code === 404) {
    rules = [];
  } else if (code === 200 && payload) {
    rules = ((payload.result || {}).rules || []).slice();
  } else {
    return [false, code, payload];
  }
  const newRule = buildRule(ttl);
  let replaced = false;
  for (let i = 0; i < rules.length; i++) {
    if (rules[i].description === RULE_DESC) {
      if (rules[i].id) newRule.id = rules[i].id;
      rules[i] = newRule;
      replaced = true;
      break;
    }
  }
  if (!replaced) rules.push(newRule);
  const [code2, payload2] = await cfApi(token, "PUT", entrypointUrl(zoneId), { rules });
  return [code2 === 200 && payload2 && payload2.success, code2, payload2];
}

async function purge(token, zoneId, urls) {
  const body = urls && urls.length ? { files: urls } : { purge_everything: true };
  const [code, payload] = await cfApi(token, "POST", CF_BASE + "/zones/" + zoneId + "/purge_cache", body);
  return [code === 200 && payload && payload.success, code, payload];
}

async function fetchRaw(url, timeoutMs = 30000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(url, {
      headers: {
        "User-Agent": USER_AGENT,
        Accept: "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
      },
      redirect: "follow",
      signal: controller.signal,
    });
    const buf = await res.arrayBuffer();
    return { status: res.status, headers: res.headers, body: new Uint8Array(buf) };
  } finally {
    clearTimeout(timer);
  }
}

function decodeBody(bytes) {
  return new TextDecoder("utf-8").decode(bytes);
}

function defaultSitemapUrl(zone) {
  let base = (zone || "").trim().replace(/\/+$/, "");
  if (!base.startsWith("http://") && !base.startsWith("https://")) base = "https://" + base;
  return base + DEFAULT_SITEMAP_PATH;
}

function xmlLocs(text) {
  const out = [];
  const re = /<loc>\s*(?:<!\[CDATA\[)?([\s\S]*?)(?:\]\]>)?\s*<\/loc>/g;
  let m;
  while ((m = re.exec(text))) {
    const v = m[1].trim();
    if (v) out.push(v);
  }
  return out;
}

function looksLikeSitemapIndex(text) {
  return /<(?:[A-Za-z0-9_]+:)?sitemapindex[\s>]/.test(text);
}

function looksLikeUrlset(text) {
  return /<(?:[A-Za-z0-9_]+:)?urlset[\s>]/.test(text);
}

async function discoverSitemapUrl(zone) {
  const first = defaultSitemapUrl(zone);
  const base = first.slice(0, -DEFAULT_SITEMAP_PATH.length);
  const candidates = [first];
  let robots = { status: 0, body: new Uint8Array() };
  try {
    robots = await fetchRaw(base + "/robots.txt");
  } catch (e) {}
  if (robots.status === 200) {
    for (const line of decodeBody(robots.body).split(/\r?\n/)) {
      if (line.trim().toLowerCase().startsWith("sitemap:")) {
        const url = line.slice(line.indexOf(":") + 1).trim();
        if (url) candidates.push(url);
      }
    }
  }
  candidates.push(base + "/sitemap.xml", base + "/sitemap_index.xml");
  const seen = new Set();
  for (const url of candidates) {
    if (seen.has(url)) continue;
    seen.add(url);
    try {
      const res = await fetchRaw(url);
      if (res.status !== 200) continue;
      const text = decodeBody(res.body);
      if (looksLikeSitemapIndex(text) || looksLikeUrlset(text)) return url;
    } catch (e) {}
  }
  return first;
}

async function collectSitemapUrls(sitemap, limit, maxSitemaps = 50) {
  const pages = [];
  const maps = [];
  const seenMaps = new Set();
  const seenPages = new Set();
  const queue = [sitemap];
  while (queue.length && maps.length < maxSitemaps) {
    const current = queue.shift();
    if (seenMaps.has(current)) continue;
    seenMaps.add(current);
    let res;
    try {
      res = await fetchRaw(current);
    } catch (exc) {
      throw new Error("사이트맵을 읽을 수 없습니다 (" + current + "): " + exc);
    }
    if (res.status !== 200) {
      throw new Error("사이트맵을 읽을 수 없습니다 (" + res.status + "): " + current);
    }
    const text = decodeBody(res.body);
    if (!looksLikeSitemapIndex(text) && !looksLikeUrlset(text)) {
      throw new Error("사이트맵 XML 오류: " + current);
    }
    maps.push(current);
    const locs = xmlLocs(text);
    if (looksLikeSitemapIndex(text)) {
      queue.push(...locs);
    } else {
      for (const loc of locs) {
        if (seenPages.has(loc)) continue;
        seenPages.add(loc);
        pages.push(loc);
        if (limit && pages.length >= limit) return [pages, maps];
      }
    }
  }
  return [pages, maps];
}

async function warmPages(sitemap, limit, delayMs, onRow) {
  const [pages, maps] = await collectSitemapUrls(sitemap, limit);
  const results = [];
  for (let i = 0; i < pages.length; i++) {
    const url = pages[i];
    const row = { url };
    try {
      const res = await fetchRaw(url);
      row.status = res.status;
      row.size = res.body.byteLength;
      row.cf_cache_status = res.headers.get("cf-cache-status");
      row.ok = res.status >= 200 && res.status < 400;
    } catch (exc) {
      row.status = null;
      row.ok = false;
      row.error = String(exc);
    }
    results.push(row);
    if (onRow) onRow(i + 1, pages.length, row);
    if (delayMs > 0 && i < pages.length - 1) {
      await new Promise((resolve) => setTimeout(resolve, delayMs));
    }
  }
  return { maps, results };
}

async function handleStatus(token, zone) {
  const logs = [];
  const zoneId = await resolveZone(token, zone);
  logs.push("zone id: " + zoneId);
  let failed = false;
  for (const [settingId] of SETTINGS) {
    const value = await getSetting(token, zoneId, settingId);
    logs.push(settingId + " = " + value);
    if (value === null) failed = true;
  }
  const [code, payload] = await cfApi(token, "GET", entrypointUrl(zoneId));
  let found = null;
  if (code === 200 && payload) {
    for (const rule of (((payload.result || {}).rules) || [])) {
      if (rule.description === RULE_DESC) {
        found = rule;
        break;
      }
    }
  }
  if (!found) {
    logs.push("WordPress 캐시 규칙: 없음");
  } else {
    const params = found.action_parameters || {};
    logs.push(
      "WordPress 캐시 규칙: 있음 (enabled=" + found.enabled + ", cache=" + params.cache +
      ", edge_ttl=" + JSON.stringify(params.edge_ttl) + ", browser_ttl=" + JSON.stringify(params.browser_ttl) + ")"
    );
  }
  return [!failed, logs];
}

async function handleSetup(token, zone, ttl) {
  const logs = [];
  const zoneId = await resolveZone(token, zone);
  for (const [settingId, baseValue] of SETTINGS) {
    const value = settingId === "browser_cache_ttl" ? ttl : baseValue;
    const [ok, code, payload] = await setSetting(token, zoneId, settingId, value);
    logs.push(settingId + " -> " + value + " : " + (ok ? "성공" : "실패 (" + code + ")"));
    if (!ok) {
      logs.push(JSON.stringify(payload));
      return [false, logs];
    }
  }
  const [ruleOk, ruleCode, rulePayload] = await applyRule(token, zoneId, ttl);
  logs.push("캐시 규칙 적용 : " + (ruleOk ? "성공" : "실패 (" + ruleCode + ")"));
  if (!ruleOk) {
    logs.push(JSON.stringify(rulePayload));
    return [false, logs];
  }
  const [purgeOk, purgeCode, purgePayload] = await purge(token, zoneId, null);
  logs.push("전체 캐시 비우기 : " + (purgeOk ? "성공" : "실패 (" + purgeCode + ")"));
  if (!purgeOk) logs.push(JSON.stringify(purgePayload));
  return [purgeOk, logs];
}

async function handlePurge(token, zone, urls) {
  const logs = [];
  const zoneId = await resolveZone(token, zone);
  const [ok, code, payload] = await purge(token, zoneId, urls && urls.length ? urls : null);
  const label = urls && urls.length ? "URL " + urls.length + "개 비우기" : "전체 캐시 비우기";
  logs.push(label + " : " + (ok ? "성공" : "실패 (" + code + ")"));
  if (!ok) logs.push(JSON.stringify(payload));
  return [ok, logs];
}

async function handleSitemap(zone, sitemap, limit) {
  const logs = [];
  sitemap = sitemap || (await discoverSitemapUrl(zone));
  logs.push("사이트맵: " + sitemap);
  const [urls, maps] = await collectSitemapUrls(sitemap, limit);
  for (const item of maps) logs.push("사이트맵 파일: " + item);
  logs.push("페이지 수: " + urls.length);
  urls.forEach((url, i) => logs.push("[" + (i + 1) + "] " + url));
  return [true, logs, urls];
}

async function handleWarm(zone, sitemap, limit) {
  const logs = [];
  sitemap = sitemap || (await discoverSitemapUrl(zone));
  logs.push("사이트맵: " + sitemap);
  const onRow = (index, total, row) => {
    const cache = row.cf_cache_status || "-";
    let text = "[" + index + "/" + total + "] " + row.status + " " + cache + " " + row.url;
    if (!row.ok) text += " (실패: " + (row.error !== undefined ? row.error : row.status) + ")";
    logs.push(text);
  };
  const { maps, results } = await warmPages(sitemap, limit, 300, onRow);
  for (const item of maps) logs.push("사이트맵 파일: " + item);
  const count = (name) => results.filter((r) => ((r.cf_cache_status || "").toUpperCase() === name)).length;
  const failed = results.filter((r) => !r.ok).length;
  logs.push(
    "완료: " + results.length + "개 요청, HIT " + count("HIT") + ", MISS " + count("MISS") + ", 실패 " + failed
  );
  return [failed === 0, logs, results];
}

async function handleApi(request, env, url) {
  const action = url.pathname.slice("/api/".length);
  if (request.method === "GET" && action === "settings") {
    return jsonResponse({});
  }
  if (request.method === "GET" && action === "warm_state") {
    return new Response(null, { status: 204 });
  }
  if (request.method !== "POST") return jsonResponse({ ok: false, logs: [], error: "not found" }, 404);

  let data;
  try {
    const text = await request.text();
    data = text ? JSON.parse(text) : {};
  } catch (e) {
    return jsonResponse({ ok: false, logs: [], error: "잘못된 요청" }, 400);
  }

  const token = (data.token || "").trim() || (env.CF_API_TOKEN || "").trim();
  const zone = normalizeZone(data.zone);
  const urls = Array.isArray(data.urls) ? data.urls : [];
  const sitemap = (data.sitemap || "").trim();
  const ttl = parseInt(data.ttl, 10) || 0;
  const limit = Math.max(0, parseInt(data.limit, 10) || 0);

  if (action === "save_settings") {
    // Worker has no local file; the page saves settings in browser localStorage.
    return jsonResponse({ ok: true, logs: [], local: true });
  }

  try {
    if (action === "sitemap" || action === "warm") {
      if (!zone && !sitemap) {
        return jsonResponse({ ok: false, logs: [], error: "도메인(zone) 또는 사이트맵 주소가 필요합니다." });
      }
      let ok, logs, pages;
      if (action === "sitemap") {
        [ok, logs, pages] = await handleSitemap(zone, sitemap, limit);
      } else {
        [ok, logs, pages] = await handleWarm(zone, sitemap, limit);
      }
      return jsonResponse({ ok, logs, pages });
    }

    if (!token) return jsonResponse({ ok: false, logs: [], error: "Cloudflare API 토큰이 없습니다." });
    if (!zone) return jsonResponse({ ok: false, logs: [], error: "도메인(zone)이 없습니다." });
    if (action === "setup" && !(ttl >= 60 && ttl <= 86400)) {
      return jsonResponse({ ok: false, logs: [], error: "TTL은 60~86400 사이여야 합니다." });
    }

    let ok, logs;
    if (action === "status") {
      [ok, logs] = await handleStatus(token, zone);
    } else if (action === "setup") {
      [ok, logs] = await handleSetup(token, zone, ttl);
    } else if (action === "purge_all") {
      [ok, logs] = await handlePurge(token, zone, []);
    } else if (action === "purge_urls") {
      if (!urls.length) [ok, logs] = [false, ["비울 URL을 입력하세요."]];
      else [ok, logs] = await handlePurge(token, zone, urls);
    } else {
      [ok, logs] = [false, ["알 수 없는 동작: " + action]];
    }
    return jsonResponse({ ok, logs });
  } catch (exc) {
    return jsonResponse({ ok: false, logs: ["오류: " + (exc && exc.message ? exc.message : String(exc))] });
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname.startsWith("/api/")) {
      return handleApi(request, env, url);
    }
    return env.ASSETS.fetch(request);
  },
};
