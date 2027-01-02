# pella-auto-renew（Patchright 版）

Pella.app 免费服务器自动续期：**Patchright** headed 浏览器走原生 cuty 24h 广告门禁，
由 pella 续期页自己发续期请求，最后**回读 `/server/detailed` 对账**确认到期时间真的涨了。
支持 `NODE_LINK` 填节点分享链接自动起本地 sing-box 作统一出口。

> **运行环境：GitHub Actions 用 Windows runner（`windows-latest`）。**
> CF 盾（Turnstile）对 Linux xvfb + CDP 合成点击不友好，Windows 真实桌面 +
> PyAutoGUI 真实鼠标点击才容易过（参考 `katabump-renew` 的实证：`uc_gui_click_captcha`
> 内部即 PyAutoGUI）。切回 CDP 点击排查时设 `PELLA_FORCE_CDP_CLICK=1`。

- `singbox_local.py`：自动找/下载 sing-box（默认 `1.14.10`，缓存在 `~/.cache/pella-sb`）、自动挑空闲端口、
  `check` 校验、起本地 mixed 入站、实测出口（先轮换多个查 IP 站，查 IP 站被节点屏蔽时回退实测 `pella.app` 可达即放行），把本地代理地址写进环境变量 `PELLA_LOCAL_PROXY_URL`。
  浏览器走该出口；起不来直接报错退出（`exit 1`），不偷偷直连。
- `renew_run.py`：入口包装。本地读 `.env`，GH 读环境变量；拉起/收尾 sing-box；透传退出码。
- `pella_renew.py`：登录（邮箱密码优先，或 `__client` cookie）→ 读 `expiry` / `renew_links` →
  Patchright 原生 cuty 门禁 → 回读对账 → RESTART → TG 通知。
- `link_to_sb.py`：把节点链接转成 sing-box 配置（`vless` / `vmess` / `trojan` / `hysteria2` / `hy2` /
  `tuic` / `ss` / `socks5` / `http` 等），兼容 `reality` 与 `mport` 端口段。

## GitHub Actions Secrets

| Secret | 必填 | 说明 |
|---|---|---|
| `PELLA_EMAIL` / `PELLA_PASSWORD` | 推荐 | 邮箱密码登录。打开 `https://www.pella.app/login` 自动填表登录（选择器同时兼容新版 `input[name=email]` + `button[type=submit]` 与旧版 `input[name=identifier]` + `.cl-formButtonPrimary`）。密码不写进日志和通知 |
| `PELLA_COOKIE` | 回退 | 不配邮箱密码时用。登录状态下 DevTools → Application → Cookies 里 **`__client`** 的值（也可粘整段 Cookie 头，脚本自动去掉绑 IP 的 `__cf` 系 cookie，保留 `__client` 等）。`__client` 必须来自**已登录**的浏览器，否则客户端上无会话（`sessions=0`） |
| `TG_BOT_TOKEN` / `TG_CHAT_ID` | 否 | Telegram 通知（也兼容 `TG_TOKEN` / `TG_CHAT` 变量名） |
| `SERVER_ID` | 否 | pella 服务器 id（URL `/server/<id>` 那串），不填用脚本默认那台 |
| `NODE_LINK` | 否 | 节点分享链接。填了自动起本地 sing-box 出口；留空直连 |

登录凭据两者都没配：退出码 `2`，不空跑。登录态失效/cookie 无会话：退出码 `3`。

## 判成功与退出码（不假绿）

- **只刷未领的 cuty 24h**（`srnky.com` 32h 跳过）；`renew_links` 全量打日志（含 `claimed`）。
- 没读到未领 cuty 时先等页面同步、再隔 90 秒重读 2 次；准备开刷前再复核一次 `claimed` 状态，
  标记翻转成已领就跳过本轮（不白走门禁）。
- **成功只认回读**：重新请求 `GET api.pella.app/server/detailed?id=`，比较 `expiry`（UTC）是否变大。
  即使浏览器回跳追踪超时，只要回读到期时间涨了也算成功。
- 有提交但**没加上时长** → 该次记失败，**整体退出码 `1`，Actions 显示失败**（不假绿）。
- 没链接可领（都已领过）属于正常状态，退出码 `0` 并汇报剩余时间。
- 续期成功且服务器 running 时自动点 **RESTART**；服务器 offline 时先点 **START** 拉起来再刷。

## 定时与触发

- cron `0 0,6,12,18 * * *`（UTC 00:00 / 06:00 / 12:00 / 18:00，北京 08:00 / 14:00 / 20:00 / 02:00）。
- 手动：Actions → Pella Auto Renew → Run workflow（分支 `main`）。
- 每次运行结束把 `time.txt` 提交到当前分支保活，并清理本 workflow 的历史 run（只留本次）。

## 本地 / VPS 运行

```bash
pip install patchright
python -m patchright install chromium

# 本地可用 .env 写 PELLA_EMAIL/PELLA_PASSWORD 或 PELLA_COOKIE、NODE_LINK、TG_BOT_TOKEN、TG_CHAT_ID
python renew_run.py            # 实跑一次（配了 NODE_LINK 会自动下载并拉起 sing-box）
HEADLESS=1 python renew_run.py # 调试用无头模式（线上默认 headless=False + xvfb）

# Linux / VPS：
xvfb-run -a -s "-screen 0 1280x800x24" python renew_run.py
```
