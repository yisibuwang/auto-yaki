# Auto-Yaki

面向 Windows 本地 PC 的 **VTB 熟肉全自动 / 半自动化工作台**，采用 **Material Design 3（Material You）** 桌面交互界面，并与外部 AI 字幕工作站 **`Nonoka Sub X`** 彻底解耦。

> **重要前提**：本软件**不附带**任何 `Nonoka Sub X` 代码、Python 运行时或 AI 模型。使用 AI 听译、说话人分轨与声纹匹配前，请先独立安装官方 [Ricori/nonoka-sub-x](https://github.com/Ricori/nonoka-sub-x/releases) 并完成至少一次启动初始化；未检测到 `Nonoka Sub X` 时，AI 听译流水线将自动锁定并提示安装引导。

---

## 核心能力
* **YouTube 自动追更与防坑下载**：RSS + `yt-dlp` 探测、SQLite `(platform, video_id)` 去重、自动跳过直播/预告/会员视频、下播后 20 分钟缓冲延迟、长短视频分流，支持 YouTube 四要素（Cookies + PO Token + Node.js + `mweb,default`）。
* **外部 `Nonoka Sub X` 无头集成**：自动探测 `%APPDATA%\Nonoka X` 与 `storage.json` 迁移路径，按任务需求拉起外部 `nonoka_x.sidecar`（Loopback HTTP + Bearer Token），并在检测到桌面端正在运行时自动避让，防止 4GB 显存冲突。
* **多角色自动分色与硬压制**：
  * 主客场自动分色（按发言时长主轨绑定 VTB 应援色，客串轨使用副色，同步回写 Nonoka 文档与导出 `.ass` / `.srt`）。
  * 进阶多人联动声纹精准识别（复用外部 Nonoka 运行时中的 WeSpeaker ResNet34 256 维声纹向量 + `info.json` 嘉宾加权 + LLM 边界兜底）。
  * FFmpeg 无人值守硬压制（优先 `h264_nvenc`，自动降级 `libx264`）。
* **文案、封面角标与审片缓冲投稿**：复用 LLM 路由生成规范中文标题/简介、Pillow 合成 VTB 主题色封面角标、审片工作台预览并封装 `biliup-rs`（强制 `copyright=2` 转载 + `source` 原链接，支持「仅自己可见」与「定时延迟发布」）。
* **灵活磁盘回收**：支持 **永久保留**、**自定义缓存体积上限（GB）FIFO 自动回收**、**按保留天数清理** 与 **混合模式**，支持单条视频及单个 VTB 永久锁定防误删，始终保留轻量 `.ass` / `.srt` / `info.json` / 封面归档。
* **严格串行 & 崩溃自愈**：全局 `Concurrency = 1` 保护 4GB 显存，重启自动回滚中断任务，支持 Windows 单实例锁、系统托盘常驻与开机自启。

---

## 本地运行指南

### 1. 准备外部依赖
* 独立安装官方 **Nonoka Sub X** 并启动一次（在「运行环境」完成模型与 LLM 配置）。
* 确保本机 PATH 或设置页配置了 `yt-dlp`、`ffmpeg`；如需 B 站自动投稿，请安装 `biliup-rs` 并登录生成 `data/cookies/biliup_cookies.json`。

### 2. 开发环境启动
```powershell
# 1) 安装后端依赖（可选加 [desktop] 启用原生 WebView2 窗口与系统托盘）
backend\.venv\Scripts\python.exe -m pip install -e "backend[dev]"

# 2) 构建 Material Design 3 前端
npm --prefix frontend install
npm --prefix frontend run build

# 3) 启动桌面工作台（默认监听 http://127.0.0.1:18920）
backend\.venv\Scripts\python.exe desktop\launcher.py
```

### 3. 运行测试
```powershell
backend\.venv\Scripts\python.exe -m pytest backend/tests -v
```

### 4. 打包 Windows 独立软件（严格排除 `vendor/`）
```powershell
backend\.venv\Scripts\python.exe -m pip install -e "backend[desktop]"
powershell -ExecutionPolicy Bypass -File desktop\build_win.ps1
```
打包脚本会自动排除 `nonoka_x` / `finesub` / `torch` 并在产出后执行防泄漏检查。

---

## 合规与社区礼仪声明
* 使用前请务必核实目标 VTB / 事务所的二创及切片搬运规定，严禁搬运明确禁止转载或会员限定内容。
* 投稿标题默认标注 `【AI熟肉】`，简介强制附带原视频链接、原发布时间、原作者与 AI 听译免责声明，严禁冒充人工精翻。
