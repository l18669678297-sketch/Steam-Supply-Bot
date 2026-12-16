"""通过 Chrome DevTools Protocol 读取 cookie —— 绕过 App-Bound Encryption.

背景
----
Chrome 127+ / Edge 158 把所有 cookie 换成 `v20` 前缀的 App-Bound Encryption：
密钥在 Local State 里，但解封绑定了 Chrome 进程的可执行文件路径和用户上下文，
普通用户进程直接调 DPAPI 拿不到明文。所以「读 Cookies 文件」这条路走不通了。

绕过方式
--------
Chrome 自己当然能解密。用 CDP 连上去，`Storage.getCookies` 返回的是**已解密的
明文**，包括 httpOnly 的 steamLoginSecure。

两个坑
------
1. Chrome 136+ 禁止 `--remote-debugging-port` 配默认 user-data-dir。
   → 把必要文件（Local State + Default/Network/Cookies）复制到临时目录，
     用那个目录当 user-data-dir 启动。v20 的密钥仍能解，因为是同一台机器、
     同一个用户、同一个 Chrome 可执行文件。
2. CDP 端口要等 Chrome 真正起来。用 `/json/version` 探测。
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

COOKIE_KEYS = ("steamLoginSecure", "sessionid", "browserid")
LOCALAPPDATA = Path(os.environ.get("LOCALAPPDATA", ""))

CHROME_PATHS = [
    Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
    Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
    LOCALAPPDATA / "Google/Chrome/Application/chrome.exe",
    Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
    Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
]

USER_DATA = {
    "chrome.exe": LOCALAPPDATA / "Google/Chrome/User Data",
    "msedge.exe": LOCALAPPDATA / "Microsoft/Edge/User Data",
}


class CDPError(Exception):
    pass


@dataclass
class CDPResult:
    ok: bool
    cookies: dict[str, str] = field(default_factory=dict)
    browser: str = ""
    message: str = ""
    detail: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "ok": self.ok, "browser": self.browser, "message": self.message,
            "lengths": {k: len(v) for k, v in self.cookies.items()},
            "detail": self.detail,
        }


def find_browser() -> tuple[Path, Path] | None:
    """返回 (可执行文件, user_data 目录)."""
    for exe in CHROME_PATHS:
        if exe.exists():
            base = USER_DATA.get(exe.name.lower())
            if base and base.exists():
                return exe, base
    return None


def pick_free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def port_ready(port: int, timeout: float = 1.0) -> bool:
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version",
                                    timeout=timeout) as r:
            return b"webSocketDebuggerUrl" in r.read(4000)
    except Exception:
        return False


SKIP_DIRS = {"cache", "code cache", "gpucache", "service worker", "blob_storage",
             "gcm_driver_store", "gpu cache", "shadercache", "dawncache",
             "component_crx_cache", "extensions", "local storage", "session storage",
             "indexeddb", "file system", "webstorage", "crashpad", "sw_reporter"}


def prepare_profile(user_data: Path, max_file: int = 12 * 1024 * 1024) -> Path:
    """复制 profile 到临时目录.

    Chrome 用不完整的 profile 启动会当成新用户，导致读不到 cookie。
    所以除了缓存类大目录，Default 下的小文件都带上。
    """
    tmp = Path(tempfile.mkdtemp(prefix="cdpprof_"))
    ls = user_data / "Local State"
    if ls.exists():
        try:
            shutil.copyfile(ls, tmp / "Local State")
        except Exception:
            pass

    src_default = user_data / "Default"
    dst_default = tmp / "Default"
    dst_default.mkdir(parents=True, exist_ok=True)
    if not src_default.exists():
        return tmp

    for item in src_default.iterdir():
        low = item.name.lower()
        if low in SKIP_DIRS:
            continue
        try:
            if item.is_file():
                if item.stat().st_size <= max_file:
                    shutil.copyfile(item, dst_default / item.name)
            elif item.is_dir() and low in ("network",):
                sub = dst_default / item.name
                sub.mkdir(parents=True, exist_ok=True)
                for f in item.iterdir():
                    if f.is_file() and f.stat().st_size <= max_file:
                        shutil.copyfile(f, sub / f.name)
        except Exception:
            continue
    return tmp


def kill_browser(exe_name: str, wait: float = 12.0) -> bool:
    """优雅关闭浏览器；失败再强杀."""
    try:
        subprocess.run(["taskkill", "/IM", exe_name],
                       capture_output=True, timeout=10,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass
    t0 = time.time()
    while time.time() - t0 < wait:
        r = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {exe_name}", "/NH"],
                           capture_output=True, text=True, timeout=6,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if exe_name.lower() not in (r.stdout or "").lower():
            return True
        time.sleep(0.5)
    return False


async def _cdp_call(ws, method: str, params: dict | None = None,
                    msg_id: int = 1, timeout: float = 20.0) -> dict:
    await ws.send(json.dumps({"id": msg_id, "method": method,
                              "params": params or {}}))
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
        msg = json.loads(raw)
        if msg.get("id") == msg_id:
            if "error" in msg:
                raise CDPError(f"CDP {method} error: {msg['error']}")
            return msg.get("result", {}) or {}
    raise CDPError(f"CDP {method} 超时")


async def read_cookies(port: int, timeout: float = 25.0) -> list[dict]:
    """连 page target，Network.enable 后 Network.getCookies."""
    import urllib.request

    import websockets

    def _targets() -> list[dict]:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list",
                                    timeout=6) as r:
            return json.loads(r.read().decode("utf-8"))

    targets = await asyncio.get_running_loop().run_in_executor(None, _targets)
    pages = [t for t in targets if t.get("type") == "page"]
    if not pages:
        raise CDPError("没有可用的 page target")

    # 挑一个 steam 相关的，否则用第一个
    page = next((t for t in pages
                 if "steamcommunity" in (t.get("url") or "")), pages[0])
    ws_url = page.get("webSocketDebuggerUrl")
    if not ws_url:
        raise CDPError("page target 没有 webSocketDebuggerUrl")

    async with websockets.connect(ws_url, max_size=64 * 1024 * 1024,
                                  open_timeout=timeout) as ws:
        await _cdp_call(ws, "Network.enable", {}, 1, timeout)
        res = await _cdp_call(ws, "Network.getCookies",
                              {"urls": ["https://steamcommunity.com",
                                        "https://steamcommunity.com/market/",
                                        "https://store.steampowered.com"]},
                              2, timeout)
        cookies = res.get("cookies") or []
        if cookies:
            return cookies

        # 再试全量（不带 urls）
        res = await _cdp_call(ws, "Storage.getCookies", {}, 3, timeout)
        return res.get("cookies") or []


def extract(cookies: list[dict]) -> dict[str, str]:
    """从 CDP 的 cookie 列表里挑出 Steam 市场要用的 3 个."""
    out: dict[str, str] = {}
    for c in cookies:
        name = c.get("name")
        domain = (c.get("domain") or "").lstrip(".").lower()
        if name not in COOKIE_KEYS:
            continue
        if "steamcommunity.com" not in domain and "steampowered.com" not in domain:
            continue
        # steamcommunity 优先
        if name in out and "steamcommunity" not in domain:
            continue
        out[name] = c.get("value", "")
    return out


def harvest(wait_close: float = 15.0, keep_profile: bool = False) -> CDPResult:
    """完整流程：关浏览器 → 复制 profile → 起调试端口 → 读 cookie → 收尾."""
    found = find_browser()
    if not found:
        return CDPResult(False, message="没找到 Chrome / Edge 安装路径")
    exe, user_data = found
    exe_name = exe.name
    browser = "Chrome" if "chrome" in exe_name.lower() else "Edge"

    if not kill_browser(exe_name, wait=wait_close):
        return CDPResult(False, browser=browser,
                         message=f"{browser} 没能在 {wait_close:.0f}s 内关闭，"
                                 f"请手动关掉所有窗口后重试")

    prof = prepare_profile(user_data)
    port = pick_free_port()
    args = [
        str(exe), f"--remote-debugging-port={port}",
        f"--user-data-dir={prof}",
        "--no-first-run", "--no-default-browser-check",
        "--disable-extensions", "--disable-sync",
        "--disable-background-networking",
        "--restore-last-session=false",
        "https://steamcommunity.com/market/",
    ]
    proc = None
    try:
        proc = subprocess.Popen(
            args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as e:
        shutil.rmtree(prof, ignore_errors=True)
        return CDPResult(False, browser=browser, message=f"启动浏览器失败: {e}")

    try:
        t0 = time.time()
        while time.time() - t0 < 25:
            if port_ready(port):
                break
            time.sleep(0.35)
        else:
            return CDPResult(False, browser=browser,
                             message="调试端口 25 秒内没起来（浏览器可能被策略禁用调试）",
                             detail={"port": port})

        cookies = asyncio.run(read_cookies(port))
        got = extract(cookies)
        missing = [k for k in COOKIE_KEYS if not got.get(k)]
        if missing:
            return CDPResult(
                False, browser=browser,
                message=f"读到了 {len(cookies)} 个 cookie，但缺 {missing}"
                        f" —— 说明这个浏览器里没登录 Steam 市场",
                detail={"total": len(cookies), "got": list(got)})
        return CDPResult(True, cookies=got, browser=browser,
                         message=f"从 {browser} 读到 {len(got)} 个 cookie",
                         detail={"total": len(cookies)})
    except CDPError as e:
        return CDPResult(False, browser=browser, message=str(e)[:300])
    except Exception as e:  # noqa: BLE001
        return CDPResult(False, browser=browser,
                         message=f"{type(e).__name__}: {e}"[:300])
    finally:
        try:
            if proc is not None:
                proc.terminate()
                try:
                    proc.wait(timeout=6)
                except Exception:
                    proc.kill()
        except Exception:
            pass
        kill_browser(exe_name, wait=6)
        if not keep_profile:
            shutil.rmtree(prof, ignore_errors=True)


def restore_browser(user_data: Path | None = None) -> None:
    """读完后把浏览器正常拉起来（恢复用户原来的窗口）."""
    found = find_browser()
    if not found:
        return
    exe, _ = found
    try:
        subprocess.Popen([str(exe)], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass


__all__ = [
    "COOKIE_KEYS", "CDPError", "CDPResult", "find_browser", "harvest",
    "extract", "read_cookies", "restore_browser", "kill_browser",
]
