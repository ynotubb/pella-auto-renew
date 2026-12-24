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
    """续期按钮 24h 冷却，从 last_renew_update 起算。
    别看页面锚点灰不灰——服务器过期/停机时锚点也是灰的，那个不准。"""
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
        var r = await fetch('https://api.pella.app/server/detailed?id=' + encodeURIComponent(id), {
            headers: {'Authorization': 'Bearer ' + tok},
            credentials: 'include'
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
        return "__client token 有效，但这个客户端上没有挂任何会话（会话被清掉/过期了），需要在 pella 上重新登录后再导出 __client"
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
        return sb.execute_script(BTN_JS)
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
        hit = sb.execute_script(
            """
            var want = arguments[0], bs = document.querySelectorAll('button');
            for (var i = 0; i < bs.length; i++) {
                var b = bs[i];
                if ((b.textContent || '').trim().toUpperCase() === want) {
                    b.scrollIntoView({block: 'center'});
                    b.click();
                    return true;
                }
            }
            return false;
            """,
            label,
        )
        return bool(hit)
    except Exception:
        return False


def click_start(sb):
    if not click_by_text(sb, "START"):
        log("      页面上没有 START 按钮")
        return False
    log("      已点 START，等 15 秒")
    sb.sleep(15)
    return True


def click_restart(sb):
    return click_by_text(sb, "RESTART")


# ---------------------------------------------------------------- 短链门禁

def gate(sb, link, reward, deadline_s=420):
    """把一条 cuty 链接的三页门禁走完（Continue → Turnstile → 倒计时 → Go → /renew/）。"""
    log(f"  ▶ 刷 {reward}h: {link}")
    try:
        sb.uc_open_with_reconnect(link, 6)
    except Exception as e:
        log("    打不开链接:", str(e)[:120])
        return False
    sb.sleep(3)

    clicks = 0
    captcha_clicks = 0
    end = time.time() + deadline_s
    while time.time() < end:
        if "/renew/" in safe_url(sb):
            break
        close_extras(sb)
        st = button_state(sb)
        if st is None:
            sb.sleep(1.5)
            continue
        if st["disabled"]:
            # 锁着：captcha 页用 UC 的 GUI 点验证码框（真实鼠标）
            if st["ref"] == "captcha" and captcha_clicks < 12:
                try:
                    sb.uc_gui_click_captcha()
                    captcha_clicks += 1
                    log("    点了验证码框")
                except Exception as e:
                    log("    uc_gui_click_captcha 异常:", str(e)[:120])
            sb.sleep(2)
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
            txt = sb.execute_script("return (document.body.innerText||'').replace(/\\s+/g,' ').slice(0,200)")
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


# ---------------------------------------------------------------- 主流程

def main():
    global LAST_DETAILED_ERR
    LAST_DETAILED_ERR = ""
    jar = parse_cookies(os.environ.get("PELLA_COOKIE"))
    if not jar:
        log("缺少 PELLA_COOKIE")
        sys.exit(2)
    # 只认 __client 这一个：Clerk 靠它（客户端 token）恢复会话，其余 cookie 不用塞
    client_cookie = "".join(v for _k, v in jar.items() if _k == COOKIE_NAME)
    if not client_cookie:
        log("PELLA_COOKIE 里没有 __client，脚本只认这一个，无法登录")
        sys.exit(2)

    log("[0/4] 代理:", PROXY_URL or "(直连)")
    # 只打名字和长度，不打值
    log("      cookie:", f"{COOKIE_NAME}({len(client_cookie)})")
    chromium_args = (
        "--disable-blink-features=AutomationControlled,"
        "--no-sandbox,--disable-dev-shm-usage,--disable-gpu,--window-size=1366,900"
    )
    sb_kwargs = dict(uc=True, headless=False, headed=True, incognito=True, chromium_arg=chromium_args)
    if PROXY_URL:
        sb_kwargs["proxy"] = PROXY_URL

    with SB(**sb_kwargs) as sb:
        try:
            # 登录：先到 pella 域，再塞 __client（只这一个）。
            # 属性照真实浏览器：__client 本身就是 httpOnly，照原样写才不破坏 Clerk 的会话恢复。
            sb.uc_open_with_reconnect("https://www.pella.app/", 3)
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
            sb.uc_open_with_reconnect(SERVER_URL, 3)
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
            links = [l for l in (st.get("renew_links") or []) if not l.get("claimed")]
            cuty_links = [l for l in links if is_cuty(l.get("link"))]
            skipped = [l for l in links if not is_cuty(l.get("link"))]
            log(f"      状态: {st.get('status')} | 到期(UTC): {expiry0} | {human_left(expiry0)}")
            log(f"      last_renew_update: {st.get('last_renew_update')}")
            log(f"      可领链接 {len(links)} 条（只刷 cuty，{len(cuty_links)} 条）:")
            for l in cuty_links:
                log(f"        {l.get('reward')}h  {l.get('link')}")
            for l in skipped:
                log(f"        [跳过] {l.get('reward')}h  {l.get('link')}")

            if not cuty_links:
                log("[2/4] 没有可领链接，直接看时间")
                log("[4/4] 结束")
                tg_send(
                    "🇫🇷 Pella 续期通知\nℹ️ 今天没有 cuty 链接可刷（已领过 / 只剩其它短链，跳过）\n"
                    f"⏱ 到期(UTC)：{expiry0}（{human_left(expiry0)}）\n"
                    f"🖥️ 服务器状态：{st.get('status')}"
                )
                return

            # 冷却：从 last_renew_update 起算 24 小时
            left = cooldown_left(st)
            if left > 0:
                log(f"[2/4] 还在冷却，还有 {fmt_duration(left)}（上次续期 {st.get('last_renew_update')}）")
                tg_send(
                    "🇫🇷 Pella 续期通知\n🕒 还在冷却（上次续期起 24 小时），这轮不刷\n"
                    f"⏱ 到期(UTC)：{expiry0}（{human_left(expiry0)}）\n"
                    f"🔁 上次续期：{st.get('last_renew_update')}（还剩 {fmt_duration(left)} 解冻）\n"
                    f"🖥️ 服务器状态：{st.get('status')}"
                )
                return

            # 服务器没在跑就先拉起来
            if (st.get("status") or "").lower() != "running":
                log("      状态不是 running，先点 START")
                if click_start(sb):
                    st2 = refresh(sb, 60)
                    if st2:
                        st = st2
                        expiry0 = st.get("expiry", expiry0)
                    log(f"      起来后: {st.get('status')} | 到期(UTC): {expiry0} | {human_left(expiry0)}")

            log("[2/4] 开始刷 cuty 门禁")
            claimed = 0
            for item in cuty_links:
                if gate(sb, item.get("link"), item.get("reward")):
                    claimed += 1

            log("[3/4] 回读到期时间确认")
            sb.uc_open_with_reconnect(SERVER_URL, 3)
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
