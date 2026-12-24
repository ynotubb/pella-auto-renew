# pella-auto-renew

Pella.app 免费服务器自动续期：每天定时用 cookie 登录面板，把页面上的
cuty 短链广告门禁真走完，最后由 pella 续期页自己把时长加上。

## 真实流程（2026-12-18 抓包还原）

1. 注入 Clerk 会话 cookie 打开服务器页；页面自己会请求
   `GET api.pella.app/server/detailed?id=<id>`，从这个 JSON 取
   `expiry`（UTC 的 `HH:MM:SS DD/MM/YYYY`）和 `renew_links`。
   ⚠️ 页面上那句 `Your server is expiring in -45 Hours ...` 是前端自己算错的，不能用它判时间。
2. 只刷 `cuty.io` 那条链接（`srnky.com` 的 32 小时那条不自动做）。门禁少一步都不给时长：
   - `cuty.io/<slug>` → `cuttty.com/<slug>`
   - 第 1 页：等 ladder 锁放开 → 点 Continue
   - 第 2 页：Turnstile 验证 → 点 I am not a robot
   - 第 3 页：8 秒倒计时 → 点 Go
   - `POST cuttty.com/go/<slug>` → 302 `https://pella.app/renew/<token>`
   - 该页前端自己 `POST api.pella.app/server/renew?id=<token>` → `{"success":"Server renewed succesfully"}`
3. 回读 `/server/detailed` 对比 expiry 确认时长真加上了 → 点 RESTART → TG 通知。

## 实现要点

- SeleniumBase UC 模式 + Chromium，`headless=False` 运行（CI 里套 `xvfb-run -a`）：
  Turnstile 在数据中心 IP 上是交互式挑战，普通 Playwright 点不动，UC 模式用真实鼠标事件 + 去 CDP 痕迹才能过。
- 按钮用 `aria-disabled` 锁，光看 `.disabled` 会点早。
- 广告 iframe / 假跳常让点击不生效：captcha 页用 `uc_gui_click_captcha()`，Go 页先真实鼠标点、没反应再退 JS click。
- 时间一律以 API 返回的 `expiry`（UTC）为准；冷却看 `last_renew_update + 24h`，不看锚点灰不灰。
- 可选 sing-box 代理出口（`NODE_LINK`），住宅 IP 过 Turnstile 更稳。

## 定时

- 一天三次：UTC 00:30 / 08:30 / 16:30（北京 08:30 / 16:30 / 00:30），cron `30 0,8,16 * * *`。
- 续期按钮有 24 小时冷却（`/server/detailed` 的 `last_renew_update` 起算），
  页面上锚点带 `opacity-50` / `pointer-events-none` 就是还在冷却 → 当轮直接退出并通知，
  解冻后最近的那一次 run 才会真去刷。
- 没有 cuty 链接时只汇报剩余时间，不报错。

## Secrets（仓库 Settings -> Secrets and variables -> Actions）

⚠️ 必须用**登录状态**下导出的 cookie。`PELLA_COOKIE` 只填单条 cookie 的值即可；
也可以直接粘整段 Cookie 请求头（`a=1; b=2` 那种），脚本会把整组都写进浏览器
（只丢弃 `__cf_bm` 这类绑出口 IP 的）。

判定标准：`__client_uat` 是 **0** 就代表当前是登出态，Clerk 不会认这份 cookie，
续期必然失败。所以导出前先确认 pella 页面是登录好的，带上 `__client` + `__client_uat`（非 0）
（有 `__session` 也一并带上，脚本按真实浏览器属性写：只有 `__session` 是 httpOnly）。

| Secret | 说明 |
|---|---|
| `PELLA_COOKIE` | 登录状态下 DevTools → Application → Cookies 里 Clerk 的 cookie 值。可以只填 `__client`，也可以粘整段 Cookie 头（带 `__client_uat` 时必须非 0，否则视为登出态） |
| `TG_BOT_TOKEN` | Telegram 机器人 token（通知用） |
| `TG_CHAT_ID` | Telegram 通知目标 chat id |
| `SERVER_ID` | pella 服务器 id（服务器页 URL `/server/<id>` 里那串）；不填则用默认那台 |
| `NODE_LINK` | 可选。代理分享链接（`hysteria2://` / `vless://` / `vmess://`），脚本会转成 sing-box 配置让浏览器走它出口；不填就直连 |

## 手动触发

Actions -> Pella Auto Renew -> Run workflow。
