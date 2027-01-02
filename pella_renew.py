#!/usr/bin/env python3
"""Pella 自动续期 —— Patchright 版（参考 hostrix-patchright 架构）。

流程：
  1. 起本地 sing-box 出口由 singbox_local.SingboxProxy 负责（renew_run.py 包住 main），
     本脚本读环境变量 PELLA_LOCAL_PROXY_URL 作为浏览器代理，没配就是直连；
  2. Patchright 起 headed Chromium：邮箱密码登录 /login（优先）或注入 __client cookie；
  3. 从页面里的 Clerk session token 调 api.pella.app/server/detailed 拿 expiry 与 renew_links；
     只刷未领的 cuty.io 24h 链接（srnky.com 32h 跳过）；offline 时先点 START；
  4. 用原生 cuty 页面走三页门禁（ladder Continue → Turnstile 坐标点框 → 倒计时 → Go），
     不拦截广告/vhit 脚本，最终落在 pella.app/renew/<token> 由该页自己发 /server/renew；
  5. 判成功只认回读：重新读 /server/detailed 比较 expiry，到期时间涨上去才算成功
     （哪怕浏览器回跳超时，只要回读涨了也算到账）；没加上就记失败、整体 exit 1，不让 Actions 假绿；
  6. 续期成功且服务器 running 时点 RESTART，发 TG 通知（国家 emoji 保持各仓库原有值）。
"""
import datetime as dt
import json
import os
import sys
import time
import urllib.parse
import urllib.request

TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN") or os.environ.get("TG_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID") or os.environ.get("TG_CHAT", "")
SERVER_ID = (os.environ.get("SERVER_ID") or "").strip() or "51b4682180514daa8f65cc052a16487c"

PELLA_EMAIL = os.environ.get("PELLA_EMAIL", "")
PELLA_PASSWORD = os.environ.get("PELLA_PASSWORD", "")
COOKIE_NAME = "__client"

SERVER_URL = f"https://www.pella.app/server/{SERVER_ID}"
LOGIN_URL = "https://www.pella.app/login"
# 选择器兼容新版原生表单（name=email + type=submit "Log in"）与旧版 Clerk UI
EMAIL_SEL = "input[name=identifier], input[name=email]"
PWD_SEL = "input[name=password]"
PRIMARY_SEL = ".cl-formButtonPrimary, button[type=submit]"
ERROR_SEL = '[data-testid="form-feedback-error"], [role="alert"]'

TIME_FMT = "%H:%M:%S %d/%m/%Y"
UTC = dt.timezone.utc
LAST_DETAILED_ERR = ""

# Playwright evaluate 直接支持 async 函数并 await 返回值（函数第一个参数是传入的 id）
# Playwright 下不再依赖 window.Clerk（pella 前端把 Clerk 打包在 React 内，window.Clerk 常是 undefined）。
# 主路径：监听 context 网络响应，直接拿页面自己请求 /server/detailed 返回的 JSON。
DETAIL_STORE = {"seq": 0, "data": None, "last_status": 0, "err": ""}
_CTX = None


def _attach_detail_listener(ctx):
    """绑定 /server/detailed 响应捕获（每个 context 只绑一次）。"""
    if getattr(ctx, "_detail_bound", False):
        return
    ctx._detail_bound = True

    def _on_resp(resp):
        try:
            url = resp.url or ""
            if "api.pella.app/server/detailed" not in url:
                return
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            rid = (q.get("id") or [""])[0]
            if rid and rid != SERVER_ID:
                return
            DETAIL_STORE["last_status"] = resp.status
            if resp.status == 200 and resp.request.method == "GET":
                data = resp.json()
                if isinstance(data, dict) and (data.get("expiry") or "renew_links" in data):
                    DETAIL_STORE["data"] = data
                    DETAIL_STORE["seq"] += 1
            else:
                DETAIL_STORE["err"] = f"HTTP {resp.status}"
        except Exception as e:
            DETAIL_STORE["err"] = str(e)[:120]

    ctx.on("response", _on_resp)


# 兜底：从上下文 cookie 里取 __session（Clerk 会话 JWT），在页面内带 Bearer 请求 API。
# 在页面里 fetch 的好处：自动走浏览器当前代理、且 Origin 就是 https://www.pella.app（不触发 CORS 拦截）。
FETCH_BEARER_JS = """
async ([id, tok]) => {
  try {
    const r = await fetch('https://api.pella.app/server/detailed?id=' + encodeURIComponent(id), {
      headers: {'Authorization': 'Bearer ' + tok}
    });
    const txt = await r.text();
    return JSON.stringify({status: r.status, body: txt.slice(0, 50000)});
  } catch (e) { return JSON.stringify({status: 0, body: String(e)}); }
}
"""


def log(msg, *rest):
    line = " ".join(str(x) for x in (msg,) + rest)
    print(f"[{dt.datetime.now().strftime('%H:%M:%S')}] {line}", flush=True)


def tg_send(text):
    if not (TG_BOT_TOKEN and TG_CHAT_ID):
        return
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
        data=json.dumps({"chat_id": TG_CHAT_ID, "text": text}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            log("TG 通知状态:", r.status)
    except Exception as e:
        log("TG 通知失败:", str(e)[:120])


def fmt_duration(secs):
    secs = int(max(0, secs))
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if d:
        parts.append(f"{d} 天")
    if h:
        parts.append(f"{h} 小时")
    if m:
        parts.append(f"{m} 分钟")
    return " ".join(parts[:2]) or f"{s} 秒"


def parse_expiry(s):
    return dt.datetime.strptime((s or "").strip(), TIME_FMT).replace(tzinfo=UTC)


def human_left(exp_str):
    try:
        secs = (parse_expiry(exp_str) - dt.datetime.now(UTC)).total_seconds()
    except Exception:
        return "时间未知"
    if secs < 0:
        return f"已过期 {fmt_duration(-secs)}"
    return f"剩 {fmt_duration(secs)}"


def is_cuty(link):
    host = (urllib.parse.urlsplit(link or "").netloc or "").lower()
    return host.endswith("cuty.io") or host.endswith("cuttty.com")


def classify_links(st):
    all_links = (st or {}).get("renew_links") or []
    unclaimed = [l for l in all_links if not l.get("claimed")]
    cuty = [l for l in unclaimed if is_cuty(l.get("link"))]
    skipped = [l for l in unclaimed if not is_cuty(l.get("link"))]
    return all_links, unclaimed, cuty, skipped


def log_links(tag, all_links, unclaimed, cuty, skipped):
    log(f"      {tag}renew_links 共 {len(all_links)} 条（全量，含已领）:")
    for l in all_links:
        log(f"        {l.get('reward')}h  claimed={l.get('claimed')}  {l.get('link')}")
    log(f"      {tag}可领链接 {len(unclaimed)} 条（只刷 cuty，{len(cuty)} 条）:")
    for l in cuty:
        log(f"        {l.get('reward')}h  {l.get('link')}")
    for l in skipped:
        log(f"        [跳过] {l.get('reward')}h  {l.get('link')}")


def parse_cookies(raw):
    """Secret 里可以只填 __client 值，也可以粘整段 Cookie 头（丢掉绑 IP 的 __cf_bm 等）。"""
    raw = (raw or "").strip().strip('"').strip("'")
    if not raw:
        return {}
    if ";" not in raw and "=" not in raw:
        return {COOKIE_NAME: raw}
    parts = {}
    for seg in raw.split(";"):
        seg = seg.strip()
        if "=" not in seg:
            continue
        k, v = seg.split("=", 1)
        k = k.strip()
        if not k or k.startswith("__cf") or k.startswith("_cf"):
            continue
        parts[k] = v.strip().strip('"')
    return parts


def mask_email(e):
    if not e or "@" not in e:
        return "(非邮箱格式)"
    a, b = e.split("@", 1)
    head = a[:2] if len(a) > 2 else a[:1]
    return f"{head}***@{b}"


# ---------------------------------------------------------------- 页面与 API

def _cookie_reason(msg):
    if not msg:
        return "读不到服务器数据（页面已登录，但没捕获到 /server/detailed）"
    if "HTTP 401" in msg or "HTTP 403" in msg:
        return f"api.pella.app 拒绝了会话（{msg}），登录态失效，需要重新登录或更新 __client"
    if "未登录" in msg or "no_session_cookie" in msg:
        return "浏览器里没有登录会话（无 __session），cookie 已失效或导出的 __client 所在客户端无会话"
    return "读取 /server/detailed 失败：" + msg[:160]


def _get_session_jwt(ctx):
    """从浏览器上下文里取 __session cookie 值（httpOnly 也能读）。"""
    try:
        cands = []
        for c in ctx.cookies():
            if c.get("name") == "__session" and c.get("value"):
                cands.append(c)
        if not cands:
            return ""
        # 取有效期最晚的那个（当前活跃会话）
        cands.sort(key=lambda c: c.get("expires", 0) or 0, reverse=True)
        return cands[0]["value"]
    except Exception:
        return ""


def _fetch_with_session_cookie(ctx):
    tok = _get_session_jwt(ctx)
    if not tok:
        return None, "no_session_cookie（上下文里没有 __session cookie）"
    for host_page in [p for p in ctx.pages if not p.is_closed() and "pella.app" in (p.url or "")][:1] or []:
        try:
            raw = host_page.evaluate(FETCH_BEARER_JS, [SERVER_ID, tok])
            obj = json.loads(raw)
            status = obj.get("status")
            body = obj.get("body", "")
            if status == 200:
                data = json.loads(body)
                if isinstance(data, dict) and (data.get("expiry") or "renew_links" in data):
                    DETAIL_STORE["data"] = data
                    DETAIL_STORE["seq"] += 1
                    return data, ""
            return None, f"HTTP {status} {body[:120]}"
        except Exception as e:
            return None, str(e)[:140]
    return None, "没有可用来发请求的 pella.app 标签页"


def get_detailed(page, timeout=60, ctx=None, do_reload=True):
    """优先等页面自己请求 /server/detailed 时捕获响应；拿不到再用 __session cookie 兜底。"""
    global LAST_DETAILED_ERR
    if ctx is None:
        ctx = _CTX
    n0 = DETAIL_STORE["seq"]
    err = ""

    if do_reload and page is not None:
        try:
            u = page.url or ""
            if u.startswith("https://www.pella.app/"):
                page.reload(wait_until="domcontentloaded", timeout=45000)
            else:
                page.goto(SERVER_URL, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            log("      刷新服务器页异常（继续等网络响应）:", str(e)[:100])

    end = time.time() + timeout
    last_cookie_try = 0.0
    while time.time() < end:
        if DETAIL_STORE["seq"] > n0 and DETAIL_STORE["data"]:
            return DETAIL_STORE["data"]
        # 10 秒还没捕获到页面的新请求，尝试用 __session 直接拉一次
        now = time.time()
        if ctx is not None and now - last_cookie_try >= 10:
            last_cookie_try = now
            d, cerr = _fetch_with_session_cookie(ctx)
            if d:
                return d
            if cerr:
                err = cerr
        page.wait_for_timeout(1000) if page is not None else time.sleep(1)

    if DETAIL_STORE["err"] and not err:
        err = DETAIL_STORE["err"]
    LAST_DETAILED_ERR = err
    log("      拿不到 /server/detailed:", err[:240] or "超时未捕获")
    return None


def safe_url(page):
    try:
        return page.url or ""
    except Exception:
        return ""


def open_url(page, url, tries=3, wait_sel=None, wait_s=20):
    for i in range(tries):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            log(f"      打开失败（第 {i + 1} 次）:", str(e)[:120])
            page.wait_for_timeout(2000)
            continue
        if not wait_sel:
            return True
        try:
            page.wait_for_selector(wait_sel, state="attached", timeout=wait_s * 1000)
            return True
        except Exception:
            pass
        log(f"      第 {i + 1} 次打开后没等到关键元素，重试")
        page.wait_for_timeout(2000)
    return False


def _fill(page, selector, text, label):
    loc = page.locator(selector).first
    try:
        loc.fill(text, timeout=15000)
    except Exception as e:
        log(f"      {label} fill 失败（{str(e)[:60]}），退回 JS 填值")
        page.evaluate(
            """([sel, val]) => {
                const el = document.querySelector(sel);
                if (!el) return false;
                const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                setter.call(el, val);
                el.dispatchEvent(new Event('input', {bubbles: true}));
                el.dispatchEvent(new Event('change', {bubbles: true}));
                return true;
            }""",
            [selector, text],
        )
    got = page.evaluate(
        "(sel) => { const e = document.querySelector(sel); return e ? (e.value || '').length : -1; }",
        selector,
    )
    if got != len(text):
        log(f"      {label} 填入校验不符（{got} != {len(text)}）")
        return False
    log(f"      {label}已填（{got} 字符）")
    return True


def _click_primary(page):
    try:
        page.locator(PRIMARY_SEL).first.click(timeout=10000)
        return True
    except Exception as e:
        log(f"      点提交按钮失败（{str(e)[:60]}），退回 JS click")
        try:
            page.evaluate(
                "(sel) => { const b = document.querySelector(sel); if (!b) return false; b.click(); return true; }",
                PRIMARY_SEL,
            )
            return True
        except Exception:
            return False


def login_by_email(page):
    log("[1/4] 邮箱密码登录", LOGIN_URL)
    if not open_url(page, LOGIN_URL, tries=3, wait_sel=EMAIL_SEL, wait_s=20):
        log("      登录页始终没出现邮箱框（页面结构可能变了 / 页面没加载出来）")
        try:
            page.screenshot(path="login_fail.png")
        except Exception:
            pass
        return False
    if not _fill(page, EMAIL_SEL, PELLA_EMAIL, "邮箱"):
        return False
    log("      邮箱:", mask_email(PELLA_EMAIL))

    # 兼容「两步式」：先等密码框，没有就点一次提交再出密码框
    try:
        page.wait_for_selector(PWD_SEL, state="attached", timeout=15000)
    except Exception:
        if not _click_primary(page):
            return False
        try:
            page.wait_for_selector(PWD_SEL, state="attached", timeout=30000)
        except Exception:
            log("      点提交后 30 秒没出现密码框")
            return False

    if not _fill(page, PWD_SEL, PELLA_PASSWORD, "密码"):
        return False
    if not _click_primary(page):
        return False
    log("      已提交，等跳转...")
    end = time.time() + 45
    while time.time() < end:
        if "/login" not in (safe_url(page) or ""):
            log("      登录成功，当前 URL:", safe_url(page))
            return True
        page.wait_for_timeout(1500)

    err = ""
    try:
        err = page.evaluate(
            "(sel) => { const e = document.querySelector(sel); return e ? (e.innerText || '').trim().slice(0, 200) : ''; }",
            ERROR_SEL,
        )
    except Exception:
        pass
    log("      登录后仍停在登录页，当前 URL:", safe_url(page))
    if err:
        log("      登录页报错:", err)
    try:
        page.screenshot(path="login_fail.png")
    except Exception:
        pass
    return False


# ---------------------------------------------------------------- 服务器控制

START_JS = """
() => {
    const els = document.querySelectorAll('button, a, [role=button], input[type=button], input[type=submit]');
    for (const el of els) {
        const t = ((el.textContent || '') + ' ' + (el.getAttribute('aria-label') || '')
                   + ' ' + (el.value || '')).replace(/\\s+/g, ' ').trim().toLowerCase();
        if (/^start\\b/.test(t)) {
            el.scrollIntoView({block: 'center'});
            el.click();
            return true;
        }
    }
    return false;
}
"""


def click_start(page):
    try:
        hit = page.evaluate(START_JS)
    except Exception as e:
        log("      找 START 按钮异常:", str(e)[:120])
        return False
    if not hit:
        log("      页面上没有 START 按钮")
        return False
    log("      已点 START，等它起来...")
    page.wait_for_timeout(3000)
    return True


def click_restart(page):
    try:
        hit = page.evaluate(
            """() => {
                const els = document.querySelectorAll('button, a, [role=button]');
                for (const e of els) {
                    const t = (e.innerText || '').trim().toUpperCase();
                    if (t === 'RESTART') { e.scrollIntoView({block: 'center'}); e.click(); return true; }
                }
                return false;
            }"""
        )
    except Exception:
        return False
    if hit:
        page.wait_for_timeout(3000)
    return bool(hit)


# ---------------------------------------------------------------- Patchright 原生门禁

INSECURE_JS = """
() => {
    const els = document.querySelectorAll('button, a, input[type=button], input[type=submit], [role=button]');
    for (const el of els) {
        const t = (el.textContent || el.value || '').replace(/\\s+/g, ' ').trim().toLowerCase();
        if (t.startsWith('send anyway')) { el.click(); return true; }
    }
    return false;
}
"""

# 假验证弹窗识别（hostrix 会话实证）：Cuty 会弹 `CONFIRM YOU ARE NOT A ROBOT` 假弹窗，
# 底部是带撇号的 `I'm not a robot`（与主按钮 `I am not a robot` 不同）。
# 点它 -> 弹广告页 -> 关掉广告标签、切回 Cuty 主窗口即放行。
# 只在含假弹窗文案的容器里找目标，避免误碰主提交按钮；返回 true 时给目标打
# data-hx-fake-btn 标记，供调用方用 query_selector 取坐标。
FAKE_MODAL_JS = """
() => {
    document.querySelectorAll('[data-hx-fake-btn]').forEach(e => e.removeAttribute('data-hx-fake-btn'));
    const vis = (el) => {
        const r = el.getBoundingClientRect();
        const st = getComputedStyle(el);
        return r.width > 20 && r.height > 10 && st.display !== 'none' && st.visibility !== 'hidden';
    };
    const norm = (s) => (s || '').replace(/[‘’]/g, "'").replace(/\\s+/g, ' ').trim().toLowerCase();
    const all = Array.from(document.querySelectorAll('body *')).filter(el => {
        const tx = norm(el.innerText || '');
        return tx.indexOf('confirm you are not a robot') >= 0;
    });
    let target = null;
    for (const el of document.querySelectorAll('button, a, [role="button"], div, span, p')) {
        if (el.id === 'submit-button' || !vis(el)) continue;
        const tx = norm(el.innerText);
        if (tx !== "i'm not a robot" && tx !== 'i am not a robot') continue;
        if (tx === 'i am not a robot' && !all.length) continue;  // 无假弹窗文案时不碰主按钮
        const childSame = Array.from(el.children || []).some(c => norm(c.innerText) === tx);
        if (childSame) continue;
        let anc = el, inModal = false;
        for (let i = 0; i < 8 && anc; i++, anc = anc.parentElement) {
            const at = (anc.innerText || '').toLowerCase();
            if (at.indexOf('confirm you are not a robot') >= 0 || at.indexOf('click the button') >= 0) { inModal = true; break; }
        }
        if (inModal || tx === "i'm not a robot") { target = el; if (inModal && el.matches('button, a, [role="button"]')) break; }
    }
    if (!target) return false;
    target.setAttribute('data-hx-fake-btn', '1');
    return true;
}
"""

# Turnstile 主世界回调记录器：wrap captchaWidget*，把 beforeInteractive/errorCallback 等
# 事件记到 meta#hx-ts-ev，用于抓 errorCallback 的真实错误码（data-captcha=interactive 是陷阱状态）。
TS_HOOK_JS = """
() => {
    if (document.getElementById('hx-ts-hook-script')) return true;
    const s = document.createElement('script');
    s.id = 'hx-ts-hook-script';
    s.textContent = `(function(){
      if (window.__hxTsHook) return; window.__hxTsHook = true; window.__hxTsEv = [];
      function wrap(){\n        try {\n          Object.getOwnPropertyNames(window).forEach(function(k){\n            if (k.indexOf('captchaWidget') === 0 && !window[k+'__hxw'] && typeof window[k] === 'function') {\n              var fn = window[k];\n              var w = function(){\n                try { window.__hxTsEv.push(k.replace('captchaWidget','w') + '=' + String(arguments[0] || 'ok').slice(0,40)); } catch(e){}
                return fn.apply(this, arguments);
              };
              try { window[k+'__hxw'] = 1; window[k] = w; } catch(e){}
            }\n          });\n        } catch(e){}\n      }\n      wrap(); setInterval(wrap, 300);\n      setInterval(function(){\n        try {\n          var m = document.getElementById('hx-ts-ev');\n          if (!m) { m = document.createElement('meta'); m.id = 'hx-ts-ev'; document.head.appendChild(m); }\n          m.setAttribute('content', JSON.stringify(window.__hxTsEv.slice(-12)));\n        } catch(e){}\n      }, 1000);\n    })();`;
    (document.head || document.documentElement).appendChild(s)
}
"""

GATE_STATE_JS = """
() => {
    const root = document.querySelector('[data-ladder]');
    const bt = document.querySelector('#submit-button');
    const inp = document.querySelector('[name="cf-turnstile-response"]');
    return {
        ref: bt ? (bt.dataset.ref || '') : '',
        disabled: bt ? (bt.disabled || bt.getAttribute('aria-disabled') === 'true') : true,
        text: bt ? (bt.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 50) : '',
        ladder: root ? (root.dataset.ladderState || '') : '',
        token: inp ? (inp.value || '').length : 0,
        captcha: (document.querySelector('[data-captcha]') ? (document.querySelector('[data-captcha]').dataset.captcha || '') : '')
    };
}
"""

SUBMIT_JS = "() => document.querySelector('#submit-button').click()"
FORMSUBMIT_JS = "() => { const b = document.querySelector('#submit-button'); if (b && b.form) b.form.requestSubmit(b); else if (b) b.click(); }"
RENEW_MARKER = "pella.app/renew/"  # 续期页 URL 特征（测试时可指向本地模拟页）

# 窗口在屏幕上的位置与尺寸（供 Windows 真实鼠标点击换算屏幕坐标）
_WININFO_JS = """
() => {
    return {
        sx: window.screenX || 0,
        sy: window.screenY || 0,
        oh: window.outerHeight,
        ih: window.innerHeight
    };
}
"""


def win_gui_click(page, cx, cy):
    """Windows 真实桌面鼠标点击（PyAutoGUI）。

    CF 盾对 CDP 合成点击（Input.dispatchMouseEvent）敏感，参考项目 katabump-renew
    实证：真实 OS 级鼠标点击（uc_gui_click_captcha 内部即 PyAutoGUI）才容易过。
    页面坐标 -> 屏幕坐标：加窗口原点 + 浏览器顶部工具栏高度（outerHeight - innerHeight）。
    返回 True 表示走了 GUI 点击；False 表示不可用（调用方退回 CDP 鼠标）。
    """
    try:
        import pyautogui
    except Exception:
        return False
    try:
        wi = page.evaluate(_WININFO_JS) or {}
        sx = int(wi.get("sx") or 0)
        sy = int(wi.get("sy") or 0)
        bar = max(0, int(wi.get("oh") or 0) - int(wi.get("ih") or 0))
        ax = int(cx + sx)
        ay = int(cy + sy + bar)
        pyautogui.FAILSAFE = False
        pyautogui.PAUSE = 0.05
        pyautogui.moveTo(ax, ay, duration=0.4)
        time.sleep(0.15)
        pyautogui.click(button="left")
        time.sleep(0.1)
        return True
    except Exception:
        return False

# CI 无 GPU，WebGL 会暴露 SwiftShader——这是 Turnstile 判定机器人最重的信号之一。
# 用 init script 覆盖到所有 frame（含 Turnstile iframe 内部采集点），伪装成真实独显。
WEBGL_SPOOF_JS = """
(() => {
    const VENDOR = 'Google Inc. (NVIDIA)';
    const RENDERER = 'ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 (0x00002503) Direct3D11 vs_5_0 ps_5_0, D3D11)';
    const patch = (Ctor) => {
        if (!Ctor || !Ctor.prototype || !Ctor.prototype.getParameter) return;
        const origGet = Ctor.prototype.getParameter;
        const origExt = Ctor.prototype.getExtension;
        Ctor.prototype.getParameter = function (p) {
            if (p === 0x1F00) return VENDOR;          // VENDOR
            if (p === 0x1F01) return RENDERER;        // RENDERER
            if (p === 0x9245) return VENDOR;          // UNMASKED_VENDOR_WEBGL
            if (p === 0x9246) return RENDERER;        // UNMASKED_RENDERER_WEBGL
            return origGet.call(this, p);
        };
        // 保证 WEBGL_debug_renderer_info 扩展「存在」，与上面的参数保持一致，避免矛盾指纹
        Ctor.prototype.getExtension = function (name) {
            if (name === 'WEBGL_debug_renderer_info') {
                return { UNMASKED_VENDOR_WEBGL: 0x9245, UNMASKED_RENDERER_WEBGL: 0x9246 };
            }
            return origExt.call(this, name);
        };
    };
    patch(window.WebGLRenderingContext);
    patch(window.WebGL2RenderingContext);
})();
"""


def browser_gate_cutty(ctx, start_url, reward=24, timeout_s=300):
    """Patchright 跑原生 cuty 三页门禁，不拦截广告/vhit 脚本。

    最终落到 pella.app/renew/<token>，由该页前端自己 POST /server/renew。
    返回 (final_url, 页面文本摘要, 回跳成功布尔值)。回跳超时也把超时异常抛给调用方，
    调用方仍会回读 /server/detailed 对账（hostrix-patchright 的口径）。
    """
    log(f"    [cuty] Patchright 开原生门禁：{start_url}")
    pg = ctx.new_page()
    # 记录 Turnstile / cuttty 关键请求失败原因，用于判断节点链路是否间歇性断流
    rf_state = {"n": 0}

    def _on_req_fail(req):
        try:
            u = req.url or ""
            if any(h in u for h in ("challenges.cloudflare.com", "cuttty.com", "turnstile")):
                rf_state["n"] += 1
                if rf_state["n"] <= 15 or "challenges.cloudflare.com" in u:
                    pu = urllib.parse.urlsplit(u)
                    log(f"    [cuty][reqfail] {pu.netloc}{pu.path[:50]} -> {req.failure}")
        except Exception:
            pass

    try:
        pg.on("requestfailed", _on_req_fail)
    except Exception:
        pass

    last_ts_click = 0.0
    ts_clicks = 0
    ts_stage_since = time.time()
    captcha_reloads = 0
    last_box_diag = 0.0
    last_stage = ""
    attempts = 0
    last_fake_click = 0.0
    fake_clicks = 0
    ts_hook_on = False
    last_ev_seen = ""
    t0 = time.time()
    try:
        pg.goto(start_url, wait_until="domcontentloaded", timeout=60000)
    except Exception as e:
        log("    [cuty] 首次打开异常（继续轮询）:", str(e)[:120])

    last_goto_retry = t0
    goto_retries = 0

    try:
        while time.time() - t0 < timeout_s:
            pages = [p for p in ctx.pages if not p.is_closed()]

            # 1) 落到 pella 登录页 = 会话失效
            login_pages = [p for p in pages if "pella.app" in (p.url or "") and "/login" in (p.url or "")]
            if login_pages:
                raise RuntimeError("被重定向到 pella 登录页（会话无效）")

            # 2) 落到 pella /renew/ 页面 = 门禁走完，等该页自己的领取请求跑完
            renew_pages = []
            for p in pages:
                u = p.url or ""
                if RENEW_MARKER in u:
                    renew_pages.append(p)
            if renew_pages:
                rpage = renew_pages[-1]
                try:
                    rpage.wait_for_load_state("domcontentloaded", timeout=10000)
                except Exception:
                    pass
                rpage.wait_for_timeout(1500)
                # 若页面停在 "Click to claim" 没自动发请求，补点一次；正在 Claiming 则耐心等
                clicked_claim = False
                end_claim = time.time() + 90
                while time.time() < end_claim:
                    try:
                        txt = rpage.evaluate("() => (document.body.innerText || '').replace(/\\s+/g, ' ').trim()")
                    except Exception:
                        txt = ""
                    low = txt.lower()
                    if "you can now close this tab" in low or "renewed" in low or "server renewed" in low:
                        break
                    if "click to claim" in low and "claiming" not in low and not clicked_claim:
                        rpage.evaluate(
                            "() => { const b = [...document.querySelectorAll('button')].find(x => /click to claim/i.test(x.innerText || '')); if (b) b.click(); }"
                        )
                        clicked_claim = True
                    if "claiming" not in low and clicked_claim:
                        break
                    rpage.wait_for_timeout(1500)
                try:
                    txt = rpage.inner_text("body")[:200].replace("\n", " ")
                except Exception:
                    txt = ""
                log(f"    [cuty] 到达续期页: {rpage.url[:90]}")
                try:
                    pg.close()
                except Exception:
                    pass
                return rpage.url, txt, True

            if pg.is_closed():
                cutty = [p for p in pages if "cuttty.com" in (p.url or "") or "cuty.io" in (p.url or "")]
                if not cutty:
                    raise RuntimeError("cuty 页面已关闭，未拿到回跳")
                pg = cutty[0]

            page = pg
            u = safe_url(page)
            # 被广告跳转带到无关域时，切回还留在 cutty/cuttty 的标签页
            if u and not any(h in u for h in ("cuttty.com", "cuty.io", "pella.app")):
                alt = [x for x in pages if x != page and not x.is_closed()
                       and ("cuttty.com" in (x.url or "") or "cuty.io" in (x.url or ""))]
                if alt:
                    pg = alt[0]
                    page = pg
                    u = safe_url(page)

            try:
                hit = page.evaluate(INSECURE_JS)
                if hit:
                    log("    [cuty] 检测到非安全表单拦截页，已点 Send anyway")
                    page.wait_for_timeout(1500)
                    continue
            except Exception:
                pass

            try:
                info = page.evaluate(GATE_STATE_JS)
            except Exception:
                page.wait_for_timeout(1000)
                continue

            ref = info["ref"]
            stage = f"{u}|{ref}"
            if stage != last_stage:
                last_stage = stage
                attempts = 0
                if ref == "captcha":
                    ts_stage_since = time.time()
                    ts_clicks = 0
                    fake_clicks = 0
                    last_fake_click = 0.0
                    ts_hook_on = False
                    last_ev_seen = ""
            now = time.time()
            if int(now - t0) % 10 < 2:
                pu = urllib.parse.urlsplit(u)
                try:
                    foc = page.evaluate("() => document.hasFocus()")
                except Exception:
                    foc = "?"
                log(f"    [cuty] ref={ref} disabled={info['disabled']} ladder={info['ladder']} "
                    f"token={info['token']} focus={foc} tabs={len(pages)} page={pu.netloc}{pu.path}")
            if int(now - t0) < 3 and ref:
                try:
                    log("    [cuty] UA=" + page.evaluate("() => navigator.userAgent"))
                except Exception:
                    pass

            if not ref:
                # 首次/中途导航被节点断流（ERR_CONNECTION_CLOSED 等）停在错误页，20s 没出按钮就重开
                now3 = time.time()
                if now3 - last_goto_retry > 20 and goto_retries < 4:
                    goto_retries += 1
                    last_goto_retry = now3
                    log(f"    [cuty] 页面无门禁按钮（可能导航被断流），重开起始链接（第 {goto_retries} 次）")
                    try:
                        page.bring_to_front()
                        page.goto(start_url, wait_until="domcontentloaded", timeout=45000)
                    except Exception as e:
                        log("    [cuty] 重开仍失败:", str(e)[:100])
                page.wait_for_timeout(1000)
                continue

            # 假验证弹窗优先处理（hostrix 会话实证）：点弹窗底部 I'm not a robot -> 弹广告 -> 关广告回主窗口即放行
            if now - last_fake_click >= 20 and fake_clicks < 6:
                found_fake = None
                try:
                    frames = page.frames
                except Exception:
                    frames = [page]
                for fr in frames:
                    try:
                        if fr.evaluate(FAKE_MODAL_JS):
                            h = fr.query_selector('[data-hx-fake-btn="1"]')
                            box = h.bounding_box() if h else None
                            if box and box["width"] > 20 and box["height"] > 10:
                                found_fake = box
                                break
                    except Exception:
                        continue
                if found_fake:
                    last_fake_click = now
                    fake_clicks += 1
                    try:
                        page.bring_to_front()
                    except Exception:
                        pass
                    cx = found_fake["x"] + found_fake["width"] / 2
                    cy = found_fake["y"] + found_fake["height"] / 2
                    if (os.name == "nt" and os.environ.get("PELLA_FORCE_CDP_CLICK") != "1"
                            and win_gui_click(page, cx, cy)):
                        way = f"gui({cx:.0f},{cy:.0f})"
                    else:
                        page.mouse.move(cx, cy, steps=4)
                        page.mouse.click(cx, cy, delay=90)
                        way = f"mouse({cx:.0f},{cy:.0f})"
                    log(f"    [cuty] 命中假验证弹窗，点底部 I'm not a robot（第 {fake_clicks} 次，{way}）")
                    page.wait_for_timeout(2500)
                    # 关掉弹出的广告标签，切回 Cuty 主窗口
                    for other in list(ctx.pages):
                        try:
                            if (other is not page and not other.is_closed()
                                    and "pella.app/renew/" not in (other.url or "")
                                    and "www.pella.app/server/" not in (other.url or "")):
                                other.close()
                        except Exception:
                            pass
                    try:
                        if page.is_closed():
                            cands = [p for p in ctx.pages if not p.is_closed()
                                     and ("cuttty.com" in (p.url or "") or "cuty.io" in (p.url or ""))]
                            if cands:
                                pg = cands[0]
                                page = pg
                        page.bring_to_front()
                    except Exception:
                        pass
                    page.wait_for_timeout(2000)
                    continue

            # Turnstile 主世界回调记录（区分 beforeInteractive / errorCallback，抓真实错误码；
            # data-captcha=interactive 是陷阱状态，errorCallback 也会置成它）
            if ref == "captcha":
                if not ts_hook_on:
                    try:
                        ts_hook_on = bool(page.evaluate(TS_HOOK_JS))
                    except Exception:
                        pass
                try:
                    ev_raw = page.evaluate(
                        "() => { const m=document.getElementById('hx-ts-ev'); return m?m.getAttribute('content'):''; }"
                    ) or ""
                    if ev_raw and ev_raw != last_ev_seen:
                        last_ev_seen = ev_raw
                        log(f"    [cuty][ts-callback] {ev_raw[:300]}")
                except Exception:
                    pass

            # 等 ladder 解锁；Turnstile 未出 token 时精准点它的 iframe 勾选框（绝不误点广告 iframe）
            if info["disabled"] or (ref == "captcha" and info["token"] < 50):
                # FR2 HAR 实证：挑战解决后会话 Cookie 承载验证态，countdown 只带 _token 也能过，
                # token 不回填时按钮也会变可点——此时不能再死等 token，直接走提交。
                if ref == "captcha" and info["token"] < 50 and not info["disabled"]:
                    log("    [cuty] 挑战已解决（按钮可点、token 未回填），直接提交（会话 Cookie 验证路径）")
                # 只在「按钮禁用且未出 token」时才点勾选框；其余情况落到下面的提交逻辑
                if ref == "captcha" and info["token"] < 50 and info["disabled"]:
                    now2 = time.time()
                    try:
                        body_txt = page.evaluate("() => (document.body.innerText || '').slice(0, 2000)")
                    except Exception:
                        body_txt = ""

                    # A) 页面明确报「The CAPTCHA couldn't load」：必须重新加载页面重试
                    if "couldn't load" in body_txt.lower() and captcha_reloads < 5:
                        captcha_reloads += 1
                        log(f"    [cuty] 页面报 CAPTCHA couldn't load，重新加载页面（第 {captcha_reloads} 次）")
                        try:
                            page.reload(wait_until="domcontentloaded", timeout=45000)
                        except Exception as e:
                            log("    [cuty] reload 异常:", str(e)[:80])
                        last_ts_click = 0.0
                        ts_stage_since = time.time()
                        page.wait_for_timeout(4000)
                        continue

                    # B) Turnstile iframe 不存在 / box 取不到：打诊断日志，30s 仍没挂载则刷新
                    has_ts_iframe = False
                    try:
                        has_ts_iframe = len(page.query_selector_all('iframe[src*="challenges.cloudflare.com"]')) > 0
                    except Exception:
                        pass

                    if not has_ts_iframe and now2 - last_box_diag >= 15:
                        last_box_diag = now2
                        try:
                            ifr = page.evaluate("() => [...document.querySelectorAll('iframe')].map(f => ((f.src||'').slice(0,60)) + ' ' + f.offsetWidth + 'x' + f.offsetHeight)")
                            log(f"    [cuty] 未见 Turnstile iframe，当前页面 iframe 列表: {ifr}")
                        except Exception as e:
                            log("    [cuty] 读取 iframe 列表异常:", str(e)[:80])

                    # CF 盾挑战冷启动：首次进入 captcha 阶段给足 30 秒（超过才刷新换会话），避免误杀慢加载
                    if (not has_ts_iframe and now2 - ts_stage_since > 30 and captcha_reloads < 5) or (
                        now2 - ts_stage_since > 75 and captcha_reloads < 3
                    ):
                        captcha_reloads += 1
                        why = "iframe 未挂载" if not has_ts_iframe else f"{int(now2 - ts_stage_since)} 秒未出 token"
                        log(f"    [cuty] {why}，刷新页面换新验证会话（第 {captcha_reloads} 次）")
                        try:
                            page.reload(wait_until="domcontentloaded", timeout=45000)
                        except Exception as e:
                            log("    [cuty] reload 异常:", str(e)[:80])
                        last_ts_click = time.time()
                        ts_clicks = 0
                        ts_stage_since = time.time()
                        page.wait_for_timeout(4000)
                        continue

                    # 参考仓实证：Turnstile 对快速连点会判罚锁死。点击节流收紧为
                    # 间隔 >=22s、单页 <=5 次，且只在 unsolved/interactive 状态点，其余状态等它变。
                    cap_state = info.get("captcha", "")
                    if ts_clicks < 5 and (now - last_ts_click) >= 22 and cap_state in ("unsolved", "interactive", ""):
                        # 先把节流时间更新为当前，任何点击异常都不会造成紧接着连点
                        last_ts_click = now
                        try:
                            # 关掉弹出的广告标签（保留当前门禁页 page），并把门禁页提到前台抢回焦点
                            for other in list(ctx.pages):
                                try:
                                    if (other is not page and not other.is_closed()
                                            and other is not ctx.pages[0]
                                            and "pella.app/renew/" not in (other.url or "")
                                            and "www.pella.app/server/" not in (other.url or "")):
                                        other.close()
                                except Exception:
                                    pass
                            page.bring_to_front()
                            page.wait_for_timeout(200)

                            box = None
                            src_host = ""
                            els = page.query_selector_all('iframe[src*="challenges.cloudflare.com"]')
                            for el in els:
                                b0 = el.bounding_box()
                                if b0 and b0["width"] > 20 and b0["height"] > 20:
                                    box, src_host = b0, "challenges.cloudflare.com"
                                    break
                            if not box:
                                for el in page.query_selector_all("iframe"):
                                    b0 = el.bounding_box()
                                    if b0 and 180 <= b0["width"] <= 420 and 45 <= b0["height"] <= 110:
                                        box = b0
                                        try:
                                            src_host = (el.get_attribute("src") or "")[:40]
                                        except Exception:
                                            src_host = ""
                                        break
                            if box:
                                # 精准点 Turnstile iframe 勾选框中心
                                cx = box["x"] + 22
                                cy = box["y"] + box["height"] / 2
                                if (os.name == "nt" and os.environ.get("PELLA_FORCE_CDP_CLICK") != "1"
                                        and win_gui_click(page, cx, cy)):
                                    way = f"gui({cx:.0f},{cy:.0f})"
                                else:
                                    page.mouse.move(cx, cy, steps=4)
                                    page.mouse.click(cx, cy, delay=80)
                                    way = f"mouse({cx:.0f},{cy:.0f})"
                                ts_clicks += 1
                                log(f"    [cuty] 点 Turnstile 勾选框（第 {ts_clicks} 次，state={cap_state}，{way}）"
                                    f" iframe={src_host} box=({box['x']:.0f},{box['y']:.0f},{box['width']:.0f}x{box['height']:.0f})")
                        except Exception as e:
                            log("    [cuty] Turnstile 点击异常:", str(e)[:80])
                page.wait_for_timeout(1500)
                # 只有实际走了「未解决→点击」这条线才继续等；已解决/可提交的直接落到提交逻辑
                if info["disabled"]:
                    continue

            before_u = page.url
            mode = attempts % 3
            try:
                page.bring_to_front()
                if mode == 0:
                    page.evaluate(SUBMIT_JS)
                elif mode == 1:
                    el = page.query_selector("#submit-button")
                    box = el.bounding_box() if el else None
                    if box:
                        x = box["x"] + box["width"] * (0.35 + 0.12 * (attempts % 3))
                        y = box["y"] + box["height"] * 0.5
                        page.mouse.move(x, y, steps=5)
                        page.mouse.click(x, y, delay=80)
                    else:
                        page.evaluate(SUBMIT_JS)
                else:
                    page.evaluate(FORMSUBMIT_JS)
                attempts += 1
                log(f"    [cuty] 提交 [{info['text']}] (ref={ref}, mode={mode})")
                for _ in range(16):
                    page.wait_for_timeout(500)
                    try:
                        nu = page.url
                        nr = page.evaluate("() => { const b=document.querySelector('#submit-button'); return b?b.dataset.ref:''; }")
                    except Exception:
                        break
                    if nu != before_u or nr != ref or "pella.app" in nu:
                        break
            except Exception as e:
                log("    [cuty] 提交异常:", str(e)[:100])
                page.wait_for_timeout(1000)

        raise RuntimeError(f"cuty 门禁超时（{timeout_s}s）未回到 pella 续期页，停在 {safe_url(pg)[:80]}")
    finally:
        try:
            if not pg.is_closed() and RENEW_MARKER not in (pg.url or ""):
                pg.screenshot(path=f"fail_{reward}h.png")
        except Exception:
            pass


# ---------------------------------------------------------------- 主流程

def run(page, ctx, use_email):
    """执行一次完整续期，返回 (退出码, 是否发生过提交失败)。"""
    log("[1/4] 打开服务器页", SERVER_URL)
    try:
        page.goto(SERVER_URL, wait_until="domcontentloaded", timeout=60000)
    except Exception as e:
        log("      打开服务器页异常:", str(e)[:120])
    # 服务器页 mount 会 POST /server/renew/update 同步/轮换链接，等它同步完再读
    page.wait_for_timeout(6000)
    st = get_detailed(page, 60)
    if not st:
        reason = _cookie_reason(LAST_DETAILED_ERR)
        log("✗ 没拿到 /server/detailed ——", reason)
        try:
            page.screenshot(path="login_fail.png")
        except Exception:
            pass
        tg_send("🇫🇷 Pella 续期通知\n❌ 续期失败：" + reason + "。")
        return 3, False

    expiry0 = st.get("expiry", "")
    all_links, links, cuty_links, skipped = classify_links(st)
    log(f"      状态: {st.get('status')} | 到期(UTC): {expiry0} | {human_left(expiry0)}")
    log(f"      last_renew_update: {st.get('last_renew_update')}")
    log_links("", all_links, links, cuty_links, skipped)

    if not cuty_links:
        for attempt in (1, 2):
            log(f"[2/4] 没读到未领 cuty 链接，等 90 秒重读（第 {attempt} 次，等链接轮换完）...")
            page.wait_for_timeout(90000)
            st = get_detailed(page, 60) or st
            expiry0 = st.get("expiry", expiry0)
            all_links, links, cuty_links, skipped = classify_links(st)
            log(f"      重读后：状态 {st.get('status')} | 到期(UTC) {expiry0} | {human_left(expiry0)}")
            log(f"      重读后 last_renew_update: {st.get('last_renew_update')}")
            log_links("重读后 ", all_links, links, cuty_links, skipped)
            if cuty_links:
                break

    if not cuty_links:
        log("[2/4] 没有可领链接，直接看时间")
        tg_send(
            "🇫🇷 Pella 续期通知\nℹ️ 没有可领的 cuty 链接（已领过 / 只剩其它短链，跳过；"
            "已等页面同步并重读 2 次）\n"
            f"⏱ 到期(UTC)：{expiry0}（{human_left(expiry0)}）\n"
            f"🖥️ 服务器状态：{st.get('status')}"
        )
        return 0, False

    # 刷之前再复核一次 claimed 状态（claimed 标记实测会读到旧值）
    page.wait_for_timeout(6000)
    st2 = get_detailed(page, 60) or st
    expiry0 = st2.get("expiry", expiry0)
    all_links, links, cuty_links, skipped = classify_links(st2)
    log(f"      复核：状态 {st2.get('status')} | 到期(UTC) {expiry0} | {human_left(expiry0)}")
    log_links("复核 ", all_links, links, cuty_links, skipped)
    if not cuty_links:
        log("      复核后 cuty 链接已变成已领（刚才读到的是旧状态），本轮不刷")
        tg_send(
            "🇫🇷 Pella 续期通知\nℹ️ 探测到未领 cuty 链接，但复核时已是已领（探测读到旧状态），本轮不刷\n"
            f"⏱ 到期(UTC)：{expiry0}（{human_left(expiry0)}）\n"
            f"🖥️ 服务器状态：{st2.get('status')}"
        )
        return 0, False
    log(f"      复核通过：仍有 {len(cuty_links)} 条未领 cuty 链接")

    # 注意顺序：不在领 cuty 之前点 START——服务器过期后必须先把时长续上才有权限 START。
    # START 逻辑放在门禁跑完并回读 expiry 之后（见下方 [3/4] 段）。

    log("[2/4] 开始刷 cuty 门禁")
    success_n = 0
    failed_action = False
    for item in cuty_links:
        before_st = get_detailed(page, 40) or st
        e_before = before_st.get("expiry", expiry0)
        reward = item.get("reward") or 24
        gate_err = None
        final_url = ""
        try:
            final_url, _, _ = browser_gate_cutty(ctx, item.get("link"), reward)
            # 关掉残余的 cuty 标签，回到服务器页读取
            try:
                page.bring_to_front()
            except Exception:
                pass
        except Exception as e:
            gate_err = e
            log(f"    ✗ 门禁异常/超时：{str(e)[:140]}")

        after_st = get_detailed(page, 45) or {}
        e_after = after_st.get("expiry", "")
        added = False
        try:
            added = parse_expiry(e_after) > parse_expiry(e_before)
        except Exception:
            added = bool(e_after) and e_after != e_before

        if added:
            success_n += 1
            extra = "（浏览器回跳超时，但对账确认已到账）" if gate_err else ""
            log(f"    ✓ 这条 cuty 续期到账{extra}：{e_before} -> {e_after}")
        else:
            detail = str(gate_err)[:120] if gate_err else f"门禁结束但到期未变（{e_before} -> {e_after}）final={final_url[:60]}"
            log(f"    ✗ 这条 cuty 未到账：{detail}")
            failed_action = True

    log("[3/4] 回读到期时间确认")
    st_after = get_detailed(page, 45) or st
    expiry1 = st_after.get("expiry", expiry0)
    log(f"      到期(UTC): {expiry0} -> {expiry1} | {human_left(expiry1)}")

    added_any = False
    try:
        added_any = parse_expiry(expiry1) > parse_expiry(expiry0)
    except Exception:
        pass

    restart_note = ""
    cur_status = (st_after.get("status") or "").lower()
    if cur_status != "running":
        # 已先走完 cuty；只有到期时间还没到未来/已续上时才值得 START（纯过期未续上点 START 无权限）
        has_time = False
        try:
            has_time = parse_expiry(expiry1) > dt.datetime.now(UTC)
        except Exception:
            pass
        if added_any or has_time:
            try:
                page.goto(SERVER_URL, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(4000)
            except Exception:
                pass
            log(f"      cuty 流程结束，状态 {st_after.get('status')}，现在点 START 拉起...")
            clicked = False
            for _ in range(3):
                if click_start(page):
                    clicked = True
                    break
                page.wait_for_timeout(3000)
            if clicked:
                deadline = time.time() + 90
                while time.time() < deadline:
                    page.wait_for_timeout(10000)
                    s_now = get_detailed(page, 30)
                    if s_now and (s_now.get("status") or "").lower() == "running":
                        st_after = s_now
                        expiry1 = st_after.get("expiry", expiry1)
                        log(f"      START 成功，已恢复 running | 到期(UTC): {expiry1}")
                        break
                else:
                    st_now = get_detailed(page, 15)
                    if st_now:
                        st_after = st_now
                    log(f"      等了 90 秒状态为 {st_after.get('status')}，未变成 running")
                restart_note = ("▶️ 已点 START，服务器已恢复 running。"
                                if (st_after.get("status") or "").lower() == "running"
                                else "⚠️ 已点 START，但服务器仍未变为 running，可能需要去面板手动处理。")
            else:
                restart_note = "⚠️ 没找到 START 按钮，需要手动启动。"
        else:
            log(f"      服务器仍已过期（状态 {st_after.get('status')}），跳过 START")
            restart_note = "⏸️ 服务器仍处过期状态，未点 START（需先续上时长）。"

    elif added_any and cur_status == "running":
        try:
            page.goto(SERVER_URL, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(4000)
        except Exception:
            pass
        restart_note = "🔄 已点 RESTART。" if click_restart(page) else "⚠️ 没点到 RESTART，节点可能还要手动重启。"

    log("[4/4] 发通知")
    if added_any and not failed_action:
        msg = (
            "🇫🇷 Pella 续期通知\n"
            f"✅ 续期成功：{success_n} 条链接\n"
            f"⏱ 到期(UTC)：{expiry0} → {expiry1}\n"
            f"⏳ 现在 {human_left(expiry1)}\n"
            f"{restart_note}\n"
            f"🖥️ 服务器状态：{st_after.get('status')}"
        )
    elif added_any and failed_action:
        msg = (
            "🇫🇷 Pella 续期通知\n"
            f"⚠️ 部分续期到账：{success_n} 条成功，其余未到账\n"
            f"⏱ 到期(UTC)：{expiry0} → {expiry1}\n"
            f"⏳ 现在 {human_left(expiry1)}\n"
            f"{restart_note}\n"
            f"🖥️ 服务器状态：{st_after.get('status')}"
        )
    else:
        msg = (
            "🇫🇷 Pella 续期通知\n"
            "⚠️ 没续上：到期时间没变\n"
            f"cuty 链接 {len(cuty_links)} 条，成功 {success_n} 条\n"
            f"⏱ 到期(UTC)：{expiry1 or expiry0}（{human_left(expiry1 or expiry0)}）\n"
            f"🖥️ 服务器状态：{st_after.get('status')}"
        )
    log(msg.replace("\n", " | "))
    tg_send(msg)
    # hostrix-patchright 口径：有失败 action 就返回非 0，Actions 显示失败、不假绿
    return (1 if failed_action else 0), failed_action


def main():
    global TG_BOT_TOKEN, TG_CHAT_ID
    TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN") or os.environ.get("TG_TOKEN", "")
    TG_CHAT_ID = os.environ.get("TG_CHAT_ID") or os.environ.get("TG_CHAT", "")

    use_email = bool(os.environ.get("PELLA_EMAIL") and os.environ.get("PELLA_PASSWORD"))
    client_cookie = parse_cookies(os.environ.get("PELLA_COOKIE", "")).get(COOKIE_NAME, "")
    if not use_email and not client_cookie:
        log("缺少登录凭据：需要 PELLA_EMAIL + PELLA_PASSWORD，或 PELLA_COOKIE 里的 __client")
        return 2

    proxy_url = os.environ.get("PELLA_LOCAL_PROXY_URL", "").strip()
    log("[0/4] 代理:", proxy_url or "(直连)")
    log("      登录方式:", "邮箱密码" if use_email else f"cookie {COOKIE_NAME}({len(client_cookie)})")

    from patchright.sync_api import sync_playwright

    launch_kw = {
        "headless": os.environ.get("HEADLESS") == "1",
        "args": [
            "--disable-blink-features=AutomationControlled",
            "--window-size=1920,1080",
            "--disable-dev-shm-usage",
        ],
    }
    if proxy_url:
        launch_kw["proxy"] = {"server": proxy_url}

    rc = 1
    with sync_playwright() as pw:
        b = pw.chromium.launch(**launch_kw)
        try:
            ctx = b.new_context(
                viewport=None,
                locale="en-US",
                timezone_id="America/New_York",
            )
            # WebGL 伪装注入到所有 frame（Turnstile 在 iframe 内采集 GPU 指纹）
            try:
                ctx.add_init_script(WEBGL_SPOOF_JS)
            except Exception as e:
                log("      WebGL 伪装注入失败（不影响主流程）:", str(e)[:80])
            if not use_email:
                cookies = []
                for k, v in parse_cookies(os.environ.get("PELLA_COOKIE", "")).items():
                    cookies.append({
                        "name": k, "value": v, "domain": ".pella.app", "path": "/",
                        "secure": True, "httpOnly": (k == COOKIE_NAME), "sameSite": "Lax",
                    })
                if cookies:
                    ctx.add_cookies(cookies)
            global _CTX
            _CTX = ctx
            _attach_detail_listener(ctx)
            page = ctx.new_page()
            if use_email:
                if not login_by_email(page):
                    tg_send("🇫🇷 Pella 续期通知\n❌ 续期失败：邮箱密码登录没成功"
                            "（账号密码不对，或登录页结构变了），请检查 PELLA_EMAIL / PELLA_PASSWORD。")
                    rc = 3
                else:
                    rc, _ = run(page, ctx, use_email)
            else:
                # cookie 模式：先到 pella 首页让 Clerk JS 恢复会话
                try:
                    page.goto("https://www.pella.app/", wait_until="domcontentloaded", timeout=60000)
                except Exception as e:
                    log("      打开 pella 首页异常:", str(e)[:120])
                rc, _ = run(page, ctx, use_email)
        finally:
            try:
                b.close()
            except Exception:
                pass
    log(f"退出码: {rc}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
