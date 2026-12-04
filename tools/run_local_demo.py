"""跨平台启动本机联调版数字人页（Flask + WebSocket + TTS + 对话模型）。

为什么要有这个入口：现场演示和组员部署都不该依赖临时脚本，也不该把 API Key
写进仓库。这个脚本只接收**凭据 CSV 的路径**（或从桌面自动发现），在进程内读一次，
设置到环境变量后不再打印；不写文件、不入库。

Windows、macOS、Linux 共用这一个入口：

    python start-psyche.py                 # 自动找凭据、自动选端口、打开浏览器
    python start-psyche.py --no-open       # 只启动，不开浏览器
    python start-psyche.py --check         # 只检查 Python 依赖，不启动
    python start-psyche.py --port 8421     # 指定端口（被占用则报错）
    python start-psyche.py --no-creds      # 用内置短句启动文字联调

也可以直接双击仓库根目录的 start-psyche.cmd（Windows）或
start-psyche.command（macOS）。
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PORT = 8421
PORT_WINDOW = range(DEFAULT_PORT, DEFAULT_PORT + 20)


def _desktop_dirs():
    """返回可能存放凭据 CSV 的桌面目录；兼容 Windows OneDrive 桌面。"""
    home = Path.home()
    candidates = [home / "Desktop", home / "桌面"]
    onedrive = os.environ.get("OneDrive") or os.environ.get("OneDriveConsumer")
    if onedrive:
        candidates.append(Path(onedrive) / "Desktop")
    userprofile = os.environ.get("USERPROFILE")
    if userprofile:
        candidates.append(Path(userprofile) / "Desktop")

    seen = set()
    for directory in candidates:
        try:
            resolved = directory.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_dir():
            continue
        seen.add(resolved)
        yield resolved


def _csv_has_creds(path: Path) -> bool:
    """桌面上常有一些名字像凭据、实际不是的 CSV；只认同时含 apiKey/apiHost 的。"""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return False
    fields = {}
    for line in text.splitlines():
        if "," in line:
            key, value = line.split(",", 1)
            fields[key.strip()] = value.strip().strip('"')
    return bool(fields.get("apiKey")) and bool(fields.get("apiHost"))


def discover_creds(explicit: str | None) -> Path | None:
    """按优先级找凭据：命令行 > PSYCHE_CREDS > 桌面常见导出文件名。"""
    if explicit:
        return Path(explicit).expanduser()
    env = os.environ.get("PSYCHE_CREDS", "").strip()
    if env:
        return Path(env).expanduser()

    patterns = ("*apiKey*.csv", "*apikey*.csv", "*APIKEY*.csv", "*DashScope*.csv", "*dashscope*.csv")
    for directory in _desktop_dirs():
        for pattern in patterns:
            for candidate in sorted(directory.glob(pattern)):
                if _csv_has_creds(candidate):
                    return candidate
    return None


def configure(creds: Path | None) -> bool:
    """把凭据与对话模型配置放进当前进程环境；返回是否启用了云端能力。"""
    if creds is None:
        return False
    if not creds.is_file():
        raise SystemExit(f"凭据文件不存在：{creds}")

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from voice.tts import load_creds

    key, host = load_creds(creds)
    os.environ["DASHSCOPE_API_KEY"] = key
    os.environ["DASHSCOPE_API_HOST"] = host
    base = host if host.startswith(("http://", "https://")) else f"https://{host}"
    # 这个入口就是本机演示的权威配置：直接覆盖，而不是 setdefault。
    # 否则从旧终端启动时会继承上一次调试留下的 endpoint/model，CSV 配的
    # qwen-plus/qwen-flash 静默失效，又会出现“模型没生效”的假象。
    os.environ["LLM_BASE_URL"] = base.rstrip("/") + "/compatible-mode/v1"
    os.environ["LLM_MODEL"] = "qwen-plus"
    os.environ["LLM_REVIEW_MODEL"] = "qwen-flash"
    os.environ["LLM_API_KEY"] = key
    os.environ["LLM_TIMEOUT"] = "25"
    os.environ.setdefault("LLM_RESPONSE_FORMAT", os.getenv("CONVERSATION_RESPONSE_FORMAT", "none"))
    return True


def _port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        return sock.connect_ex((host, port)) == 0


def choose_port(host: str, requested: int | None) -> int:
    """选一个可用端口；默认端口被占用时自动顺延，显式指定时直接报错。"""
    if requested is not None:
        if _port_in_use(host, requested):
            raise SystemExit(
                f"端口 {requested} 已被占用。请先停掉旧服务，或用 --port 指定其他端口。"
            )
        return requested

    for port in PORT_WINDOW:
        if not _port_in_use(host, port):
            if port != DEFAULT_PORT:
                print(f"端口 {DEFAULT_PORT} 已被占用，改用 {port} 启动本次代码。")
            return port
    raise SystemExit(
        f"{PORT_WINDOW.start}–{PORT_WINDOW.stop - 1} 都被占用。"
        "请先停掉旧服务，或用 --port 指定端口。"
    )


def check_dependencies() -> bool:
    """只检查启动所需依赖；dashscope 只影响云端对话/TTS，不作为硬门槛。"""
    missing = []
    for module in ("flask", "flask_sock", "simple_websocket"):
        try:
            __import__(module)
        except ModuleNotFoundError:
            missing.append(module)

    if missing:
        print("缺少启动依赖：" + ", ".join(missing))
        print("请在项目根目录运行：")
        print(f"  {sys.executable} -m pip install -r requirements-live.txt")
        return False

    try:
        __import__("dashscope")
    except ModuleNotFoundError:
        print("提示：未安装 dashscope，云端 TTS 不可用。")
        print(f"  {sys.executable} -m pip install dashscope")
    else:
        print("依赖检查通过：Flask / WebSocket / DashScope 可用。")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--creds", help="控制台导出的 DashScope 凭据 CSV；不传就自动找桌面 CSV")
    parser.add_argument("--no-creds", action="store_true", help="使用内置回复的文字联调，关闭模型和语音服务")
    parser.add_argument("--port", type=int, default=None, help=f"监听端口；默认 {DEFAULT_PORT}，被占用时自动顺延")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--open", dest="open_browser", action="store_true", default=True, help="启动后打开浏览器（默认）")
    parser.add_argument("--no-open", dest="open_browser", action="store_false", help="不打开浏览器（测试/远程用）")
    parser.add_argument("--check", action="store_true", help="只检查依赖，不启动服务")
    args = parser.parse_args()

    if args.check:
        raise SystemExit(0 if check_dependencies() else 1)

    creds, enabled = None, False
    if not args.no_creds:
        creds = discover_creds(args.creds)
        try:
            enabled = configure(creds)
        except SystemExit as exc:
            # 桌面上可能有同名但不是 DashScope 的 CSV；按服务端环境继续。
            print(f"凭据读取失败：{exc}；将按启动环境继续。", file=sys.stderr)
        # ASR 预热失败只影响麦克风，应用会自动降级。
        os.environ.setdefault("VOICE_ASR_BACKEND", "funasr")

    # 先选端口再加载模型：端口被占用时可以立即退出，不用白等 ASR 预热。
    env_port = os.environ.get("PSYCHE_PORT", "").strip()
    requested = args.port if args.port is not None else (int(env_port) if env_port else None)
    port = choose_port(args.host, requested)

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        from app import create_app
        from app.media import Media
    except ModuleNotFoundError as exc:
        print(f"启动失败：缺少依赖 {exc.name}。", file=sys.stderr)
        print(f"请在项目根目录运行：{sys.executable} -m pip install -r requirements-live.txt", file=sys.stderr)
        raise SystemExit(1) from exc

    if args.no_creds:
        print("正在启动文字联调……", flush=True)
        application = create_app({"DIALOGUE_PROVIDER": False, "MEDIA": Media()})
    else:
        print("正在加载应用与语音模型，首次启动可能需要十几秒……", flush=True)
        application = create_app()
    url = f"http://{args.host}:{port}/web/avatar-preview/index.html?live=1"
    print(f"数字人页：{url}")
    if args.no_creds:
        print("文字联调：使用内置回复，ASR 与 TTS 已关闭。")
    elif enabled and creds is not None:
        print(f"对话与 TTS：已读取凭据 {creds.name}（不打印 Key）")
    else:
        print("未加载凭据 CSV。模型和语音能力以应用配置为准。")
    print("关闭这个终端窗口或按 Ctrl+C 停止服务。", flush=True)

    if args.open_browser:
        # create_app 会预热 ASR，端口要过几秒才真正监听；固定 sleep 会让浏览器
        # 先打开一个“连接被拒绝”的页面。这里轮询端口，就绪后再开。
        def open_when_ready() -> None:
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                try:
                    with socket.create_connection((args.host, port), timeout=0.5):
                        break
                except OSError:
                    time.sleep(0.3)
            webbrowser.open(url)

        threading.Thread(target=open_when_ready, daemon=True).start()

    try:
        application.run(host=args.host, port=port, debug=False, use_reloader=False)
    except OSError as exc:
        # 另一个窗口刚好抢占了端口时，不要甩一整段 traceback 给演示者。
        print(f"启动失败：{args.host}:{port} 无法监听（{exc}）。", file=sys.stderr)
        print("请关闭占用该端口的窗口，或用 --port 指定另一个端口。", file=sys.stderr)
        raise SystemExit(1) from exc
    except KeyboardInterrupt:
        print("\n服务已停止。")


if __name__ == "__main__":
    main()
