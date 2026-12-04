# 一键启动 / 部署说明（Windows · macOS · Linux）

本仓库的正式启动入口是根目录的 `start-psyche.py`，Windows 和 macOS 的双击脚本都只是它的包装。它会启动 Flask + WebSocket + 数字人页，视觉推理仍在浏览器内完成，原始摄像头画面不上传。

> 请用 `git clone` 获取仓库，不要下载 GitHub 的 ZIP：ZIP 不会按 `.gitattributes` 转换行尾，Windows 的 `.cmd` 可能拿到 LF 版本而无法正常双击运行。

## 1. 先准备 Python 依赖

要求 **Python 3.11 或更新版本**。在仓库根目录执行：

```bash
python -m pip install -r requirements-live.txt
```

Windows 如果 `python` 指向 Microsoft Store 的占位程序，请用：

```bat
py -3 -m pip install -r requirements-live.txt
```

`requirements-live.txt` 只包含网页、WebSocket 和 DashScope 客户端。需要麦克风 ASR 时，再按 `wanghao/requirements-asr.txt` 安装 FunASR；不装也能用文字输入和摄像头，ASR 会自动降级。

## 2. 准备 DashScope 凭据（可选）

完整对话与 TTS 需要一份控制台导出的 CSV，文件名通常包含 `apiKey`。任选一种方式：

- 放到桌面，启动脚本会自动查找；
- 设置环境变量：

```bash
# macOS / Linux
export PSYCHE_CREDS="$HOME/Desktop/默认业务空间-apiKey-xxxx.csv"
```

```powershell
# Windows PowerShell
$env:PSYCHE_CREDS="$HOME\Desktop\默认业务空间-apiKey-xxxx.csv"
```

- 或启动时传入：

```bash
python start-psyche.py --creds "/path/to/apiKey.csv"
```

凭据只在 Python 进程内读取一次，不打印、不写入仓库。**不要把 CSV 提交到 git。**

也可以按对话模块说明在启动环境配置模型。只做文字联调时，使用 `--no-creds` 启动内置回复。

## 3. 启动

### Windows

双击仓库根目录的 **`start-psyche.cmd`**。

或在 PowerShell / cmd 中：

```bat
start-psyche.cmd
```

也可以直接：

```bat
py -3 start-psyche.py
```

### macOS

双击仓库根目录的 **`start-psyche.command`**。

如果 macOS 提示“无法打开”，右键 → 打开，或在终端执行：

```bash
chmod +x start-psyche.command
./start-psyche.command
```

也可以直接：

```bash
python3 start-psyche.py
```

### Linux

```bash
chmod +x start-psyche.sh
./start-psyche.sh
```

### 任意系统（统一入口）

```bash
python start-psyche.py
```

启动后终端会打印实际地址，例如：

```text
数字人页：http://127.0.0.1:8421/web/avatar-preview/index.html?live=1
```

浏览器会自动打开；没有自动打开时，手动访问终端里的地址。

## 4. 常用参数

| 参数 | 作用 |
|---|---|
| `--check` | 只检查 Python 依赖，不启动服务 |
| `--no-open` | 启动但不打开浏览器 |
| `--port 8424` | 指定端口；被占用时直接报错 |
| `--no-creds` | 直接使用内置回复做文字联调。跳过 CSV、环境中的对话模型与云端语音配置，以及 ASR 预热。 |
| `--creds PATH` | 指定凭据 CSV |
| `--host 0.0.0.0` | 允许局域网访问（需要自行处理防火墙/HTTPS） |

也可以用环境变量 `PSYCHE_PYTHON` 指定解释器，例如已有的 `.venv/bin/python`；不设置时启动脚本会依次查找项目 `.venv`、`.venv-asr` 和系统 `python3`。

默认端口是 **8421**。如果 8421 已有旧服务，启动器会自动顺延到 8422–8440 中第一个空闲端口，并在终端打印实际地址；**以终端地址为准**。如果显式传了 `--port` 或设置了 `PSYCHE_PORT`，端口被占用时不会自动顺延，而是提示先停掉旧服务。

## 5. 停止

最简单是关闭启动窗口。在终端里运行时按 `Ctrl+C`；Windows 双击的 `.cmd` 窗口可能会追问
`Terminate batch job (Y/N)?`，回答 `Y` 即可。

## 6. 常见问题

### 提示缺少 Flask 依赖

在项目根目录执行：

```bash
python -m pip install -r requirements-live.txt
```

Windows 用 `py -3 -m pip install -r requirements-live.txt`。

### 页面能开，但没有摄像头

- 浏览器地址必须是 `http://127.0.0.1:...` 或 `https://...`，`file://` 打不开摄像头；
- 首次使用要在浏览器弹窗里允许摄像头；
- 关闭其他占用摄像头的软件（会议、直播工具）。

### 对话一直用内置短句

终端应显示“已读取凭据”。如果没有：

1. 确认 CSV 在桌面，或设置了 `PSYCHE_CREDS`；
2. 用 `--creds` 明确指定路径；
3. 确认 CSV 里有 `apiKey` 和 `apiHost` 两列；
4. 看终端日志里的 `对话提供方：已配置`。

### 端口被占用

默认会自动顺延。想固定端口时，先停掉旧服务：

```bash
# macOS / Linux 查看占用
lsof -nP -iTCP:8421 -sTCP:LISTEN
```

```bat
rem Windows 查看占用
netstat -ano | findstr :8421
```

### 小组其他人只想看数字人页面

启动文字联调：

```bash
python start-psyche.py --no-creds
```

页面保留文字对话和浏览器视觉入口。麦克风转写、TTS 和模型生成已关闭。
摄像头仍使用浏览器端视觉依赖，初次加载可能需要联网。

## 7. 相关文件

| 文件 | 用途 |
|---|---|
| `start-psyche.py` | 跨平台统一入口 |
| `start-psyche.cmd` | Windows 双击启动 |
| `start-psyche.command` | macOS 双击启动 |
| `start-psyche.sh` | Linux 启动 |
| `tools/run_local_demo.py` | 实际启动逻辑：选端口、读凭据、开浏览器 |
| `requirements-live.txt` | 网页/WebSocket/DashScope 依赖 |
| `docs/one-click-start.md` | 本文 |
