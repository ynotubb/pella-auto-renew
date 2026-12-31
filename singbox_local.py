#!/usr/bin/env python3
"""本地拉起 sing-box mixed 入站，供 pella API HTTP 与 Patchright 浏览器共用同一个出口。

参考 hostrix-patchright 的 singbox_local.py：自动找/下载 sing-box（默认 1.14.10，
缓存到 ~/.cache/pella-sb），自动挑空闲端口，check 通过再启动，实测出口 IP，
就绪后把本地 HTTP 代理地址写进环境变量 PELLA_LOCAL_PROXY_URL。
"""
import json
import os
import platform
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

from link_to_sb import config_from_link, summary

DEFAULT_SB_VERSION = "1.14.10"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _find_binary_in(path):
    p = Path(path)
    if p.is_file():
        return p, p.parent
    names = ("sing-box.exe",) if os.name == "nt" else ("sing-box",)
    for n in names:
        hits = list(p.rglob(n))
        if hits:
            return hits[0], hits[0].parent
    raise FileNotFoundError("解压目录里找不到 sing-box 二进制: " + str(p))


def ensure_singbox():
    explicit = os.environ.get("SINGBOX_BIN", "").strip()
    if explicit and Path(explicit).exists():
        p = Path(explicit).resolve()
        return str(p), str(p.parent)
    which = shutil.which("sing-box")
    if which:
        return which, str(Path(which).resolve().parent)

    ver = (os.environ.get("SINGBOX_VERSION") or DEFAULT_SB_VERSION).lstrip("v")
    sysname, machine = platform.system().lower(), platform.machine().lower()
    arch = "arm64" if machine in ("arm64", "aarch64") else "amd64"
    base = Path(os.environ.get("SINGBOX_CACHE_DIR") or (Path.home() / ".cache" / "pella-sb"))
    cache_dir = base / f"v{ver}-{sysname}-{arch}"
    exe_name = "sing-box.exe" if sysname == "windows" else "sing-box"
    marker_dir = cache_dir / f"active-{ver}"
    if (marker_dir / exe_name).exists():
        return str(marker_dir / exe_name), str(marker_dir)

    cache_dir.mkdir(parents=True, exist_ok=True)
    if sysname == "windows":
        url = f"https://github.com/SagerNet/sing-box/releases/download/v{ver}/sing-box-{ver}-windows-amd64.zip"
        pkg = cache_dir / f"sb-{ver}.zip"
        urllib.request.urlretrieve(url, pkg)
        with zipfile.ZipFile(pkg) as z:
            z.extractall(cache_dir / f"v{ver}-unpacked")
        bin_path, bin_parent = _find_binary_in(cache_dir / f"v{ver}-unpacked")
        if marker_dir.exists():
            shutil.rmtree(marker_dir)
        shutil.copytree(bin_parent, marker_dir)
        return str(marker_dir / exe_name), str(marker_dir)

    if sysname == "linux":
        url = f"https://github.com/SagerNet/sing-box/releases/download/v{ver}/sing-box-{ver}-linux-{arch}.tar.gz"
    else:
        url = f"https://github.com/SagerNet/sing-box/releases/download/v{ver}/sing-box-{ver}-darwin-{arch}.tar.gz"
    pkg = cache_dir / f"sb-{ver}.tar.gz"
    print("[proxy] 下载 sing-box " + ver + " …", flush=True)
    urllib.request.urlretrieve(url, pkg)
    with tarfile.open(pkg) as t:
        t.extractall(cache_dir / f"v{ver}-unpacked", filter="data")
    bin_path, bin_parent = _find_binary_in(cache_dir / f"v{ver}-unpacked")
    if marker_dir.exists():
        shutil.rmtree(marker_dir)
    shutil.copytree(bin_parent, marker_dir)  # 整目录保留（含 libcronet.so）
    exe = marker_dir / exe_name
    exe.chmod(0o755)
    return str(exe), str(marker_dir)


class SingboxProxy:
    @classmethod
    def from_env(cls):
        return cls(os.environ.get("NODE_LINK", "") or os.environ.get("HX_PROXY", ""))

    def __init__(self, link=None, listen_port=None):
        self.link = (link if link is not None else os.environ.get("NODE_LINK", "")).strip()
        self.listen_port = listen_port or _free_port()
        self.proc = None
        self.tmp = None
        self.proxy_url = ""
        self._old_env_proxy = None

    def __enter__(self):
        if not self.link:
            return None
        self.tmp = tempfile.mkdtemp(prefix="psb-")
        try:
            cfg = config_from_link(self.link, self.listen_port)
            cfg_path = os.path.join(self.tmp, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False)
            if os.name != "nt":
                try:
                    os.chmod(cfg_path, 0o600)
                except Exception:
                    pass
            print(f"[node] {summary(cfg['outbounds'][0])}", flush=True)

            bin_path, bin_dir = ensure_singbox()
            env = dict(os.environ)
            for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
                env.pop(k, None)
            if os.name != "nt":
                env["LD_LIBRARY_PATH"] = bin_dir + (":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")

            check = subprocess.run([bin_path, "check", "-c", cfg_path], env=env, capture_output=True, text=True, timeout=30)
            if check.returncode != 0:
                raise RuntimeError("sing-box check 失败: " + (check.stderr or check.stdout)[-800:])

            log_path = os.path.join(self.tmp, "sing-box.log")
            self._logf = open(log_path, "w", encoding="utf-8")
            self.proc = subprocess.Popen([bin_path, "run", "-c", cfg_path], stdout=self._logf, stderr=subprocess.STDOUT, env=env)
            self.proxy_url = f"http://127.0.0.1:{self.listen_port}"

            deadline = time.time() + 15
            while time.time() < deadline:
                if self.proc.poll() is not None:
                    break
                try:
                    with socket.create_connection(("127.0.0.1", self.listen_port), timeout=0.5):
                        break
                except OSError:
                    time.sleep(0.3)
            else:
                raise RuntimeError("sing-box 端口未就绪\n" + self._log_tail(log_path))

            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": self.proxy_url, "https": self.proxy_url}))
            exit_ip = None
            err = None
            for _ in range(4):
                try:
                    with opener.open("https://api.ipify.org", timeout=15) as r:
                        exit_ip = r.read().decode().strip()
                        break
                except Exception as e:
                    err = e
                    time.sleep(2)
            if not exit_ip:
                raise RuntimeError("sing-box 出口探测失败: %s\n%s" % (err, self._log_tail(log_path)))

            self._old_env_proxy = os.environ.get("PELLA_LOCAL_PROXY_URL")
            os.environ["PELLA_LOCAL_PROXY_URL"] = self.proxy_url
            print(f"[proxy] sing-box 已就绪（本地 mixed 127.0.0.1:{self.listen_port}），出口 IP: {exit_ip}", flush=True)
            return self.proxy_url
        except Exception:
            self.__exit__(None, None, None)
            raise

    @staticmethod
    def _log_tail(path):
        try:
            return Path(path).read_text(encoding="utf-8", errors="replace")[-1200:]
        except Exception:
            return ""

    def __exit__(self, exc_type, exc, tb):
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=6)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None
        if hasattr(self, "_logf") and self._logf:
            try:
                self._logf.close()
            except Exception:
                pass
            self._logf = None
        if self._old_env_proxy is not None:
            os.environ["PELLA_LOCAL_PROXY_URL"] = self._old_env_proxy
        else:
            os.environ.pop("PELLA_LOCAL_PROXY_URL", None)
        if self.tmp and Path(self.tmp).exists():
            shutil.rmtree(self.tmp, ignore_errors=True)
        self.tmp = None
