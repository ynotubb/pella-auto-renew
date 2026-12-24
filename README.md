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

- Playwright + Chromium，`headless=False` 运行（CI 里套 `xvfb-run -a`）：短链门禁要真浏览器。
- 按钮用 `aria-disabled` 锁，光看 `.disabled` 会点早。
- 广告 iframe 常盖住按钮，Playwright 坐标点击会超时 → 直接触发元素的 `click()`。
- 时间一律以 API 返回的 `expiry`（UTC）为准。

## 定时

- 一天三次：UTC 00:30 / 08:30 / 16:30（北京 08:30 / 16:30 / 00:30），cron `30 0,8,16 * * *`。
- 续期按钮有 24 小时冷却（`/server/detailed` 的 `last_renew_update` 起算），
  页面上锚点带 `opacity-50` / `pointer-events-none` 就是还在冷却 → 当轮直接退出并通知，
  解冻后最近的那一次 run 才会真去刷。
- 没有 cuty 链接时只汇报剩余时间，不报错。

## Secrets（仓库 Settings -> Secrets and variables -> Actions）

| Secret | 说明 |
|---|---|
| `PELLA_COOKIE` | 登录 pella 后 DevTools → Application → Cookies 里那个 Clerk 会话 cookie 的值 |
| `TG_BOT_TOKEN` | Telegram 机器人 token（通知用） |
| `TG_CHAT_ID` | Telegram 通知目标 chat id |
| `SERVER_ID` | pella 服务器 id（服务器页 URL `/server/<id>` 里那串）；不填则用默认那台 |

## 手动触发

Actions -> Pella Auto Renew -> Run workflow。
