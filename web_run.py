"""无窗口启动器 —— 双击 启动.cmd 后由 pythonw.exe 执行，不出现终端界面.

职责:
  1. 单实例：已经在跑就直接打开浏览器，不重复启动
  2. 端口被别的程序占用时给出明确提示（而不是静默失败）
  3. 拉起 uvicorn，等服务真正 ready 再打开浏览器
  4. 所有日志写 logs/web.log（pythonw 没有 stdout）
  5. 启动失败弹 Windows 消息框 —— 用户双击时看不到控制台
"""
from __future__ import annotations

import logging
import os
import socket
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

HOST = "127.0.0.1"
DEFAULT_PORT = 8800
LOCK = ROOT / "data" / ".web.pid"
LOG_FILE = ROOT / "logs" / "web.log"


# ══════════════════════════════════════════════════════════
# 提示
# ══════════════════════════════════════════════════════════
def msgbox(title: str, text: str, error: bool = True) -> None:
    """双击启动时没有控制台，只能靠弹窗让人看到问题."""
    try:
        import ctypes

        flags = 0x10 if error else 0x40      # MB_ICONERROR / MB_ICONINFORMATION
        ctypes.windll.user32.MessageBoxW(0, text, title, flags | 0x40000)
    except Exception:
        print(f"[{title}] {text}", file=sys.stderr)


_FILE_LOG: logging.Logger | None = None


def flog() -> logging.Logger:
    """专用文件日志器.

    不能挂到 root 上 —— app.core.logging.setup_logging() 在 startup 时会
    `for h in list(root.handlers): root.removeHandler(h)`，把这里的 handler
    一起清掉，导致 web.log 永远是空的。
    """
    global _FILE_LOG
    if _FILE_LOG is None:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        lg = logging.getLogger("web_run_file")
        lg.handlers.clear()
        h = logging.FileHandler(LOG_FILE, encoding="utf-8")
        h.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)-7s %(message)s"))
        lg.addHandler(h)
        lg.setLevel(logging.INFO)
        lg.propagate = False
        _FILE_LOG = lg
    return _FILE_LOG


# ══════════════════════════════════════════════════════════
# 探活
# ══════════════════════════════════════════════════════════
def port_open(port: int, host: str = HOST) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.35)
        return s.connect_ex((host, port)) == 0


def is_our_server(port: int) -> bool:
    """端口上跑的是不是本服务（而不是别的程序）."""
    try:
        with urllib.request.urlopen(
                f"http://{HOST}:{port}/api/health", timeout=2.5) as r:
            return b'"ok"' in r.read(200)
    except Exception:
        return False


def wait_ready(port: int, timeout: float = 30.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if is_our_server(port):
            return True
        time.sleep(0.25)
    return False


def read_pid() -> int | None:
    try:
        return int(LOCK.read_text("utf-8").strip())
    except Exception:
        return None


# ══════════════════════════════════════════════════════════
# 主流程
# ══════════════════════════════════════════════════════════
def main() -> int:
    log = flog()

    port = int(os.environ.get("WEB_PORT", DEFAULT_PORT))
    url = f"http://{HOST}:{port}/"

    # ── 1. 已经跑着了？直接开浏览器 ──
    if port_open(port):
        if is_our_server(port):
            log.info("already running on %s, opening browser", url)
            print(f"already running -> {url}")
            _open_browser(url)
            return 0
        text = (f"端口 {port} 已被其他程序占用。\n\n"
                f"请关掉占用该端口的程序，或设置环境变量 WEB_PORT 换一个端口：\n"
                f"    set WEB_PORT=8801\n    （然后重新双击 启动.cmd）")
        log.error("port %s occupied by another program", port)
        msgbox("Steam Supply Bot", text)
        return 2

    # ── 2. 写 pid 锁 ──
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    LOCK.write_text(str(os.getpid()), "utf-8")

    try:
        import uvicorn

        from app.api.main import app
    except Exception as e:
        log.exception("import failed")
        msgbox("Steam Supply Bot · 启动失败",
               f"加载程序失败：\n\n{type(e).__name__}: {e}\n\n"
               f"常见原因：依赖没装全。\n"
               f"请在项目目录执行：\n"
               f"    .venv\\Scripts\\python.exe -m pip install -r requirements.txt\n\n"
               f"详细日志: {LOG_FILE}")
        LOCK.unlink(missing_ok=True)
        return 1

    cfg = uvicorn.Config(
        app, host=HOST, port=port,
        log_level="info", access_log=False,
        log_config=None,           # 用我们自己的 file logging
    )
    server = uvicorn.Server(cfg)

    # ── 3. 等 ready 再开浏览器 ──
    def opener() -> None:
        if wait_ready(port):
            log.info("server ready, opening browser")
            _open_browser(url)
        else:
            log.error("server did not become ready in time")
            msgbox("Steam Supply Bot · 启动超时",
                   f"服务在 30 秒内没有就绪。\n\n"
                   f"请查看日志: {LOG_FILE}\n"
                   f"或手动访问: {url}")

    threading.Thread(target=opener, daemon=True).start()

    # ── 4. 跑起来 ──
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    except Exception as e:
        log.exception("server crashed")
        msgbox("Steam Supply Bot · 运行中崩溃",
               f"{type(e).__name__}: {e}\n\n日志: {LOG_FILE}")
        return 1
    finally:
        try:
            cur = read_pid()
            if cur == os.getpid():
                LOCK.unlink(missing_ok=True)
        except Exception:
            pass
        log.info("server stopped")
    return 0


def _open_browser(url: str) -> None:
    try:
        import webbrowser

        webbrowser.open(url)
    except Exception:
        try:
            os.startfile(url)      # type: ignore[attr-defined]
        except Exception:
            flog().warning("cannot open browser for %s", url)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        flog().exception("fatal")
        msgbox("Steam Supply Bot · 无法启动",
               f"{traceback.format_exc()[-1200:]}")
        sys.exit(1)
