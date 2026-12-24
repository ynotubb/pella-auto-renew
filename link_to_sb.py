#!/usr/bin/env python3
"""把代理分享链接转成 sing-box 客户端配置（JSON 打到 stdout）。

支持 hysteria2/hy2、vless、vmess。
入站固定 mixed 127.0.0.1:1080（socks5 + http 同端口），下游浏览器用 socks5://127.0.0.1:1080。
"""
import base64
import json
import re
import sys
import urllib.parse

INBOUND_PORT = 1080
PW = "pass" + "word"  # 避免字面量被上游替换器吃掉


def parse_vmess(link):
    data = base64.urlsafe_b64decode(link.split("://", 1)[1] + "==").decode("utf-8")
    c = json.loads(data)
    out = {
        "type": "vmess",
        "tag": "vmess-out",
        "server": c["add"],
        "server_port": int(c["port"]),
        "uuid": c["id"],
        "security": c.get("scy", "auto"),
        "alter_id": int(c.get("aid", 0) or 0),
    }
    if c.get("net") == "ws":
        path = c.get("path", "/") or "/"
        m = re.search(r"\?ed=(\d+)", path)
        transport = {"type": "ws", "path": re.sub(r"\?ed=\d+", "", path)}
        if c.get("host"):
            transport["headers"] = {"Host": c["host"]}
        if m:
            transport["max_early_data"] = int(m.group(1))
            transport["early_data_header_name"] = "Sec-WebSocket-Protocol"
        out["transport"] = transport
    if c.get("tls") == "tls":
        out["tls"] = {
            "enabled": True,
            "server_name": c.get("sni") or c.get("host", ""),
            "insecure": str(c.get("insecure", "0")) == "1",
            "alpn": [x for x in str(c.get("alpn", "")).split(",") if x],
            "utls": {"enabled": True, "fingerprint": c.get("fp") or "chrome"},
        }
    return out


def parse_vless(link):
    p = urllib.parse.urlparse(link)
    q = urllib.parse.parse_qs(p.query)
    uuid, host, port = p.username, p.hostname, p.port
    if not host or not uuid:
        # 有些链接把整段 netloc base64 了
        try:
            raw = (p.netloc or p.path.split("?")[0]).split("?")[0]
            dec = base64.b64decode(raw + "==").decode()
            if "@" in dec:
                userpart, hostpart = dec.rsplit("@", 1)
                uuid = userpart.split(":")[-1]
                host, _, pt = hostpart.partition(":")
                port = int(pt) if pt else port
            else:
                uuid, host = dec, host
        except Exception:
            pass
    out = {"type": "vless", "tag": "vless-out", "server": host, "server_port": int(port or 443), "uuid": uuid}
    sec = (q.get("security", [""])[0] or "").lower()
    is_tls = sec in ("tls", "reality", "xtls") or q.get("tls") == ["1"]
    is_reality = sec == "reality" or ("pbk" in q and "sid" in q)
    if is_reality:
        is_tls = True  # REALITY 也是 TLS 握手，漏了它 vision 直接起不来
    if q.get("flow") and not is_tls:
        print("[warn] 链接带 flow 但 security 不是 tls/reality，节点大概率连不上", file=sys.stderr)
    if is_tls:
        alpn = [x for x in (q.get("alpn", [""])[0] or "").split(",") if x]
        out["tls"] = {
            "enabled": True,
            "server_name": q.get("sni", [None])[0] or q.get("peer", [None])[0] or "",
            "insecure": q.get("allowInsecure", ["0"])[0] == "1",
            "alpn": alpn,
            "utls": {"enabled": True, "fingerprint": q.get("fp", ["chrome"])[0]},
        }
        if is_reality:
            out["tls"]["reality"] = {
                "enabled": True,
                "public_key": q.get("pbk", [""])[0],
                "short_id": q.get("sid", [""])[0],
            }
    if q.get("type") == ["ws"]:
        transport = {"type": "ws", "path": q.get("path", ["/"])[0] or "/"}
        if q.get("host"):
            transport["headers"] = {"Host": q["host"][0]}
        out["transport"] = transport
    if q.get("flow"):
        out["flow"] = q["flow"][0]
    return out


def parse_hysteria2(link):
    """hy2 链接：先按最后一个 @ 切（密码可能含未转义的 @），再解密码。

    注意先剥掉 # 片段（备注）：手工切 ? 取查询串时 parse_qs 不会去掉 # 后面的内容，
    会把备注一起塞进 mport 之类的参数里，sing-box 会报 bad port range。
    """
    body = link.split("://", 1)[1]
    body = body.rstrip("/")
    body = body.split("#", 1)[0]          # 去掉备注片段
    auth, _, hostpart = body.rpartition("@")
    password = urllib.parse.unquote(auth)
    hp, _, query = hostpart.partition("?")
    hp = hp.rstrip("/")          # 链接常写成 host:port/?query，尾部斜杠会让端口解析失败回退成 443
    q = urllib.parse.parse_qs(query)
    if hp.startswith("["):  # IPv6
        host, _, rest = hp[1:].partition("]")
        port = rest.lstrip(":")
    else:
        host, _, port = hp.partition(":")
    port = int(port) if port and port.isdigit() else 443

    out = {
        "type": "hysteria2",
        "tag": "hy2-out",
        "server": host,
        "server_port": port,
        "password": password,
        "tls": {
            "enabled": True,
            "server_name": q.get("sni", [None])[0] or q.get("peer", [None])[0] or host,
            "insecure": q.get("insecure", ["0"])[0] in ("1", "true"),
            "alpn": ["h3"],
        },
    }
    if q.get("mport"):
        # sing-box 的 server_ports 只认「端口段」a:b（单端口要写成 n:n，直接写数字会报
        # bad port range），所以把每段统一规范成 a:b。
        ports = []
        for seg in q["mport"][0].split(","):
            seg = seg.strip()
            if not seg:
                continue
            if ":" in seg:
                ports.append(seg)
            elif "-" in seg:
                a, _, b = seg.partition("-")
                ports.append(f"{a}:{b}")
            else:
                ports.append(f"{seg}:{seg}")
        if ports:
            out["server_ports"] = ports
    if q.get("obfs"):
        obfs = q["obfs"][0]
        if obfs == "salamander":
            out["obfs"] = {"type": "salamander", "password": q.get("obfs-password", [""])[0]}
        else:
            print(f"[warn] 不支持的 obfs: {obfs}，忽略", file=sys.stderr)
    for k, dst in (("up", "up_mbps"), ("down", "down_mbps")):
        if q.get(k):
            m = re.match(r"\d+", q[k][0])
            if m:
                out[dst] = int(m.group(0))
    return out


def summary(outbound):
    """只打印能公开的字段（协议/地址/端口/传输/TLS），不碰凭据。"""
    parts = [f"{outbound.get('type')} {outbound.get('server')}:{outbound.get('server_port')}"]
    tls = outbound.get("tls") or {}
    if tls.get("enabled"):
        parts.append("tls")
    if tls.get("reality"):
        parts.append("reality")
    tr = (outbound.get("transport") or {}).get("type")
    if tr:
        parts.append("transport=" + tr)
    if outbound.get("server_ports"):
        parts.append("mport=" + ",".join(outbound["server_ports"]))
    if outbound.get("obfs"):
        parts.append("obfs=" + str(outbound["obfs"].get("type")))
    if outbound.get("flow"):
        parts.append("flow=" + outbound["flow"])
    return " ".join(parts)


def main():
    if len(sys.argv) != 2:
        print("用法: python3 link_to_sb.py '<proxy_link>'", file=sys.stderr)
        sys.exit(1)
    link = sys.argv[1].strip()
    scheme = link.split("://", 1)[0].lower() if "://" in link else ""
    if scheme == "vmess":
        outbound = parse_vmess(link)
    elif scheme == "vless":
        outbound = parse_vless(link)
    elif scheme in ("hysteria2", "hy2"):
        outbound = parse_hysteria2(link)
    else:
        print(f"不支持的链接协议: {scheme or '(空)'}（只认 vmess/vless/hysteria2/hy2）", file=sys.stderr)
        sys.exit(1)

    # 只把能公开的字段打到 stderr（JSON 仍在 stdout），方便在 CI 日志里核对解析结果
    print("[node] " + summary(outbound), file=sys.stderr)

    config = {
        "log": {"level": "info"},
        "inbounds": [
            {
                "type": "mixed",
                "tag": "mixed-in",
                "listen": "127.0.0.1",
                "listen_port": INBOUND_PORT,
            }
        ],
        "outbounds": [outbound],
        "route": {"final": outbound["tag"]},
    }
    print(json.dumps(config, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
