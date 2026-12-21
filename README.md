<p align="center"><img src="desktop/assets/app_icon.png" alt="Auto-Yaki" width="160"></p>

<h1 align="center">Auto-Yaki</h1>

<p align="center"><em>Windows 本地 VTB 熟肉自动化工作台：追更下载、AI 听译、应援色字幕压制、B 站审片投稿一站式完成</em></p>

当前版本 **V1.1**（Windows 64 位便携版）。

订阅频道自动追更，或直接粘贴一条视频链接开始烤肉。任务按顺序逐个处理，挂在后台即可。

> 第一次使用？请阅读 **[新手使用指南](docs/USER_GUIDE.md)**。

> **注意**：本软件不附带 AI 字幕程序，需要另外安装 [Nonoka Sub X](https://github.com/Ricori/nonoka-sub-x/releases) 或 [FineSub CLI](https://github.com/caca2331/finesub)。

---

## 主要功能

- **自动追更**：粘贴 YouTube 频道链接即可订阅，有新视频时自动下载处理；也可以直接贴单条视频链接。下载途中支持随时暂停，恢复时自动断点续下。
- **AI 听译**：调用本机的 Nonoka Sub X 或 FineSub CLI 生成双语字幕。用 Nonoka 时可以一键跳转去精修字幕。
- **应援色字幕**：主播字幕自动使用应援色，联动嘉宾用副色，然后压制成硬字幕视频。
- **审片与投稿**：成品先进入审片台供你预览确认，再投稿到 B 站。支持扫码登录、发布模板、仅自己可见、定时发布或**立刻公开发布**。
- **省心管理**：常用工具在软件内一键下载；缓存视频自动清理，字幕会一直保留；支持托盘后台运行、开机自启、深浅色主题和自动检查更新。

---

## 快速上手

1. 从 [Releases](https://github.com/yisibuwang/auto-yaki/releases/latest) 下载 `AutoYaki-V1.1-win64.zip`，解压后双击 **`AutoYaki.exe`**。
2. 在 **「环境配置」** 选择 AI 引擎，并一键下载 `yt-dlp`、`FFmpeg`（要投稿 B 站的话再下载 `biliup-rs`）。
3. 如需投稿，在 **「B 站投稿」** 扫码登录。
4. 在 **「VTB 档案」** 添加频道，或在 **「任务队列」** 粘贴视频链接，开始烤肉。

**两个 AI 引擎怎么选**：大多数用户推荐 **Nonoka Sub X**（装好就能用，还能可视化精修字幕）；熟悉命令行的用户可以选 **FineSub CLI**，更轻量。

---

## 本地构建与打包

源码开发需要 **Python 3.12+** 与 **Node.js 20+**：

```powershell
# 1. 安装后端与桌面打包依赖
backend\.venv\Scripts\python.exe -m pip install -e "backend[dev,desktop]"

# 2. 构建前端界面
npm --prefix frontend install
npm --prefix frontend run build

# 3. 源码直接启动桌面端（默认监听 http://127.0.0.1:18920）
backend\.venv\Scripts\python.exe desktop\launcher.py
```

运行全部后端测试：

```powershell
backend\.venv\Scripts\python.exe -m pytest backend/tests -v
```

打包 Windows 独立软件（自动排除 `vendor/` 与上游 AI 引擎代码）：

```powershell
# 本地测试打包（保留 dist/AutoYaki/data/ 里的本机测试数据）
pwsh -NoProfile -ExecutionPolicy Bypass -File desktop\build_win.ps1

# 对外纯净发版（自动剔除 data/ 并导出零私人数据的 release/AutoYaki-V1.1-win64.zip）
pwsh -NoProfile -ExecutionPolicy Bypass -File desktop\build_win.ps1 -Release -Version V1.1
```

> 平时本地测试如果希望和默认目录彻底隔离，可设置环境变量 `AUTO_YAKI_DATA_DIR` 指向仓库外的独立文件夹。

---

## 目录

```text
backend/        Python 后端核心（FastAPI 守护服务、SQLite 状态机、任务队列流水线与外部引擎适配器）
frontend/       React + Vite + Material Design 3 桌面界面
desktop/        Windows 桌面启动器（WebView2 + 系统托盘 + 单实例锁）、图标资源与打包脚本
docs/           新手使用指南（USER_GUIDE.md）
```

---

## 使用与合规须知

- 请先确认目标 VTuber / 所属事务所是否允许切片或整场搬运，切勿搬运禁止转载或会员限定内容。
- 默认标题会标注 `【AI熟肉】`，简介强制附带原视频链接、原作者、发布时间与 AI 听译说明，请勿冒充人工精翻。

---

## 许可证

本项目以 **[GNU General Public License v3.0 (GPL-3.0)](LICENSE)** 开源分发。

---

## 致谢

- [Ricori/nonoka-sub-x](https://github.com/Ricori/nonoka-sub-x)：优秀的本地 AI 听译、分轨与 JASSUB 可视化字幕工作站
- [caca2331/finesub](https://github.com/caca2331/finesub)：开源 Whisper 听译与多模态纠错核心
- [yt-dlp](https://github.com/yt-dlp/yt-dlp)：视频、封面与元数据下载工具
- [FFmpeg](https://ffmpeg.org/)：硬字幕烧录与媒体处理工具
- [biliup/biliup-rs](https://github.com/biliup/biliup-rs)：稳定的 B 站命令行投稿工具
- 以及 FastAPI、Uvicorn、React、Vite、pywebview、PyInstaller、pystray、Pillow、APScheduler 等开源项目
