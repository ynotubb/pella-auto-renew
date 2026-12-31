#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Pella 自动续期 —— SeleniumBase UC 模式（过 Cloudflare Turnstile）+ 可选 sing-box 代理出口。

流程：
1. 注入 Clerk 会话 cookie 打开服务器页；
2. 用页面里的 Clerk token 调 api.pella.app/server/detailed，拿 expiry / renew_links；
3. 冷却：last_renew_update + 24h 之内不刷；
4. 只刷 cuty.io 链接：UC 模式开短链 → Continue → Turnstile（uc_gui_click_captcha 真实鼠标）
   → 倒计时 → Go（真人鼠标）→ 跳 pella.app/renew/<token> 等 Claiming 完成；
5. 回读 expiry 确认加上了 → 点 RESTART → TG 通知。

环境变量：
  PELLA_COOKIE   Clerk 会话 cookie 值（整段 Cookie 头也认，只取 __client）
  SERVER_ID      pella 服务器 id
  TG_BOT_TOKEN / TG_CHAT_ID   Telegram 通知
  PROXY_URL      sing-box 本地 socks5，如 socks5://127.0.0.1:1080（不填直连）
"""
import datetime as dt
import json
import os
import random
import sys
import time
import urllib.parse
import urllib.request

from selenium.webdriver.common.action_chains import ActionChains
from seleniumbase import SB

COOKIE_NAME = "__client"
SERVER_ID = os.environ.get("SERVER_ID") or "51b4682180514daa8f65cc052a16487c"
SERVER_URL = f"https://www.pella.app/server/{SERVER_ID}"
API_DETAILED = "https://api.pella.app/server/detailed?id=" + SERVER_ID
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")
PROXY_URL = (os.environ.get("PROXY_URL") or os.environ.get("PROXY") or "").strip()
# 邮箱密码登录（首选）：填了就用它登录，不用导出 cookie
PELLA_EMAIL = os.environ.get("PELLA_EMAIL", "").strip()
PELLA_PASSWORD = os.environ.get("PELLA_PASSWORD", "")

LOGIN_URL = "https://www.pella.app/login"
# 选择器同时兼容两种形态：旧版 Clerk Hosted UI（name=identifier + .cl-formButtonPrimary）、
# 新版原生表单（name=email + type=submit 的 "Log in" 按钮）。实测 2026-12-30 是新版。
EMAIL_SEL = "input[name=identifier], input[name=email]"
PWD_SEL = "input[name=password]"
PRIMARY_SEL = ".cl-formButtonPrimary, button[type=submit]"  # Clerk 提交按钮 / 新版 "Log in"
ERROR_SEL = '[data-testid="form-feedback-error"], [role="alert"]'

TIME_FMT = "%H:%M:%S %d/%m/%Y"
UTC = dt.timezone.utc
LAST_DETAILED_ERR = ""


def log(*a):
    print(*a, flush=True)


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
            log("TG 通知状态:", r.status, r.read().decode()[:160])
    except Exception as e:
        log("TG 通知失败:", e)


def parse_cookies(raw):
    """Secret 里可能只填一个值，也可能粘了整段 Cookie 头（a=1; b=2）。
    整段时全都要——Clerk 少了 __client_uat 就不认登录态，会报 ERR:no_session。
    __cf_bm / _cf 之类绑出口 IP 的丢掉，换代理出口反而会失效。"""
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
        v = v.strip().strip('"')
        if not k or k.startswith("__cf") or k.startswith("_cf"):
            continue
        parts[k] = v
    return parts


def pick_cookie(raw):
    """兼容旧调用：只返回 __client 的值。"""
    c = parse_cookies(raw)
    return c.get(COOKIE_NAME) or c.get("__session") or ""


def is_cuty(link):
    host = (urllib.parse.urlsplit(link or "").netloc or "").lower()
    return host.endswith("cuty.io") or host.endswith("cuttty.com")


def classify_links(st):
    """把 /server/detailed 里的 renew_links 拆成（全量, 未领, cuty, 非cuty）。"""
    all_links = (st or {}).get("renew_links") or []
    unclaimed = [l for l in all_links if not l.get("claimed")]
    cuty = [l for l in unclaimed if is_cuty(l.get("link"))]
    skipped = [l for l in unclaimed if not is_cuty(l.get("link"))]
    return all_links, unclaimed, cuty, skipped


def log_links(tag, all_links, unclaimed, cuty, skipped):
    """把链接情况打全（含 claimed 状态），方便和网站页面上看到的对上。"""
    log(f"      {tag}renew_links 共 {len(all_links)} 条（全量，含已领）:")
    for l in all_links:
        log(f"        {l.get('reward')}h  claimed={l.get('claimed')}  {l.get('link')}")
    log(f"      {tag}可领链接 {len(unclaimed)} 条（只刷 cuty，{len(cuty)} 条）:")
    for l in cuty:
        log(f"        {l.get('reward')}h  {l.get('link')}")
    for l in skipped:
        log(f"        [跳过] {l.get('reward')}h  {l.get('link')}")


def parse_expiry(s):
    return dt.datetime.strptime((s or "").strip(), TIME_FMT).replace(tzinfo=UTC)


def fmt_duration(secs):
    d, rem = divmod(int(secs), 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    out = []
    if d:
        out.append(f"{d} 天")
    if d or h:
        out.append(f"{h} 小时")
    out.append(f"{m} 分钟")
    return " ".join(out)


def human_left(s):
    if not s:
        return "未知"
    try:
        secs = (parse_expiry(s) - dt.datetime.now(UTC)).total_seconds()
    except Exception:
        return "格式不认识"
    if secs < 0:
        return f"已过期 {fmt_duration(-secs)}"
    return f"剩 {fmt_duration(secs)}"


def cooldown_left(st):
    """（已不再用作闸门，仅保留给日志/排查参考）续期按钮 24h 冷却，从 last_renew_update 起算。

    实测 pella 前端按钮的 disabled 只看「更新中 || 已领」，并没有这个时间闸门，
    所以主流程不再拿它挡续期。
    """
    lru = (st or {}).get("last_renew_update")
    if not lru:
        return 0
    try:
        end = parse_expiry(lru) + dt.timedelta(hours=24)
    except Exception:
        return 0
    return max(0.0, (end - dt.datetime.now(UTC)).total_seconds())


# ---------------------------------------------------------------- 浏览器里的小工具

FETCH_DETAILED_JS = """
var cb = arguments[arguments.length - 1];
var id = arguments[0];
(async function () {
    try {
        // 等 Clerk 初始化 + 从客户端 token 恢复会话（最多 15s）
        var deadline = Date.now() + 15000;
        while (Date.now() < deadline) {
            if (window.Clerk && window.Clerk.loaded && window.Clerk.session) break;
            await new Promise(function (r) { setTimeout(r, 500); });
        }
        if (!window.Clerk) { cb('ERR:no_clerk cookie=' + document.cookie.replace(/=[^;]*/g, '')); return; }
        if (!window.Clerk.session) {
            var c = window.Clerk;
            // 直接问 Clerk FAPI：这个 __client token 到底认不认、上面挂着几个会话。
            // 这条能一锤定音：token 被拒 / 认但无会话 / 网络不通。
            var fapi = c.frontendApi || 'clerk.pella.app';
            var fstat = 'ERR';
            var fdiag = 'status=ERR';
            try {
                var fr = await fetch('https://' + fapi + '/v1/client', {credentials: 'include'});
                var fb = await fr.text();
                // 防泄漏：把长 token（session JWT 等）替换掉，只留结构
                fb = fb.replace(/[A-Za-z0-9_-]{120,}/g, '<token>');
                fstat = fr.status + ' ' + fb.slice(0, 160);
                fdiag = 'status=' + fr.status;
                var fj = null;
                try { fj = JSON.parse(fb); } catch (e2) {}
                if (fj && fj.response) {
                    var rc = fj.response;
                    fdiag += ' client_id=' + (rc.id || '?')
                            + ' sessions=' + ((rc.sessions || []).length);
                }
            } catch (e) { fstat = 'ERR ' + e; fdiag = 'status=ERR ' + e; }
            var diag = [
                'loaded=' + (c.loaded ? 1 : 0),
                'client=' + (c.client ? ((c.client.sessions || []).length) : 'null'),
                'fapi=' + fapi,
                'probe=' + fdiag,
                'now=' + Math.floor(Date.now() / 1000),
                'user=' + (c.user ? 1 : 0)
            ].join(' ');
            cb('ERR:no_session ' + diag + ' body=' + fstat
               + ' cookie=' + document.cookie.replace(/=[^;]*/g, ''));
            return;
        }
        var tok = await window.Clerk.session.getToken();
        // 只带 Bearer 令牌，不要 credentials:'include'：api.pella.app 的响应是
        // access-control-allow-origin: * 且不带 allow-credentials，带凭证的跨域
        // 请求会被浏览器拦掉，fetch 直接抛 TypeError: Failed to fetch（前端自身
        // 就是这么调的，实测 2026-12-24）。
        var r = await fetch('https://api.pella.app/server/detailed?id=' + encodeURIComponent(id), {
            headers: {'Authorization': 'Bearer ' + tok}
        });
        cb(await r.text());
    } catch (e) { cb('ERR:' + e); }
})();
"""

BTN_JS = r"""
var b = document.querySelector('#submit-button');
if (!b) return null;
return {disabled: !!b.disabled || b.getAttribute('aria-disabled') === 'true',
        ref: b.getAttribute('data-ref') || '',
        text: (b.textContent || '').replace(/\s+/g, ' ').trim()};
"""


def _cookie_reason(msg):
    """把 /server/detailed 的失败原因翻译成人话，用于 TG 通知。"""
    if not msg:
        return "cookie 无效或已过期"
    if "probe=status=401" in msg or "probe=status=403" in msg:
        return "Clerk FAPI 拒了这个 __client token（401/403），token 已失效，需要重新登录后导出最新 __client"
    if "no_clerk" in msg:
        return "页面里没加载到 Clerk 脚本，无法取会话"
    if "sessions=0" in msg:
        return (
            "__client token 有效，但这个客户端上没有挂任何会话（会话被清掉/过期了）。"
            "治本：仓库 Secrets 里配 PELLA_EMAIL + PELLA_PASSWORD 走邮箱密码登录，脚本自己登录、不再依赖 cookie；"
            "或在 pella 上重新登录后重新导出 __client（但还会再过期）"
        )
    if "no_session" in msg and "sessions=" in msg:
        return "客户端上挂着会话，但页面没绑上（多半缺 __session），需要连 __session 一起导出"
    if "no_session" in msg:
        return "Clerk 不认这份 __client，需要重新登录后导出最新 __client"
    return "取不到 /server/detailed：" + msg[:80]


def get_detailed(sb, timeout=60):
    """用页面里的 Clerk token 直接调 /server/detailed。
    失败时把最后一次的错误存到 LAST_DETAILED_ERR，供 TG 通知解释原因。"""
    global LAST_DETAILED_ERR
    end = time.time() + timeout
    last = ""
    while time.time() < end:
        try:
            # 注意：SeleniumBase 的 execute_async_script(script, timeout=None) 第二个位置参数是
            # 超时时间，不是脚本参数；脚本参数必须走原生 driver，否则 SERVER_ID 会被当 timeout。
            out = sb.driver.execute_async_script(FETCH_DETAILED_JS, SERVER_ID)
        except Exception as e:
            out = "ERR:" + str(e)
        last = out
        if out and not out.startswith("ERR"):
            try:
                return json.loads(out)
            except Exception:
                pass
        sb.sleep(2)
    LAST_DETAILED_ERR = last
    # 探针要打全：sessions 的数字被截断就没法定案，放宽到 240
    log("      拿不到 /server/detailed:", str(last)[:240])
    return None


def refresh(sb, timeout=60):
    try:
        sb.refresh_page()
    except Exception:
        pass
    return get_detailed(sb, timeout)


def button_state(sb):
    try:
        return sb.driver.execute_script(BTN_JS)
    except Exception:
        return None  # 正在导航 / 会话抖动


def safe_url(sb):
    try:
        return sb.get_current_url() or ""
    except Exception:
        return ""


def close_extras(sb):
    """广告/假点击会弹新标签页，关掉回到主窗口。"""
    try:
        handles = sb.driver.window_handles
        if len(handles) > 1:
            for h in handles[1:]:
                try:
                    sb.driver.switch_to.window(h)
                    sb.driver.close()
                except Exception:
                    pass
            sb.driver.switch_to.window(handles[0])
    except Exception:
        pass


def human_click(sb, selector):
    """真人鼠标：滚到元素、随机偏移、停一下再点。"""
    try:
        el = sb.wait_for_element(selector, timeout=3)
        sb.scroll_to(selector)
        sb.sleep(0.3)
        w, h = el.size["width"], el.size["height"]
        x = random.randint(int(w * 0.2), int(w * 0.8))
        y = random.randint(int(h * 0.2), int(h * 0.8))
        ac = ActionChains(sb.driver)
        ac.move_to_element_with_offset(el, x - w // 2, y - h // 2)
        ac.pause(random.uniform(0.3, 0.7))
        ac.click()
        ac.perform()
        return True
    except Exception as e:
        log("      真人点击失败:", str(e)[:120])
        return False


def click_by_text(sb, label):
    try:
        # 值内联进脚本：UC 模式下 sb.execute_script 走 Playwright 的 page.evaluate，
        # 裸 return / arguments 都不可靠，包成 IIFE 并把参数写死最稳。
        hit = sb.driver.execute_script(
            """
            var want = %s, bs = document.querySelectorAll('button');
            for (var i = 0; i < bs.length; i++) {
                var b = bs[i];
                if ((b.textContent || '').trim().toUpperCase() === want) {
                    b.scrollIntoView({block: 'center'});
                    b.click();
                    return true;
                }
            }
            return false;
            """
            % json.dumps(label),
        )
        return bool(hit)
    except Exception:
        return False


START_JS = """
var els = document.querySelectorAll('button, a, [role=button], input[type=button], input[type=submit]');
for (var i = 0; i < els.length; i++) {
    var t = ((els[i].textContent || '') + ' ' + (els[i].getAttribute('aria-label') || '')
             + ' ' + (els[i].value || '')).replace(/\\s+/g, ' ').trim().toLowerCase();
    if (/^start\\b/.test(t)) {
        els[i].scrollIntoView({block: 'center'});
        els[i].click();
        return true;
    }
}
return false;
"""


def click_start(sb):
    """点 START 把 offline 的服务器拉起来。

    按钮文案不一定是精确的 "START"（可能是 Start server / Start now，或只有
    aria-label），所以按「以 start 开头」匹配，别只认精确等于。
    """
    try:
        hit = sb.driver.execute_script(START_JS)
    except Exception as e:
        log("      找 START 按钮异常:", str(e)[:120])
        return False
    if not hit:
        log("      页面上没有 START 按钮")
        return False
    log("      已点 START，等它起来...")
    sb.sleep(3)
    return True


def click_restart(sb):
    return click_by_text(sb, "RESTART")


# ---------------------------------------------------------------- 短链门禁

INSECURE_JS = """
var els = document.querySelectorAll('button, a, input[type=button], input[type=submit], [role=button]');
for (var i = 0; i < els.length; i++) {
    var t = (els[i].textContent || els[i].value || '').replace(/\\s+/g, ' ').trim().toLowerCase();
    if (t.indexOf('send anyway') === 0) {
        els[i].scrollIntoView({block: 'center'});
        els[i].click();
        return true;
    }
}
return false;
"""


def dismiss_insecure(sb):
    """广告链里有 HTTP 表单提交，Chrome 会弹「不安全」拦截页，必须点 Send anyway 才继续。

    不处理的话页面上没有 #submit-button，门禁循环会一直空转到超时。
    """
    try:
        hit = sb.driver.execute_script(INSECURE_JS)
    except Exception:
        return False
    if hit:
        log("      检测到非安全表单拦截页，已点 Send anyway")
        sb.sleep(1.5)
        return True
    return False


def gate(sb, link, reward, deadline_s=420):
    """把一条 cuty 链接的三页门禁走完（Continue → Turnstile → 倒计时 → Go → /renew/）。"""
    log(f"  ▶ 刷 {reward}h: {link}")
    if not open_url(sb, link, tries=3, wait_sel="#submit-button", wait_s=20):
        log("    门禁页打不开 / 没有提交按钮")
        return False
    sb.sleep(2)

    clicks = 0
    captcha_clicks = 0
    last_captcha_click = 0.0   # 上次点验证码框的时间，用来强制留出求解间隔
    renav = 0          # 被广告跳走后重开门禁链接的次数
    stuck_polls = 0    # 连续多少轮页面上没有提交按钮
    end = time.time() + deadline_s
    while time.time() < end:
        if "/renew/" in safe_url(sb):
            break
        close_extras(sb)
        dismiss_insecure(sb)
        st = button_state(sb)
        if st is None:
            # 正在导航 / 被广告跳到没有提交按钮的页面
            stuck_polls += 1
            if stuck_polls >= 4 and renav < 6:
                stuck_polls = 0
                renav += 1
                log(f"      页面上没有提交按钮（疑似被广告跳走），重开门禁链接（第 {renav} 次）")
                try:
                    sb.driver.get(link)
                    sb.sleep(3)
                except Exception as e:
                    log("      重开失败:", str(e)[:120])
            else:
                sb.sleep(1.5)
            continue
        stuck_polls = 0
        if st["disabled"]:
            # 锁着：captcha 页用 UC 的 GUI 点验证码框（真实鼠标）。
            # 关键：点完必须给 Turnstile 留求解时间（几秒到几十秒），这期间再点
            # 会把它反复重置，反而永远过不去（实测连点 11 次、1 分钟原地打转）。
            # 所以最多点 5 次，且两次点击之间至少隔 30 秒；间隔内只等不点。
            if st["ref"] == "captcha" and captcha_clicks < 5:
                now = time.time()
                if captcha_clicks == 0 or (now - last_captcha_click) >= 30:
                    try:
                        sb.uc_gui_click_captcha()
                        captcha_clicks += 1
                        last_captcha_click = now
                        log(f"    点了验证码框（第 {captcha_clicks} 次，等它求解）")
                    except Exception as e:
                        log("    uc_gui_click_captcha 异常:", str(e)[:120])
                else:
                    log("    等 Turnstile 求解中（不连点）")
            sb.sleep(3)
            continue

        clicks += 1
        ref = st["ref"]
        log(f"    第 {clicks} 次点击 [{st['text']}] (ref={ref})")
        try:
            if ref == "show":
                # Go：先真人鼠标点，没反应（被广告层挡了/假跳）退回 JS click
                human_click(sb, "#submit-button")
                sb.sleep(2.5)
                close_extras(sb)
                if button_state(sb) == st and "/renew/" not in safe_url(sb):
                    log("      真人点击没反应，退回 JS click")
                    sb.js_click("#submit-button")
            else:
                sb.js_click("#submit-button")
        except Exception as e:
            log("      点击失败:", str(e)[:120])
        sb.sleep(2.5)
        close_extras(sb)
        if clicks > 40:
            break

    url = safe_url(sb)
    if "/renew/" not in url:
        log("    ✗ 没走到 pella 续期页，停在:", url[:110])
        try:
            txt = sb.driver.execute_script(
                "return (document.body.innerText||'')"
                ".replace(/\\s+/g,' ').slice(0,200);"
            )
        except Exception:
            txt = "(读不到页面文字)"
        log("    页面:", txt)
        try:
            sb.save_screenshot(f"fail_{reward}h.png")
        except Exception:
            pass
        return False

    log("    到达续期页:", url[:100])
    # /renew 页还在 Claiming 时提前离开会掐断领取请求
    for _ in range(60):
        try:
            if "claiming" not in (sb.get_page_source() or "").lower():
                break
        except Exception:
            break
        sb.sleep(2)
    return True


def mask_email(e):
    """日志里只露邮箱前缀和域名，不露完整邮箱。"""
    if not e or "@" not in e:
        return "(非邮箱格式)"
    a, b = e.split("@", 1)
    head = a[:2] if len(a) > 2 else a[:1]
    return f"{head}***@{b}"


def _wait_sel(sb, selector, timeout=30):
    """等元素出现在 DOM 里，超时返回 False。"""
    js = "return !!document.querySelector(%s);" % json.dumps(selector)
    end = time.time() + timeout
    while time.time() < end:
        try:
            if sb.driver.execute_script(js):
                return True
        except Exception:
            pass
        sb.sleep(1)
    return False


def _input_len(sb, selector):
    """读输入框已填字符数（读不到返回 -1）。"""
    js = (
        "var e = document.querySelector(%s);"
        "return e ? e.value.length : -1;" % json.dumps(selector)
    )
    try:
        return int(sb.driver.execute_script(js))
    except Exception:
        return -1


def open_url(sb, url, tries=3, wait_sel=None, wait_s=20):
    """打开页面并等关键元素出现。

    用原生 sb.driver.get()：UC 模式下 sb.open() 会激活 CDP 模式 / 断开 chromedriver，
    之后 sb.driver.execute_async_script 会打到已经死掉的驱动端口（实测报
    HTTPConnectionPool ... Failed to establish a new connection）；而
    uc_open_with_reconnect 的断连重连又偶发「打开了但不渲染」。原生 get 最稳。
    """
    for i in range(tries):
        try:
            sb.driver.get(url)
        except Exception as e:
            log(f"      打开失败（第 {i + 1} 次）:", str(e)[:120])
            sb.sleep(2)
            continue
        if wait_sel is None or _wait_sel(sb, wait_sel, wait_s):
            return True
        log(f"      第 {i + 1} 次打开后没等到关键元素，重试")
        sb.sleep(2)
    return False


def _fill(sb, selector, text, label):
    """清空后填入，并核对字符数。

    Clerk 是 React 受控输入：优先用真实按键（sb.type）；元素不可见/不可点时
    退回 JS 设值 + 派发 input/change 事件（React 认原生 input 事件）。
    """
    try:
        sb.clear(selector)
    except Exception:
        pass
    try:
        sb.type(selector, text)
    except Exception as e:
        log(f"      sb.type 不可用（{str(e)[:60]}），退回 JS 填值")
        sb.driver.execute_script(
            "var el = document.querySelector(%s);"
            "if (!el) return -1;"
            "var setter = Object.getOwnPropertyDescriptor("
            "window.HTMLInputElement.prototype, 'value').set;"
            "setter.call(el, %s);"
            "el.dispatchEvent(new Event('input', {bubbles: true}));"
            "el.dispatchEvent(new Event('change', {bubbles: true}));"
            "return el.value.length;" % (json.dumps(selector), json.dumps(text)),
        )
    n = _input_len(sb, selector)
    if n != len(text):
        log(f"      {label}未完整填入（填入 {n}，期望 {len(text)}）")
        return False
    log(f"      {label}已填（{len(text)} 字符）")
    return True


def _click_primary(sb):
    try:
        sb.click(PRIMARY_SEL)
        return True
    except Exception as e:
        log("      点提交按钮失败:", str(e)[:120])
        return False


def login_by_email(sb):
    """邮箱+密码登录 pella。成功返回 True。

    表单结构实测：2026-12-24 是 Clerk Hosted UI（input[name=identifier] +
    .cl-formButtonPrimary）；2026-12-30 已换成原生表单（input[name=email] +
    type=submit 的 "Log in" 按钮）。选择器用逗号同时兼容两种，密码框两种都一样。
    报错文案旧版在 [data-testid="form-feedback-error"]，新版在 [role=alert]。
    """
    log("[1/4] 邮箱密码登录", LOGIN_URL)
    if not open_url(sb, LOGIN_URL, tries=3, wait_sel=EMAIL_SEL, wait_s=20):
        log("      登录页始终没出现邮箱框（页面结构可能变了）")
        return False
    if not _fill(sb, EMAIL_SEL, PELLA_EMAIL, "邮箱"):
        return False
    log("      邮箱:", mask_email(PELLA_EMAIL))

    # 有的形态是两步式：先点一次 Continue 才出密码框。
    # 先等一会儿，确认不是「页面还没渲染完」就误点 Continue
    if not _wait_sel(sb, PWD_SEL, 15):
        if not _click_primary(sb):
            return False
        sb.sleep(2)
        if not _wait_sel(sb, PWD_SEL, 30):
            log("      点 Continue 后 30 秒没出现密码框")
            return False
    if not _fill(sb, PWD_SEL, PELLA_PASSWORD, "password"):
        return False

    if not _click_primary(sb):
        return False
    log("      已提交，等跳转...")
    end = time.time() + 45
    while time.time() < end:
        if "/login" not in (safe_url(sb) or ""):
            log("      登录成功，当前 URL:", safe_url(sb))
            return True
        sb.sleep(1.5)

    err = ""
    try:
        err = sb.driver.execute_script(
            "var e = document.querySelector(%s);"
            "return e ? (e.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 200) : '';"
            % json.dumps(ERROR_SEL),
        )
    except Exception:
        pass
    log("      登录后仍停在登录页，当前 URL:", safe_url(sb))
    if err:
        log("      登录页报错:", err)
    try:
        sb.save_screenshot("login_fail.png")
    except Exception:
        pass
    return False


# ---------------------------------------------------------------- 主流程

def main():
    global LAST_DETAILED_ERR
    LAST_DETAILED_ERR = ""
    use_email = bool(PELLA_EMAIL and PELLA_PASSWORD)
    jar = parse_cookies(os.environ.get("PELLA_COOKIE"))
    client_cookie = "".join(v for _k, v in jar.items() if _k == COOKIE_NAME)
    if not use_email and not client_cookie:
        log("缺少登录凭据：需要 PELLA_EMAIL + PELLA_PASSWORD，或 PELLA_COOKIE 里的 __client")
        sys.exit(2)

    log("[0/4] 代理:", PROXY_URL or "(直连)")
    log("      登录方式:", "邮箱密码" if use_email else f"cookie {COOKIE_NAME}({len(client_cookie)})")
    chromium_args = (
        "--disable-blink-features=AutomationControlled,"
        "--no-sandbox,--disable-dev-shm-usage,--disable-gpu,--window-size=1366,900"
    )
    sb_kwargs = dict(uc=True, headless=False, headed=True, incognito=True, chromium_arg=chromium_args)
    if PROXY_URL:
        sb_kwargs["proxy"] = PROXY_URL

    with SB(**sb_kwargs) as sb:
        # UA 版本修正：SeleniumBase UC 默认发出的 UA 是 Chrome/x.0.0.0（版本被截断，
        # 是自动化的典型特征，Turnstile/Cloudflare 会据此扣分）。按浏览器真实版本
        # 覆盖成完整版本。注意：启动参数 --user-agent 会被 UC 模式改回去（实测无效），
        # 必须用 CDP 的 Network.setUserAgentOverride。
        try:
            _ver = (sb.driver.capabilities or {}).get("browserVersion") or ""
            if _ver:
                _ua = (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                    " (KHTML, like Gecko) Chrome/%s Safari/537.36" % _ver
                )
                sb.driver.execute_cdp_cmd(
                    "Network.setUserAgentOverride",
                    {"userAgent": _ua, "platform": "Win32"},
                )
                log(f"[0/4] UA 已按真实版本覆盖: Chrome/{_ver}")
        except Exception as e:
            log("      UA 覆盖失败（忽略）:", str(e)[:120])
        try:
            if use_email:
                if not login_by_email(sb):
                    tg_send(
                        "🇫🇷 Pella 续期通知\n❌ 续期失败：邮箱密码登录没成功"
                        "（账号密码不对，或登录页结构变了），请检查 PELLA_EMAIL / PELLA_PASSWORD。"
                    )
                    return
            else:
                # 登录：先到 pella 域，再塞 __client（只这一个）。
                # 属性照真实浏览器：__client 本身就是 httpOnly，照原样写才不破坏 Clerk 的会话恢复。
                sb.driver.get("https://www.pella.app/")
                spec = {
                    "name": COOKIE_NAME,
                    "value": client_cookie,
                    "domain": ".pella.app",
                    "path": "/",
                    "secure": True,
                    "httpOnly": True,
                    "sameSite": "Lax",
                }
                r = sb.driver.execute_cdp_cmd("Network.setCookie", spec)
                if not r.get("success", True):
                    log("      cookie 写入失败:", r)
            log("[1/4] 打开服务器页", SERVER_URL)
            sb.driver.get(SERVER_URL)
            # 服务器页一加载会自己 POST /server/renew/update 同步续期链接，这一步会把
            # 链接轮换、刷新 last_renew_update。等它同步完再读，否则读到的可能是轮换
            # 前的旧链接（实测：脚本读到链接的下一秒就轮换了，cuty 链接正好没被识别到）。
            sb.sleep(6)
            st = get_detailed(sb, 60)
            if not st:
                reason = _cookie_reason(LAST_DETAILED_ERR)
                log("✗ 没拿到 /server/detailed ——", reason, "| 当前 URL:", sb.get_current_url())
                try:
                    sb.save_screenshot("login_fail.png")
                except Exception:
                    pass
                tg_send("🇫🇷 Pella 续期通知\n❌ 续期失败：" + reason + "。")
                return

            expiry0 = st.get("expiry", "")
            all_links, links, cuty_links, skipped = classify_links(st)
            log(f"      状态: {st.get('status')} | 到期(UTC): {expiry0} | {human_left(expiry0)}")
            log(f"      last_renew_update: {st.get('last_renew_update')}")
            log_links("", all_links, links, cuty_links, skipped)

            if not cuty_links:
                # 第一次读到的可能是轮换前的旧链接：服务器页自己的 renew/update 同步
                # 随时会把链接换掉（实测脚本读到链接的下一秒就轮换了）。等一会儿重读，
                # 别因为读到旧链接就断定没有。
                for attempt in (1, 2):
                    log(f"[2/4] 没读到未领 cuty 链接，等 90 秒重读（第 {attempt} 次，等页面把链接轮换完）...")
                    sb.sleep(90)
                    st = get_detailed(sb, 60) or st
                    expiry0 = st.get("expiry", expiry0)
                    all_links, links, cuty_links, skipped = classify_links(st)
                    log(f"      重读后：状态 {st.get('status')} | 到期(UTC) {expiry0} | {human_left(expiry0)}")
                    log(f"      重读后 last_renew_update: {st.get('last_renew_update')}")
                    log_links("重读后 ", all_links, links, cuty_links, skipped)
                    if cuty_links:
                        break

            if not cuty_links:
                log("[2/4] 没有可领链接，直接看时间")
                log("[4/4] 结束")
                tg_send(
                    "🇫🇷 Pella 续期通知\nℹ️ 没有可领的 cuty 链接（已领过 / 只剩其它短链，跳过；"
                    "已等页面同步并重读 2 次）\n"
                    f"⏱ 到期(UTC)：{expiry0}（{human_left(expiry0)}）\n"
                    f"🖥️ 服务器状态：{st.get('status')}"
                )
                return

            # 刷之前再复核一次链接状态：claimed 标记实测会读到旧值（链接其实已领，
            # 探测却报未领），直接按它开刷会白走一遍门禁（实测就是这样卡在 Turnstile）。
            # 隔几秒重读确认，标记翻转就跳过本轮，不再浪费门禁。
            sb.sleep(6)
            st2 = get_detailed(sb, 60) or st
            expiry0 = st2.get("expiry", expiry0)
            all_links, links, cuty_links, skipped = classify_links(st2)
            log(f"      复核：状态 {st2.get('status')} | 到期(UTC) {expiry0} | {human_left(expiry0)}")
            log_links("复核 ", all_links, links, cuty_links, skipped)
            if not cuty_links:
                log("      复核后 cuty 链接已变成已领（刚才读到的是旧状态），本轮不刷")
                log("[4/4] 结束")
                tg_send(
                    "🇫🇷 Pella 续期通知\nℹ️ 探测到未领 cuty 链接，但复核时已是已领"
                    "（探测读到旧状态），本轮不刷\n"
                    f"⏱ 到期(UTC)：{expiry0}（{human_left(expiry0)}）\n"
                    f"🖥️ 服务器状态：{st2.get('status')}"
                )
                return
            log(f"      复核通过：仍有 {len(cuty_links)} 条未领 cuty 链接")

            # 可刷判据跟产品自己的 UI 对齐：pella 前端按钮的 disabled 只看
            # 「更新中 || 已领」（见 2851 chunk 里的 disabled:b||e.claimed），
            # 并没有「上次续期 + 24h」这种时间闸门。所以只要有未领的 cuty 链接就
            # 上去刷，让服务器自己说了算，不再自己发明冷却规则把该刷的挡掉。
            if st.get("last_renew_update"):
                log(f"[2/4] 上次续期 {st.get('last_renew_update')}（仅记录，不作闸门）")
            log(f"[2/4] 有 {len(cuty_links)} 条未领 cuty 链接，开刷")

            # 服务器没在跑（offline 等）就先点 START 拉起来，并轮询等它真的 running
            if (st.get("status") or "").lower() != "running":
                log(f"      状态 {st.get('status')}，先点 START 拉起来")
                if click_start(sb):
                    up = False
                    deadline = time.time() + 90
                    while time.time() < deadline:
                        sb.sleep(10)
                        st2 = refresh(sb, 60)
                        if st2 and (st2.get("status") or "").lower() == "running":
                            st, expiry0 = st2, st2.get("expiry", expiry0)
                            up = True
                            break
                        log(f"      还没起来（{(st2 or {}).get('status') or '读不到'}），继续等")
                    if up:
                        log(f"      已起来: running | 到期(UTC): {expiry0} | {human_left(expiry0)}")
                    else:
                        log("      等了 90 秒还没起来，继续走续期流程")
                else:
                    log("      没点到 START，跳过拉起")

            log("[2/4] 开始刷 cuty 门禁")
            claimed = 0
            for item in cuty_links:
                if gate(sb, item.get("link"), item.get("reward")):
                    claimed += 1

            log("[3/4] 回读到期时间确认")
            sb.driver.get(SERVER_URL)
            st2 = get_detailed(sb, 60) or {}
            expiry1 = st2.get("expiry", "")
            log(f"      到期(UTC): {expiry0} -> {expiry1} | {human_left(expiry1)}")

            added = False
            if expiry0 and expiry1:
                try:
                    added = parse_expiry(expiry1) > parse_expiry(expiry0)
                except Exception:
                    added = expiry1 != expiry0

            restart_note = ""
            if added and (st2.get("status") or "") == "running":
                restart_note = "🔄 已点 RESTART。" if click_restart(sb) else "⚠️ 没点到 RESTART，节点可能还要手动重启。"

            log("[4/4] 发通知")
            if added:
                msg = (
                    "🇫🇷 Pella 续期通知\n"
                    f"✅ 续期成功：{claimed} 条链接\n"
                    f"⏱ 到期(UTC)：{expiry0} → {expiry1}\n"
                    f"⏳ 现在 {human_left(expiry1)}\n"
                    f"{restart_note}\n"
                    f"🖥️ 服务器状态：{st2.get('status')}"
                )
            else:
                msg = (
                    "🇫🇷 Pella 续期通知\n"
                    "⚠️ 没续上：到期时间没变\n"
                    f"cuty 链接 {len(cuty_links)} 条，成功 {claimed} 条\n"
                    f"⏱ 到期(UTC)：{expiry1 or expiry0}（{human_left(expiry1 or expiry0)}）\n"
                    f"🖥️ 服务器状态：{st2.get('status')}"
                )
            log(msg)
            tg_send(msg)
        finally:
            try:
                sb.driver.quit()
            except Exception:
                pass


if __name__ == "__main__":
    main()
