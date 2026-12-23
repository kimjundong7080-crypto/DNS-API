# DNS-API

Cloudflare / Hostinger DNS를 터미널에서 다루는 단일 파일 CLI입니다. 외부 패키지 없이 Python 3.8+ 표준 라이브러리만 사용합니다.

## 환경 변수

```powershell
$env:CF_API_TOKEN       = "Cloudflare API 토큰"
$env:CF_ACCOUNT_ID      = "Cloudflare 계정 ID"
$env:HOSTINGER_API_TOKEN = "Hostinger API 토큰"
```

`.env` 파일은 지원하지 않습니다. 셸 환경 변수나 시크릿 매니저를 사용하세요.

## 사용법

```powershell
python dns_api.py cf-zones
python dns_api.py cf-records --zone example.com
python dns_api.py cf-record-set --zone example.com --type TXT --name example.com --content "v=spf1 ~all"
python dns_api.py cf-record-delete --zone example.com --type TXT --name example.com
python dns_api.py cf-tunnels
python dns_api.py cf-tunnel-config --id <tunnel-id>
python dns_api.py cf-tunnel-delete --id <tunnel-id>
python dns_api.py hs-domains
python dns_api.py hs-domain example.com
python dns_api.py hs-ns-set example.com --ns1 ns1.example.net --ns2 ns2.example.net
python dns_api.py blogger-setup --zone example.com
python dns_api.py snapshot --out docs/dns-snapshot.json
```

## WordPress 정적 캐시 (Cloudflare)

`wp_cache.py`는 WordPress 사이트를 Cloudflare 엣지에서 정적 캐시합니다. `dns_api.py`의 API 함수를 재사용하며 `CF_API_TOKEN`이 필요합니다.

```powershell
python wp_cache.py status --zone example.com
python wp_cache.py setup --zone example.com --ttl 3600
python wp_cache.py purge --zone example.com
python wp_cache.py purge --zone example.com --url https://example.com/post-1/
python wp_cache.py warm --zone example.com
python wp_cache.py warm --zone example.com --sitemap https://example.com/custom-sitemap.xml --limit 20 --delay 0.5
```

`warm`은 사이트맵(또는 사이트맵 목록 파일)을 읽고 그 안의 페이지 주소를 차례로 요청합니다. 첫 요청이라 `MISS`여도 Cloudflare 캐시에 저장되므로, 다음 방문자부터는 `HIT`를 받습니다. 토큰은 필요 없고 `--purge`를 함께 쓰면 먼저 전체 캐시를 비웁니다. 결과는 `HIT`/`MISS`/실패 개수와 URL별 JSON으로 출력됩니다.

`setup`이 하는 일:

1. `cache_level=aggressive`, `browser_cache_ttl=--ttl`, `development_mode=off` 설정.
2. 캐시 규칙 `wp-static-cache (WordPress)` 생성 또는 수정. 캐시를 켜고 엣지·브라우저 TTL을 `--ttl`으로 고정.
3. 전체 캐시 비우기 (`--no-purge`로 생략).

캐시 규칙은 다음 요청을 제외합니다.

- 경로: `/wp-admin`, `/wp-login.php`, `/wp-json`, `/wp-cron.php`, `/xmlrpc.php`, `/wc-api`, `/cart`, `/checkout`, `/my-account`, `/wp-sitemap.xml`
- 쿠키: `wordpress_logged_in`, `wordpress_sec`, `wp-postpass`, `comment_author`, `woocommerce_items_in_cart`, `woocommerce_cart_hash`

주의: 로그인·장바구니·댓글처럼 동적인 페이지가 캐시되면 안 됩니다. 위 경로/쿠키 설정은 사이트 구조에 맞게 `wp_cache.py`에서 조정하세요.

### 적용 순서

1. **조건 확인**
   - Cloudflare 캐시는 **프록시 켜짐(주황색 구름)** 레코드에만 적용됩니다.
   - `python dns_api.py cf-records --zone example.com`으로 `proxied` 값을 확인합니다. `false`면 캐시가 동작하지 않습니다.
   - 프록시를 켜려면: `python dns_api.py cf-record-set --zone example.com --type A --name example.com --content <IP> --proxied`
   - HTTPS가 먼저 정상이어야 합니다. SSL 모드는 Full(strict)를 권장합니다.
   - WordPress `wp-config.php`에 실제 방문자 IP·HTTPS 설정이 필요합니다. 예: `$_SERVER['HTTPS'] = 'on';` (또는 Cloudflare Flexible SSL 플러그인 사용)
2. **현재 상태 확인**
   ```powershell
   $env:CF_API_TOKEN = "..."
   python wp_cache.py status --zone example.com
   ```
3. **정적 캐시 적용**
   ```powershell
   python wp_cache.py setup --zone example.com --ttl 3600
   ```
   - `cache_level=aggressive`: 정적 파일을 최대한 캐시합니다.
   - 브라우저·엣지 TTL은 3600초(1시간)입니다. 글 수정이 잦으면 600~1800으로 낮추세요.
4. **결과 확인**
   - 브라우저 개발자 도구 → 응답 헤더 `cf-cache-status`를 봅니다.
     - `HIT`: 캐시에서 제공.
     - `MISS`: 처음 요청.
     - `BYPASS` / `DYNAMIC`: 캐시하지 않음.
   - 로그인한 상태에서 `/wp-admin`이 `BYPASS`인지 확인합니다.
   - `python wp_cache.py status --zone example.com`으로 설정과 규칙 적용 여부를 다시 확인합니다.
5. **글을 수정하면 캐시 비우기**
   - 전체: `python wp_cache.py purge --zone example.com`
   - 글 하나: `python wp_cache.py purge --zone example.com --url https://example.com/해당글/`
   - WordPress 공식 "Cloudflare" 플러그인을 쓰면 글 저장 시 자동으로 비울 수 있습니다.
6. **문제없으면 TTL을 늘리고**, 글 수정 시 퍼지 자동화를 추가합니다.

### 주의할 점

- **쇼핑몰(WooCommerce)**: 장바구니·결제·마이페이지 경로를 제외해야 합니다. 주문·재고가 바뀌면 즉시 퍼지하세요.
- **주석·검색 결과·회원 페이지**: 동적 내용은 캐시되면 안 됩니다. 필요하면 `BYPASS_PATHS`/`BYPASS_COOKIES`에 추가하세요.
- **WordPress 로그인 쿠키**: 이름이 `wordpress_logged_in_xxxx`처럼 접미사가 붙어도 `contains` 조건으로 잡습니다.
- **폼(댓글, 검색)**: POST 요청은 Cloudflare가 자동으로 캐시하지 않습니다. 다만 현재 규칙은 `/?s=` 같은 GET 검색 결과를 막지 않으므로, 필요하면 규칙에 예외를 더하세요.
- 로그인 세션이 섞이는 사이트는 위험합니다. 적용 전에 `status`와 테스트 페이지의 `cf-cache-status`를 먼저 확인하세요.

### 비용을 줄이는 대안

- 무료 플랜에서 위 방법으로 대부분 해결됩니다.
- 유료 **Cloudflare APO for WordPress**는 WordPress 전용 캐시입니다. 자동 퍼지와 모바일 분리 캐시를 제공합니다. 이 도구는 APO 없이 무료로 같은 효과를 내는 방식입니다.

### 화면(UI)

```powershell
python wp_cache_gui.py
```

토큰·도메인·TTL을 입력하고 버튼으로 조작합니다: 상태 확인, 정적 캐시 적용, 전체 캐시 비우기, URL 목록 비우기. tkinter만 사용하며 결과는 아래 로그 창에 표시됩니다.

### 웹 화면 (로컬 서버)

```powershell
python wp_web.py
```

브라우저에서 http://127.0.0.1:8123 을 엽니다. 같은 기능을 웹 화면으로 제공합니다. 이 주소는 이 컴퓨터에서만 열립니다. 포트를 바꾸려면 `--port 8200` 처럼 지정하세요.

웹 화면 버튼:

- **상태 확인**: 현재 캐시 설정과 규칙을 보여 줍니다.
- **정적 캐시 적용**: `setup`과 같은 작업을 합니다. TTL(초)을 함께 씁니다.
- **전체 캐시 비우기**: 사이트의 모든 캐시를 비웁니다.
- **설정 저장**: 토큰·도메인·TTL·사이트맵·최대 페이지 수를 `local/web_settings.json`에 저장합니다. 다음에 페이지를 열면 저장한 값을 자동으로 채웁니다.
- **URL 캐시 비우기**: 입력한 URL의 캐시만 비웁니다.
- **사이트맵 읽기**: 사이트맵 주소를 읽고 페이지 목록을 로그에 보여 줍니다. 토큰은 필요 없습니다.
- **사이트맵 읽고 캐싱**: 사이트맵의 페이지를 하나씩 차례로 요청해 Cloudflare 캐시에 넣습니다. 요청 사이에 0.3초 쉬고, 최대 페이지 수가 0이면 전체를 처리합니다.
- **캐시 상태 카드**: 사이트맵을 읽거나 캐싱하면 페이지별 타일이 색으로 표시됩니다. 초록 `HIT`, 주황 `MISS`, 파랑 `기타(BYPASS 등)`, 회색 `헤더 없음`, 빨강 `실패`입니다. 위 막대와 숫자로 전체 비율을 보여 주고, 캐싱 중에는 0.5초마다 갱신합니다. 각 타일에 페이지 응답 크기를, 요약에는 전체 응답 크기와 캐시된 응답(HIT/MISS 등)의 합계 용량을 표시합니다.

토큰 칸을 비우면 `CF_API_TOKEN` 환경 변수, 그것도 없으면 `local/credentials.json`의 `cloudflare.api_token`을 씁니다. 도메인 칸에 `https://uotoma.com/`처럼 URL을 넣어도 `uotoma.com`으로 자동 정리합니다.

사이트맵 칸을 비우면 자동으로 찾습니다: `/wp-sitemap.xml` → `robots.txt`의 `Sitemap:` 줄 → `/sitemap.xml` → `/sitemap_index.xml` 순서로, 200 응답과 올바른 XML을 주는 첫 주소를 씁니다.

### Cloudflare Workers 버전

같은 웹 화면을 Cloudflare Worker로 올릴 수 있게 `worker/`에 별도 사본을 둡니다. 파이썬 서버 없이 Worker가 화면과 `/api/*`를 직접 처리합니다.

```powershell
python worker/build_page.py      # wp_web.py의 화면을 worker/public/index.html로 생성
cd worker
npx wrangler dev --port 8787     # 로컬 시험
export CF_API_TOKEN=...; npx wrangler deploy   # 배포 (PowerShell은 $env:CF_API_TOKEN = "...")
```

- Worker 파일: `worker/src/worker.js`(API 구현), `worker/wrangler.toml`(계정 ID·정적 자산 바인딩), `worker/public/`(화면과 아이콘).
- API 토큰은 Worker 비밀값 `CF_API_TOKEN`으로 넣습니다: `npx wrangler secret put CF_API_TOKEN`. 화면의 토큰 칸을 채우면 그 값도 쓸 수 있습니다.
- 설정 저장은 서버 파일이 없으므로 브라우저 `localStorage`에 저장합니다.
- 사이트맵 용량 표시는 그대로 동작합니다. 캐싱 진행 중 실시간 갱신은 로컬 파이썬 서버에서만 동작하고, Worker에서는 끝난 결과를 한 번에 보여 줍니다.
- 배포에는 Workers Scripts 편집 권한이 있는 API 토큰(또는 `npx wrangler login`)이 필요합니다. 지금 토큰은 조회만 되어 배포가 거부되었습니다.

## 로컬 자료

- `local/credentials.json` — API 토큰/키 (Git 제외)
- `docs/dns-snapshot.json` — Cloudflare zone/레코드/터널 + Hostinger 도메인 스냅샷
- `docs/dns-status.md` — 사람이 읽는 현황 요약

## Blogger 연결

`blogger-setup`은 Cloudflare zone에 다음 레코드를 만듭니다. 모두 **프록시 끔(DNS only)** 입니다.

| 타입 | 이름 | 값 |
|---|---|---|
| A | `example.com` | `216.239.32.21`, `216.239.34.21`, `216.239.36.21`, `216.239.38.21` |
| CNAME | `www.example.com` | `ghs.google.com` |

DNS 이후 단계는 Blogger UI에서만 가능합니다.

1. 설정 → 게시중단 → 맞춤 도메인에 `www.example.com` 입력 후 저장
2. `example.com` → `www.example.com` 리디렉션 켜기
3. HTTPS 사용 설정 (인증서 발급까지 최대 24시간)

Hostinger API는 도메인 DNS 레코드 편집 기능을 제공하지 않습니다(네임서버 변경만 가능). DNS 레코드를 API로 관리하려면 zone을 Cloudflare로 이전해야 합니다.

## 주의

- 자격증명을 코드나 저장소에 커밋하지 마세요.
- `cf-tunnel-delete`, `hs-ns-set`, `cf-record-delete`는 되돌릴 수 없는 작업입니다.
- Blogger 연결 시 Cloudflare 프록시를 켜면 Google 인증서 발급·검증이 실패할 수 있습니다.
