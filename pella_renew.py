#!/usr/bin/env python3
"""Pella.app 免费服务器自动续期（Playwright，按真实抓包还原）。

真实流程（2026-12-18 手刷抓包验证）：

  1. 注入 Clerk 会话 cookie，打开服务器页。页面自己会请求
     GET /server/detailed?id=<id>，我们从那个 JSON 里取真正的
     expiry（UTC 的 "HH:MM:SS DD/MM/YYYY"）和 renew_links。
     页面上那句 "is expiring in -45 Hours" 是前端自己算错的，不能拿来判时间。

  2. 只刷 cuty.io 那条可领链接（srnky.com 那套 32h 不自动做），门禁必须真走完：
        cuty.io/<slug>  ->  302 cuttty.com/<slug>
        第 1 页  #submit-button 等 ladder 放开（Continue）
        第 2 页  Turnstile 验证（I am not a robot）
        第 3 页  8 秒倒计时（Go）
        POST cuttty.com/go/<slug> -> 302 https://pella.app/renew/<token>
        pella 前端自己 POST api.pella.app/server/renew?id=<token>
        -> {"success":"Server renewed succesfully"}

  3. 回读 /server/detailed 对比 expiry 确认真的加了时长，点 RESTART，发 TG。

环境变量：PELLA_COOKIE / TG_BOT_TOKEN / TG_CHAT_ID / SERVER_ID
"""

import asyncio
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

from playwright.async_api import async_playwright

COOKIE_NAME = "__client"
SERVER_ID = os.environ.get("SERVER_ID") or "51b4682180514daa8f65cc052a16487c"  # 空串也回退默认
SERVER_URL = f"https://www.pella.app/server/{SERVER_ID}"
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")

TIME_FMT = "%H:%M:%S %d/%m/%Y"
UTC = dt.timezone.utc

ALLOWED_PAGES: set = set()   # 我们自己开/要用的页面；其它（广告弹的）一律关掉
DETAILED: dict = {}   # 最近一次 /server/detailed 的响应体
RENEW: list = []      # 本页发的 /server/renew 结果 (status, body)


def log(*a):
    print(*a, flush=True)


def tg_send(text):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        log("未配置 TG，跳过通知")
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


def is_cuty(link):
    """只自动刷 cuty.io 这条链（cuttty.com 是它的落地域名）；srnky.com 那套参数不碰。"""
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
    """expiry 是 UTC 的 "HH:MM:SS DD/MM/YYYY"，跟现在比出剩余/过期多久。"""
    if not s:
        return "未知"
    try:
        secs = (parse_expiry(s) - dt.datetime.now(UTC)).total_seconds()
    except Exception:
        return "格式不认识"
    if secs < 0:
        return f"已过期 {fmt_duration(-secs)}"
    return f"剩 {fmt_duration(secs)}"


# ---------------------------------------------------------------- 页面事件


async def on_response(resp):
    """从页面自己发的请求里拿数据，省得自己算 Authorization。"""
    try:
        url, req = resp.url, resp.request
        if "api.pella.app/server/detailed" in url and req.method == "GET" and resp.status == 200:
            j = await resp.json()
            DETAILED.clear()
            DETAILED.update(j)
        elif "api.pella.app/server/renew?" in url and req.method == "POST":
            RENEW.append((resp.status, (await resp.text())[:200]))
    except Exception:
        pass


async def close_stray_page(p):
    """假点击/广告会 window.open 出新标签页，留着没用还占内存。"""
    await asyncio.sleep(1)
    try:
        if p not in ALLOWED_PAGES:
            await p.close()
    except Exception:
        pass


async def wait_detailed(timeout=90):
    for _ in range(timeout):
        if DETAILED:
            return DETAILED
        await asyncio.sleep(1)
    return None


async def refresh_state(page, timeout=90):
    DETAILED.clear()
    await page.reload(wait_until="domcontentloaded", timeout=60000)
    return await wait_detailed(timeout)


async def page_text(page, n=220):
    try:
        return await page.evaluate(
            "n => (document.body.innerText || '').replace(/\\s+/g, ' ').slice(0, n)", n
        )
    except Exception:
        return "(读不到页面文字)"


# ---------------------------------------------------------------- 短链门禁


async def try_captcha(page, cap):
    """Turnstile / hCaptcha / reCAPTCHA 的框在跨域 iframe 里，能点就点一下。
    拿不到 checkbox（嵌套 frame / shadow DOM）就按坐标点 widget 左侧那个方框——
    CI 的数据中心 IP 上 Turnstile 是交互式，不点它按钮永远 aria-disabled。"""
    if cap["clicks"] >= 10:
        return
    # 已通过就别乱点
    try:
        state = await page.evaluate(
            "() => { const t = document.querySelector('#turnstile-container'); return t ? t.getAttribute('data-captcha') : ''; }"
        )
        if state == "solved":
            return
    except Exception:
        pass
    for sel in (
        "iframe[src*='challenges.cloudflare.com']",
        "iframe[title*='Turnstile']",
        "iframe[src*='hcaptcha.com']",
        "iframe[title*='hCaptcha']",
        "iframe[src*='recaptcha']",
    ):
        try:
            fl = page.frame_locator(sel)
            box = fl.locator("input[type='checkbox']").first
            if await box.count() > 0:
                await box.click(timeout=2000)
                cap["clicks"] += 1
                log("    点了验证码框")
                return
        except Exception:
            continue
    # 坐标兜底：widget 是 300x65，复选框在左侧约 (26, 32) 处
    try:
        box = await page.locator("#turnstile-container").bounding_box()
        if box and box["width"] > 100 and box["height"] > 40:
            x = box["x"] + 26
            y = box["y"] + box["height"] / 2
            await page.mouse.move(x, y, steps=5)
            await asyncio.sleep(0.2)
            await page.mouse.click(x, y)
            cap["clicks"] += 1
            log("    按坐标点了验证码框")
    except Exception:
        pass


async def button_state(page):
    try:
        return await page.evaluate(
            """() => {
                const b = document.querySelector('#submit-button');
                if (!b) return null;
                return {
                    // 站点用 aria-disabled 锁按钮，光看 .disabled 会点早了
                    disabled: !!b.disabled || b.getAttribute('aria-disabled') === 'true',
                    ref: b.getAttribute('data-ref') || '',
                    waiting: b.getAttribute('data-wait-for') || '',
                    text: (b.textContent || '').replace(/\\s+/g, ' ').trim(),
                };
            }"""
        )
    except Exception:
        return None  # 正在导航


async def js_click_submit(page):
    """广告的 iframe 常盖在按钮上，Playwright 的坐标点击会超时；直接触发元素 click。"""
    await page.evaluate(
        "() => { const b = document.querySelector('#submit-button'); if (b) b.click(); }"
    )


async def click_submit(page):
    """先按人的点法：滚到按钮、鼠标移过去、随机偏移点一下。
    按钮被广告层盖住（elementFromPoint 不是它）或坐标点没引起任何变化，再退回 JS click。"""
    try:
        info = await page.evaluate(
            """() => {
                const b = document.querySelector('#submit-button');
                if (!b) return null;
                b.scrollIntoView({block: 'center'});
                const r = b.getBoundingClientRect();
                const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
                const top = document.elementFromPoint(cx, cy);
                return {x: r.x, y: r.y, w: r.width, h: r.height,
                        covered: !(top === b || b.contains(top))};
            }"""
        )
        if info and not info["covered"] and info["w"] > 4 and info["h"] > 4:
            import random
            x = info["x"] + info["w"] * random.uniform(0.25, 0.75)
            y = info["y"] + info["h"] * random.uniform(0.25, 0.75)
            await page.mouse.move(x, y, steps=random.randint(3, 8))
            await asyncio.sleep(random.uniform(0.15, 0.4))
            await page.mouse.click(x, y)
            return
    except Exception:
        pass
    await js_click_submit(page)


async def wait_enabled(page, cap, timeout=150):
    end = time.time() + timeout
    while time.time() < end:
        st = await button_state(page)
        if st and not st["disabled"]:
            return st
        await try_captcha(page, cap)
        await asyncio.sleep(2)
    return None


async def wait_step_change(page, old_ref, timeout=15):
    """点完之后等这一页换掉：ref 变了 / URL 变了 / 按钮没了（正在导航）。
    点了几秒没反应 = 假点击（弹广告去了），返回 False 让上层重点。"""
    end = time.time() + timeout
    while time.time() < end:
        await asyncio.sleep(1.5)
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=3000)
        except Exception:
            pass
        if "/renew/" in page.url:
            return True
        st = await button_state(page)
        if st is None or st.get("ref") != old_ref:
            return True
    return False


async def claim(ctx, item, reward):
    """把一条可领链接的门禁走完，靠 pella 前端自己发 /server/renew 完成续期。"""
    link = item.get("link", "")
    log(f"  ▶ 刷 {reward}h: {link}")
    n0 = len(RENEW)
    page = await ctx.new_page()
    ALLOWED_PAGES.add(page)
    cap = {"clicks": 0}
    try:
        try:
            await page.goto(link, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            log("    打不开链接:", e)
            return False

        # 每次 Go 假跳（302 回同一个短链首页）要再走一遍 first→captcha→show，
        # 实测 HAR 里连点 3 次 Go 才真跳 pella，一轮假循环就烧掉 3 次点击，所以给到 30。
        tries = 0
        while tries < 30 and "/renew/" not in page.url:
            st = await wait_enabled(page, cap, 150)
            if not st:
                log("    ✗ 门禁没走完（按钮一直没解锁），页面:", await page_text(page))
                await page.screenshot(path=f"fail_{reward}h.png")
                return False
            ref = st.get("ref") or ""
            tries += 1
            log(f"    第 {tries} 次点击 [{st.get('text', '')}] (ref={ref})")
            try:
                await click_submit(page)
            except Exception as e:
                log("    点击失败:", e)
                await page.screenshot(path=f"fail_{reward}h.png")
                return False
            if await wait_step_change(page, ref, 15):
                log("      页面换了")
            else:
                log("      没跳转（多半弹了广告），等 2 秒重点")
                await asyncio.sleep(2)

        if "/renew/" not in page.url:
            log("    ✗ 没走到 pella 续期页，停在:", page.url[:110])
            log("    页面:", await page_text(page))
            await page.screenshot(path=f"fail_{reward}h.png")
            return False

        log("    到达续期页:", page.url[:100])
        for _ in range(60):
            if len(RENEW) > n0:
                break
            await asyncio.sleep(1)
        if len(RENEW) > n0:
            # /renew 页还在 Claiming 时提前关页会掐断领取请求，等它跑完
            for _ in range(60):
                try:
                    if "claiming" not in (await page.content()).lower():
                        break
                except Exception:
                    break
                await asyncio.sleep(2)
            code, body = RENEW[-1]
            log(f"    /server/renew -> HTTP {code} {body}")
            if "renewed" in body.lower():
                return True
            log("    ✗ 服务端没认这一条")
            return False
        log("    ✗ 页面没发 /server/renew（没登录或被拦）")
        await page.screenshot(path=f"fail_{reward}h.png")
        return False
    finally:
        ALLOWED_PAGES.discard(page)
        await page.close()


# ---------------------------------------------------------------- 主流程


async def click_restart(page):
    try:
        btn = page.locator("button", has_text=re.compile(r"^\s*RESTART\s*$", re.I)).first
        await btn.click(timeout=15000)
        log("已点 RESTART，等 60 秒让服务器起来")
        await asyncio.sleep(60)
        return True
    except Exception as e:
        log("没点到 RESTART:", e)
        return False


async def click_start(page):
    """服务器没在跑（STOPPED/SUSPENDED）先把 START 点起来，不然续完还是停的。"""
    try:
        hit = await page.evaluate(
            """() => {
                const bs = [...document.querySelectorAll('button')];
                const b = bs.find(x => (x.textContent || '').trim().toUpperCase() === 'START');
                if (!b) return false;
                b.scrollIntoView({block: 'center'});
                b.click();
                return true;
            }"""
        )
        if not hit:
            log("      页面上没有 START 按钮")
            return False
        log("      已点 START，等 15 秒")
        await asyncio.sleep(15)
        return True
    except Exception as e:
        log("      点 START 失败:", e)
        return False


async def cooling(page, links):
    """续期按钮还在冷却时，锚点 class 会带 opacity-50 / pointer-events-none。
    只看这次要刷的那几条链接：页面上的其它链接（已领过的）本来就灰着，拿它们判会误报。"""
    hrefs = [l.get("link") for l in (links or []) if l.get("link")]
    if not hrefs:
        return False
    try:
        hit = await page.evaluate(
            r"""hrefs => {
                const as = [...document.querySelectorAll('a[href]')];
                for (const a of as) {
                    const h = a.getAttribute('href') || '';
                    if (!hrefs.some(x => h === x || h.includes(x) || x.includes(h))) continue;
                    if (/opacity-50|pointer-events-none/.test(a.className || '')) return h;
                }
                return '';
            }""",
            hrefs,
        )
        if hit:
            log(f"      冷却中的链接: {hit}")
        return bool(hit)
    except Exception:
        return False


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


def pick_cookie(raw):
    """Secret 里可能只填值，也可能粘了整段 Cookie 头（a=1; b=2）。
    整段时只挑会话那个（COOKIE_NAME，退而求其次 __session），其它 cookie 一律不设——
    __cf_bm 之类绑 IP，硬塞进去反而会被 Cloudflare 挡。"""
    raw = (raw or "").strip().strip('"').strip("'")
    if ";" not in raw:
        if "=" in raw and raw.split("=", 1)[0].strip().strip('"') == COOKIE_NAME:
            return raw.split("=", 1)[1].strip().strip('"')
        return raw
    parts = {}
    for seg in raw.split(";"):
        seg = seg.strip()
        if "=" in seg:
            k, v = seg.split("=", 1)
            parts[k.strip()] = v.strip().strip('"')
    if COOKIE_NAME in parts:
        return parts[COOKIE_NAME]
    if "__session" in parts:
        return parts["__session"]
    return raw


async def main():
    cookie = pick_cookie(os.environ.get("PELLA_COOKIE"))
    if not cookie:
        log("缺少 PELLA_COOKIE")
        sys.exit(2)
    if ";" in cookie or " " in cookie:
        log("PELLA_COOKIE 解析后仍含非法字符（分号/空格），请检查 Secret")
        sys.exit(2)

    headless = os.environ.get("PELLA_HEADLESS", "0") == "1"

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--lang=en-US",
            ],
        )
        ctx = await browser.new_context(locale="en-US", viewport={"width": 1366, "height": 900})
        await ctx.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        await ctx.add_cookies(
            [
                {
                    "name": COOKIE_NAME,
                    "value": cookie,
                    "domain": ".pella.app",
                    "path": "/",
                    "expires": -1,
                    "httpOnly": True,
                    "secure": True,
                    "sameSite": "Lax",
                }
            ]
        )
        ctx.on("response", on_response)
        ctx.on("page", close_stray_page)

        page = await ctx.new_page()
        ALLOWED_PAGES.add(page)
        log("[1/4] 打开服务器页", SERVER_URL)
        await page.goto(SERVER_URL, wait_until="domcontentloaded", timeout=60000)
        st = await wait_detailed(90)
        if not st:
            log("✗ 没等到 /server/detailed —— cookie 多半失效了，当前 URL:", page.url)
            await page.screenshot(path="login_fail.png")
            tg_send(
                "🇫🇷 Pella 续期通知\n❌ 续期失败：cookie 已失效（服务器页打不开），请重新导出 PELLA_COOKIE。"
            )
            await browser.close()
            sys.exit(1)

        expiry0 = st.get("expiry", "")
        links = [l for l in (st.get("renew_links") or []) if not l.get("claimed")]
        cuty_links = [l for l in links if is_cuty(l.get("link"))]
        skipped = [l for l in links if not is_cuty(l.get("link"))]
        log(f"      状态: {st.get('status')} | 到期(UTC): {expiry0} | {human_left(expiry0)}")
        log(f"      detailed 字段: {','.join(sorted(st.keys()))}")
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
            await browser.close()
            return

        # 服务器没在跑就先拉起来（照抄原项目：先 START 再判时间）
        if (st.get("status") or "").lower() != "running":
            log("      状态不是 running，先点 START")
            if await click_start(page):
                st = await refresh_state(page, 90) or st
                expiry0 = st.get("expiry", expiry0)
                log(f"      起来后: {st.get('status')} | 到期(UTC): {expiry0} | {human_left(expiry0)}")

        # 冷却：从 last_renew_update 起算 24 小时。锚点变灰不能当冷却——服务器过期时它也灰。
        left = cooldown_left(st)
        if left > 0:
            log(f"[2/4] 还在冷却，还有 {fmt_duration(left)}（上次续期 {st.get('last_renew_update')}）")
            tg_send(
                "🇫🇷 Pella 续期通知\n"
                "🕒 还在冷却（上次续期起 24 小时），这轮不刷\n"
                f"⏱ 到期(UTC)：{expiry0}（{human_left(expiry0)}）\n"
                f"🔁 上次续期：{st.get('last_renew_update')}（还剩 {fmt_duration(left)} 解冻）\n"
                f"🖥️ 服务器状态：{st.get('status')}"
            )
            await browser.close()
            return
        if await cooling(page, cuty_links):
            log("      锚点是灰的，但按 last_renew_update 算冷却已过，照样刷")

        log("[2/4] 开始刷 cuty 门禁")
        claimed = 0
        for item in cuty_links:
            if await claim(ctx, item, item.get("reward")):
                claimed += 1

        log("[3/4] 回读到期时间确认")
        st2 = await refresh_state(page, 90)
        expiry1 = (st2 or {}).get("expiry", "")
        log(f"      到期(UTC): {expiry0} -> {expiry1} | {human_left(expiry1)}")

        added = False
        if expiry0 and expiry1:
            try:
                added = parse_expiry(expiry1) > parse_expiry(expiry0)
            except Exception:
                added = expiry1 != expiry0

        restart_note = ""
        if added and (st2 or {}).get("status") == "running":
            restart_note = "🔄 已点 RESTART。" if await click_restart(page) else "⚠️ 没点到 RESTART，节点可能还要手动重启。"

        log("[4/4] 发通知")
        if added:
            msg = (
                "🇫🇷 Pella 续期通知\n"
                f"✅ 续期成功：{claimed} 条链接\n"
                f"⏱ 到期(UTC)：{expiry0} → {expiry1}\n"
                f"⏳ 现在 {human_left(expiry1)}\n"
                f"{restart_note}\n"
                f"🖥️ 服务器状态：{(st2 or {}).get('status')}"
            )
        else:
            msg = (
                "🇫🇷 Pella 续期通知\n"
                "⚠️ 没续上：到期时间没变\n"
                f"cuty 链接 {len(cuty_links)} 条，成功 {claimed} 条\n"
                f"⏱ 到期(UTC)：{expiry1 or expiry0}（{human_left(expiry1 or expiry0)}）\n"
                f"🖥️ 服务器状态：{(st2 or {}).get('status')}"
            )
        log(msg)
        tg_send(msg)
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
