"""HTTP server of ZIKO Media: public download pages and the web dashboard (aiohttp).

Public:   GET /d/<token>          landing page (file info, password form)
          POST /d/<token>         password check -> short-lived signed grant
          GET|HEAD /d/<token>/raw streamed download with HTTP Range (resumable)
Panel:    /panel/...              session from a one-time login link sent by the bot (/panel)

Security: link tokens are 192-bit random values stored only as SHA-256; every panel query is
bound to the session's tenant (platform admins may pick any tenant); POST forms carry a CSRF
token; responses send a strict CSP, nosniff and no-referrer; downloads are always attachments;
storage paths never appear in a response.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import logging
import re
import secrets
import time
from datetime import timedelta
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from aiohttp import web

from zikomedia import __version__
from zikomedia.i18n import DEFAULT_LANGUAGE, privacy_text, t
from zikomedia.numbers import is_uint, parse_uint
from zikomedia.ratelimit import Concurrency, SlidingWindow
from zikomedia.store import KINDS, FileRecord, NotFound, Session, iso, verify_password

logger = logging.getLogger("zikomedia.web")
e = html.escape
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
COOKIE = "ziko_panel"
COOKIE_GRANT = "ziko_grant"  # path-scoped to /d/<token>, so distinct links never collide
GRANT_SECONDS = 15 * 60
RESUME_SECONDS = 6 * 3600
BUNDLE_GRANT_SECONDS = 3600  # once one item of a bundle is charged, how long the rest ride free
PAGE_SIZE = 50
_PASSWORD_CONCURRENCY = 2  # concurrent scrypt verifications allowed system-wide
# Content-report thresholds (finding #5 of the 1.6.0 review): past this many PENDING reports on
# one file, its links are auto-revoked pending review; past this many pending reports in total
# for one tenant, the owner stops being notified again (admins still are -- see report() below).
REPORT_AUTO_HIDE_THRESHOLD = 3
REPORT_OWNER_NOTIFY_CAP = 30
_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")
AUTODELETE = ((0, "خاموش"), (30, "۳۰ ثانیه"), (60, "۱ دقیقه"), (300, "۵ دقیقه"), (1800, "۳۰ دقیقه"),
              (3600, "۱ ساعت"))
_STATE_HTTP = {"not_found": 404, "revoked": 410, "deleted": 410, "expired": 410, "exhausted": 410,
               "suspended": 403, "missing": 410, "held": 403}
_STATE_TEXT = {
    "not_found": ("لینک پیدا نشد", "This link does not exist."),
    "revoked": ("این لینک باطل شده است", "This link was revoked."),
    "deleted": ("این فایل حذف شده است", "This file was deleted."),
    "expired": ("مهلت این لینک تمام شده است", "This link has expired."),
    "exhausted": ("سقف دانلود این لینک پر شده است", "The download limit of this link was reached."),
    "suspended": ("این سرویس موقتاً غیرفعال است", "This service is temporarily unavailable."),
    "missing": ("فایل در دسترس نیست", "The file is not available."),
    "held": ("این فایل موقتاً در حال بررسی است", "This file is temporarily unavailable while it is reviewed."),
}
# script-src 'self' (1.6.1, finding F-01): the only script is /static/app.js below -- no inline
# <script> and no inline event handlers (onclick=...) anywhere, both stay blocked by this policy.
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")

CSS = """
:root{--bg:#0f1220;--panel:#171b2e;--panel2:#1e2340;--line:#2a3058;--text:#e8eaf6;--muted:#9aa0c3;
--brand:#7c5cff;--brand2:#22d3ee;--ok:#22c55e;--warn:#f59e0b;--bad:#ef4444;--r:14px}
*{box-sizing:border-box}html{direction:rtl}body{margin:0;background:var(--bg);color:var(--text);
font:15px/1.6 Vazirmatn,Tahoma,"Segoe UI",system-ui,sans-serif}a{color:var(--brand2);text-decoration:none}
a:hover{text-decoration:underline}.wrap{display:flex;min-height:100vh}
.side{width:230px;background:var(--panel);border-left:1px solid var(--line);padding:18px 12px;flex-shrink:0}
.logo{font-weight:800;font-size:22px;letter-spacing:1px;margin:0 8px 18px;background:linear-gradient(90deg,var(--brand),var(--brand2));
-webkit-background-clip:text;background-clip:text;color:transparent}.side a{display:block;padding:9px 12px;border-radius:10px;color:var(--muted);margin:2px 0}
.side a.on,.side a:hover{background:var(--panel2);color:var(--text);text-decoration:none}
.main{flex:1;padding:24px;min-width:0}.top{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:18px}
h1{font-size:22px;margin:0}h2{font-size:17px;margin:22px 0 10px}.muted{color:var(--muted)}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:12px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--r);padding:16px}
.card b{display:block;font-size:22px}.card span{color:var(--muted);font-size:13px}
.box{background:var(--panel);border:1px solid var(--line);border-radius:var(--r);padding:16px;margin-bottom:16px;overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:14px}th,td{padding:9px 8px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
th{color:var(--muted);font-weight:600}td.name{white-space:normal;word-break:break-all;max-width:360px}
input,select,button{font:inherit;color:var(--text);background:var(--panel2);border:1px solid var(--line);border-radius:10px;padding:8px 10px}
button,.btn{background:var(--brand);border-color:var(--brand);cursor:pointer;color:#fff;padding:8px 14px;border-radius:10px;display:inline-block}
button.ghost{background:transparent;color:var(--text)}button.danger{background:var(--bad);border-color:var(--bad)}
form.inline{display:inline}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.pill{display:inline-block;padding:2px 9px;border-radius:99px;font-size:12px;background:var(--panel2);border:1px solid var(--line)}
.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}
.meter{height:10px;background:var(--panel2);border-radius:99px;overflow:hidden}.meter i{display:block;height:100%;background:linear-gradient(90deg,var(--brand),var(--brand2))}
.flash{background:#13283a;border:1px solid var(--brand2);padding:12px 14px;border-radius:var(--r);margin-bottom:16px;word-break:break-all}
.center{max-width:520px;margin:8vh auto;padding:0 16px}.dl{font-size:18px;padding:12px 22px}
code{background:var(--panel2);padding:2px 6px;border-radius:6px;direction:ltr;unicode-bidi:embed}
.field{display:flex;flex-direction:column;gap:4px;margin-bottom:12px}.field label{color:var(--muted);font-size:13px}
@media(max-width:820px){.wrap{flex-direction:column}.side{width:auto;border-left:0;border-bottom:1px solid var(--line);display:flex;flex-wrap:wrap;gap:4px}
.logo{width:100%}.main{padding:14px}}
"""
# meter widths use classes w0..w100 (inline styles are blocked by the CSP)
CSS += "".join(f".w{i}{{width:{i}%}}" for i in range(0, 101))
CSS += "[hidden]{display:none!important}"

# The single script of the whole site, served from /static/app.js so the strict CSP above can
# allow it with script-src 'self' (an inline <script> or onclick=... is refused by browsers).
#  1. Panel login: the one-time token arrives in the URL fragment (#t=..., never sent to the
#     server or written to access logs); copy it into the login form, then drop it from history.
#  2. Confirmation prompts: any <form data-confirm="..."> asks before submitting.
JS = """(function () {
  'use strict';
  function ready(fn) {
    if (document.readyState !== 'loading') { fn(); } else { document.addEventListener('DOMContentLoaded', fn); }
  }
  ready(function () {
    var form = document.getElementById('loginform');
    if (!form) { return; }
    var params = new URLSearchParams(location.hash.replace(/^#/, ''));
    var t = params.get('t') || '';
    if (t) {
      document.getElementById('loginform-t').value = t;
      history.replaceState(null, '', location.pathname);
      form.hidden = false;
    } else {
      var missing = document.getElementById('loginform-missing');
      if (missing) { missing.hidden = false; }
    }
  });
  document.addEventListener('submit', function (ev) {
    var message = ev.target && ev.target.getAttribute && ev.target.getAttribute('data-confirm');
    if (message && !window.confirm(message)) { ev.preventDefault(); }
  }, true);
})();
"""
SCRIPT_TAG = "<script src='/static/app.js' defer></script>"

NAV = [("overview", "", "📊 داشبورد"), ("files", "files", "🗂 فایل‌ها"), ("links", "links", "🔗 لینک‌ها"),
       ("users", "users", "👥 کاربران"), ("bots", "bots", "🤖 ربات‌های زیرمجموعه"),
       ("storage", "storage", "💾 فضای ذخیره‌سازی"), ("analytics", "analytics", "📈 آمار دانلود"),
       ("expiration", "expiration", "⏳ انقضا"), ("reports", "reports", "🚩 گزارش‌های تخلف"),
       ("settings", "settings", "⚙️ تنظیمات"),
       ("logs", "logs", "📜 گزارش رویدادها"), ("security", "security", "🛡 امنیت")]


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def quota_line(stored: int, quota_mb: int) -> tuple[int, str]:
    """(meter percent, text); quota 0 = unlimited."""
    if not quota_mb:
        return 0, f"{human_size(stored)} (بدون سقف)"
    percent = min(100, round(100 * stored / (quota_mb * 1024 * 1024)))
    return percent, f"{human_size(stored)} از {quota_mb:,} MB ({percent}%)"


def size_cap(mb: int) -> str:
    return "نامحدود (تا سقف تلگرام)" if not mb else f"{mb:,} MB"


def short_time(value: str | None) -> str:
    return value.replace("T", " ").removesuffix("Z")[:16] if value else "—"


def parse_range(header: str | None, size: int) -> tuple[int, int] | None | str:
    """(start, end) for a single satisfiable range, None for no range, "invalid" otherwise."""
    if not header:
        return None
    match = _RANGE.fullmatch(header.strip())
    if match is None or size == 0:
        return "invalid"
    first, last = match.groups()
    if first == "" and last == "":
        return "invalid"
    if first == "":
        length = int(last)
        if length == 0:
            return "invalid"
        return max(0, size - length), size - 1
    start = int(first)
    end = int(last) if last else size - 1
    if start >= size or end < start:
        return "invalid"
    return start, min(end, size - 1)


def content_disposition(name: str) -> str:
    fallback = re.sub(r'[^A-Za-z0-9._ -]', "_", name).strip() or "download"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


class FilesWeb:
    def __init__(self, service: Any) -> None:
        self.svc = service
        self.store = service.store
        cfg = service.config
        self.page_limiter = SlidingWindow(cfg.downloads_per_minute)
        self.password_limiter = SlidingWindow(10, window=600)
        # A per-link cap alone does not bound total cost: a client can spread attempts across
        # many different password-protected links. This caps one client's total password checks
        # regardless of how many links they try, and the semaphore below caps how many scrypt
        # computations (each briefly CPU- and memory-heavy) run at once across ALL clients, so
        # this one endpoint cannot starve the shared thread pool that uploads/downloads also use.
        self.password_ip_limiter = SlidingWindow(30, window=600)
        self.password_slots = Concurrency(_PASSWORD_CONCURRENCY)
        self.login_limiter = SlidingWindow(20, window=600)
        # Public, no-login content reports: bounded the same way as the password form above --
        # per-link (a flood of reports against one file) AND per-client (a flood across many
        # different files/links from the same visitor).
        self.report_limiter = SlidingWindow(5, window=600)
        self.report_ip_limiter = SlidingWindow(15, window=600)
        self.parallel = Concurrency(cfg.max_parallel_downloads)
        self.resume: dict[tuple[int, str], float] = {}
        # One-time reveal of a just-created link's full URL (it is shown nowhere else — only the
        # hash is stored). Keyed by a random nonce in the redirect, popped (not just read) on the
        # next GET, so refreshing that page never re-shows it and resubmitting the create-link
        # form (the actual Post/Redirect/Get fix) never creates a second link.
        self.link_reveal: dict[str, tuple[float, str]] = {}
        # (link_id, client) -> expiry: once one item of a bundle link has been charged against
        # max_downloads, the SAME client may fetch the OTHER items of that same bundle for free
        # within this window — otherwise a 5-file bundle with max_downloads=1 would only ever let
        # one of its files actually be downloaded.
        self.bundle_grant: dict[tuple[int, str], float] = {}

    # ------------------------------------------------------------------ helpers
    def from_proxy(self, remote: str) -> bool:
        import ipaddress
        try:
            address = ipaddress.ip_address(remote)
        except ValueError:
            return False
        return any(address in ipaddress.ip_network(net) for net in self.svc.config.trusted_proxies)

    def client(self, request: web.Request) -> str:
        remote = request.remote or ""
        if self.svc.config.trust_proxy and self.from_proxy(remote):
            forwarded = request.headers.get("X-Forwarded-For", "")
            if forwarded:
                return forwarded.split(",")[-1].strip()[:64]
        return remote[:64]

    def client_tag(self, request: web.Request) -> str:
        """Pseudonymous client identifier for download statistics (no raw IPs stored)."""
        digest = hmac.new(self.svc.config.secret_key, self.client(request).encode(), hashlib.sha256)
        return digest.hexdigest()[:16]

    def grant(self, link_id: int) -> str:
        expires = int(time.time()) + GRANT_SECONDS
        sig = hmac.new(self.svc.config.secret_key, f"{link_id}:{expires}".encode(), hashlib.sha256).hexdigest()
        return f"{expires}.{sig[:40]}"

    def grant_ok(self, link_id: int, grant: str) -> bool:
        expires, _, sig = grant.partition(".")
        if not is_uint(expires) or int(expires) < time.time():
            return False
        expected = hmac.new(self.svc.config.secret_key, f"{link_id}:{expires}".encode(),
                            hashlib.sha256).hexdigest()[:40]
        return hmac.compare_digest(expected, sig)

    REVEAL_SECONDS = 120

    def store_reveal(self, html: str) -> str:
        nonce = secrets.token_urlsafe(16)
        if len(self.link_reveal) > 10_000:  # bound memory under abuse; expired entries first
            now = time.time()
            self.link_reveal = {k: v for k, v in self.link_reveal.items() if v[0] > now}
        self.link_reveal[nonce] = (time.time() + self.REVEAL_SECONDS, html)
        return nonce

    def pop_reveal(self, nonce: str) -> str | None:
        """Consumes the entry: a second call (page refresh, back button) returns None."""
        expires, html = self.link_reveal.pop(nonce, (0, None))
        return html if expires > time.time() else None

    def public_page(self, title: str, body: str, *, status: int = 200) -> web.Response:
        doc = (f"<!doctype html><html lang=fa dir=rtl><head><meta charset=utf-8>"
               f"<meta name=viewport content='width=device-width,initial-scale=1'>"
               f"<meta name=robots content='noindex,nofollow'><title>{e(title)}</title>"
               f"<link rel=stylesheet href='/static/app.css'>{SCRIPT_TAG}</head><body><div class=center>"
               f"<div class=logo>ZIKO Media</div>{body}</div></body></html>")
        return web.Response(text=doc, status=status, content_type="text/html")

    def state_page(self, state: str) -> web.Response:
        fa, en = _STATE_TEXT.get(state, _STATE_TEXT["not_found"])
        return self.public_page(fa, f"<div class=box><h1>{e(fa)}</h1><p class=muted>{e(en)}</p></div>",
                                status=_STATE_HTTP.get(state, 404))

    # ------------------------------------------------------------------ public routes
    async def landing(self, request: web.Request) -> web.StreamResponse:
        token = request.match_info["token"]
        if not TOKEN_RE.fullmatch(token):
            return self.state_page("not_found")
        if not self.page_limiter.allow(("page", self.client(request))):
            raise web.HTTPTooManyRequests(text="Too many requests")
        view = await self.store.resolve_link(token)
        if view.state != "ok":
            return self.state_page(view.state)
        file = view.file
        link = view.link
        assert file is not None and link is not None
        items = view.items or (file,)
        expiry = link.expires_at or file.expires_at
        rows = [("انقضا", short_time(expiry) if expiry else "بدون انقضا")]
        if len(items) == 1:
            rows = [("نام", e(file.name)), ("حجم", human_size(file.size)),
                    ("نوع", f"<code>{e(file.mime)}</code>"), *rows]
        else:
            rows = [("تعداد فایل", str(len(items))), ("حجم کل", human_size(sum(i.size for i in items))), *rows]
        if link.max_downloads:
            rows.append(("دانلود باقی‌مانده", str(max(0, link.max_downloads - link.downloads))))
        table = "".join(f"<tr><th>{k}</th><td class=name>{v}</td></tr>" for k, v in rows)
        tg_url = self.svc.telegram_url(link.tenant_id, token)
        tg_button = (f"<a class='btn dl' href='{e(tg_url)}' rel=nofollow>📥 دریافت در تلگرام</a>" if tg_url else "")
        brand = f"<p class=muted>{e(view.brand_name)}</p>" if view.brand_name else ""
        title = file.name if len(items) == 1 else f"{len(items)} فایل"
        if view.telegram_only:
            reason = ("برای دریافت این فایل باید در کانال‌های ربات عضو باشید؛ ربات عضویت را بررسی می‌کند."
                      if any(i.web_downloadable for i in items) else
                      "این فایل بزرگ است و مستقیم داخل تلگرام تحویل داده می‌شود (بدون محدودیت حجم).")
            report_link = f"<p class=muted><a href='/d/{e(token)}/report' rel=nofollow>🚩 گزارش این فایل</a></p>"
            return self.public_page(title, f"<div class=box>{brand}<h1>📄 {e(title)}</h1><table>{table}</table>"
                                           f"<p class=muted>{e(reason)}</p>"
                                           f"{tg_button or '<p class=bad>ربات در دسترس نیست.</p>'}"
                                           # The report link belongs INSIDE the box -- it sat after
                                           # </div> before, so it rendered outside the card (minor
                                           # visual finding from the 1.6.0 review).
                                           f"{report_link}</div>")
        error = "<p class=bad>رمز نادرست است.</p>" if request.query.get("e") == "1" else ""
        granted = not view.password_hash or self.grant_ok(link.id, request.cookies.get(COOKIE_GRANT, ""))
        if not granted:
            action = (f"<form method=post><input type=hidden name=csrf value={e(self.public_csrf_token(token))}>"
                      f"{error}<div class=field><label>رمز فایل</label>"
                      "<input type=password name=password required maxlength=128 autocomplete=off></div>"
                      "<button class=dl type=submit>⬇️ دانلود</button></form>")
        elif len(items) == 1:
            # The grant travels only as the cookie set by password(); it never needs to appear in
            # this URL, so this link is clean even for a password-protected single-file download.
            action = f"<a class='btn dl' href='/d/{e(token)}/raw' rel=nofollow>⬇️ دانلود</a>"
        else:
            entries = "".join(
                f"<tr><td class=name>{e(i.name)}</td><td>{human_size(i.size)}</td>"
                f"<td><a href='/d/{e(token)}/raw?i={n}' rel=nofollow>⬇️ دانلود</a></td></tr>"
                for n, i in enumerate(items))
            action = f"<table>{entries}</table>"
        alt = f"<p></p>{tg_button}" if tg_button and granted else ""
        report_link = f"<p class=muted><a href='/d/{e(token)}/report' rel=nofollow>🚩 گزارش این فایل</a></p>"
        return self.public_page(title, f"<div class=box>{brand}<h1>📄 {e(title)}</h1>"
                                       f"<table>{table}</table><p></p>{action}{alt}"
                                       # Same box-containment fix as the telegram_only branch above.
                                       f"{report_link}</div>")

    async def password(self, request: web.Request) -> web.StreamResponse:
        self.check_origin(request)
        token = request.match_info["token"]
        if not TOKEN_RE.fullmatch(token):
            return self.state_page("not_found")
        view = await self.store.resolve_link(token)
        if view.state != "ok" or view.link is None:
            return self.state_page(view.state)
        if not view.password_hash:
            raise web.HTTPSeeOther(f"/d/{token}/raw")
        client = self.client(request)
        if not self.password_limiter.allow((view.link.id, client)):
            raise web.HTTPTooManyRequests(text="Too many attempts; try again in 10 minutes")
        if not self.password_ip_limiter.allow(client):
            raise web.HTTPTooManyRequests(text="Too many attempts; try again in 10 minutes")
        form = await request.post()
        self.check_public_csrf(request, token, form)
        given = str(form.get("password", ""))[:128]
        ok = False
        if given:
            if not self.password_slots.acquire("global"):
                raise web.HTTPTooManyRequests(text="Server is busy; try again shortly")
            try:
                ok = await asyncio.to_thread(verify_password, given, view.password_hash)
            finally:
                self.password_slots.release("global")
        if ok:
            target = "" if len(view.items) > 1 else "/raw"  # a bundle returns to its file list
            # The grant now lives only in an HttpOnly cookie scoped to this one link's path, never
            # in the URL: a URL carrying a capability token can end up in browser history, a proxy
            # access log, or a chat/link-preview fetch; a cookie sent only by the browser does not.
            response = web.HTTPSeeOther(f"/d/{token}{target}")
            response.set_cookie(COOKIE_GRANT, self.grant(view.link.id), max_age=GRANT_SECONDS,
                               path=f"/d/{token}", httponly=True,
                               secure=self.svc.config.secure_cookies, samesite="Lax")
            raise response
        raise web.HTTPSeeOther(f"/d/{token}?e=1")

    # ------------------------------------------------------------------ public content report
    REPORT_REASONS = (
        ("spam", "اسپم یا تبلیغات ناخواسته"),
        ("malware", "فایل مخرب یا ناامن"),
        ("copyright", "نقض مالکیت/کپی‌رایت"),
        ("illegal", "محتوای غیرقانونی"),
        ("other", "دلیل دیگر"),
    )

    async def report_form(self, request: web.Request) -> web.StreamResponse:
        token = request.match_info["token"]
        if not TOKEN_RE.fullmatch(token):
            return self.state_page("not_found")
        if request.query.get("sent") == "1":
            # Shown right after a successful submission (see report() below) -- deliberately NOT
            # re-checking the link's current state first: once a report crosses the auto-hide
            # threshold, submitting THIS report may have just revoked this very link, and the
            # reporter must still see "thank you", not a confusing "this link was revoked" page.
            body = ("<div class=box><h1>🚩 گزارش ثبت شد</h1>"
                   "<p class=muted>از گزارش شما سپاسگزاریم؛ مدیر این ربات بررسی می‌کند.</p>"
                   f"<p></p><a class=ghost href='/d/{e(token)}'>↩️ بازگشت به فایل</a></div>")
            return self.public_page("گزارش ثبت شد", body)
        view = await self.store.resolve_link(token)
        if view.state != "ok" or view.file is None:
            return self.state_page(view.state)
        options = "".join(f"<option value={value}>{e(label)}</option>" for value, label in self.REPORT_REASONS)
        body = (f"<div class=box><h1>🚩 گزارش این فایل</h1>"
               f"<p class=muted>{e(view.file.name)}</p>"
               f"<form method=post><input type=hidden name=csrf value={e(self.public_csrf_token(token))}>"
               f"<div class=field><label>دلیل گزارش</label>"
               f"<select name=reason required>{options}</select></div>"
               "<div class=field><label>توضیح (اختیاری)</label>"
               "<textarea name=detail maxlength=500 rows=3></textarea></div>"
               "<button class=dl type=submit>ارسال گزارش</button></form>"
               f"<p></p><a class=ghost href='/d/{e(token)}'>↩️ انصراف</a></div>")
        return self.public_page("گزارش این فایل", body)

    async def report(self, request: web.Request) -> web.StreamResponse:
        self.check_origin(request)
        token = request.match_info["token"]
        if not TOKEN_RE.fullmatch(token):
            return self.state_page("not_found")
        view = await self.store.resolve_link(token)
        if view.state != "ok" or view.file is None or view.link is None:
            return self.state_page(view.state)
        client = self.client(request)
        if not self.report_limiter.allow((view.link.id, client)):
            raise web.HTTPTooManyRequests(text="Too many reports for this link; try again later")
        if not self.report_ip_limiter.allow(client):
            raise web.HTTPTooManyRequests(text="Too many reports; try again later")
        form = await request.post()
        self.check_public_csrf(request, token, form)
        reason = str(form.get("reason", "")).strip()
        if reason not in dict(self.REPORT_REASONS):
            raise web.HTTPSeeOther(f"/d/{token}/report")
        detail = str(form.get("detail", ""))[:500]
        await self.store.file_report(
            tenant_id=view.file.tenant_id, file_id=view.file.id, link_id=view.link.id,
            reason=reason, detail=detail, reporter_client=self.client_tag(request))
        reason_label = dict(self.REPORT_REASONS).get(reason, reason)
        # Counts DISTINCT reporters (finding F-02): one client re-posting the form -- the per-link
        # limit still allows several -- must not be able to take a file offline alone.
        reporters = await self.store.count_pending_reporters(tenant_id=view.file.tenant_id,
                                                             file_id=view.file.id)
        auto_hidden = False
        if reporters >= REPORT_AUTO_HIDE_THRESHOLD:
            # Put the file ON HOLD while a human reviews it: fully reversible from /panel/reports
            # ("release" or dismissing the reports) and leaves every link untouched, unlike the
            # old revoke. A no-op (False) once already held.
            auto_hidden = await self.svc.for_tenant(view.file.tenant_id).hold_file(
                view.file.id, actor="system:auto_hold")
        hide_note = (f" این فایل پس از گزارش {reporters} نفر به‌طور موقت از دسترس خارج شد"
                    " (از پنل قابل بازگردانی است)." if auto_hidden else "")
        owner_hook = self.svc.hooks.notify_tenant
        if owner_hook is not None:
            pending_for_owner = await self.store.count_pending_reports(tenant_id=view.file.tenant_id)
            # Caps how many Telegram messages one bot owner can be bombarded with: past the cap,
            # reports still get recorded (above) and admins are still told (below), but the owner
            # themself stops getting a new message per report.
            if pending_for_owner <= REPORT_OWNER_NOTIFY_CAP:
                try:
                    await owner_hook(view.file.tenant_id,
                                     f"🚩 گزارش جدید روی فایل «{view.file.name}»: {reason_label}."
                                     f"{hide_note} از پنل وب (/panel/reports) بررسی کنید.")
                except Exception:
                    logger.info("Owner report notification failed tenant_id=%s", view.file.tenant_id,
                               exc_info=True)
        admin_hook = self.svc.hooks.notify_admins
        if admin_hook is not None:
            try:
                # Unlike the owner, the platform admin is always told -- a bad-faith owner must
                # not be able to simply ignore reports against their own bot (finding #5: "only
                # the bot owner is notified; the platform admin gets nothing, and a malicious
                # owner can ignore the report").
                await admin_hook(f"🚩 گزارش جدید (ربات #{view.file.tenant_id}) روی فایل "
                                 f"«{view.file.name}»: {reason_label}.{hide_note} از /panel/reports بررسی کنید.")
            except Exception:
                logger.info("Admin report notification failed tenant_id=%s", view.file.tenant_id, exc_info=True)
        raise web.HTTPSeeOther(f"/d/{token}/report?sent=1")

    async def raw(self, request: web.Request) -> web.StreamResponse:
        token = request.match_info["token"]
        if not TOKEN_RE.fullmatch(token):
            return self.state_page("not_found")
        client = self.client(request)
        if not self.page_limiter.allow(("raw", client)):
            raise web.HTTPTooManyRequests(text="Too many requests")
        view = await self.store.resolve_link(token)
        link, file = view.link, view.file
        resume_key = (link.id, client) if link else None
        resumable = bool(resume_key and self.resume.get(resume_key, 0) > time.time())
        is_bundle = bool(view.items and len(view.items) > 1)
        bundle_granted = bool(is_bundle and resume_key and self.bundle_grant.get(resume_key, 0) > time.time())
        if view.state != "ok" and not (view.state == "exhausted" and (resumable or bundle_granted)):
            return self.state_page(view.state)
        assert link is not None and file is not None
        if view.password_hash and not self.grant_ok(link.id, request.cookies.get(COOKIE_GRANT, "")):
            raise web.HTTPSeeOther(f"/d/{token}")
        index = request.query.get("i", "0")
        items = view.items or (file,)
        if not is_uint(index) or int(index) >= len(items):
            return self.state_page("not_found")
        file = items[int(index)]
        if view.telegram_only or not file.web_downloadable:
            raise web.HTTPSeeOther(f"/d/{token}")  # the landing page offers delivery in Telegram
        if not self.svc.backend.exists(file.storage_key):
            logger.error("Stored blob missing tenant=%s file=%s", file.tenant_id, file.id)
            return self.state_page("missing")
        size = file.size
        etag = f'"{file.sha256[:32]}"'
        rng = parse_range(request.headers.get("Range"), size)
        if_range = request.headers.get("If-Range")
        if rng is not None and if_range and if_range != etag:
            rng = None  # the client's partial copy is of another version: send the whole file
        if rng == "invalid":
            raise web.HTTPRequestRangeNotSatisfiable(headers={"Content-Range": f"bytes */{size}"})
        start, end = (rng if isinstance(rng, tuple) else (0, size - 1))
        headers = {
            "Content-Type": file.mime if "/" in file.mime else "application/octet-stream",
            "Content-Disposition": content_disposition(file.name),
            "Accept-Ranges": "bytes", "ETag": etag, "Cache-Control": "private, no-store",
            "Content-Length": str(max(0, end - start + 1)),
            # The uploader chose the MIME type: if a browser ever renders the file anyway, it
            # runs sandboxed (no scripts, no same-origin access) on top of nosniff + attachment.
            "Content-Security-Policy": CSP + "; sandbox",
        }
        status = 206 if isinstance(rng, tuple) else 200
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        if request.method == "HEAD":
            return web.Response(status=status, headers=headers)
        # Every request counts as a download, except: the continuation (start > 0) of a transfer
        # this client already started (the limit cannot be bypassed by re-requesting from byte
        # 0), and — for a bundle link — any item once this client has already been charged once
        # for this same bundle (otherwise a multi-file bundle would only ever let ONE of its
        # files be fully downloaded under a small max_downloads).
        if not self.parallel.acquire(client):
            raise web.HTTPTooManyRequests(text="Too many parallel downloads")
        counted = False
        proceeding = False
        try:
            if bundle_granted:
                pass  # already charged for this bundle; this item rides along for free
            elif start == 0 or not resumable:
                if not await self.store.start_download(link.id, file_id=file.id):
                    return self.state_page("exhausted")
                counted = True
            proceeding = True
        finally:
            # Covers every early exit (the "exhausted" return above and any exception, including
            # a cancelled request): the slot is released here unless streaming is about to start,
            # in which case the later finally block (after the response) releases it instead.
            if not proceeding:
                self.parallel.release(client)
        sent = 0
        response = web.StreamResponse(status=status, headers=headers)
        apply_security_headers(request, response.headers)  # must happen before prepare() (B-01)
        try:
            await response.prepare(request)
            if size:
                async for chunk in self.svc.backend.read(file.storage_key, start, end):
                    await response.write(chunk)
                    sent += len(chunk)
            await response.write_eof()
        except (ConnectionResetError, ConnectionError):
            pass  # client went away; it may resume with a Range request
        finally:
            self.parallel.release(client)
            complete = sent == end - start + 1
            # A resume window is only granted when this transfer did NOT finish (the connection
            # was cut mid-stream): that is the one case an honest client needs to continue without
            # being charged a second download. A transfer that completed in full has nothing left
            # to resume, so no window is granted for it — closing the "burn one byte via Range,
            # then fetch the rest for free" bypass of max_downloads (the free continuation is only
            # reachable after a complete, uninterrupted response, which this now refuses to grant).
            if complete:
                self.resume.pop((link.id, client), None)
            else:
                self.resume[(link.id, client)] = time.time() + RESUME_SECONDS
                if len(self.resume) > 100_000:
                    now = time.time()
                    self.resume = {k: v for k, v in self.resume.items() if v > now}
            if counted and is_bundle:
                self.bundle_grant[(link.id, client)] = time.time() + BUNDLE_GRANT_SECONDS
                if len(self.bundle_grant) > 100_000:
                    now = time.time()
                    self.bundle_grant = {k: v for k, v in self.bundle_grant.items() if v > now}
            try:
                await self.store.finish_download(
                    link=link, client=self.client_tag(request), sent=sent, file_id=file.id,
                    status=("complete" if complete else "partial") + ("" if counted else "-resume"))
            except Exception:
                logger.warning("Recording a download failed", exc_info=True)
        return response

    async def css(self, _request: web.Request) -> web.Response:
        return web.Response(text=CSS, content_type="text/css",
                            headers={"Cache-Control": "public, max-age=3600"})

    async def js(self, _request: web.Request) -> web.Response:
        return web.Response(text=JS, content_type="text/javascript",
                            headers={"Cache-Control": "public, max-age=3600"})

    async def panel_root(self, _request: web.Request) -> web.Response:
        raise web.HTTPSeeOther("/panel/")

    async def health(self, _request: web.Request) -> web.Response:
        # Identifies this server, so the setup panel can tell it apart from another proxy target.
        return web.Response(text="ziko-media ok")

    def _legal_page(self, key: str) -> web.Response:
        """Renders a legal text (bot.py also sends the same ``key`` to Telegram users via /privacy
        or /terms) as a shareable web page -- added so a link to it can be given out, not just the
        in-chat command (the 1.6.0 review found no web page existed for either)."""
        text = (privacy_text(DEFAULT_LANGUAGE, encrypted=self.svc.config.encrypt_blobs)
                if key == "legal.privacy" else t(key, DEFAULT_LANGUAGE))
        title, _, rest = text.partition("</b>")
        title = re.sub(r"^[^<]*<b>", "", title).strip()
        paragraphs = "".join(f"<p>{e(p).replace(chr(10), '<br>')}</p>" for p in rest.strip().split("\n\n"))
        return self.public_page(title, f"<div class=box><h1>{e(title)}</h1>{paragraphs}</div>")

    async def privacy_page(self, _request: web.Request) -> web.Response:
        return self._legal_page("legal.privacy")

    async def terms_page(self, _request: web.Request) -> web.Response:
        return self._legal_page("legal.terms")

    async def health_json(self, _request: web.Request) -> web.Response:
        """Machine-readable health, with no session/CSRF required: an external uptime monitor
        (UptimeRobot and the like) or the operator's own CLI needs this reachable without a
        one-time Telegram login link. Deliberately reports no secrets, no per-tenant detail, and
        no fleet-size or version fingerprint either -- an uptime monitor only needs status/db_ok/
        disk_ok and the HTTP status code; anything beyond that is reconnaissance value handed to
        anyone who finds this URL, for no operational benefit."""
        import json as _json

        db_ok = True
        try:
            await self.store._fetchone("SELECT 1")  # noqa: SLF001 - a trivial liveness probe
        except Exception:
            db_ok = False
        try:
            _used, free = self.svc.backend.disk_usage()
            disk_free_mb = free // (1024 * 1024)
        except Exception:
            disk_free_mb = -1
        disk_ok = disk_free_mb < 0 or disk_free_mb >= 256  # same margin LocalBackend itself enforces
        body = {
            "status": "ok" if db_ok and disk_ok else "degraded",
            "db_ok": db_ok,
            "disk_ok": disk_ok,
        }
        return web.json_response(body, status=200 if body["status"] == "ok" else 503,
                                 dumps=lambda v: _json.dumps(v, ensure_ascii=False))

    # ------------------------------------------------------------------ panel: auth
    def _invalid_login_page(self) -> web.Response:
        return self.public_page("ورود ناموفق", "<div class=box><h1>لینک ورود نامعتبر است</h1>"
                                "<p class=muted>لینک یک‌بار مصرف است و ۱۰ دقیقه اعتبار دارد. "
                                "در ربات دوباره /panel را بفرستید.</p></div>", status=403)

    async def login(self, request: web.Request) -> web.StreamResponse:
        """Shows a confirmation page without spending the token.

        An automated fetch of this GET URL (a Telegram link-preview bot, a proxy access-log
        replay, antivirus link scanning) only renders this page; only the POST below, submitted
        by an actual browser, consumes the one-time token and creates a session.

        The token now arrives in the URL FRAGMENT (``#t=...``, see service.py::issue_login_url), not
        the query string, so it is never sent to this server on the GET and cannot show up in an
        access log, a proxy log, or a Referer header. That means this handler can no longer
        peek/validate the token server-side on first load -- /static/app.js (the ``JS`` constant,
        allowed by the CSP's script-src 'self'; an inline <script> would be blocked) reads
        ``location.hash`` and fills the hidden POST field instead; the real check still happens
        only in login_confirm() below, exactly as before. A legacy ``?t=...`` link already
        delivered before this change still works via the fallback path.
        """
        if not self.login_limiter.allow(self.client(request)):
            raise web.HTTPTooManyRequests(text="Too many login attempts")
        legacy_token = request.query.get("t", "")
        if legacy_token:
            if not TOKEN_RE.fullmatch(legacy_token) or not await self.store.peek_login_token(legacy_token):
                return self._invalid_login_page()
            return self.public_page("ورود به پنل", f"""<div class=box><h1>ورود به پنل مدیریت</h1>
                <p class=muted>برای ورود، همین دکمه را بزنید.</p>
                <form method=post action='/panel/login'>
                    <input type=hidden name=t value='{e(legacy_token)}'>
                    <button class=dl type=submit>ورود</button>
                </form></div>""")
        # No inline script here (blocked by the CSP, finding F-01): /static/app.js (loaded by
        # public_page) copies the fragment token into the form and un-hides it. The form starts
        # hidden so a missing/garbled fragment shows the "incomplete link" message instead.
        return self.public_page("ورود به پنل", """<div class=box><h1>ورود به پنل مدیریت</h1>
            <p class=muted>برای ورود، همین دکمه را بزنید.</p>
            <form method=post action='/panel/login' id=loginform hidden>
                <input type=hidden name=t id=loginform-t value=''>
                <button class=dl type=submit>ورود</button>
            </form>
            <p class=bad id=loginform-missing hidden>لینک ناقص است؛ دوباره از ربات /panel را بفرستید.</p>
            <noscript><p class=bad>برای ورود به پنل، جاوااسکریپت مرورگر را روشن کنید.</p></noscript>
        </div>""")

    async def login_confirm(self, request: web.Request) -> web.StreamResponse:
        if not self.login_limiter.allow(self.client(request)):
            raise web.HTTPTooManyRequests(text="Too many login attempts")
        form = await request.post()
        token = str(form.get("t", ""))
        result = None
        if TOKEN_RE.fullmatch(token):
            result = await self.store.consume_login_token(token, client=self.client_tag(request))
        if result is None:
            return self._invalid_login_page()
        sid, _session = result
        response = web.HTTPSeeOther("/panel/")
        response.set_cookie(COOKIE, sid, max_age=8 * 3600, path="/panel", httponly=True,
                            secure=self.svc.config.secure_cookies, samesite="Lax")
        raise response

    async def session(self, request: web.Request) -> Session:
        sid = request.cookies.get(COOKIE, "")
        session = await self.store.get_session(sid) if sid else None
        if session is None:
            raise web.HTTPSeeOther("/panel/signed-out")
        return session

    async def signed_out(self, _request: web.Request) -> web.Response:
        return self.public_page("خروج", "<div class=box><h1>برای ورود به پنل</h1>"
                                "<p>در ربات تلگرام دستور <code>/panel</code> را بفرستید و لینک ورود "
                                "یک‌بار مصرف را باز کنید.</p></div>", status=401)

    def check_origin(self, request: web.Request) -> None:
        """Rejects a cross-origin POST before it touches any state. Shared by every POST handler,
        including the public, session-less ones (/d/<token>, /d/<token>/report): those have no
        session and therefore no CSRF token to check, but a forged cross-site POST is exactly as
        possible against them as against a panel form, so the Origin check applies unconditionally
        rather than only when a session happens to exist."""
        origin = request.headers.get("Origin")
        if origin and origin != "null":
            expected = urlsplit(self.svc.config.public_url)
            got = urlsplit(origin)
            if (got.scheme, got.netloc) != (expected.scheme, expected.netloc):
                raise web.HTTPForbidden(text="cross-origin request refused")

    def public_csrf_token(self, link_token: str) -> str:
        """Session-less anti-CSRF token for the two public forms (/d/<token>, /d/<token>/report).

        check_origin() alone still lets a request through when the browser sends no Origin
        header (or "null", e.g. a request from a sandboxed iframe or some privacy-hardened
        browser setups) -- that gap is exactly as forgeable as a panel form with no CSRF token,
        so these session-less forms get one too, bound to the one link token they belong to
        (not to a session, since a public visitor has none).
        """
        return hmac.new(self.svc.config.secret_key, f"public-csrf:{link_token}".encode(),
                        hashlib.sha256).hexdigest()[:32]

    def check_public_csrf(self, request: web.Request, link_token: str, data: Any) -> None:
        expected = self.public_csrf_token(link_token)
        if not hmac.compare_digest(str(data.get("csrf", "")), expected):
            raise web.HTTPForbidden(text="invalid CSRF token")

    async def form(self, request: web.Request, session: Session) -> Any:
        """POST body after CSRF and same-origin checks."""
        self.check_origin(request)
        data = await request.post()
        if not hmac.compare_digest(str(data.get("csrf", "")), session.csrf):
            raise web.HTTPForbidden(text="invalid CSRF token")
        return data

    def tenant_of(self, session: Session, raw: Any) -> int:
        """The tenant a request may act on. Children are pinned to their own tenant."""
        value = str(raw or "").strip()
        if session.is_master:
            return parse_uint(value, 0)
        if value and value != str(session.scope):
            raise web.HTTPForbidden(text="not your tenant")
        return session.scope

    def actor(self, session: Session) -> str:
        return f"{'admin' if session.is_master else 'owner'}:{session.user_id}"

    # ------------------------------------------------------------------ panel: layout
    async def tenant_label(self, tenant_id: int) -> str:
        if tenant_id == 0:
            return "ربات مستر"
        bots = await self.bots()
        bot = next((b for b in bots if b["bot_id"] == tenant_id), None)
        return f"@{bot['username']}" if bot else f"ربات {tenant_id}"

    async def bots(self) -> list[dict[str, Any]]:
        hook = self.svc.hooks.list_bots
        return await hook() if hook else []

    async def selector(self, session: Session, tenant_id: int, path: str) -> str:
        if not session.is_master:
            return f"<span class=pill>{e(await self.tenant_label(tenant_id))}</span>"
        options = [(0, "ربات مستر")] + [(b["bot_id"], "@" + b["username"]) for b in await self.bots()]
        known = {t for t, _ in options}
        options += [(t, f"ربات {t}") for t in await self.store.tenant_ids() if t not in known]
        opts = "".join(f"<option value={t}{' selected' if t == tenant_id else ''}>{e(label)}</option>"
                       for t, label in options)
        return (f"<form method=get action='{e(path)}' class=row><select name=tenant>{opts}</select>"
                "<button class=ghost type=submit>نمایش</button></form>")

    def page(self, session: Session, active: str, title: str, body: str, *, tools: str = "",
             flash: str = "") -> web.Response:
        links = "".join(
            f"<a class='{'on' if key == active else ''}' href='/panel/{href}'>{label}</a>"
            for key, href, label in NAV if key != "bots" or session.is_master)
        who = "مدیر پلتفرم" if session.is_master else "مالک ربات"
        doc = (f"<!doctype html><html lang=fa dir=rtl><head><meta charset=utf-8>"
               f"<meta name=viewport content='width=device-width,initial-scale=1'>"
               f"<meta name=robots content='noindex,nofollow'><title>{e(title)} · ZIKO Media</title>"
               f"<link rel=stylesheet href='/static/app.css'>{SCRIPT_TAG}</head><body><div class=wrap>"
               f"<nav class=side><div class=logo>ZIKO Media</div>{links}"
               f"<form method=post action='/panel/logout'><input type=hidden name=csrf value='{e(session.csrf)}'>"
               f"<button class=ghost type=submit>خروج</button></form>"
               f"<p class=muted>{who} · {session.user_id}<br>v{e(__version__)}</p></nav>"
               f"<main class=main><div class=top><h1>{e(title)}</h1>{tools}</div>"
               f"{f'<div class=flash>{flash}</div>' if flash else ''}{body}</main></div></body></html>")
        return web.Response(text=doc, content_type="text/html")

    def csrf(self, session: Session) -> str:
        return f"<input type=hidden name=csrf value='{e(session.csrf)}'>"

    @staticmethod
    def cards(items: list[tuple[str, str]]) -> str:
        return "<div class=cards>" + "".join(
            f"<div class=card><b>{v}</b><span>{k}</span></div>" for k, v in items) + "</div>"

    # ------------------------------------------------------------------ panel: pages
    async def overview(self, request: web.Request) -> web.Response:
        session = await self.session(request)
        if session.is_master and not request.query.get("tenant"):
            stats = await self.store.global_stats()
            usage = await self.store.per_tenant_usage()
            bots = await self.bots()
            body = self.cards([
                ("فایل فعال", f"{stats['files']:,}"), ("فضای اشغال‌شده", human_size(stats["stored"])),
                ("حجم منطقی (بدون حذف تکراری)", human_size(stats["logical"])),
                ("دانلودها", f"{stats['downloads']:,}"), ("پهنای باند مصرفی", human_size(stats["bandwidth"])),
                ("ربات‌های زیرمجموعه", str(len(bots))), ("کاربران", f"{stats['users']:,}")])
            rows = ""
            labels = {0: "ربات مستر", **{b["bot_id"]: "@" + b["username"] for b in bots}}
            for tid, u in sorted(usage.items(), key=lambda kv: -kv[1]["stored"])[:15]:
                rows += (f"<tr><td><a href='/panel/files?tenant={tid}'>{e(labels.get(tid, str(tid)))}</a></td>"
                         f"<td>{u['files']:,}</td><td>{human_size(u['stored'])}</td><td>{u['downloads']:,}</td>"
                         f"<td>{human_size(u['bandwidth'])}</td></tr>")
            body += ("<h2>مصرف به تفکیک ربات</h2><div class=box><table><tr><th>ربات</th><th>فایل</th>"
                     f"<th>فضا</th><th>دانلود</th><th>پهنای باند</th></tr>{rows or '<tr><td>—</td></tr>'}</table></div>")
            body += await self.audit_table(await self.store.audit_global(limit=10), master=True, title="آخرین رویدادها")
            return self.page(session, "overview", "داشبورد پلتفرم", body,
                             tools=await self.selector(session, -1, "/panel/"))
        tenant = self.tenant_of(session, request.query.get("tenant"))
        files = self.svc.for_tenant(tenant)
        usage = await files.usage()
        settings = await files.settings()
        percent, quota_text = quota_line(usage["stored"], settings.quota_mb)
        body = self.cards([
            ("فایل فعال", f"{usage['files']:,}"), ("فضای اشغال‌شده", human_size(usage["stored"])),
            ("دانلودها", f"{usage['downloads']:,}"), ("پهنای باند مصرفی", human_size(usage["bandwidth"])),
            ("کاربران", f"{usage['users']:,}"), ("لینک فعال", f"{usage['links']:,}")])
        body += (f"<h2>سهمیه</h2><div class=box><div class=meter><i class=w{percent}></i></div>"
                 f"<p class=muted>{quota_text}</p>"
                 f"<p>وضعیت سرویس: {'<span class=bad>معلق</span>' if settings.suspended else '<span class=ok>فعال</span>'}"
                 f" · آپلود: {'همه' if settings.upload_policy == 'everyone' else 'فقط مالک'}</p></div>")
        recent, _ = await files.list_files(limit=8)
        body += "<h2>آخرین فایل‌ها</h2>" + self.files_table(session, tenant, recent, selectable=False)
        return self.page(session, "overview", "داشبورد", body,
                         tools=await self.selector(session, tenant, "/panel/"))

    def files_table(self, session: Session, tenant: int, records: list[FileRecord], *, selectable: bool) -> str:
        if not records:
            return "<div class=box><p class=muted>فایلی پیدا نشد.</p></div>"
        rows = ""
        for r in records:
            check = f"<td><input type=checkbox name=ids value={r.id}></td>" if selectable else ""
            state = ("<span class=bad>حذف‌شده</span>" if r.deleted_at else
                     f"<span class=pill>{e(r.kind)}</span>")
            rows += (f"<tr>{check}<td>#{r.id}</td><td class=name><a href='/panel/files/{r.id}?tenant={tenant}'>"
                     f"{e(r.name)}</a></td><td>{state}</td><td>{human_size(r.size)}</td>"
                     f"<td><code>{e(r.mime)}</code></td><td>{r.downloads:,}</td><td>{short_time(r.created_at)}</td>"
                     f"<td>{short_time(r.expires_at) if r.expires_at else 'بدون انقضا'}</td><td>{r.uploader_id}</td></tr>")
        head = "<th></th>" if selectable else ""
        return (f"<div class=box><table><tr>{head}<th>شناسه</th><th>نام</th><th>نوع</th><th>حجم</th><th>MIME</th>"
                f"<th>دانلود</th><th>آپلود</th><th>انقضا</th><th>کاربر</th></tr>{rows}</table></div>")

    async def files_page(self, request: web.Request) -> web.Response:
        session = await self.session(request)
        tenant = self.tenant_of(session, request.query.get("tenant"))
        q = request.query
        offset = parse_uint(q.get("offset", "0"), 0)
        uploader = parse_uint(q.get("uploader", ""))
        records, total = await self.svc.for_tenant(tenant).list_files(
            query=q.get("q", "")[:100], kind=q.get("kind", ""), status=q.get("status", "active"),
            order=q.get("order", "new"), uploader_id=uploader, limit=PAGE_SIZE, offset=offset)
        kinds = "".join(f"<option value={k}{' selected' if q.get('kind') == k else ''}>{k}</option>" for k in KINDS)
        statuses = "".join(f"<option value={k}{' selected' if q.get('status', 'active') == k else ''}>{v}</option>"
                           for k, v in (("active", "فعال"), ("expiring", "دارای انقضا"), ("deleted", "حذف‌شده"),
                                        ("all", "همه")))
        orders = "".join(f"<option value={k}{' selected' if q.get('order', 'new') == k else ''}>{v}</option>"
                         for k, v in (("new", "جدیدترین"), ("old", "قدیمی‌ترین"), ("big", "بزرگ‌ترین"),
                                      ("popular", "پردانلودترین"), ("expiry", "نزدیک‌ترین انقضا")))
        search = (f"<form method=get class='row box'><input type=hidden name=tenant value={tenant}>"
                  f"<input name=q placeholder='جست‌وجوی نام' value='{e(q.get('q', ''))}'>"
                  f"<select name=kind><option value=''>همه‌ی انواع</option>{kinds}</select>"
                  f"<select name=status>{statuses}</select><select name=order>{orders}</select>"
                  f"<input name=uploader placeholder='شناسه کاربر' value='{e(q.get('uploader', ''))}' size=12>"
                  "<button type=submit>فیلتر</button></form>")
        table = self.files_table(session, tenant, records, selectable=True)
        bulk = (f"<form method=post action='/panel/files/delete'>{self.csrf(session)}"
                f"<input type=hidden name=tenant value={tenant}>{table}"
                "<button class=danger type=submit>🗑 حذف موارد انتخاب‌شده</button></form>")
        nav = ""
        params = {k: v for k, v in q.items() if k != "offset"}
        if offset > 0:
            nav += f"<a href='?{e(urlencode({**params, 'offset': max(0, offset - PAGE_SIZE)}))}'>« قبلی</a> "
        if offset + PAGE_SIZE < total:
            nav += f"<a href='?{e(urlencode({**params, 'offset': offset + PAGE_SIZE}))}'>بعدی »</a>"
        body = search + f"<p class=muted>{total:,} فایل</p>" + bulk + f"<p>{nav}</p>"
        return self.page(session, "files", "مدیریت فایل‌ها", body,
                         tools=await self.selector(session, tenant, "/panel/files"),
                         flash=e(request.query.get("done", "")))

    async def file_detail(self, request: web.Request, *, flash: str = "") -> web.Response:
        session = await self.session(request)
        tenant = self.tenant_of(session, request.query.get("tenant"))
        files = self.svc.for_tenant(tenant)
        file_id = request.match_info["file_id"]
        if not flash:
            reveal = request.query.get("reveal", "")
            flash = (reveal and self.pop_reveal(reveal)) or e(request.query.get("done", ""))
        record = await files.get_file(int(file_id), include_deleted=True) if is_uint(file_id) else None
        if record is None:
            raise web.HTTPNotFound(text="file not found")
        info = [("نام", e(record.name)), ("حجم", human_size(record.size)), ("MIME", f"<code>{e(record.mime)}</code>"),
                ("نوع", e(record.kind)), ("SHA-256", f"<code>{e(record.sha256[:16])}…</code>"),
                ("آپلود", f"{short_time(record.created_at)} · کاربر {record.uploader_id}"),
                ("انقضا", short_time(record.expires_at) if record.expires_at else "بدون انقضا"),
                ("دانلود", f"{record.downloads:,} · {human_size(record.bytes_served)}"),
                ("وضعیت", "<span class=bad>حذف‌شده</span>" if record.deleted_at else "<span class=ok>فعال</span>")]
        body = "<div class=box><table>" + "".join(f"<tr><th>{k}</th><td class=name>{v}</td></tr>" for k, v in info) + \
               "</table></div>"
        if not record.deleted_at:
            body += (f"<h2>ساخت لینک جدید</h2><form method=post action='/panel/files/{record.id}/link' class='box'>"
                     f"{self.csrf(session)}<input type=hidden name=tenant value={tenant}><div class=row>"
                     f"<div class=field><label>انقضا (روز، خالی = مثل فایل)</label><input name=days type=number min=1 "
                     f"max={self.svc.config.max_expiry_days}></div>"
                     "<div class=field><label>سقف دانلود (خالی = نامحدود)</label><input name=limit type=number min=1></div>"
                     "<div class=field><label>رمز (اختیاری)</label><input name=password type=password maxlength=128 "
                     "autocomplete=new-password></div></div><button type=submit>🔗 ساخت لینک</button></form>")
            body += (f"<h2>تغییر انقضای فایل</h2><form method=post action='/panel/files/{record.id}/expiry' class='box row'>"
                     f"{self.csrf(session)}<input type=hidden name=tenant value={tenant}>"
                     f"<input name=days type=number min=0 max={self.svc.config.max_expiry_days} required "
                     "placeholder='روز از امروز؛ ۰ = بدون انقضا'><button type=submit>ذخیره</button></form>")
            body += (f"<form method=post action='/panel/files/delete' class=box>{self.csrf(session)}"
                     f"<input type=hidden name=tenant value={tenant}><input type=hidden name=ids value={record.id}>"
                     "<button class=danger type=submit>🗑 حذف فایل و همه‌ی لینک‌ها</button></form>")
        body += "<h2>لینک‌ها</h2>" + self.links_table(session, tenant, await files.list_links(file_id=record.id))
        return self.page(session, "files", f"فایل #{record.id}", body, flash=flash,
                         tools=f"<a href='/panel/files?tenant={tenant}'>بازگشت به فایل‌ها</a>")

    def links_table(self, session: Session, tenant: int, links: list[tuple[Any, str]]) -> str:
        if not links:
            return "<div class=box><p class=muted>لینکی وجود ندارد.</p></div>"
        now = iso(self.store.clock())
        rows = ""
        for link, name in links:
            if link.revoked_at:
                state = "<span class=bad>باطل</span>"
            elif link.expires_at and link.expires_at <= now:
                state = "<span class=warn>منقضی</span>"
            elif link.max_downloads and link.downloads >= link.max_downloads:
                state = "<span class=warn>سقف پر</span>"
            else:
                state = "<span class=ok>فعال</span>"
            revoke = "" if link.revoked_at else (
                f"<form method=post action='/panel/links/revoke' class=inline>{self.csrf(session)}"
                f"<input type=hidden name=tenant value={tenant}><input type=hidden name=link value={link.id}>"
                "<button class=ghost type=submit>باطل کردن</button></form>")
            rows += (f"<tr><td>#{link.id}</td><td class=name><a href='/panel/files/{link.file_id}?tenant={tenant}'>"
                     f"{e(name)}</a></td><td>{state}</td><td>{'🔒' if link.has_password else '—'}</td>"
                     f"<td>{link.downloads}{('/' + str(link.max_downloads)) if link.max_downloads else ''}</td>"
                     f"<td>{short_time(link.expires_at) if link.expires_at else 'بدون انقضا'}</td>"
                     f"<td>{short_time(link.created_at)}</td><td>{revoke}</td></tr>")
        return ("<div class=box><table><tr><th>لینک</th><th>فایل</th><th>وضعیت</th><th>رمز</th><th>دانلود</th>"
                f"<th>انقضا</th><th>ساخت</th><th></th></tr>{rows}</table>"
                "<p class=muted>آدرس لینک‌ها فقط هنگام ساخت نمایش داده می‌شود (فقط هش آن ذخیره است).</p></div>")

    async def links_page(self, request: web.Request) -> web.Response:
        session = await self.session(request)
        tenant = self.tenant_of(session, request.query.get("tenant"))
        active = request.query.get("active") == "1"
        links = await self.svc.for_tenant(tenant).list_links(active_only=active, limit=200)
        toggle = (f"<p><a href='?tenant={tenant}&active={'0' if active else '1'}'>"
                  f"{'نمایش همه' if active else 'فقط لینک‌های فعال'}</a></p>")
        return self.page(session, "links", "مدیریت لینک‌ها", toggle + self.links_table(session, tenant, links),
                         tools=await self.selector(session, tenant, "/panel/links"),
                         flash=e(request.query.get("done", "")))

    async def users_page(self, request: web.Request) -> web.Response:
        session = await self.session(request)
        tenant = self.tenant_of(session, request.query.get("tenant"))
        users = await self.svc.for_tenant(tenant).list_users(limit=200)
        rows = ""
        for u in users:
            action = "unban" if u["banned"] else "ban"
            rows += (f"<tr><td>{u['user_id']}</td><td>{u['files']}</td><td>{u['uploads']}</td>"
                     f"<td>{short_time(u['first_seen'])}</td><td>{short_time(u['last_seen'])}</td>"
                     f"<td>{'<span class=bad>مسدود</span>' if u['banned'] else '<span class=ok>مجاز</span>'}</td>"
                     f"<td><a href='/panel/files?tenant={tenant}&uploader={u['user_id']}'>فایل‌ها</a></td>"
                     f"<td><form method=post action='/panel/users/ban' class=inline>{self.csrf(session)}"
                     f"<input type=hidden name=tenant value={tenant}><input type=hidden name=user value={u['user_id']}>"
                     f"<input type=hidden name=action value={action}><button class=ghost type=submit>"
                     f"{'رفع مسدودی' if u['banned'] else 'مسدود کردن'}</button></form></td></tr>")
        body = ("<div class=box><table><tr><th>کاربر</th><th>فایل فعال</th><th>آپلود</th><th>اولین بار</th>"
                f"<th>آخرین بار</th><th>وضعیت</th><th></th><th></th></tr>{rows or '<tr><td>—</td></tr>'}</table></div>")
        return self.page(session, "users", "کاربران", body,
                         tools=await self.selector(session, tenant, "/panel/users"),
                         flash=e(request.query.get("done", "")))


    async def reports_page(self, request: web.Request) -> web.Response:
        session = await self.session(request)
        tenant = self.tenant_of(session, request.query.get("tenant"))
        scope = None if session.is_master else tenant
        offset = parse_uint(request.query.get("offset", ""), 0)
        total = await self.store.count_pending_reports(tenant_id=scope)
        reports = await self.store.list_pending_reports(tenant_id=scope, limit=PAGE_SIZE, offset=offset)
        reason_labels = dict(self.REPORT_REASONS)
        rows = ""
        for r in reports:
            # r.file_name comes from list_pending_reports()'s own join -- no more one get_file()
            # call per row (N+1, fixed in 1.6.1). A file already hard-removed would show as the
            # fallback "فایل #id"; a soft-deleted one (the normal case) still has its name.
            name = e(r.file_name) if r.file_name else f"فایل #{r.file_id}"
            if r.file_held:
                name += " <span class='pill warn'>⏸ در انتظار بررسی</span>"
            detail = f"<br><span class=muted>{e(r.detail)}</span>" if r.detail else ""
            release = ("<form method=post action='/panel/reports/resolve' class=inline>"
                       f"{self.csrf(session)}<input type=hidden name=tenant value={tenant}>"
                       f"<input type=hidden name=report value={r.id}><input type=hidden name=action value=release>"
                       "<button class=ghost type=submit>▶️ بازگرداندن فایل</button></form>") if r.file_held else ""
            rows += (f"<tr><td>{short_time(r.reported_at)}</td>"
                     f"<td><a href='/panel/files/{r.file_id}?tenant={r.tenant_id}'>{name}</a></td>"
                     f"<td>{e(reason_labels.get(r.reason, r.reason))}{detail}</td>"
                     f"<td><form method=post action='/panel/reports/resolve' class=inline>{self.csrf(session)}"
                     f"<input type=hidden name=tenant value={tenant}><input type=hidden name=report value={r.id}>"
                     "<input type=hidden name=action value=resolve>"
                     f"<button class=ghost type=submit>بررسی شد</button></form>{release}"
                     f"<form method=post action='/panel/reports/resolve' class=inline>{self.csrf(session)}"
                     f"<input type=hidden name=tenant value={tenant}><input type=hidden name=report value={r.id}>"
                     "<input type=hidden name=action value=dismiss>"
                     "<button class=ghost type=submit>رد گزارش</button></form>"
                     f"<form method=post action='/panel/reports/resolve' class=inline>{self.csrf(session)}"
                     f"<input type=hidden name=tenant value={tenant}><input type=hidden name=report value={r.id}>"
                     "<input type=hidden name=action value=disable_link>"
                     "<button class=ghost type=submit>🔒 غیرفعال‌کردن لینک</button></form>"
                     # data-confirm is handled by /static/app.js; an inline onclick= would be
                     # silently blocked by the CSP (finding F-10) and delete with no prompt.
                     "<form method=post action='/panel/reports/resolve' class=inline "
                     f"data-confirm='این فایل حذف شود؟'>{self.csrf(session)}"
                     f"<input type=hidden name=tenant value={tenant}><input type=hidden name=report value={r.id}>"
                     "<input type=hidden name=action value=delete_file>"
                     "<button class=danger type=submit>🗑 حذف فایل</button></form></td></tr>")
        body = ("<div class=box><table><tr><th>تاریخ</th><th>فایل</th><th>دلیل</th><th></th></tr>"
                f"{rows or '<tr><td colspan=4 class=muted>گزارشی در انتظار نیست.</td></tr>'}</table></div>")
        nav = ""
        if offset > 0:
            nav += f"<a href='?{e(urlencode({'tenant': tenant, 'offset': max(0, offset - PAGE_SIZE)}))}'>« قبلی</a> "
        if offset + PAGE_SIZE < total:
            nav += f"<a href='?{e(urlencode({'tenant': tenant, 'offset': offset + PAGE_SIZE}))}'>بعدی »</a>"
        body = f"<p class=muted>{total:,} گزارش در انتظار</p>" + body + f"<p>{nav}</p>"
        return self.page(session, "reports", "گزارش‌های تخلف", body,
                         tools=await self.selector(session, tenant, "/panel/reports"),
                         flash=e(request.query.get("done", "")))

    async def do_resolve_report(self, request: web.Request) -> web.StreamResponse:
        session = await self.session(request)
        data = await self.form(request, session)
        tenant = self.tenant_of(session, data.get("tenant"))
        report_id = str(data.get("report", "")).strip()
        action = str(data.get("action", "")).strip()
        if not is_uint(report_id) or action not in {"resolve", "dismiss", "disable_link", "delete_file", "release"}:
            raise self.back("/panel/reports", tenant, "درخواست نامعتبر بود.")
        report = await self.store.get_report(int(report_id))
        if report is None or (not session.is_master and report.tenant_id != tenant):
            raise self.back("/panel/reports", tenant, "این گزارش پیدا نشد.")
        # The two direct actions (finding #5 of the 1.6.0 review: "no action is possible from the
        # same page -- only mark reviewed or dismiss") take effect on the FILE/LINK first, then
        # fall through to resolve_report() below exactly like "resolve" -- taking action on a
        # report IS resolving it, there is no separate un-acted-but-handled state to track.
        if action == "disable_link":
            await self.svc.for_tenant(report.tenant_id).revoke_link(report.link_id, actor=self.actor(session))
            action = "resolve"
        elif action == "delete_file":
            await self.svc.delete_files(self.svc.for_tenant(report.tenant_id), [report.file_id],
                                        actor=self.actor(session))
            action = "resolve"
        elif action == "release":
            # The reports behind an automatic hold were judged unfounded: lift the hold (every
            # link works again, unchanged) and dismiss ALL pending reports on that file, so the
            # same reports cannot immediately re-trigger the hold.
            files = self.svc.for_tenant(report.tenant_id)
            released = await files.release_file(report.file_id, actor=self.actor(session))
            count = await self.store.dismiss_pending_reports_for_file(
                tenant_id=report.tenant_id, file_id=report.file_id, resolved_by=session.user_id)
            done = (f"فایل دوباره در دسترس است؛ {count} گزارش رد شد." if released
                    else f"{count} گزارش رد شد.")
            raise self.back("/panel/reports", tenant, done)
        result = await self.store.resolve_report(
            int(report_id), resolved_by=session.user_id, dismiss=action == "dismiss")
        if result is not None and action == "dismiss":
            # Dismissing reports can drop a held file back below the threshold: release it then,
            # so "dismiss" never leaves a file stuck offline with no reports left to explain it.
            remaining = await self.store.count_pending_reporters(tenant_id=report.tenant_id,
                                                                 file_id=report.file_id)
            if remaining < REPORT_AUTO_HIDE_THRESHOLD:
                await self.svc.for_tenant(report.tenant_id).release_file(
                    report.file_id, actor=self.actor(session))
        if result is None:
            done = "این گزارش قبلاً رسیدگی شده بود."
        elif data.get("action") == "disable_link":
            done = "لینک غیرفعال شد و گزارش بررسی‌شده علامت‌گذاری شد."
        elif data.get("action") == "delete_file":
            done = "فایل حذف شد و گزارش بررسی‌شده علامت‌گذاری شد."
        else:
            done = "گزارش بررسی‌شده علامت‌گذاری شد." if action == "resolve" else "گزارش رد شد."
        raise self.back("/panel/reports", tenant, done)

    async def bots_page(self, request: web.Request) -> web.Response:
        session = await self.session(request)
        if not session.is_master:
            raise web.HTTPForbidden(text="platform administrators only")
        usage = await self.store.per_tenant_usage()
        rows = ""
        for b in await self.bots():
            tid = b["bot_id"]
            u = usage.get(tid, {"files": 0, "stored": 0, "downloads": 0, "bandwidth": 0})
            settings = await self.svc.for_tenant(tid).settings()
            bot_form = (f"<form method=post action='/panel/bots/toggle' class=inline>{self.csrf(session)}"
                        f"<input type=hidden name=bot value={tid}><input type=hidden name=enable "
                        f"value={'0' if b['enabled'] else '1'}><button class='{'danger' if b['enabled'] else ''}' "
                        f"type=submit>{'تعلیق ربات' if b['enabled'] else 'فعال‌سازی ربات'}</button></form>")
            files_form = (f"<form method=post action='/panel/tenants/suspend' class=inline>{self.csrf(session)}"
                          f"<input type=hidden name=tenant value={tid}><input type=hidden name=suspend "
                          f"value={'0' if settings.suspended else '1'}><button class=ghost type=submit>"
                          f"{'فعال‌سازی فایل' if settings.suspended else 'تعلیق فایل'}</button></form>")
            rows += (f"<tr><td>@{e(b['username'])}</td><td>{tid}</td><td>{b['user_id']}</td>"
                     f"<td>{'<span class=ok>فعال</span>' if b['enabled'] else '<span class=bad>معلق</span>'} "
                     f"<span class=pill>{e(b.get('runtime', ''))}</span></td>"
                     f"<td>{'<span class=bad>معلق</span>' if settings.suspended else 'فعال'}</td>"
                     f"<td><a href='/panel/files?tenant={tid}'>{u['files']:,}</a></td><td>{human_size(u['stored'])}</td>"
                     f"<td>{u['downloads']:,}</td><td>{bot_form} {files_form}</td></tr>")
        body = ("<div class=box><table><tr><th>ربات</th><th>Bot ID</th><th>مالک</th><th>ربات</th><th>سرویس فایل</th>"
                f"<th>فایل</th><th>فضا</th><th>دانلود</th><th></th></tr>{rows or '<tr><td>—</td></tr>'}</table>"
                "<p class=muted>تعلیق ربات، ربات زیرمجموعه را متوقف میکند و دادهها حذف نمیشوند. "
                "تعلیق فایل فقط لینکها و آپلود همان ربات را متوقف میکند.</p></div>")
        return self.page(session, "bots", "ربات‌های زیرمجموعه", body, flash=e(request.query.get("done", "")))

    async def storage_page(self, request: web.Request) -> web.Response:
        session = await self.session(request)
        tenant = self.tenant_of(session, request.query.get("tenant"))
        files = self.svc.for_tenant(tenant)
        usage, settings = await files.usage(), await files.settings()
        percent, quota_text = quota_line(usage["stored"], settings.quota_mb)
        web_note = (f"فایل‌های تا {settings.web_limit_mb:,} مگ روی سرور ذخیره می‌شوند و لینک وب دارند؛ "
                   "بزرگ‌ترها فقط داخل تلگرام تحویل داده می‌شوند و فضای سرور مصرف نمی‌کنند."
                   if settings.web_limit_mb else
                   "این ربات فقط تلگرام است: هیچ فایلی روی سرور ذخیره نمی‌شود و لینک وب ساخته نمی‌شود.")
        body = (f"<div class=box><h2>سهمیه‌ی این ربات</h2><div class=meter><i class=w{percent}></i></div>"
                f"<p>{quota_text} · {usage['files']:,} فایل · سقف هر فایل: {size_cap(settings.max_file_mb)}</p>"
                f"<p class=muted>{web_note}</p>"
                "<p class=muted>فایل‌های تکراری یک ربات فقط یک‌بار ذخیره می‌شوند؛ فضا به تفکیک هر ربات "
                "حساب می‌شود و بین ربات‌ها اشتراکی ندارد.</p></div>")
        if session.is_master:
            used, free = self.svc.backend.disk_usage()
            stats = await self.store.global_stats()
            body += (f"<div class=box><h2>پیکربندی سرور</h2><table>"
                     f"<tr><th>Backend</th><td>{e(self.svc.backend.name)}</td></tr>"
                     f"<tr><th>فضای آزاد دیسک</th><td>{human_size(free)}</td></tr>"
                     f"<tr><th>کل فایل‌ها (پس از حذف تکراری)</th><td>{human_size(stats['stored'])}</td></tr>"
                     f"<tr><th>سقف پیش‌فرض هر ربات</th><td>{quota_line(0, self.svc.config.tenant_quota_mb)[1]}</td></tr>"
                     f"<tr><th>سقف لینک وب</th><td>{self.svc.config.max_file_mb:,} MB"
                     f"{' (Bot API محلی)' if self.svc.config.bot_api_url else ''}</td></tr></table></div>")
        return self.page(session, "storage", "فضای ذخیره‌سازی", body,
                         tools=await self.selector(session, tenant, "/panel/storage"))

    async def analytics_page(self, request: web.Request) -> web.Response:
        session = await self.session(request)
        tenant = self.tenant_of(session, request.query.get("tenant"))
        files = self.svc.for_tenant(tenant)
        series = await files.downloads_by_day(30)
        days = {d: (n, b) for d, n, b in series}
        today = self.store.clock()
        labels = [iso(today - timedelta(days=i))[:10] for i in range(29, -1, -1)]
        peak = max([days.get(d, (0, 0))[0] for d in labels] + [1])
        bars = ""
        for i, d in enumerate(labels):
            n = days.get(d, (0, 0))[0]
            h = round(150 * n / peak)
            bars += (f"<rect x='{i * 20 + 2}' y='{160 - h}' width='16' height='{h}' rx='3' fill='#7c5cff'>"
                     f"<title>{d}: {n}</title></rect>")
        chart = (f"<div class=box><svg viewBox='0 0 600 170' width='100%' height='200' role=img "
                 f"aria-label='downloads per day'>{bars}<line x1='0' y1='160' x2='600' y2='160' stroke='#2a3058'/>"
                 f"</svg><p class=muted>دانلودهای ۳۰ روز اخیر (بیشینه‌ی روزانه: {peak if series else 0})</p></div>")
        total_n = sum(n for _, n, _ in series)
        total_b = sum(b for _, _, b in series)
        body = self.cards([("دانلود ۳۰ روز", f"{total_n:,}"), ("پهنای باند ۳۰ روز", human_size(total_b))]) + chart
        body += "<h2>پردانلودترین فایل‌ها</h2>" + self.files_table(session, tenant, await files.top_files(10),
                                                                     selectable=False)
        return self.page(session, "analytics", "آمار دانلود", body,
                         tools=await self.selector(session, tenant, "/panel/analytics"))

    async def expiration_page(self, request: web.Request) -> web.Response:
        session = await self.session(request)
        tenant = self.tenant_of(session, request.query.get("tenant"))
        files = self.svc.for_tenant(tenant)
        settings = await files.settings()
        soon, total = await files.list_files(status="expiring", order="expiry", limit=50)
        body = (f"<form method=post action='/panel/settings' class=box>{self.csrf(session)}"
                f"<input type=hidden name=tenant value={tenant}><input type=hidden name=only value=expiry>"
                f"<div class=field><label>انقضای پیش‌فرض فایل‌های جدید (روز؛ ۰ = بدون انقضا؛ حداکثر "
                f"{self.svc.config.max_expiry_days})</label><input name=default_expiry_days type=number min=0 "
                f"max={self.svc.config.max_expiry_days} value={settings.default_expiry_days}></div>"
                "<button type=submit>ذخیره</button><p class=muted>فایل‌های منقضی و لینک‌هایشان به‌صورت خودکار "
                "پاک می‌شوند؛ پاک‌سازی هر چند دقیقه اجرا می‌شود.</p></form>")
        body += f"<h2>نزدیک به انقضا ({total:,})</h2>" + self.files_table(session, tenant, soon, selectable=False)
        return self.page(session, "expiration", "مدیریت انقضا", body,
                         tools=await self.selector(session, tenant, "/panel/expiration"),
                         flash=e(request.query.get("done", "")))

    async def settings_page(self, request: web.Request) -> web.Response:
        session = await self.session(request)
        tenant = self.tenant_of(session, request.query.get("tenant"))
        s = await self.svc.for_tenant(tenant).settings()
        cfg = self.svc.config

        def sel(name: str, options: list[tuple[str, str]], current: str) -> str:
            return f"<select name={name}>" + "".join(
                f"<option value={k}{' selected' if k == current else ''}>{v}</option>" for k, v in options) + "</select>"

        per_user_quota = s.per_user_quota_mb or ""
        master_only = ""
        if session.is_master:
            current = "" if s.custom_quota_mb is None else str(s.custom_quota_mb)
            master_only = (f"<div class=field><label>سهمیه‌ی فضای سرور (MB؛ ۰ = نامحدود؛ خالی = پیش‌فرض "
                           f"{cfg.tenant_quota_mb})</label>"
                           f"<input name=quota_mb type=number min=0 value='{current}'></div>")
        body = (f"<form method=post action='/panel/settings' class=box>{self.csrf(session)}"
                f"<input type=hidden name=tenant value={tenant}>"
                f"<div class=field><label>سرویس فایل در این ربات</label>"
                f"{sel('enabled', [('1', 'فعال'), ('0', 'خاموش (رفتار قبلی ربات)')], '1' if s.enabled else '0')}</div>"
                f"<div class=field><label>چه کسی می‌تواند فایل بفرستد؟</label>"
                f"{sel('upload_policy', [('owner', 'فقط مالک'), ('everyone', 'همه‌ی کاربران ربات')], s.upload_policy)}</div>"
                f"<div class=field><label>سقف حجم هر فایل (MB؛ خالی = نامحدود تا سقف تلگرام)</label>"
                f"<input name=max_file_mb type=number min=0 max=4000 value='{s.custom_max_file_mb or ''}' "
                f"placeholder='نامحدود'></div>"
                f"<div class=field><label>ضد کپی (فایل تحویلی در تلگرام قابل فوروارد و ذخیره نباشد)</label>"
                f"{sel('protect_content', [('0', 'خاموش'), ('1', 'روشن')], '1' if s.protect_content else '0')}</div>"
                f"<div class=field><label>حذف خودکار فایل تحویلی در تلگرام</label>"
                f"{sel('autodelete_seconds', [(str(v), t) for v, t in AUTODELETE], str(s.autodelete_seconds))}</div>"
                f"<div class=field><label>سهمیه‌ی هر کاربر وقتی آپلود برای همه باز است (MB؛ خالی = نامحدود)</label>"
                f"<input name=per_user_quota_mb type=number min=0 value='{per_user_quota}'></div>"
                f"<div class=field><label>انقضای پیش‌فرض (روز؛ ۰ = بدون انقضا)</label><input name=default_expiry_days "
                f"type=number min=0 max={cfg.max_expiry_days} value={s.default_expiry_days}></div>{master_only}"
                f"<div class=field><label>نام نمایشی (برند) در صفحه‌ی دانلود و پیام ربات</label>"
                f"<input name=brand_name maxlength=64 value='{e(s.brand_name)}'></div>"
                f"<div class=field><label>حذف پیام اصلی کاربر پس از ذخیره</label>"
                f"{sel('delete_original', [('1', 'بله'), ('0', 'خیر')], '1' if s.delete_original else '0')}</div>"
                "<button type=submit>ذخیره‌ی تنظیمات</button></form>")
        return self.page(session, "settings", "تنظیمات", body,
                         tools=await self.selector(session, tenant, "/panel/settings"),
                         flash=e(request.query.get("done", "")))

    async def audit_table(self, rows: list[dict[str, Any]], *, master: bool, title: str = "") -> str:
        if not rows:
            return f"{f'<h2>{title}</h2>' if title else ''}<div class=box><p class=muted>رویدادی ثبت نشده است.</p></div>"
        cells = []
        for r in rows:
            tenant_cell = f"<td>{r['tenant_id']}</td>" if master else ""
            cells.append(f"<tr><td>{short_time(r['at'])}</td>{tenant_cell}<td>{e(r['actor'])}</td>"
                         f"<td><code>{e(r['action'])}</code></td><td>{e(r['target'])}</td>"
                         f"<td class=name>{e(r['detail'])}</td></tr>")
        body = "".join(cells)
        head = "<th>ربات</th>" if master else ""
        return (f"{f'<h2>{title}</h2>' if title else ''}<div class=box><table><tr><th>زمان (UTC)</th>{head}"
                f"<th>انجام‌دهنده</th><th>رویداد</th><th>هدف</th><th>جزئیات</th></tr>{body}</table></div>")

    async def logs_page(self, request: web.Request) -> web.Response:
        session = await self.session(request)
        if session.is_master and not request.query.get("tenant"):
            rows = await self.store.audit_global(limit=300)
            body = await self.audit_table(rows, master=True)
            tenant = -1
        else:
            tenant = self.tenant_of(session, request.query.get("tenant"))
            body = await self.audit_table(await self.svc.for_tenant(tenant).audit_log(limit=300), master=False)
        return self.page(session, "logs", "گزارش رویدادها (Audit)", body,
                         tools=await self.selector(session, tenant, "/panel/logs"))

    async def security_page(self, request: web.Request) -> web.Response:
        session = await self.session(request)
        sessions = await self.store.list_sessions(session.scope)
        rows = "".join(f"<tr><td>{s['user_id']}</td><td>{short_time(s['created_at'])}</td>"
                       f"<td>{short_time(s['expires_at'])}</td><td><code>{e(s['client'])}</code></td></tr>"
                       for s in sessions if s["user_id"] == session.user_id or session.is_master)
        body = ("<div class=box><h2>نشست‌های فعال</h2><table><tr><th>کاربر</th><th>ورود</th><th>انقضا</th>"
                f"<th>شناسه‌ی کلاینت</th></tr>{rows}</table>"
                f"<form method=post action='/panel/security/revoke'>{self.csrf(session)}"
                "<button class=danger type=submit>خروج از همه‌ی نشست‌های من</button></form></div>")
        body += ("<div class=box><h2>چگونه محافظت می‌شود</h2><ul>"
                 "<li>لینک‌ها ۱۹۲ بیت تصادفی‌اند و فقط هش SHA-256 آن‌ها ذخیره می‌شود.</li>"
                 "<li>رمز لینک‌ها با scrypt ذخیره می‌شود؛ تلاش‌های رمز و درخواست‌ها برای هر IP محدود است.</li>"
                 "<li>هر ربات فقط به فایل‌ها، کاربران و گزارش‌های خودش دسترسی دارد.</li>"
                 "<li>ورود به پنل فقط با لینک یک‌بار مصرف از ربات؛ نشست ۸ ساعته و فرم‌ها با توکن CSRF.</li>"
                 "<li>فایل‌ها همیشه به‌صورت پیوست دانلود می‌شوند و مسیر ذخیره‌سازی هرگز نمایش داده نمی‌شود.</li>"
                 "</ul></div>")
        return self.page(session, "security", "امنیت", body)

    # ------------------------------------------------------------------ panel: actions
    def back(self, path: str, tenant: int, done: str) -> web.HTTPSeeOther:
        return web.HTTPSeeOther(f"{path}?" + urlencode({"tenant": tenant, "done": done}))

    async def do_delete(self, request: web.Request) -> web.StreamResponse:
        session = await self.session(request)
        data = await self.form(request, session)
        tenant = self.tenant_of(session, data.get("tenant"))
        ids = [int(v) for v in data.getall("ids", []) if is_uint(str(v))][:500]
        if ids:
            await self.svc.delete_files(self.svc.for_tenant(tenant), ids, actor=self.actor(session))
        raise self.back("/panel/files", tenant, f"{len(ids)} فایل حذف شد." if ids else "موردی انتخاب نشده بود.")

    async def do_link(self, request: web.Request) -> web.StreamResponse:
        session = await self.session(request)
        data = await self.form(request, session)
        tenant = self.tenant_of(session, data.get("tenant"))
        files = self.svc.for_tenant(tenant)
        file_id = request.match_info["file_id"]
        days = str(data.get("days", "")).strip()
        limit = str(data.get("limit", "")).strip()
        try:
            _link, token = await files.create_link(
                int(file_id) if is_uint(file_id) else -1, created_by=session.user_id,
                expires_days=parse_uint(days),
                max_downloads=parse_uint(limit),
                password=str(data.get("password", "")) or None, actor=self.actor(session))
        except NotFound:
            raise web.HTTPNotFound(text="file not found") from None
        except ValueError as exc:
            raise self.back(f"/panel/files/{file_id}", tenant, f"خطا: {exc}") from None
        url = self.svc.link_url(token)
        nonce = self.store_reveal(
            f"✅ لینک ساخته شد (فقط همین یک‌بار نمایش داده می‌شود):<br><code>{e(url)}</code>")
        # Redirect (not a direct 200 render): refreshing the resulting page, or the browser
        # resubmitting this POST after a back-button, can no longer create a second link.
        raise web.HTTPSeeOther(f"/panel/files/{file_id}?" + urlencode({"tenant": tenant, "reveal": nonce}))

    async def do_expiry(self, request: web.Request) -> web.StreamResponse:
        session = await self.session(request)
        data = await self.form(request, session)
        tenant = self.tenant_of(session, data.get("tenant"))
        files = self.svc.for_tenant(tenant)
        file_id = request.match_info["file_id"]
        days = str(data.get("days", "")).strip()
        if not is_uint(file_id) or not is_uint(days):
            raise web.HTTPBadRequest(text="invalid input")
        value = min(int(days), self.svc.config.max_expiry_days)
        expires = iso(self.store.clock() + timedelta(days=value)) if value > 0 else None
        if not await files.set_file_expiry(int(file_id), expires, actor=self.actor(session)):
            raise web.HTTPNotFound(text="file not found")
        raise web.HTTPSeeOther(f"/panel/files/{file_id}?tenant={tenant}")

    async def do_revoke(self, request: web.Request) -> web.StreamResponse:
        session = await self.session(request)
        data = await self.form(request, session)
        tenant = self.tenant_of(session, data.get("tenant"))
        link = str(data.get("link", ""))
        ok = is_uint(link) and await self.svc.for_tenant(tenant).revoke_link(int(link), actor=self.actor(session))
        raise self.back("/panel/links", tenant, "لینک باطل شد." if ok else "لینک پیدا نشد.")

    async def do_ban(self, request: web.Request) -> web.StreamResponse:
        session = await self.session(request)
        data = await self.form(request, session)
        tenant = self.tenant_of(session, data.get("tenant"))
        user = str(data.get("user", ""))
        if not is_uint(user):
            raise web.HTTPBadRequest(text="invalid user")
        banned = data.get("action") == "ban"
        await self.svc.for_tenant(tenant).set_banned(int(user), banned, actor=self.actor(session))
        raise self.back("/panel/users", tenant, "کاربر مسدود شد." if banned else "مسدودی برداشته شد.")

    async def do_settings(self, request: web.Request) -> web.StreamResponse:
        session = await self.session(request)
        data = await self.form(request, session)
        tenant = self.tenant_of(session, data.get("tenant"))
        cfg = self.svc.config
        changes: dict[str, Any] = {}

        def number(name: str) -> int | None:
            raw = str(data.get(name, "")).strip()
            return parse_uint(raw)

        expiry = number("default_expiry_days")
        if expiry is not None:
            changes["default_expiry_days"] = min(expiry, cfg.max_expiry_days)
        if data.get("only") != "expiry":
            changes["enabled"] = data.get("enabled") == "1"
            changes["upload_policy"] = "everyone" if data.get("upload_policy") == "everyone" else "owner"
            size = number("max_file_mb")
            changes["max_file_mb"] = min(size, 4000) if size else None
            changes["protect_content"] = data.get("protect_content") == "1"
            seconds = number("autodelete_seconds") or 0
            changes["autodelete_seconds"] = seconds if seconds in {v for v, _ in AUTODELETE} else 0
            changes["per_user_quota_mb"] = number("per_user_quota_mb") or 0
            changes["brand_name"] = str(data.get("brand_name", ""))
            changes["delete_original"] = data.get("delete_original") == "1"
            if session.is_master:
                changes["quota_mb"] = number("quota_mb")  # None = default, 0 = unlimited
        try:
            await self.svc.for_tenant(tenant).update_settings(self.actor(session), **changes)
        except ValueError as exc:
            raise self.back("/panel/settings", tenant, f"خطا: {exc}") from None
        target = "/panel/expiration" if data.get("only") == "expiry" else "/panel/settings"
        raise self.back(target, tenant, "تنظیمات ذخیره شد.")

    async def do_bot_toggle(self, request: web.Request) -> web.StreamResponse:
        session = await self.session(request)
        if not session.is_master:
            raise web.HTTPForbidden(text="platform administrators only")
        data = await self.form(request, session)
        bot = str(data.get("bot", ""))
        hook = self.svc.hooks.set_bot_enabled
        if not is_uint(bot) or hook is None:
            raise web.HTTPBadRequest(text="invalid bot")
        enable = data.get("enable") == "1"
        await hook(int(bot), enable)
        await self.store.audit_platform(self.actor(session), "bot.enable" if enable else "bot.suspend", bot)
        raise web.HTTPSeeOther("/panel/bots?" + urlencode({"done": "ربات فعال شد." if enable else "ربات معلق شد."}))

    async def do_tenant_suspend(self, request: web.Request) -> web.StreamResponse:
        session = await self.session(request)
        if not session.is_master:
            raise web.HTTPForbidden(text="platform administrators only")
        data = await self.form(request, session)
        tenant = self.tenant_of(session, data.get("tenant"))
        suspend = data.get("suspend") == "1"
        await self.svc.for_tenant(tenant).update_settings(self.actor(session), suspended=suspend)
        raise web.HTTPSeeOther("/panel/bots?" + urlencode(
            {"done": "سرویس فایل معلق شد." if suspend else "سرویس فایل فعال شد."}))

    async def do_revoke_sessions(self, request: web.Request) -> web.StreamResponse:
        session = await self.session(request)
        await self.form(request, session)
        await self.store.revoke_user_sessions(session.user_id, session.scope)
        raise web.HTTPSeeOther("/panel/signed-out")

    async def do_logout(self, request: web.Request) -> web.StreamResponse:
        session = await self.session(request)
        await self.form(request, session)
        await self.store.revoke_session(request.cookies.get(COOKIE, ""))
        response = web.HTTPSeeOther("/panel/signed-out")
        response.del_cookie(COOKIE, path="/panel")
        raise response


FILES_WEB: web.AppKey[FilesWeb] = web.AppKey("files_web", FilesWeb)


def apply_security_headers(request: web.Request, headers: Any) -> None:
    """The headers every response carries. Called by the middleware below for normal responses,
    and by FilesWeb.raw() itself BEFORE prepare(): a streamed download has already sent its
    headers by the time the middleware runs, so anything added there was silently dropped
    (finding B-01 of the 1.6.3 audit: the file itself went out without nosniff/CSP)."""
    headers.setdefault("Content-Security-Policy", CSP)
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("Referrer-Policy", "no-referrer")
    headers.setdefault("X-Frame-Options", "DENY")
    headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    headers.setdefault("Permissions-Policy",
                       "geolocation=(), camera=(), microphone=(), payment=(), usb=()")
    # TLS is terminated by the reverse proxy (Caddy etc.): aiohttp sees plain HTTP either way, so
    # whether the *public* address is HTTPS comes from configuration, not from this connection.
    if request.app[FILES_WEB].svc.config.secure_cookies:
        headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if request.path.startswith("/panel"):
        headers.setdefault("Cache-Control", "no-store")


@web.middleware
async def security_headers(request: web.Request, handler: Any) -> web.StreamResponse:
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        response = exc
        if exc.status >= 500:
            raise
    except Exception:
        logger.exception("Unhandled error in files web server")
        response = web.Response(status=500, text="internal error")
    if not getattr(response, "prepared", False):  # a streamed download already set them itself (see raw())
        apply_security_headers(request, response.headers)
    if isinstance(response, web.HTTPException):
        raise response
    return response


def create_app(service: Any) -> web.Application:
    app = web.Application(middlewares=[security_headers], client_max_size=64 * 1024)
    w = FilesWeb(service)
    app[FILES_WEB] = w
    r = app.router
    r.add_get("/healthz", w.health)
    r.add_get("/panel/health", w.health_json)
    r.add_get("/privacy", w.privacy_page)
    r.add_get("/terms", w.terms_page)
    r.add_get("/static/app.css", w.css)
    r.add_get("/static/app.js", w.js)
    r.add_get("/d/{token}", w.landing, allow_head=False)
    r.add_post("/d/{token}", w.password)
    r.add_route("GET", "/d/{token}/raw", w.raw)
    r.add_route("HEAD", "/d/{token}/raw", w.raw)
    r.add_get("/d/{token}/report", w.report_form)
    r.add_post("/d/{token}/report", w.report)
    r.add_get("/panel/login", w.login)
    r.add_post("/panel/login", w.login_confirm)
    r.add_get("/panel/signed-out", w.signed_out)
    r.add_get("/panel/", w.overview)
    r.add_get("/panel", w.panel_root)
    r.add_get("/panel/files", w.files_page)
    r.add_get("/panel/files/{file_id}", w.file_detail)
    r.add_post("/panel/files/delete", w.do_delete)
    r.add_post("/panel/files/{file_id}/link", w.do_link)
    r.add_post("/panel/files/{file_id}/expiry", w.do_expiry)
    r.add_get("/panel/links", w.links_page)
    r.add_post("/panel/links/revoke", w.do_revoke)
    r.add_get("/panel/users", w.users_page)
    r.add_post("/panel/users/ban", w.do_ban)
    r.add_get("/panel/reports", w.reports_page)
    r.add_post("/panel/reports/resolve", w.do_resolve_report)
    r.add_get("/panel/bots", w.bots_page)
    r.add_post("/panel/bots/toggle", w.do_bot_toggle)
    r.add_post("/panel/tenants/suspend", w.do_tenant_suspend)
    r.add_get("/panel/storage", w.storage_page)
    r.add_get("/panel/analytics", w.analytics_page)
    r.add_get("/panel/expiration", w.expiration_page)
    r.add_get("/panel/settings", w.settings_page)
    r.add_post("/panel/settings", w.do_settings)
    r.add_get("/panel/logs", w.logs_page)
    r.add_get("/panel/security", w.security_page)
    r.add_post("/panel/security/revoke", w.do_revoke_sessions)
    r.add_post("/panel/logout", w.do_logout)
    return app
