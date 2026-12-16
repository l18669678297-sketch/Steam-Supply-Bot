"""从本机 Chromium 系浏览器读取并解密 Steam cookie.

为什么需要
----------
手工从 DevTools 复制 3 个 cookie 容易出错（steamLoginSecure 一千多字符）。
浏览器自己就存着，能读出来就不用复制。

技术路径
--------
`<User Data>/<Profile>/Network/Cookies` 是 SQLite，值被两层保护：

  1. 主密钥在 `Local State` 的 `os_crypt.encrypted_key`（base64），
     再用 Windows DPAPI（当前用户）加密 → win32crypt.CryptUnprotectData
  2. cookie 值 `v10`/`v11` 前缀 = AES-256-GCM
     布局：3 字节前缀 + 12 字节 nonce + 密文 + 16 字节 tag

限制（都是硬事实，不是偷懒）
----------------------------
* 浏览器运行时**独占锁** Cookies 文件，读不了。VSS 需要管理员权限。
  → 只能请用户关掉浏览器。
* 新版 Chromium 的 App-Bound Encryption（`v20`）绑定了进程可执行文件路径，
  普通权限无法解 → 明确报错，走手工路径。
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

COOKIE_KEYS = ("steamLoginSecure", "sessionid", "browserid")
LOCALAPPDATA = Path(os.environ.get("LOCALAPPDATA", ""))

BROWSERS: dict[str, Path] = {
    "Chrome": LOCALAPPDATA / "Google/Chrome/User Data",
    "Chrome Beta": LOCALAPPDATA / "Google/Chrome Beta/User Data",
    "Edge": LOCALAPPDATA / "Microsoft/Edge/User Data",
    "Brave": LOCALAPPDATA / "BraveSoftware/Brave-Browser/User Data",
    "Vivaldi": LOCALAPPDATA / "Vivaldi/User Data",
    "360极速": LOCALAPPDATA / "360Chrome/Chrome/User Data",
    "QQ浏览器": LOCALAPPDATA / "Tencent/QQBrowser/User Data",
}

PROC_NAMES = {
    "Chrome": ("chrome.exe",),
    "Chrome Beta": ("chrome.exe",),
    "Edge": ("msedge.exe",),
    "Brave": ("brave.exe",),
    "Vivaldi": ("vivaldi.exe",),
    "360极速": ("360chrome.exe", "360se.exe"),
    "QQ浏览器": ("QQBrowser.exe",),
}


class BrowserImportError(Exception):
    pass


class AppBoundEncryption(BrowserImportError):
    pass


# ══════════════════════════════════════════════════════════
@dataclass
class Found:
    browser: str
    profile: str
    user_data: Path
    db: Path
    cookies: dict[str, str] = field(default_factory=dict)
    warning: str = ""

    @property
    def complete(self) -> bool:
        return all(k in self.cookies for k in COOKIE_KEYS)

    def label(self) -> str:
        return f"{self.browser} / {self.profile}"


@dataclass
class ScanResult:
    found: list[Found] = field(default_factory=list)      # 完整可用的
    blocked: list[Found] = field(default_factory=list)    # 有 cookie 但读/解失败
    running: dict[str, int] = field(default_factory=dict)  # 浏览器 → 进程数
    scanned: int = 0

    def as_dict(self) -> dict:
        return {
            "found": [{"browser": f.browser, "profile": f.profile,
                       "label": f.label(),
                       "lengths": {k: len(v) for k, v in f.cookies.items()}}
                      for f in self.found],
            "blocked": [{"browser": b.browser, "profile": b.profile,
                         "label": b.label(), "warning": b.warning[:300]}
                        for b in self.blocked],
            "running": self.running,
            "scanned": self.scanned,
            "ok": bool(self.found),
        }


# ══════════════════════════════════════════════════════════
# 解密
# ══════════════════════════════════════════════════════════
def _dpapi_unprotect(blob: bytes) -> bytes:
    import win32crypt

    return win32crypt.CryptUnprotectData(blob, None, None, None, 0)[1]


def master_key(user_data: Path) -> bytes | None:
    ls = user_data / "Local State"
    if not ls.exists():
        return None
    try:
        blob = json.loads(ls.read_text(encoding="utf-8"))
        enc = base64.b64decode(blob["os_crypt"]["encrypted_key"])
    except Exception:
        return None
    if enc[:5] != b"DPAPI":
        return None
    try:
        return _dpapi_unprotect(enc[5:])
    except Exception:
        return None


def decrypt_value(raw: bytes, key: bytes) -> str:
    if not raw:
        return ""
    prefix = raw[:3]
    if prefix in (b"v10", b"v11"):
        from Crypto.Cipher import AES

        nonce, payload = raw[3:15], raw[15:]
        if len(payload) < 16:
            raise ValueError("密文太短")
        plain = AES.new(key, AES.MODE_GCM, nonce=nonce).decrypt_and_verify(
            payload[:-16], payload[-16:])
        return plain.decode("utf-8", errors="replace")
    if prefix == b"v20":
        raise AppBoundEncryption(
            "cookie 是 v20（App-Bound Encryption），普通权限解不了")
    return _dpapi_unprotect(raw).decode("utf-8", errors="replace")


# ══════════════════════════════════════════════════════════
# 扫描
# ══════════════════════════════════════════════════════════
def profile_dbs(user_data: Path) -> list[Path]:
    if not user_data.exists():
        return []
    out: list[Path] = []
    try:
        for prof in sorted(user_data.iterdir()):
            if not prof.is_dir():
                continue
            for rel in ("Network/Cookies", "Cookies"):
                p = prof / rel
                if p.exists():
                    out.append(p)
                    break
    except Exception:
        pass
    return out


def process_count(browser: str) -> int:
    n = 0
    for exe in PROC_NAMES.get(browser, ()):
        try:
            r = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {exe}", "/NH"],
                               capture_output=True, text=True, timeout=6,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            n += sum(1 for ln in (r.stdout or "").splitlines()
                     if exe.lower() in ln.lower())
        except Exception:
            pass
    return n


def _read_rows(db: Path) -> tuple[list, str]:
    """返回 (rows, 错误). 先复制再读；锁住时试 immutable."""
    tmpdir = Path(tempfile.mkdtemp(prefix="ck_"))
    dst = tmpdir / "c.db"
    try:
        try:
            shutil.copyfile(db, dst)
            target = dst
        except PermissionError:
            target = db          # 走 immutable 只读
        uri = (f"file:{target.as_posix()}?mode=ro&immutable=1"
               if target is db else str(target))
        con = sqlite3.connect(uri, uri=uri.startswith("file:"), timeout=3)
        try:
            cur = con.cursor()
            # 注意：新版 Chromium 的 value 列是空串，真实值在 encrypted_value
            cur.execute("SELECT host_key, name, value, encrypted_value "
                        "FROM cookies WHERE name IN (?,?,?)", COOKIE_KEYS)
            return cur.fetchall(), ""
        finally:
            con.close()
    except Exception as e:  # noqa: BLE001
        return [], f"{type(e).__name__}: {e}"
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def scan(wait_seconds: int = 0, on_wait=None) -> ScanResult:
    """扫描所有浏览器. wait_seconds > 0 时，若有浏览器占用文件就等它关闭."""
    res = ScanResult()

    def once() -> None:
        res.found.clear()
        res.blocked.clear()
        res.running.clear()
        res.scanned = 0
        for browser, base in BROWSERS.items():
            if not base.exists():
                continue
            res.running[browser] = process_count(browser)
            for db in profile_dbs(base):
                res.scanned += 1
                prof = db.parent.parent.name
                rows, err = _read_rows(db)
                if err:
                    res.blocked.append(Found(browser, prof, base, db,
                                             warning=f"读取失败（{err}）"))
                    continue
                if not rows:
                    continue
                key = master_key(base)
                if key is None:
                    res.blocked.append(Found(
                        browser, prof, base, db,
                        warning="拿不到主密钥（Local State 缺 "
                                "os_crypt.encrypted_key）"))
                    continue
                got: dict[str, str] = {}
                warns: list[str] = []
                for row in rows:
                    name = row[1]
                    if name in got:
                        continue
                    plain = row[2]
                    enc = row[3]
                    try:
                        if enc:
                            got[name] = decrypt_value(bytes(enc), key)
                        elif plain:
                            got[name] = str(plain)
                        else:
                            warns.append(f"{name}: 库里的值是空的")
                    except AppBoundEncryption as e:
                        warns.append(f"{name}: {e}")
                    except Exception as e:  # noqa: BLE001
                        warns.append(f"{name}: {type(e).__name__}: {e}")
                f = Found(browser, prof, base, db, got, " | ".join(warns))
                (res.found if f.complete else res.blocked).append(f)

    once()

    if wait_seconds and not res.found:
        waiting = [b for b, n in res.running.items() if n > 0]
        if waiting:
            t0 = time.time()
            while time.time() - t0 < wait_seconds:
                if on_wait:
                    on_wait(int(time.time() - t0), waiting)
                time.sleep(2.0)
                if not any(process_count(b) > 0 for b in waiting):
                    time.sleep(0.8)
                    break
            once()
    return res


def diag_hint(res: ScanResult) -> str:
    """给前端用的一句话结论."""
    if res.found:
        return f"找到 {len(res.found)} 份可用 cookie"
    running = [b for b, n in res.running.items() if n > 0]
    if running:
        return (f"{'/'.join(running)} 正在运行，Cookies 文件被独占锁住。"
                f"关掉浏览器后重试（或直接手工粘贴那 3 个值）")
    if res.blocked:
        w = res.blocked[0].warning
        if "App-Bound" in w or "v20" in w:
            return "浏览器用了 App-Bound Encryption（v20），普通权限解不了，请手工粘贴"
        return f"读到了 cookie 但解不开：{w[:160]}"
    if res.scanned == 0:
        return "本机没找到任何 Chromium 系浏览器的 cookie 库"
    return "浏览器里没有登录 Steam（找不到 steamLoginSecure）—— 先在浏览器里打开一次市场页"


__all__ = [
    "COOKIE_KEYS", "BROWSERS", "BrowserImportError", "AppBoundEncryption",
    "Found", "ScanResult", "scan", "master_key", "decrypt_value",
    "process_count", "diag_hint",
]
