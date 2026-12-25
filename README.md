# pella-auto-renew

Pella.app 免费服务器自动续期：每天定时登录面板（邮箱密码，或回退用 cookie），
把页面上的 cuty 短链广告门禁真走完，最后由 pella 续期页自己把时长加上。

## 用法

**1. 配登录凭据（二选一）**

- **首选：邮箱密码。** 仓库 Settings → Secrets and variables → Actions 里加两条：
  - `PELLA_EMAIL`：Pella 账号邮箱
  - `PELLA_PASSWORD`：Pella 账号密码

  脚本会自己打开 `https://www.pella.app/login`，用 Clerk 的登录表单登录
  （邮箱框 `input[name=identifier]`、密码框 `input[name=password]`、
  提交按钮 `.cl-formButtonPrimary`），登录成功再进续期流程。密码只用于登录，
  不写进日志和通知。
- **回退：cookie。** 不加邮箱密码，改加 `PELLA_COOKIE`，填登录状态下
  DevTools → Application → Cookies 里 `__client` 的值（整段 Cookie 头也认，只取 `__client`）。
  导出前必须确认 pella 是登录状态，登出后导出的 `__client` 指向的客户端上没有会话，续期必然失败。
- 两者都没配：脚本直接退出并提示缺凭据，不会空跑。

**2. 其余 Secret**

`TG_BOT_TOKEN` + `TG_CHAT_ID`（续期结果通知）、`SERVER_ID`（不填则用默认那台）、
`NODE_LINK`（可选，代理分享链接；不填就直连）。

**3. 跑起来**

- 定时：cron 一天四次（UTC 00:00 / 06:00 / 12:00 / 18:00，即北京 08:00 / 14:00 / 20:00 / 02:00），不用手动管。
- 手动：Actions → Pella Auto Renew → Run workflow，分支选 **main**。

**4. 看结果**

日志从 `[0/4] 代理` 起是主流程，`登录方式:` 那行会告诉你这次用的是邮箱密码还是 cookie；
续期结果看 TG 通知。失败时日志会给具体原因（登录没成功 / cookie 无会话 / 门禁没过等），
不用猜。

## 真实流程（2026-12-18 抓包还原）

1. 登录面板（邮箱密码首选，未配则注入 Clerk 会话 cookie）后打开服务器页；
   页面自己会请求 `GET api.pella.app/server/detailed?id=<id>`，从这个 JSON 取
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

- 一天四次：UTC 00:00 / 06:00 / 12:00 / 18:00（北京 08:00 / 14:00 / 20:00 / 02:00），
  cron `0 0,6,12,18 * * *`。
- **可刷判据跟 pella 自己的前端一致：只要有「未领」的 cuty 链接就刷**，没有
  「上次续期 + 24h」这种时间闸门。pella 前端那个 `Add 24 Hours (cuty)` 按钮的
  `disabled` 只看「更新中 || 已领」（源码里 `disabled:b||e.claimed`），链接没被领
  就是可点的。所以脚本不再拿 `last_renew_update` 卡自己——以前就是这里判断错了，
  把明明能刷的轮次挡掉了。
- 链接按 ~24h 轮换（页面上写 `Links update every 24 hours`）：领掉之后到下次轮换前
  不会再有可领链接，所以一天最多也就刷上一次，不用担心重复刷。
- 没有 cuty 链接时只汇报剩余时间，不报错。

## Secrets（仓库 Settings -> Secrets and variables -> Actions）

**首选邮箱密码登录**，不用导出 cookie：填了 `PELLA_EMAIL` + `PELLA_PASSWORD`，
脚本会自己在 `https://www.pella.app/login` 上用 Clerk 的登录表单登录（邮箱框
`input[name=identifier]`、密码框 `input[name=password]`、提交按钮
`.cl-formButtonPrimary`），登录成功再进续期流程。

没填邮箱密码时，回退到 cookie：脚本**只认 `__client` 这一个 cookie**，其余
（`__client_uat`、`__session` 等）不用填。`PELLA_COOKIE` 直接填 `__client` 的值即可；
如果整段粘了 Cookie 请求头（`a=1; b=2` 那种），脚本会只挑出 `__client`，其余忽略。

判定标准：导出前先确认 pella 页面是**登录状态**。`__client` 里带的客户端 token 是登录态的载体，
登出后再导出，脚本拿它去问 Clerk 会被判定为无会话，续期必然失败。

**自检方法**（只针对 cookie 方式）：在已登录的 pella 页面控制台里跑这一句，
看客户端上挂了几个会话：

```js
fetch('https://clerk.pella.app/v1/client', {credentials:'include'})
  .then(r => r.json())
  .then(d => console.log('client_id=' + d.response.id,
                         'sessions=' + d.response.sessions.length));
```

`sessions` 必须 **大于 0** 才算登录态。脚本日志里的 `client_id` 就是注入的 `__client`
指向的客户端——两个 `client_id` 对不上，说明粘的不是当前浏览器正在用的那个 `__client`。

**更省事的判断**：不用跑上面这句。只要 pella 页面上能正常看到你的服务器列表（没被弹去登录页），
这个浏览器就是登录态，直接从它的 F12 → Application → Cookies → pella.app 里复制 `__client`
即可，那份值必然指向一个有会话的客户端。

| Secret | 说明 |
|---|---|
| `PELLA_EMAIL` | Pella 账号邮箱（**首选登录方式**，和 `PELLA_PASSWORD` 一起填） |
| `PELLA_PASSWORD` | Pella 账号密码（只用于登录，不写进日志/通知） |
| `PELLA_COOKIE` | 可选，回退用。登录状态下 DevTools → Application → Cookies 里 **`__client`** 的值（脚本只认这一个；粘整段 Cookie 头时只取 `__client`） |
| `TG_BOT_TOKEN` | Telegram 机器人 token（通知用） |
| `TG_CHAT_ID` | Telegram 通知目标 chat id |
| `SERVER_ID` | pella 服务器 id（服务器页 URL `/server/<id>` 里那串）；不填则用默认那台 |
| `NODE_LINK` | 可选。代理分享链接（`hysteria2://` / `vless://` / `vmess://`），脚本会转成 sing-box 配置让浏览器走它出口；不填就直连 |

## 手动触发

Actions -> Pella Auto Renew -> Run workflow。
