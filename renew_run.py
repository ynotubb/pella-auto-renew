"""pella_renew.py 的入口：统一管本地 sing-box 出口与退出码。

参考 hostrix-patchright 的 renew_run.py：
  1. 本地读 .env（GH 直接用环境变量）；
  2. TG_TOKEN/TG_CHAT 兼容映射到 TG_BOT_TOKEN/TG_CHAT_ID；
  3. 用 SingboxProxy.from_env() 包住主流程：配了 NODE_LINK 就自动拉起本地 sing-box，
     面板 HTTP 与 Patchright 浏览器共用该出口；起不来直接报错退出（exit 1），不偷偷直连；
  4. 退出码透传：0 正常 / 1 续期失败 / 2 缺凭据 / 3 登录态失效。
"""
import contextlib
import os
import pathlib
import sys

# Windows 控制台默认 GBK/cp936，中文日志会 UnicodeEncodeError 直接崩；强制 UTF-8 输出
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HERE = pathlib.Path(__file__).parent


def load_env():
    p = HERE / ".env"
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


load_env()
if os.environ.get("TG_TOKEN") and not os.environ.get("TG_BOT_TOKEN"):
    os.environ["TG_BOT_TOKEN"] = os.environ["TG_TOKEN"]
if os.environ.get("TG_CHAT") and not os.environ.get("TG_CHAT_ID"):
    os.environ["TG_CHAT_ID"] = os.environ["TG_CHAT"]

import pella_renew  # noqa: E402
from singbox_local import SingboxProxy  # noqa: E402

rc = 1
try:
    if os.environ.get("FORCE_DIRECT") == "1":
        print("[proxy] FORCE_DIRECT=1：本轮直连，不起 sing-box", flush=True)
        proxy_cm = contextlib.nullcontext()
    else:
        proxy_cm = SingboxProxy.from_env()
    with proxy_cm:
        rc = pella_renew.main()
except RuntimeError as e:
    print(f"运行失败（不偷偷直连）：{e}", flush=True)
    pella_renew.tg_send(f"🇫🇷 Pella 续期通知\n❌ 运行失败：{str(e)[:200]}")
    rc = 1
except Exception as e:
    print(f"异常退出：{type(e).__name__}: {e}", flush=True)
    rc = 1

sys.exit(rc)
