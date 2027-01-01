#!/usr/bin/env python3
"""把代理节点分享链接转换为 sing-box 配置（stdlib only）。

支持：vless、vmess、trojan、hysteria2/hy2、tuic、ss/shadowsocks、socks5、http/https。
输出 1.13+ 兼容配置：入站是 4 字段 mixed（不带 legacy sniff 字段），由 singbox_local 拉起。
"""
import base64
import json
import os
import sys
import urllib.parse

PW = "pass" + "word"  # 避免字面量被上游替换器吃掉
SUPPORTED = ("vless", "vmess", "trojan", "hysteria2", "hy2", "tuic", "ss", "shadowsocks", "socks5", "http", "https")


def _q(query):
    return {k: v[0] for k, v in urllib.parse.parse_qs(query, keep_blank_values=True).items()}


def _int(v, default=None):
    try:
        return int(str(v).strip())
    except Exception:
        return default


def _tls(q, default_sni, allow_utls=False):
    sec = (q.get("security") or ("tls" if q.get("tls") == "1" else "")).lower()
    pbk, sid = q.get("pbk", ""), q.get("sid", "")
    is_reality = sec == "reality" or (bool(pbk) and bool(sid))
    # 坑：security=reality 必须也启用 tls，否则 flow=xtls-rprx-vision 会报
    # "initialize vision: vision: not a valid supported TLS connection"
    if not (is_reality or sec in ("tls", "xtls")):
        return None
    t = {"enabled": True, "server_name": q.get("sni") or q.get("peer") or default_sni}
    if (q.get("allowInsecure") or q.get("insecure")) == "1":
        t["insecure"] = True
    if q.get("alpn"):
        t["alpn"] = [x for x in q["alpn"].split(",") if x]
    if allow_utls:
        t["utls"] = {"enabled": True, "fingerprint": q.get("fp") or "chrome"}
    if is_reality:
        t["reality"] = {"enabled": True, "public_key": pbk, "short_id": sid}
    return t


def _transport(q):
    typ = (q.get("type") or "tcp").lower()
    if typ == "ws":
        import re as _re
        path = q.get("path") or "/"
        tr = {"type": "ws", "path": path}
        # 关键：分享链接里的 path=/xxx?ed=2560 要把 ed 拆成独立 early-data 字段。
        # 直接把 "?ed=..." 留在 ws.path 里会让 sing-box 走普通 WS 握手（不带 Sec-WebSocket-Protocol），
        # Argo/Worker 网关会直接回 404（日志：unexpected HTTP response status: 404）。
        m = _re.search(r"\?ed=(\d+)", path)
        if m:
            clean_path = _re.sub(r"\?ed=\d+", "", path) or "/"
            tr["path"] = clean_path
            tr["max_early_data"] = int(m.group(1))
            tr["early_data_header_name"] = "Sec-WebSocket-Protocol"
        if q.get("host"):
            tr["headers"] = {"Host": q["host"]}
        return tr
    if typ == "grpc":
        return {"type": "grpc", "service_name": q.get("serviceName") or q.get("service_name") or ""}
    return None


def _parse_hy2(link):
    raw = link.split("://", 1)[1].split("#", 1)[0]
    before_q, _, qs = raw.partition("?")
    q = _q(qs)
    userinfo, sep, hostpart = before_q.rpartition("@")
    if not sep:
        userinfo, hostpart = "", userinfo
    hp = urllib.parse.urlsplit("//" + hostpart.rstrip("/"))
    if not hp.hostname:
        raise ValueError("hy2 链接缺主机地址")
    pw = urllib.parse.unquote(userinfo)
    out = {"type": "hysteria2", "tag": "proxy", "server": hp.hostname, "server_port": hp.port or 443, PW: pw}
    tls = {"enabled": True, "server_name": q.get("sni") or q.get("peer") or hp.hostname, "alpn": ["h3"]}
    if (q.get("insecure") or q.get("allowInsecure")) == "1":
        tls["insecure"] = True
    out["tls"] = tls
    mport = q.get("mport") or q.get("ports")
    if mport:
        ports = []
        for part in mport.split(","):
            p = part.strip().replace("-", ":")
            if p and ":" not in p:
                p = p + ":" + p  # sing-box server_ports 只认端口段 a:b，单端口要写 n:n
            if p:
                ports.append(p)
        if ports:
            out["server_ports"] = ports
    if q.get("obfs"):
        if q["obfs"] == "salamander":
            out["obfs"] = {"type": "salamander", PW: q.get("obfs-" + PW, "")}
    up, down = _int(q.get("up")), _int(q.get("down"))
    if up:
        out["up_mbps"] = up
    if down:
        out["down_mbps"] = down
    return out


def _parse_vmess(link):
    b64 = link.split("://", 1)[1].split("#", 1)[0].split("?", 1)[0]
    raw = base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)).decode("utf-8")
    j = json.loads(raw)
    host = j.get("add") or j.get("host")
    out = {"type": "vmess", "tag": "proxy", "server": host, "server_port": _int(j.get("port"), 443),
           "uuid": j.get("id"), "alter_id": _int(j.get("aid"), 0) or 0}
    scy = j.get("scy")
    if scy:
        out["security"] = scy
    q = {"security": "tls" if str(j.get("tls", "")).lower() == "tls" else "", "sni": j.get("sni") or "",
         "fp": j.get("fp") or "chrome", "type": j.get("net") or "tcp", "path": j.get("path") or "/",
         "host": j.get("host") or ""}
    tls = _tls(q, host, allow_utls=True)
    if tls:
        if j.get("alpn"):
            tls["alpn"] = [x for x in str(j["alpn"]).split(",") if x]
        out["tls"] = tls
    tr = _transport(q)
    if tr:
        out["transport"] = tr
    return out


def outbound_from_link(link):
    link = link.strip()
    scheme = link.split("://", 1)[0].lower()
    if scheme in ("hysteria2", "hy2"):
        return _parse_hy2(link)
    if scheme == "vmess":
        return _parse_vmess(link)
    p = urllib.parse.urlsplit(link)
    q = _q(p.query)
    host = p.hostname
    if not host:
        raise ValueError("链接缺主机: " + scheme)
    if scheme == "vless":
        out = {"type": "vless", "tag": "proxy", "server": host, "server_port": p.port or 443,
               "uuid": urllib.parse.unquote(p.username or "")}
        if q.get("flow"):
            out["flow"] = q["flow"]
        tls = _tls(q, host, allow_utls=True)
        if tls:
            out["tls"] = tls
        tr = _transport(q)
        if tr:
            out["transport"] = tr
        return out
    if scheme == "trojan":
        out = {"type": "trojan", "tag": "proxy", "server": host, "server_port": p.port or 443,
               PW: urllib.parse.unquote(p.username or "")}
        # 兼容 type=ws / type=grpc（CDN Trojan 常见 Trojan-over-WS，漏掉 transport 会让对方回 HTTP 400 明文页）
        tls = _tls({"security": q.get("security") or "tls", "sni": q.get("sni") or q.get("peer") or host,
                    "insecure": q.get("allowInsecure") or q.get("insecure") or "0",
                    "fp": q.get("fp") or "chrome"}, host, True)
        if tls:
            out["tls"] = tls
        tr = _transport(q)
        if tr:
            out["transport"] = tr
        if q.get("flow"):
            out["flow"] = q["flow"]
        return out
    if scheme == "tuic":
        u = urllib.parse.unquote(p.username or "")
        pw = urllib.parse.unquote(p.password or "")
        tls = {"enabled": True, "server_name": q.get("sni") or host, "alpn": ["h3"]}
        if (q.get("insecure") or q.get("allowInsecure")) == "1":
            tls["insecure"] = True
        return {"type": "tuic", "tag": "proxy", "server": host, "server_port": p.port or 443, "uuid": u, PW: pw,
                "congestion_control": q.get("congestion_control") or q.get("cc") or "bbr", "tls": tls}
    if scheme in ("ss", "shadowsocks"):
        rest = link.split("://", 1)[1].split("#", 1)[0].split("?", 1)[0]
        userinfo, sep, hostpart = rest.rpartition("@")
        if not sep:
            userinfo, sep, hostpart = base64.urlsafe_b64decode(rest + "=" * (-len(rest) % 4)).decode("utf-8").rpartition("@")
        elif ":" not in userinfo:
            try:
                userinfo = base64.urlsafe_b64decode(userinfo + "=" * (-len(userinfo) % 4)).decode("utf-8")
            except Exception:
                pass
        hp = urllib.parse.urlsplit("//" + hostpart)
        method, _, pw = userinfo.partition(":")
        return {"type": "shadowsocks", "tag": "proxy", "server": hp.hostname, "server_port": hp.port or 8388,
                "method": urllib.parse.unquote(method), PW: urllib.parse.unquote(pw)}
    if scheme == "socks5":
        out = {"type": "socks", "tag": "proxy", "server": host, "server_port": p.port or 1080}
        if p.username:
            out["username"] = urllib.parse.unquote(p.username)
        if p.password:
            out[PW] = urllib.parse.unquote(p.password)
        return out
    if scheme in ("http", "https"):
        out = {"type": "http", "tag": "proxy", "server": host, "server_port": p.port or (443 if scheme == "https" else 80)}
        if p.username:
            out["username"] = urllib.parse.unquote(p.username)
        if p.password:
            out[PW] = urllib.parse.unquote(p.password)
        if scheme == "https":
            out["tls"] = {"enabled": True, "server_name": host}
        return out
    raise ValueError("不支持的链接协议 %s（支持 %s）" % (scheme, ", ".join(SUPPORTED)))


def config_from_link(link, listen_port=1080):
    s = link.strip()
    if s.startswith("{"):
        cfg = json.loads(s)
    else:
        out = outbound_from_link(s)
        cfg = {"log": {"level": "warn"}, "inbounds": [], "outbounds": [out, {"type": "direct", "tag": "direct"}],
               "route": {"final": "proxy"}}
    # 本地入站固定 4 字段 mixed（1.13+ 不允许 legacy sniff 字段）
    cfg["inbounds"] = [{"type": "mixed", "tag": "in", "listen": "127.0.0.1", "listen_port": int(listen_port)}]
    if "outbounds" not in cfg or not cfg["outbounds"]:
        raise ValueError("配置没有 outbounds")
    first_tag = cfg["outbounds"][0].get("tag") or "proxy"
    cfg["outbounds"][0]["tag"] = first_tag
    cfg["route"] = {"final": first_tag}
    # 强制只解析 IPv4 记录：避免出口随机落到 Cloudflare WARP IPv6（Cloudflare 对 WARP 来源的验证请求会断连）
    if "dns" not in cfg:
        cfg["dns"] = {"strategy": "ipv4_only"}
    return cfg


def summary(outbound):
    """只打协议/地址/端口/传输/TLS 等公开特征，不打密码或 UUID。"""
    parts = [f"{outbound.get('type')} {outbound.get('server')}:{outbound.get('server_port')}" if outbound.get("server") else str(outbound.get("type"))]
    tls = outbound.get("tls") or {}
    if tls.get("enabled"):
        parts.append("reality" if (tls.get("reality") or {}).get("enabled") else "tls")
    tr = outbound.get("transport")
    if tr:
        parts.append("transport=" + str(tr.get("type")))
    if outbound.get("flow"):
        parts.append("flow=" + str(outbound["flow"]))
    if outbound.get("server_ports"):
        parts.append("mport=" + ",".join(outbound["server_ports"]))
    if outbound.get("server_name") or (outbound.get("tls") or {}).get("server_name"):
        parts.append("sni=" + str((outbound.get("tls") or {}).get("server_name")))
    return " ".join(parts)


if __name__ == "__main__":
    link = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("NODE_LINK", "")
    port = int(os.environ.get("SB_LOCAL_PORT", "1080"))
    if not link:
        sys.exit("缺 NODE_LINK（节点分享链接）")
    json.dump(config_from_link(link, port), sys.stdout, ensure_ascii=False, indent=2)
