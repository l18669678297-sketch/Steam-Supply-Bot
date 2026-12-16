"""双击启动菜单 — 由 启动.cmd 调用, 也可以直接 python launcher.py 运行.

设计原则:
  1. 环境问题在这里一次性解决, 不让用户看到 traceback
  2. 所有能力都转调 app.cli / scripts.bind_account.py, 不重复实现业务逻辑
  3. 每一步都告诉用户"为什么"和"下一步做什么"
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PY = sys.executable
IS_WIN = os.name == "nt"

# ══════════════════════════════════════════════════════════
# 终端输出
# ══════════════════════════════════════════════════════════
def _enable_utf8_console() -> None:
    if not IS_WIN:
        return
    try:
        import ctypes

        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except Exception:
        pass
    os.environ.setdefault("PYTHONUTF8", "1")


def cls() -> None:
    os.system("cls" if IS_WIN else "clear")


def hr(ch: str = "─", n: int = 66) -> None:
    print(ch * n)


def pause(msg: str = "按回车返回菜单…") -> None:
    try:
        input(f"\n{msg}")
    except (EOFError, KeyboardInterrupt):
        print()


def ok(msg: str) -> None:
    print(f"  [OK]   {msg}")


def warn(msg: str) -> None:
    print(f"  [WARN] {msg}")


def err(msg: str) -> None:
    print(f"  [ERR]  {msg}")


def info(msg: str) -> None:
    print(f"         {msg}")


def ask(prompt: str, default: str) -> str:
    try:
        v = input(f"{prompt} [{default}]: ").strip()
    except (EOFError, KeyboardInterrupt):
        return default
    return v or default


# ══════════════════════════════════════════════════════════
# 环境自检
# ══════════════════════════════════════════════════════════
REQUIRED_MODULES = ("httpx", "sqlalchemy", "aiosqlite", "pydantic_settings",
                    "fastapi", "numpy", "keyring")


class Env:
    venv_ok: bool = False
    deps_ok: bool = False
    env_file: bool = False
    db_exists: bool = False
    py_version: str = ""
    accounts: list[dict] = []
    problems: list[str] = []


def check_env(silent: bool = False) -> Env:
    e = Env()
    e.py_version = sys.version.split()[0]
    major, minor = sys.version_info[:2]
    if (major, minor) < (3, 11):
        e.problems.append(f"Python {e.py_version} 太旧, 需要 3.11+")

    e.venv_ok = (ROOT / ".venv" / ("Scripts" if IS_WIN else "bin") /
                 ("python.exe" if IS_WIN else "python")).exists()
    if not e.venv_ok:
        e.problems.append("缺少 .venv — 重新双击 启动.cmd 会自动创建")

    missing = []
    for m in REQUIRED_MODULES:
        try:
            __import__(m)
        except Exception:
            missing.append(m)
    e.deps_ok = not missing
    if missing:
        e.problems.append(f"缺少依赖: {', '.join(missing)}")

    e.env_file = (ROOT / ".env").exists()
    if not e.env_file:
        src = ROOT / ".env.example"
        if src.exists():
            shutil.copyfile(src, ROOT / ".env")
            e.env_file = True
            if not silent:
                warn("已从 .env.example 生成 .env（默认 DRY_RUN=true）")
        else:
            e.problems.append("缺少 .env 和 .env.example")

    e.db_exists = (ROOT / "data" / "steam.db").exists()

    acc_file = ROOT / "accounts.json"
    if acc_file.exists():
        try:
            import json

            blob = json.loads(acc_file.read_text("utf-8"))
            items = blob.get("accounts") if isinstance(blob, dict) else blob
            e.accounts = [a for a in (items or []) if isinstance(a, dict)]
        except Exception:
            e.accounts = []
    return e


def db_stats() -> dict:
    """直接读 SQLite, 不走 async 引擎."""
    p = ROOT / "data" / "steam.db"
    out = {"ticks": 0, "items": 0, "orders": 0, "assets": {}, "exists": p.exists()}
    if not p.exists():
        return out
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=3)
        cur = con.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name LIKE 'price_tick_%'")
        parts = [r[0] for r in cur.fetchall()]
        total = 0
        for t in parts:
            try:
                cur.execute(f"SELECT COUNT(*) FROM {t}")
                total += int(cur.fetchone()[0] or 0)
            except Exception:
                pass
        out["ticks"] = total
        try:
            cur.execute("SELECT COUNT(*) FROM item")
            out["items"] = int(cur.fetchone()[0] or 0)
        except Exception:
            pass
        try:
            cur.execute("SELECT COUNT(*) FROM order_log")
            out["orders"] = int(cur.fetchone()[0] or 0)
        except Exception:
            pass
        try:
            cur.execute("SELECT state, COUNT(*) FROM asset GROUP BY state")
            out["assets"] = {k: int(v) for k, v in cur.fetchall()}
        except Exception:
            pass
        con.close()
    except Exception:
        pass
    return out


# ══════════════════════════════════════════════════════════
# 子进程
# ══════════════════════════════════════════════════════════
def run(args: list[str], title: str = "") -> int:
    """调用子进程, 继承终端 (实时看到输出)."""
    if title:
        print()
        hr("═")
        print(f"  {title}")
        hr("═")
        print()
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        return subprocess.call(args, cwd=str(ROOT), env=env)
    except FileNotFoundError as e:
        err(f"命令不存在: {e}")
        return 127
    except KeyboardInterrupt:
        print("\n  (已中断)")
        return 130


def cli(*args: str, title: str = "") -> int:
    return run([PY, "-m", "app.cli", *args], title=title)


def script(rel: str, *args: str, title: str = "") -> int:
    return run([PY, str(ROOT / rel), *args], title=title)


# ══════════════════════════════════════════════════════════
# 菜单项
# ══════════════════════════════════════════════════════════
def m_init() -> None:
    rc = cli("init", title="初始化：建表 + 资金池 + 账号模板")
    if rc == 0:
        ok("数据库就绪")
        ok("accounts.example.json 已生成")
        info("下一步：菜单 2 绑定你的 Steam 账号")
    else:
        err(f"init 失败 (exit {rc})")
    pause()


def m_bind() -> None:
    e = check_env()
    names = [a.get("account") for a in e.accounts if a.get("account")]
    if names:
        print(f"  已有账号: {', '.join(names)}")
    acc = ask("要绑定的账号名", names[0] if names else "acc1")
    print()
    print("  先确认：浏览器已登录 Steam 且能打开 steamcommunity.com/market/")
    print("  F12 → Application → Cookies → https://steamcommunity.com")
    print("  复制 steamLoginSecure / sessionid / browserid 三个值")
    print()
    use_proxy = ask("要走代理吗? (y/N)", "N").lower().startswith("y")
    extra: list[str] = []
    if use_proxy:
        p = ask("代理地址 (http://user:pass@host:port)", "")
        if p:
            extra += ["--proxy", p]
    rc = script("scripts/bind_account.py", "bind", "--account", acc, *extra,
                title=f"绑定账号 {acc}")
    if rc == 0:
        ok("绑定完成")
        info(f"下一步：菜单 3 复查，或菜单 4 开始采集")
    else:
        err("绑定未完成 —— 按上面提示修正后重试")
    pause()


def m_venues() -> None:
    """平台 API 绑定 — 命令行版；图形版在 看板 → 平台 API 绑定."""
    import subprocess as sp

    print("  第三方平台 API 是 A 线的货源。没绑也能跑（用折扣估算），")
    print("  绑了之后选品会改用真实第三方价，ROI 计算才准。")
    print()
    r = sp.call([PY, "-m", "app.venues.cli", "list"], cwd=str(ROOT))
    print()
    print("   [1] 绑定平台        [2] 测试连通性")
    print("   [3] 解绑            [4] 看签名构造（校准用）")
    print("   [5] 拉真实价格      [b] 返回")
    choice = input("\n  选择 > ").strip().lower()
    if choice == "b" or not choice:
        return
    if choice == "1":
        print(f"\n  可用平台: buff / youpin / c5 / igxe / custom")
        ven = ask("平台", "buff")
        sp.call([PY, "-m", "app.venues.cli", "bind", ven], cwd=str(ROOT))
    elif choice == "2":
        ven = ask("平台（留空=全部已绑定）", "")
        args = [PY, "-m", "app.venues.cli", "test"]
        if ven:
            args.append(ven)
        sp.call(args, cwd=str(ROOT))
    elif choice == "3":
        ven = ask("要解绑的平台", "buff")
        sp.call([PY, "-m", "app.venues.cli", "unbind", ven], cwd=str(ROOT))
    elif choice == "4":
        ven = ask("平台", "buff")
        sp.call([PY, "-m", "app.venues.cli", "sign", ven], cwd=str(ROOT))
    elif choice == "5":
        name = ask("饰品名（market_hash_name）",
                   "AK-47 | Redline (Field-Tested)")
        sp.call([PY, "-m", "app.venues.cli", "price", name], cwd=str(ROOT))
    pause()


def m_check() -> None:
    rc = script("scripts/bind_account.py", "list",
                title="账号与 cookie 完整度")
    print()
    script("scripts/bind_account.py", "check", "--all",
           title="在线校验（会发真实请求到 Steam）")
    if rc != 0:
        warn("列表读取有问题")
    pause()


def m_collect_steam() -> None:
    rounds = ask("采集轮数（每轮约 15 个标的 × 2 次请求）", "5")
    interval = ask("轮间隔秒数（单 IP 20/min 限制，别低于 35）", "35")
    targets = ask("标的数量", "15")
    cli("collect", "--mode", "steam", "--rounds", rounds,
        "--interval", interval, "--targets", targets,
        title="采集真实行情")
    info("提示：这个命令可以挂着跑几小时，Ctrl+C 随时中断，断点会续采")
    pause()


def m_collect_sync() -> None:
    days = ask("生成多少天历史", "75")
    step = ask("采样步长（分钟）", "30")
    cli("collect", "--mode", "sync", "--days", days, "--step", step,
        title="生成合成行情（离线，用于跑通流程）")
    warn("合成数据只用来验证代码路径，胜率不代表真实市场")
    pause()


def m_backtest() -> None:
    days = ask("回测多少天", "75")
    step = ask("采样步长（小时）", "6")
    print("\n  是否跑阈值敏感性扫描？（多花几秒，但能看出门槛该定多少）")
    sweep = ask("跑 sweep? (Y/n)", "Y").lower().startswith("y")
    args = ["backtest", "--days", days, "--step-hours", step, "--save"]
    if sweep:
        args.append("--sweep")
    cli(*args, title="回测：胜率 / ROI / 阈值敏感性")
    info("报告已存到 data/backtest.json")
    print()
    print("  怎么读这份报告：")
    print("   · by_route     A 线可行 / B 线多半不成立（这是市场结构决定的）")
    print("   · by_regime    低价期过滤到底提了多少胜率")
    print("   · sweep        MIN_ROI 越高单笔越肥但机会越少，看 trades 掉到几位数")
    pause()


def m_select() -> None:
    capital = ask("本次现金本金 (A 线起点)", "30000")
    rate = ask("日资金成本 DAILY_RATE", "0.0005")
    discount = ask("Steam 余额现金折扣 BALANCE_DISCOUNT（★必须用真实数据校准）",
                   "0.20")
    use_venues = ask("用已绑定的平台 API 拉真实第三方价? (y/N)", "N").lower().startswith("y")
    extra = ["--use-venues"] if use_venues else []
    cli("select", "--capital", capital, "--daily-rate", rate,
        "--discount", discount, "--save", *extra,
        title=f"选品：资金约束下的最优清单 (capital={capital})")
    info("清单已存到 data/selection.json")
    print()
    print("  如果输出「无候选达门槛」或「因单品上限被排除」：")
    print("   · 本金太小 → 单品 15% 上限买不起主流标的是正常的，加大 --capital")
    print("   · 或放宽 .env 里 MAX_SINGLE_ITEM_PCT（风险自担）")
    pause()


def m_run() -> None:
    print("  DRY_RUN = 只算不下单（强烈建议先跑两周）")
    print("  LIVE    = 真实下单，会动真钱")
    print()
    live = ask("要真实下单吗? 输入 LIVE 确认，其他任意键 = DRY_RUN", "DRY") == "LIVE"
    capital = ask("本次现金本金", "30000")
    args = ["run", "--capital", capital, "--save"]
    if live:
        print()
        warn("即将真实下单。确认：环境已配好独立 IP、小额试水、能承受亏损")
        if ask("再输一次 LIVE 确认", "") != "LIVE":
            info("已取消，回到 DRY_RUN")
            live = False
    if live:
        args.append("--live")
    acc = ask("限定账号（留空=全部）", "")
    if acc:
        args += ["--account", acc]
    if ask("同时把已到期的可用资产挂出去卖? (y/N)", "N").lower().startswith("y"):
        args.append("--sell")
    cli(*args, title=f"执行 ({'LIVE 真实下单' if live else 'DRY_RUN'})")
    info("报告已存到 data/exec_report.json")
    pause()


def m_state() -> None:
    cli("state", "--mature", title="库存 / 资金池 / 订单状态")
    print()
    info("COOLDOWN = 168h 冷却中，AVAILABLE = 可上架，LISTED = 已挂单，SOLD = 已成交")
    pause()


def m_serve() -> None:
    port = ask("看板端口", "8800")
    print()
    print(f"  启动后打开浏览器访问 http://127.0.0.1:{port}")
    print("  这个窗口保持开着就是服务在跑，Ctrl+C 停止")
    pause("按回车启动…")
    cli("serve", "--port", port, title="看板服务")


def m_status() -> None:
    cls()
    e = check_env()
    st = db_stats()
    hr("═")
    print("  当前状态")
    hr("═")
    print(f"  Python        {e.py_version}  ({'venv' if e.venv_ok else '未用 venv'})")
    print(f"  依赖          {'齐备' if e.deps_ok else '缺失'}")
    print(f"  配置 .env     {'已就绪' if e.env_file else '缺失'}")

    from app.config import settings

    print(f"  DRY_RUN       {settings.DRY_RUN}"
          f"{'  ← 只算不下单' if settings.DRY_RUN else '  ← 真实下单模式'}")
    print(f"  数据库        {'已建' if st['exists'] else '未建（走菜单 1）'}")
    if st["exists"]:
        print(f"  行情 tick     {st['ticks']:,} 条 / {st['items']} 个标的")
        print(f"  订单记录      {st['orders']} 条")
        if st["assets"]:
            print(f"  资产          " + "  ".join(
                f"{k}={v}" for k, v in sorted(st["assets"].items())))
        else:
            print(f"  资产          无")
    print(f"  账号          {len(e.accounts)} 个"
          f"{'  ' + ', '.join(a.get('account', '?') for a in e.accounts) if e.accounts else ''}")
    try:
        from app.venues.registry import list_venues

        venues = list_venues()
        bound = [v["name"] for v in venues if v["bound"]]
        print(f"  平台 API      {len(bound)}/{len(venues)} 已绑定"
              f"{'  ' + ', '.join(bound) if bound else '  （未绑定, 用折扣估算）'}")
    except Exception:
        pass
    print(f"  手续费        Steam {float(settings.steam_sell_fee_rate):.0%}"
          f" / 平台 {float(settings.PLATFORM_FEE):.1%}"
          f" / 余额折扣 {float(settings.BALANCE_DISCOUNT):.0%}")
    print(f"  资金          cash {float(settings.CAPITAL_CASH):.0f}"
          f" / wallet {float(settings.CAPITAL_WALLET):.0f}")
    if e.problems:
        print()
        for p in e.problems:
            err(p)
    print()
    input("  按回车返回菜单…")


def m_taskmgr() -> None:
    cli("--help", title="所有可用命令") if False else None
    print()
    hr("═")
    print("  命令行等价写法（想自己敲或写批处理时用）")
    hr("═")
    rows = [
        ("初始化",            "python -m app.cli init"),
        ("绑定账号",          "python scripts/bind_account.py bind --account acc1"),
        ("校验账号",          "python scripts/bind_account.py check --all"),
        ("平台API-列表",      "python -m app.venues.cli list"),
        ("平台API-绑定",      "python -m app.venues.cli bind buff"),
        ("平台API-测试",      "python -m app.venues.cli test"),
        ("平台API-取价",      "python -m app.venues.cli price \"AK-47 | Redline (FT)\""),
        ("采集真实行情",      "python -m app.cli collect --mode steam --rounds 5 --interval 35"),
        ("生成合成行情",      "python -m app.cli collect --mode sync --days 75 --step 30"),
        ("回测",              "python -m app.cli backtest --days 75 --step-hours 6 --sweep"),
        ("选品",              "python -m app.cli select --capital 30000"),
        ("执行(DRY_RUN)",     "python -m app.cli run --capital 30000"),
        ("执行(LIVE)",        "python -m app.cli run --capital 30000 --live"),
        ("状态",              "python -m app.cli state --mature"),
        ("看板",              "python -m app.cli serve --port 8800"),
        ("测试",              "python -m pytest tests"),
    ]
    for name, cmd in rows:
        print(f"  {name:<18} {cmd}")
    print()
    pause()


# ══════════════════════════════════════════════════════════
# 菜单
# ══════════════════════════════════════════════════════════
MENU = [
    ("1", "初始化 / 重建数据库", m_init),
    ("2", "绑定 Steam 账号", m_bind),
    ("3", "检查账号与 cookie", m_check),
    ("v", "绑定第三方平台 API（BUFF/悠悠/C5/IGXE）", m_venues),
    ("", "", None),
    ("4", "采集真实行情", m_collect_steam),
    ("5", "生成合成行情（离线演示）", m_collect_sync),
    ("", "", None),
    ("6", "回测（含阈值扫描）", m_backtest),
    ("7", "选品（出最优清单）", m_select),
    ("8", "执行（默认 DRY_RUN）", m_run),
    ("9", "库存 / 资金 / 订单", m_state),
    ("0", "启动看板", m_serve),
    ("", "", None),
    ("s", "查看当前状态", m_status),
    ("h", "命令行速查", m_taskmgr),
    ("q", "退出", None),
]


def show_menu() -> None:
    cls()
    st = db_stats()
    hr("═")
    print("  Steam 饰品跨市场供货机器人")
    try:
        from app.config import settings

        mode = "DRY_RUN（只算不下单）" if settings.DRY_RUN else "LIVE（真实下单）"
    except Exception:
        mode = "配置读取失败"
    print(f"  模式: {mode}")
    metric = f"  tick {st['ticks']:,}  ·  标的 {st['items']}  ·  订单 {st['orders']}"
    if st["assets"]:
        metric += "  ·  " + " ".join(f"{k}={v}" for k, v in sorted(st["assets"].items()))
    print(metric)
    hr("═")
    for key, label, _ in MENU:
        if not key:
            print()
            continue
        print(f"   [{key}]  {label}")
    hr("─")


def main(argv: list[str] | None = None) -> int:
    _enable_utf8_console()
    args = argv if argv is not None else sys.argv[1:]

    if "--check" in args:
        e = check_env(silent=True)
        print(f"python {e.py_version} venv={e.venv_ok} deps={e.deps_ok} "
              f"env={e.env_file} db={e.db_exists} accounts={len(e.accounts)}")
        for p in e.problems:
            print(f"PROBLEM {p}")
        return 0 if not e.problems else 1

    handlers = {k: f for k, _, f in MENU if k}

    # 快捷模式: 启动.cmd 4  → 直接跑菜单项 4, 不进菜单
    if args and args[0].strip().lower() in handlers:
        fn = handlers[args[0].strip().lower()]
        if fn is None:
            return 0
        try:
            fn()
        except KeyboardInterrupt:
            print("\n  (已中断)")
        return 0

    # 启动自检
    cls()
    hr("═")
    print("  环境自检")
    hr("═")
    e = check_env()
    if e.venv_ok:
        ok(f"虚拟环境（Python {e.py_version}）")
    else:
        warn("未在 .venv 里运行（不影响使用，但依赖可能不全）")
    if e.deps_ok:
        ok("依赖齐备")
    else:
        err("依赖缺失 — 关掉窗口重新双击 启动.cmd")
    if e.env_file:
        ok("配置文件 .env")
    else:
        err("配置文件缺失")
    if e.db_exists:
        ok("数据库已建")
    else:
        warn("数据库未建 — 菜单 1 初始化")
    print()
    if e.problems and not e.deps_ok:
        for p in e.problems:
            err(p)
        pause("依赖不全，先修好再继续。按回车退出…")
        return 1
    print("  按回车进入菜单…")
    try:
        input()
    except (EOFError, KeyboardInterrupt):
        pass

    while True:
        show_menu()
        try:
            choice = input("\n  请选择 > ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if choice in ("q", "quit", "exit"):
            print("\n  再见。")
            return 0
        fn = handlers.get(choice)
        if fn is None:
            print("  无效选项")
            pause()
            continue
        try:
            fn()
        except KeyboardInterrupt:
            print("\n  (已中断)")
            pause()
        except Exception as exc:  # noqa: BLE001
            err(f"{type(exc).__name__}: {exc}")
            pause()


if __name__ == "__main__":
    sys.exit(main())
