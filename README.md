<p align="center"><img src="desktop/assets/app_icon.png" alt="Auto-Yaki" width="160"></p>

<h1 align="center">Auto-Yaki</h1>

<p align="center"><em>Windows 本地 VTB 熟肉全自动 / 半自动化工作台：追更下载、AI 听译分色、硬压字幕到 B 站审片投稿一站式完成</em></p>

当前版本 **V1.0**（Windows 64 位便携版）。

平时自己给推的 VTuber 搬运或烤熟肉，每次都要手动盯更新、下载视频、丢进听译软件、调字幕颜色、压制、翻标题简介再投稿到 B 站，步骤非常琐碎。**Auto-Yaki** 把这一整套流程串成了自动化工作台：你可以订阅频道自动追更，也可以直接贴一条视频链接开始烤肉；所有任务采用单并发串行执行，避免多任务同时争抢显卡资源，安心挂在后台即可。

> 新手第一次使用？建议直接阅读图文步骤详尽的 **[新手使用指南（docs/USER_GUIDE.md）](docs/USER_GUIDE.md)**。

> **重要说明**：本软件**不附带**任何 AI 字幕程序或大模型权重。AI 听译能力通过调用你本机独立安装的 [Nonoka Sub X](https://github.com/Ricori/nonoka-sub-x/releases) 或 [FineSub CLI](https://github.com/caca2331/finesub) 完成，未安装外部引擎时软件会自动提示并锁定 AI 处理阶段。

---

## 功能

- **自动追更与单链烤肉**
  - **VTB 档案**：直接粘贴 YouTube 频道链接或 `@handle`，点击「自动解析」即可识别频道 ID 与名称；自动跳过正在直播、未开播预告和会员限定视频，直播结束后默认等待缓冲期再抓取，避免踩中转码期。
  - **单视频直链**：不想订阅整个频道时，在「任务队列」或「仪表盘」直接粘贴一条视频链接（普通视频 / Shorts / 直播回放）即可加入全自动队列，若所属频道已建档会自动套用对应的应援色和模板。
- **两种外部 AI 引擎可选**
  - 在「环境配置」可自由选择 **Nonoka Sub X** 或 **FineSub CLI**，详见下方对比表。
  - 使用 **Nonoka Sub X** 时，处理完成的视频会**自动出现在 Nonoka 首页媒体库**中；审片时发现翻译不满意，可一键拉起 Nonoka 桌面端精修时间轴，保存后点「重配色并重新压制」即可合入最新字幕。
  - 「模型设置」页与本机 Nonoka 的全局翻译模型**严格双向同步**（含本地 Antigravity / Codex / CodeBuddy CLI、Gemini、OpenAI、DeepSeek、Kimi、阿里云百炼等全部提供商与分阶段路由）。
- **应援色自动分轨与硬字幕压制**
  - 自动将主说话人字幕设为该 VTB 的应援色，客串说话人使用副色；支持导入 10～30 秒人声样本建立声纹库，在多人联动时更准确地区分角色颜色。
  - 使用 FFmpeg 自动压制硬字幕，优先启用 NVIDIA NVENC 硬件加速，不支持时自动切换为 CPU（x264）。
- **审片台与 B 站投稿中心**
  - 成品压制后不会直接公开，而是进入「审片台」供你预览成品视频、封面和抽样双语字幕，并支持 Telegram / Discord / Webhook 推送提醒。
  - 封面支持自动裁成 16:9，角标文案**可留空**（留空即保持干净原封面，不贴多余文字）。
  - 独立的「B 站投稿」页支持 **手机哔哩哔哩 App 扫码登录**（同时保留手动导入 `cookies.json`），并可集中管理多套**发布模板**（标题前缀、含动态占位符的简介模板、15 个常用中文分区、标签与缓冲模式）；投稿强制使用转载模式（`copyright=2`）并附带原视频链接，支持「仅自己可见」或「定时延迟发布」留出审核与撤回缓冲。
- **开箱即用的环境与磁盘管理**
  - 「环境配置」页内置 `yt-dlp`、`FFmpeg`、`biliup-rs`、`Node.js` 一键下载，自动放进软件目录 `data/tools/`，无需折腾系统环境变量；YouTube 和 B 站 Cookies 均可在软件内直接粘贴或导入（仅存本机，不回显明文）。
  - 「存储清理」页支持 **永久保留**、**按总缓存上限（GB）自动删旧**、**按天数清理** 或 **混合模式**，也可单独锁定某个 VTB 或某条视频永不删除；清理时只删大体积视频文件，始终保留 `.ass` / `.srt` 字幕和元数据归档。
- **日常桌面体验**
  - Material Design 3 界面，支持浅色 / 深色主题切换、关闭窗口最小化到系统托盘后台运行、Windows 开机自启、防多开单实例锁与无黑框运行。
  - 每次打开软件会自动静默检查 GitHub 新版本，也可在「关于」页手动点击「检查更新」。
  - **开发者小彩蛋**：在「关于」页连续点击项目图标 **10 次** 可开启开发者模式，支持直接导入本地视频测试完整工作流。

---

## 外部 AI 引擎怎么选？

| 对比项 | Nonoka Sub X（桌面工作站） | FineSub CLI（纯命令行） |
| --- | --- | --- |
| 适合人群 | 大多数用户，想要开箱即用与精修字幕 | 熟悉 Python 命令行、追求轻量的进阶用户 |
| 安装方式 | [官网下载安装包](https://github.com/Ricori/nonoka-sub-x/releases) 启动一次即可 | 自行配置 [finesub](https://github.com/caca2331/finesub) 的 `.venv` 与环境密钥 |
| 审片跳转精修 | 支持（自动写入 Nonoka 首页媒体库，一键拉起编辑） | 不支持（无可视化编辑器） |
| 模型同步与声纹分轨 | 完整支持（与 Nonoka 全局翻译模型双向同步） | 仅按命令行参数与本地 `.env` 运行 |

---

## 安装与上手

1. 前往 [Releases](https://github.com/yisibuwang/auto-yaki/releases/latest) 下载 `AutoYaki-V1.0-win64.zip`，解压到任意目录。
2. 双击 **`AutoYaki.exe`** 启动（首次启动会在同级目录自动创建 `data/` 存放你的配置与数据）。
3. 进入左侧 **「环境配置」**：
   - 安装并先打开过一次外部引擎 **Nonoka Sub X**（或在页面切换到 FineSub CLI 并填写路径）；如使用代理可顺手填上全局网络代理。
   - 在工具链卡片中一键下载 **`yt-dlp`**、**`FFmpeg`**（需要自动投稿 B 站则一并下载 **`biliup-rs`**）。
4. 如需自动投稿 B 站，进入 **「B 站投稿」** 直接用手机哔哩哔哩 App **扫码登录**（也可手动导入 `cookies.json`），并按习惯编辑发布模板。
5. 进入 **「VTB 档案」** 粘贴推的 YouTube 频道链接，或者直接到 **「任务队列」** 粘贴一条视频链接，即可开始自动烤肉。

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

# 对外纯净发版（自动剔除 data/ 并导出零私人数据的 release/AutoYaki-V1.0-win64.zip）
pwsh -NoProfile -ExecutionPolicy Bypass -File desktop\build_win.ps1 -Release -Version V1.0
```

> 平时本地测试如果希望和默认目录彻底隔离，可设置环境变量 `AUTO_YAKI_DATA_DIR` 指向仓库外的独立文件夹。

---

## 目录

```text
backend/        Python 后端核心（FastAPI 守护服务、SQLite 状态机、串行流水线与外部引擎适配器）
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
