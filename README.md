# Auto-Yaki (`V1.0`)

面向 Windows 本地 PC 的 **VTuber 熟肉全自动 / 半自动化工作台**，采用 **Material Design 3（Material You）** 桌面交互界面，与外部 AI 字幕引擎（**`Nonoka Sub X`** / **`FineSub CLI`**）彻底解耦。

> **架构与解耦声明**：本软件**不附带**任何 `Nonoka Sub X` 或 `FineSub` 源码、Python 运行时或 AI 模型权重。使用 AI 听译与分轨前，请独立安装 [Ricori/nonoka-sub-x](https://github.com/Ricori/nonoka-sub-x/releases)（推荐）或 [caca2331/finesub](https://github.com/caca2331/finesub)；未检测到外部引擎时，AI 阶段将自动锁定并在「环境配置」页给出安装引导。

---

## 核心功能一览

- **频道自动追更 & 单视频直链烤肉**
  - **VTB 档案**：直接粘贴 YouTube 频道链接或 `@handle`，自动解析 `Channel ID` 与频道名称；支持 RSS + `yt-dlp` 定时轮询、SQLite 去重、建档基线保护、自动跳过直播/预告/会员内容、下播后缓冲延迟与长短视频分流。
  - **任务队列单链直投**：无需先建档，直接粘贴任意 YouTube 视频链接（普通视频 / Shorts / 直播回放）即可自动探测、匹配已建档 VTB 并进入全自动流水线。
- **双外部 AI 引擎 & Nonoka 深度联动**
  - 在 **「环境配置」** 自由切换 **Nonoka Sub X（完整工作站）** 与 **FineSub CLI（纯命令行）**。
  - 使用 `Nonoka Sub X` 时，处理完成的视频会自动同步写入 **Nonoka 首页媒体库（`library.json`）**，在 **「审片台」** 可一键拉起 Nonoka 桌面端精修时间轴，保存后点「重配色并重新压制」即可无损合入最新字幕。
  - **模型设置** 与本机 `Nonoka Sub X` 的全局翻译/纠错模型路由 **严格双向同步**（含本地 Antigravity / Codex / CodeBuddy CLI、Gemini、OpenAI、DeepSeek、Kimi、阿里云百炼、兼容提供商等全部路由）。
- **多说话人应援色分轨 & 硬字幕压制**
  - 支持主客场自动分色及进阶 **WeSpeaker ResNet34 256 维声纹底库** 多人联动精准分色，导出规范 `.ass` / `.srt`。
  - FFmpeg 无人值守硬字幕烧录（优先 `h264_nvenc`，失败自动降级 `libx264`）。
- **B 站投稿中心 & 发布模板**
  - 独立 **「B 站投稿」** 页面，集中管理 `biliup-rs` 账号 Cookies、多套 **发布模板**（标题前缀、动态占位符简介模板、15 个常用中文分区、默认标签与缓冲投稿模式）及投稿历史。
  - 强制遵循 B 站转载合规（`copyright=2` + `source` 原链接），默认提供「仅自己可见」与「定时延迟发布」审核缓冲；封面角标支持留空以保留干净原封面。
- **一键工具下载 & 灵活磁盘回收**
  - **「环境配置」** 内置 `yt-dlp`、`FFmpeg`、`biliup-rs`、`Node.js` 一键下载到便携目录 `data/tools/`，并支持软件内直接输入 YouTube / B 站 Cookies（仅存本机，不回显明文）。
  - **「存储清理」** 支持永久保留、自定义体积上限（GB）FIFO 自动回收、按保留天数清理与混合策略，支持单视频与单 VTB 永久锁定，始终保留 `.ass` / `.srt` / `info.json` 轻量归档。
- **桌面原生体验 & 自动检查更新**
  - 全局 `Concurrency = 1` 严格串行防爆 4GB 显存，Windows 无黑框子进程封装、单实例互斥、系统托盘常驻与开机自启。
  - 每次启动自动检查 [GitHub Releases](https://github.com/yisibuwang/auto-yaki/releases) 更新，也可在 **「关于」** 页手动点击「检查更新」。

---

## 快速使用（Windows 便携版）

1. 前往 [Releases](https://github.com/yisibuwang/auto-yaki/releases/latest) 下载 `AutoYaki-V1.0-win64.zip` 并解压到任意英文或中文目录。
2. 双击运行 `AutoYaki.exe`（首次运行会在同级目录自动初始化独立的 `data/` 数据目录）。
3. 进入左侧 **「环境配置」**：
   - 安装并初始化外部引擎 **Nonoka Sub X**（或配置独立 **FineSub CLI**）。
   - 一键下载 `yt-dlp`、`FFmpeg`（以及投稿所需的 `biliup-rs`）。
4. 在 **「VTB 档案」** 添加频道，或在 **「任务队列」** 直接粘贴一条视频链接开始自动烤肉！

---

## 本地开发与纯净发版

### 1. 开发环境启动
```powershell
# 1) 安装后端依赖（带 desktop 支持原生 WebView2 窗口与系统托盘）
backend\.venv\Scripts\python.exe -m pip install -e "backend[dev,desktop]"

# 2) 构建 Material Design 3 前端
npm --prefix frontend install
npm --prefix frontend run build

# 3) 启动桌面工作台（默认监听 http://127.0.0.1:18920）
backend\.venv\Scripts\python.exe desktop\launcher.py
```

### 2. 运行自动化测试
```powershell
backend\.venv\Scripts\python.exe -m pytest backend/tests -v
```

### 3. 打包本地测试版 / 对外纯净发版
```powershell
# 本地迭代打包（自动保留 dist/AutoYaki/data/ 个人测试数据）
pwsh -NoProfile -ExecutionPolicy Bypass -File desktop\build_win.ps1

# 对外发布打包（自动导出零个人数据、零 Cookies 的纯净安装包 release/AutoYaki-V1.0-win64.zip）
pwsh -NoProfile -ExecutionPolicy Bypass -File desktop\build_win.ps1 -Release -Version V1.0
```
> 也可通过设置环境变量 `AUTO_YAKI_DATA_DIR` 指定独立的数据目录，实现开发与测试数据物理隔离。

---

## 致谢与合规声明

- 衷心感谢 [Ricori/nonoka-sub-x](https://github.com/Ricori/nonoka-sub-x)、[caca2331/finesub](https://github.com/caca2331/finesub)、[yt-dlp](https://github.com/yt-dlp/yt-dlp)、[FFmpeg](https://ffmpeg.org/)、[biliup-rs](https://github.com/biliup/biliup-rs)、FastAPI、React、pywebview 与 Pillow 等开源项目。
- 使用前请务必确认目标 VTB / 事务所的二创与搬运规范，严禁搬运禁止转载或会员限定内容，严禁冒充人工精翻。
- 本项目以 [MIT License](LICENSE) 开源。
