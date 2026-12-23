#!/usr/bin/env python3
"""Tkinter UI for wp_cache.py (WordPress static caching on Cloudflare)."""

import os
import queue
import threading
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk

import dns_api
import wp_cache


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("WordPress 정적 캐시 (Cloudflare)")
        self.geometry("760x600")
        self._queue = queue.Queue()
        self._set_icon()
        self._build()
        self._poll()

    def _set_icon(self):
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
        ico = os.path.join(base, "icon.ico")
        png = os.path.join(base, "icon.png")
        try:
            if os.name == "nt" and os.path.exists(ico):
                self.iconbitmap(ico)
            elif os.path.exists(png):
                self._icon_img = tk.PhotoImage(file=png)
                self.iconphoto(True, self._icon_img)
        except tk.TclError:
            pass

    # ── UI ──────────────────────────────────────────
    def _build(self):
        pad = {"padx": 8, "pady": 4}
        top = ttk.Frame(self)
        top.pack(fill="x", **pad)

        ttk.Label(top, text="Cloudflare API 토큰").grid(row=0, column=0, sticky="w")
        self.var_token = tk.StringVar(value=os.environ.get("CF_API_TOKEN", ""))
        self.entry_token = ttk.Entry(top, textvariable=self.var_token, show="*", width=48)
        self.entry_token.grid(row=0, column=1, columnspan=3, sticky="we", padx=4)
        self.var_show = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="표시", variable=self.var_show, command=self._toggle_token).grid(
            row=0, column=4, sticky="w"
        )

        ttk.Label(top, text="도메인 (zone)").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.var_zone = tk.StringVar()
        ttk.Entry(top, textvariable=self.var_zone, width=30).grid(
            row=1, column=1, sticky="w", padx=4, pady=(8, 0)
        )

        ttk.Label(top, text="캐시 TTL (초)").grid(row=2, column=0, sticky="w", pady=(8, 0))
        self.var_ttl = tk.StringVar(value="3600")
        ttk.Spinbox(top, from_=60, to=86400, increment=60, textvariable=self.var_ttl, width=10).grid(
            row=2, column=1, sticky="w", padx=4, pady=(8, 0)
        )
        top.columnconfigure(3, weight=1)

        buttons = ttk.Frame(self)
        buttons.pack(fill="x", **pad)
        self.btn_status = ttk.Button(buttons, text="상태 확인", command=self.on_status)
        self.btn_status.pack(side="left")
        self.btn_setup = ttk.Button(buttons, text="정적 캐시 적용", command=self.on_setup)
        self.btn_setup.pack(side="left", padx=(6, 0))
        self.btn_purge_all = ttk.Button(buttons, text="전체 캐시 비우기", command=self.on_purge_all)
        self.btn_purge_all.pack(side="left", padx=(6, 0))

        self.var_progress = tk.StringVar(value="대기")
        ttk.Label(buttons, textvariable=self.var_progress).pack(side="right")

        purge = ttk.Frame(self)
        purge.pack(fill="x", **pad)
        warm = ttk.Frame(self)
        warm.pack(fill="x", **pad)
        ttk.Label(warm, text="사이트맵 주소 (비우면 https://도메인/wp-sitemap.xml)").pack(anchor="w")
        self.var_sitemap = tk.StringVar()
        ttk.Entry(warm, textvariable=self.var_sitemap, width=60).pack(side="left", fill="x", expand=True, pady=(4, 0))
        self.btn_warm = ttk.Button(warm, text="사이트맵 캐싱", command=self.on_warm)
        self.btn_warm.pack(side="left", padx=(6, 0), pady=(4, 0))

        ttk.Label(purge, text="URL 비우기 (한 줄에 하나씩)").pack(anchor="w")
        self.txt_urls = tk.Text(purge, height=4, width=40)
        self.txt_urls.pack(side="left", fill="x", expand=True, pady=(4, 0))
        self.btn_purge_urls = ttk.Button(purge, text="URL 캐시 비우기", command=self.on_purge_urls)
        self.btn_purge_urls.pack(side="left", padx=(6, 0), pady=(4, 0))

        ttk.Label(self, text="결과").pack(anchor="w", padx=8)
        self.out = scrolledtext.ScrolledText(self, height=20, state="disabled")
        self.out.pack(fill="both", expand=True, padx=8, pady=(0, 8))

    def _toggle_token(self):
        self.entry_token.configure(show="" if self.var_show.get() else "*")

    # ── helpers ─────────────────────────────────────
    def _log(self, text):
        self.out.configure(state="normal")
        self.out.insert("end", text + "\n")
        self.out.see("end")
        self.out.configure(state="disabled")

    def _busy(self, flag):
        state = "disabled" if flag else "normal"
        for btn in (self.btn_status, self.btn_setup, self.btn_purge_all, self.btn_purge_urls, self.btn_warm):
            btn.configure(state=state)
        self.var_progress.set("처리 중..." if flag else "대기")

    def _inputs(self, need_ttl=False):
        token = self.var_token.get().strip()
        zone = self.var_zone.get().strip()
        if not token:
            messagebox.showwarning("확인", "Cloudflare API 토큰을 입력하세요.")
            return None
        if not zone:
            messagebox.showwarning("확인", "도메인(zone)을 입력하세요.")
            return None
        ttl = None
        if need_ttl:
            try:
                ttl = int(self.var_ttl.get())
                if not 60 <= ttl <= 86400:
                    raise ValueError
            except ValueError:
                messagebox.showwarning("확인", "TTL은 60~86400 사이의 초 값이어야 합니다.")
                return None
        os.environ["CF_API_TOKEN"] = token
        return zone, ttl

    def _run_async(self, label, work):
        self._busy(True)
        self._log("── " + label)

        def runner():
            try:
                work()
            except Exception as exc:  # keep UI alive and show the error
                self._queue.put(("error", str(exc)))
            finally:
                self._queue.put(("done", label))

        threading.Thread(target=runner, daemon=True).start()

    def _poll(self):
        try:
            while True:
                kind, value = self._queue.get_nowait()
                if kind == "log":
                    self._log(value)
                elif kind == "error":
                    self._log("오류: " + value)
                    messagebox.showerror("오류", value)
                elif kind == "done":
                    self._busy(False)
        except queue.Empty:
            pass
        self.after(100, self._poll)

    # ── actions ─────────────────────────────────────
    def on_status(self):
        inputs = self._inputs()
        if not inputs:
            return
        zone, _ = inputs

        def work():
            zone_id = dns_api.resolve_zone(zone)
            self._queue.put(("log", "zone id: " + zone_id))
            for setting_id, _ in wp_cache.SETTINGS:
                value = wp_cache.get_setting(zone_id, setting_id)
                self._queue.put(("log", "%s = %s" % (setting_id, value)))
            code, payload = dns_api.api("GET", wp_cache.entrypoint_url(zone_id), dns_api.cf_token())
            found = None
            if code == 200 and isinstance(payload, dict):
                for rule in (payload.get("result") or {}).get("rules") or []:
                    if rule.get("description") == wp_cache.RULE_DESC:
                        found = rule
                        break
            if not found:
                self._queue.put(("log", "WordPress 캐시 규칙: 없음"))
                return
            params = found.get("action_parameters") or {}
            self._queue.put((
                "log",
                "WordPress 캐시 규칙: 있음 (enabled=%s, cache=%s, edge_ttl=%s, browser_ttl=%s)"
                % (found.get("enabled"), params.get("cache"),
                   params.get("edge_ttl"), params.get("browser_ttl")),
            ))

        self._run_async("상태 확인", work)

    def on_setup(self):
        inputs = self._inputs(need_ttl=True)
        if not inputs:
            return
        zone, ttl = inputs
        if not messagebox.askyesno(
            "확인",
            "다음 설정을 적용합니다.\n\n"
            "- cache_level = aggressive\n"
            "- browser_cache_ttl = %d\n"
            "- development_mode = off\n"
            "- WordPress 캐시 규칙 생성/수정\n"
            "- 전체 캐시 비우기\n\n계속할까요?" % ttl,
        ):
            return

        def work():
            zone_id = dns_api.resolve_zone(zone)
            for setting_id, value in wp_cache.SETTINGS:
                if setting_id == "browser_cache_ttl":
                    value = ttl
                ok, code, payload = wp_cache.set_setting(zone_id, setting_id, value)
                self._queue.put((
                    "log",
                    "%s -> %s : %s" % (setting_id, value, "성공" if ok else "실패 (%s)" % code),
                ))
                if not ok:
                    self._queue.put(("log", str(payload)))
                    return
            ok, code, payload = wp_cache.apply_rule(zone_id, ttl)
            self._queue.put((
                "log",
                "캐시 규칙 적용 : %s" % ("성공" if ok else "실패 (%s)" % code),
            ))
            if not ok:
                self._queue.put(("log", str(payload)))
                return
            ok, code, payload = wp_cache.purge(zone_id)
            self._queue.put((
                "log", "전체 캐시 비우기 : %s" % ("성공" if ok else "실패 (%s)" % code)
            ))

        self._run_async("정적 캐시 적용", work)

    def on_purge_all(self):
        inputs = self._inputs()
        if not inputs:
            return
        zone, _ = inputs
        if not messagebox.askyesno("확인", "도메인 %s의 전체 캐시를 비웁니다. 계속할까요?" % zone):
            return

        def work():
            zone_id = dns_api.resolve_zone(zone)
            ok, code, payload = wp_cache.purge(zone_id)
            self._queue.put((
                "log", "전체 캐시 비우기 : %s" % ("성공" if ok else "실패 (%s)" % code)
            ))
            if not ok:
                self._queue.put(("log", str(payload)))

        self._run_async("전체 캐시 비우기", work)

    def on_purge_urls(self):
        inputs = self._inputs()
        if not inputs:
            return
        zone, _ = inputs
        urls = [line.strip() for line in self.txt_urls.get("1.0", "end").splitlines() if line.strip()]
        if not urls:
            messagebox.showwarning("확인", "비울 URL을 한 줄에 하나씩 입력하세요.")
            return

        def work():
            zone_id = dns_api.resolve_zone(zone)
            ok, code, payload = wp_cache.purge(zone_id, urls)
            self._queue.put((
                "log", "URL %d개 비우기 : %s" % (len(urls), "성공" if ok else "실패 (%s)" % code)
            ))
            if not ok:
                self._queue.put(("log", str(payload)))

        self._run_async("URL 캐시 비우기", work)

    def on_warm(self):
        zone = self.var_zone.get().strip()
        sitemap = self.var_sitemap.get().strip()
        if not zone and not sitemap:
            messagebox.showwarning("확인", "도메인(zone) 또는 사이트맵 주소를 입력하세요.")
            return
        sitemap = sitemap or wp_cache.default_sitemap_url(zone)

        def work():
            self._queue.put(("log", "사이트맵: " + sitemap))

            def progress(index, total, row):
                status = row.get("status")
                cache = row.get("cf_cache_status") or "-"
                text = "[%d/%d] %s %s %s" % (index, total, status, cache, row["url"])
                if not row.get("ok"):
                    text += " (실패: %s)" % row.get("error", status)
                self._queue.put(("log", text))

            maps, results = wp_cache.warm(sitemap, 0, 0.3, progress)
            for item in maps:
                self._queue.put(("log", "사이트맵 파일: " + item))

            def count(name):
                return sum(1 for r in results if (r.get("cf_cache_status") or "").upper() == name)

            failed = sum(1 for r in results if not r.get("ok"))
            self._queue.put((
                "log",
                "완료: %d개 요청, HIT %d, MISS %d, 실패 %d"
                % (len(results), count("HIT"), count("MISS"), failed),
            ))

        self._run_async("사이트맵 캐싱", work)


def main():
    App().mainloop()


if __name__ == "__main__":
    main()
