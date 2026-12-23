#!/usr/bin/env python3
"""WordPress static caching on Cloudflare (stdlib only, reuses dns_api)."""

import argparse
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

import dns_api

USER_AGENT = "wp-cache-warmer/1.0"
DEFAULT_SITEMAP_PATH = "/wp-sitemap.xml"

RULE_DESC = "wp-static-cache (WordPress)"
RULE_PHASE = "http_request_cache_settings"

# Never cache these paths (login, admin, API, shop cart and account).
BYPASS_PATHS = (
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
)
# Never cache requests that carry these cookies (logged-in users, comments, shop cart).
BYPASS_COOKIES = (
    "wordpress_logged_in",
    "wordpress_sec",
    "wp-postpass",
    "comment_author",
    "woocommerce_items_in_cart",
    "woocommerce_cart_hash",
)

# Cloudflare values that must be set for static page caching.
SETTINGS = (
    ("cache_level", "aggressive"),
    ("browser_cache_ttl", None),  # filled from --ttl
    ("development_mode", "off"),
)


def build_expression():
    parts = []
    for path in BYPASS_PATHS:
        parts.append('not starts_with(http.request.uri.path, "%s")' % path)
    for cookie in BYPASS_COOKIES:
        parts.append('not http.cookie contains "%s"' % cookie)
    return " and ".join(parts)


def build_rule(ttl):
    return {
        "description": RULE_DESC,
        "expression": build_expression(),
        "action": "set_cache_settings",
        "enabled": True,
        "action_parameters": {
            "cache": True,
            "edge_ttl": {"mode": "override_origin", "default": ttl},
            "browser_ttl": {"mode": "override_origin", "default": ttl},
        },
    }


def set_setting(zone, setting_id, value):
    url = dns_api.CF_BASE + "/zones/" + zone + "/settings/" + setting_id
    code, payload = dns_api.api("PATCH", url, dns_api.cf_token(), {"value": value})
    ok = code == 200 and isinstance(payload, dict) and payload.get("success")
    return ok, code, payload


def get_setting(zone, setting_id):
    url = dns_api.CF_BASE + "/zones/" + zone + "/settings/" + setting_id
    code, payload = dns_api.api("GET", url, dns_api.cf_token())
    if code != 200 or not isinstance(payload, dict):
        return None
    result = payload.get("result") or {}
    return result.get("value")


def entrypoint_url(zone):
    return dns_api.CF_BASE + "/zones/" + zone + "/rulesets/phases/" + RULE_PHASE + "/entrypoint"


def apply_rule(zone, ttl):
    code, payload = dns_api.api("GET", entrypoint_url(zone), dns_api.cf_token())
    if code == 404:
        rules = []
    elif code == 200 and isinstance(payload, dict):
        rules = list((payload.get("result") or {}).get("rules") or [])
    else:
        return False, code, payload

    new_rule = build_rule(ttl)
    replaced = False
    for index, rule in enumerate(rules):
        if rule.get("description") == RULE_DESC:
            if "id" in rule:
                new_rule["id"] = rule["id"]
            rules[index] = new_rule
            replaced = True
            break
    if not replaced:
        rules.append(new_rule)

    code, payload = dns_api.api(
        "PUT", entrypoint_url(zone), dns_api.cf_token(), {"rules": rules}
    )
    ok = code == 200 and isinstance(payload, dict) and payload.get("success")
    return ok, code, payload


def purge(zone, urls=None):
    body = {"files": urls} if urls else {"purge_everything": True}
    url = dns_api.CF_BASE + "/zones/" + zone + "/purge_cache"
    code, payload = dns_api.api("POST", url, dns_api.cf_token(), body)
    ok = code == 200 and isinstance(payload, dict) and payload.get("success")
    return ok, code, payload


def default_sitemap_url(zone):
    zone = (zone or "").strip().rstrip("/")
    if not zone.startswith(("http://", "https://")):
        zone = "https://" + zone
    return zone + DEFAULT_SITEMAP_PATH


def discover_sitemap_url(zone):
    """Find a sitemap for the zone: /wp-sitemap.xml, robots.txt Sitemap:, /sitemap.xml."""
    first = default_sitemap_url(zone)
    base = first[: -len(DEFAULT_SITEMAP_PATH)]
    candidates = [first]
    try:
        code, headers, body = fetch(base + "/robots.txt")
    except Exception:
        code, body = 0, b""
    if code == 200:
        for line in body.decode("utf-8", "replace").splitlines():
            if line.lower().startswith("sitemap:"):
                url = line.split(":", 1)[1].strip()
                if url:
                    candidates.append(url)
    candidates += [base + "/sitemap.xml", base + "/sitemap_index.xml"]
    seen = set()
    for url in candidates:
        if url in seen:
            continue
        seen.add(url)
        try:
            code, headers, body = fetch(url)
        except Exception:
            continue
        if code != 200:
            continue
        try:
            ET.fromstring(body)
        except ET.ParseError:
            continue
        return url
    return first


def fetch(url, timeout=30):
    """Return (status, headers, body). HTTP errors still return status and headers."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, b""


def _xml_tag(tag):
    return tag.rsplit("}", 1)[-1]


def _xml_locs(root):
    return [
        el.text.strip()
        for el in root.iter()
        if _xml_tag(el.tag) == "loc" and el.text and el.text.strip()
    ]


def collect_sitemap_urls(sitemap, limit=0, max_sitemaps=50):
    """Read a sitemap or sitemap index. Return (page_urls, sitemap_urls)."""
    pages, maps, seen_maps, seen_pages = [], [], set(), set()
    queue = [sitemap]
    while queue and len(maps) < max_sitemaps:
        current = queue.pop(0)
        if current in seen_maps:
            continue
        seen_maps.add(current)
        code, headers, body = fetch(current)
        if code != 200:
            raise RuntimeError("사이트맵을 읽을 수 없습니다 (%s): %s" % (code, current))
        try:
            root = ET.fromstring(body)
        except ET.ParseError as exc:
            raise RuntimeError("사이트맵 XML 오류 (%s): %s" % (current, exc))
        maps.append(current)
        locs = _xml_locs(root)
        if _xml_tag(root.tag) == "sitemapindex":
            queue.extend(locs)
        else:
            for loc in locs:
                if loc not in seen_pages:
                    seen_pages.add(loc)
                    pages.append(loc)
                    if limit and len(pages) >= limit:
                        return pages, maps
    return pages, maps


def warm(sitemap, limit=0, delay=0.5, log=None):
    """Request each page URL so Cloudflare stores it in cache.

    log(index, total, row) is called after each request.
    Return (sitemap_urls, results).
    """
    pages, maps = collect_sitemap_urls(sitemap, limit=limit)
    total = len(pages)
    results = []
    for index, url in enumerate(pages, 1):
        row = {"url": url}
        try:
            code, headers, body = fetch(url)
            row["status"] = code
            row["size"] = len(body or b"")
            row["cf_cache_status"] = (headers.get("cf-cache-status") if headers else None)
            row["ok"] = 200 <= code < 400
        except Exception as exc:  # network errors must not stop the whole run
            row["status"] = None
            row["ok"] = False
            row["error"] = str(exc)
        results.append(row)
        if log:
            log(index, total, row)
        if delay and delay > 0 and index < total:
            time.sleep(delay)
    return maps, results


def cmd_status(args):
    zone = dns_api.resolve_zone(args.zone)
    row = {"zone": args.zone}
    for setting_id, _ in SETTINGS:
        row[setting_id] = get_setting(zone, setting_id)

    code, payload = dns_api.api("GET", entrypoint_url(zone), dns_api.cf_token())
    rule = None
    if code == 200 and isinstance(payload, dict):
        for item in (payload.get("result") or {}).get("rules") or []:
            if item.get("description") == RULE_DESC:
                rule = item
                break
    row["wp_cache_rule"] = bool(rule)
    if rule:
        params = rule.get("action_parameters") or {}
        row["rule_cache"] = params.get("cache")
        row["edge_ttl"] = params.get("edge_ttl")
        row["browser_ttl"] = params.get("browser_ttl")
        row["rule_enabled"] = rule.get("enabled")
    dns_api.out(row)
    return 0


def cmd_setup(args):
    zone = dns_api.resolve_zone(args.zone)
    results = []
    for setting_id, value in SETTINGS:
        if setting_id == "browser_cache_ttl":
            value = args.ttl
        ok, code, payload = set_setting(zone, setting_id, value)
        results.append({"setting": setting_id, "value": value, "status": code, "ok": ok})
        if not ok:
            results.append({"error": payload})
            dns_api.out(results)
            return 1

    ok, code, payload = apply_rule(zone, args.ttl)
    results.append({"rule": RULE_DESC, "status": code, "ok": ok})
    if not ok:
        results.append({"error": payload})
        dns_api.out(results)
        return 1

    if not args.no_purge:
        ok, code, payload = purge(zone)
        results.append({"purge": "everything", "status": code, "ok": ok})
    dns_api.out(results)
    return 0 if all(r.get("ok", True) for r in results) else 1


def cmd_purge(args):
    zone = dns_api.resolve_zone(args.zone)
    ok, code, payload = purge(zone, args.url or None)
    dns_api.out(payload)
    return 0 if ok else 1


def cmd_warm(args):
    sitemap = args.sitemap or discover_sitemap_url(args.zone)
    if args.purge:
        zone = dns_api.resolve_zone(args.zone)
        ok, code, payload = purge(zone)
        if not ok:
            dns_api.out({"purge": "everything", "status": code, "ok": False, "error": payload})
            return 1

    def progress(index, total, row):
        status = row.get("status")
        cache = row.get("cf_cache_status") or "-"
        line = "[%d/%d] %s %s %s" % (index, total, status, cache, row["url"])
        if not row.get("ok"):
            line += " (실패: %s)" % row.get("error", status)
        sys.stderr.write(line + "\n")
        sys.stderr.flush()

    try:
        maps, results = warm(sitemap, args.limit, args.delay, progress)
    except Exception as exc:
        dns_api.out({"sitemap": sitemap, "ok": False, "error": str(exc)})
        return 1

    def count(name):
        return sum(1 for r in results if (r.get("cf_cache_status") or "").upper() == name)

    failed = sum(1 for r in results if not r.get("ok"))
    dns_api.out(
        {
            "sitemap": sitemap,
            "sitemaps": maps,
            "total": len(results),
            "hit": count("HIT"),
            "miss": count("MISS"),
            "failed": failed,
            "ok": failed == 0,
            "results": results,
        }
    )
    return 0 if failed == 0 else 1


def build_parser():
    parser = argparse.ArgumentParser(
        prog="wp-cache", description=__doc__
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("status", help="show cache settings and the WordPress cache rule")
    p.add_argument("--zone", required=True, help="zone id or name")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser(
        "setup",
        help="enable aggressive cache, add the WordPress cache rule and purge",
    )
    p.add_argument("--zone", required=True, help="zone name, e.g. example.com")
    p.add_argument("--ttl", type=int, default=3600, help="edge/browser cache TTL in seconds")
    p.add_argument("--no-purge", action="store_true", help="skip purge after setup")
    p.set_defaults(func=cmd_setup)

    p = sub.add_parser("purge", help="purge whole cache or given URLs")
    p.add_argument("--zone", required=True, help="zone id or name")
    p.add_argument("--url", action="append", help="URL to purge (repeatable)")
    p.set_defaults(func=cmd_purge)

    p = sub.add_parser(
        "warm",
        help="read the sitemap and request each page to fill the cache",
    )
    p.add_argument("--zone", required=True, help="zone name, e.g. example.com")
    p.add_argument(
        "--sitemap",
        help="sitemap URL (default: https://ZONE/wp-sitemap.xml)",
    )
    p.add_argument("--limit", type=int, default=0, help="max page URLs (0 = all)")
    p.add_argument("--delay", type=float, default=0.5, help="seconds between requests")
    p.add_argument(
        "--purge", action="store_true", help="purge whole cache before warming"
    )
    p.set_defaults(func=cmd_warm)

    return parser


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
