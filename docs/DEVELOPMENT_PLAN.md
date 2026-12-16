# Auto-Yaki 开发设计与架构文档

> **项目定位**：面向 Windows 本地 PC 的独立 VTB 熟肉全自动/半自动化搬运软件。
> **核心理念**：轻量本体 + 强解耦外部 AI 引擎（不附带 `nonoka-sub-x`，用户独立安装后自动探测直连）+ Material Design 3 现代桌面体验。

---

## 1. 项目概述与工程约束

### 1.1 核心业务闭环
```text
监控指定 YouTube VTB 频道更新 → 自动去重与缓冲延迟下载（含封面与元数据）
→ 探测并按需拉起本机已安装的 Nonoka Sub X Sidecar 引擎执行 AI 听译与说话人分轨
→ 按 VTB 应援色/声纹底库自动改写 ASS 样式 → FFmpeg 无人值守硬压制输出 MP4
→ LLM 生成中文标题/简介 + Pillow 合成封面角标 → 进入审片缓冲工作台（并推送通知）
→ biliup-rs 自动投稿至 B 站（强制转载标注）→ 按用户自定义策略（永久保留 / 体积上限 / 保留天数）管理缓存
```

### 1.2 关键架构原则与硬约束
1. **彻底解耦 `Nonoka Sub X`**：
   - 本软件发行包**不包含**任何 `nonoka-sub-x` 源码、Python 运行时或 AI 模型，体积控制在轻量级（几十 MB）。
   - 软件启动时强制检测用户本机是否已独立安装并初始化官方 `Nonoka Sub X`；**未安装时锁定 AI 听译/压制功能并展示安装引导**。
   - 通信严格限定在**独立子进程 + Loopback HTTP REST API** 边界，既免除重复下载十余 GB 模型与重复配置 LLM 密钥，也保持清晰的 GPL-3.0 开源合规边界。
2. **严格串行防 OOM（`Concurrency = 1`）**：
   - 基准硬件：`NVIDIA GeForce RTX 3050 Laptop GPU`（**4 GB VRAM**）。
   - 所有高显存/高算力任务（人声分离、ASR、声纹分轨、视频压制）必须在全局唯一单通道队列中严格串行；启动前检测 `Nonoka Sub X` 桌面端是否正在运行以避免抢占显存。
3. **长短视频分流**：
   - 短视频 / 切片 / 歌回（如 `≤ 45 min`）：默认全自动跑完并进入审片队列。
   - 超长直播回放（如 `> 45 min` 或 `2–6 h`）：可配置为仅自动归档字幕、按时长切分 P、或切换云端 ASR 引擎（如 `gemini` / `scribe`），避免本地 4GB 显存耗时过长与 B 站卡审。
4. **合规与社区礼仪**：
   - 强制在 VTB 档案中记录“搬运/切片许可状态”，严禁无视禁止搬运声明。
   - 标题强制加注 AI 标识前缀（如 `【AI熟肉】`），简介必须附带原视频链接、原发布时间、原作者与 AI 翻译声明；`biliup` 强制 `copyright=2`（转载）并填写 `source`。

---

## 2. 总体系统架构

### 2.1 分层架构图

```mermaid
flowchart TD
    subgraph UI["1. 桌面壳 & UI 层 (Material Design 3)"]
        Shell["Windows 托盘壳 (pywebview + pystray / 后期可换 Tauri v2)"]
        WebUI["MD3 Web 应用 (仪表盘 / VTB档案 / 任务队列 / 审片台 / 设置)"]
        Shell --> WebUI
    end

    subgraph Core["2. 核心调度服务 (Python FastAPI + SQLite)"]
        API["REST API + WebSocket 实时日志"]
        Scheduler["APScheduler 定时轮询器"]
        Queue["串行任务执行器 (Concurrency = 1)"]
        DB[("SQLite 状态机与元数据")]
        Detector["NonokaDetector 外部依赖探测与门禁"]
        API --> DB
        Scheduler --> Queue
        Queue --> DB
        Queue --> Detector
    end

    subgraph ExternalAI["3. 外部独立软件 (用户自装 Nonoka Sub X)"]
        Sidecar["nonoka_x.sidecar (Loopback HTTP + Bearer Token)"]
        FineSub["FineSub ASR / 说话人分轨 / LLM 路由 / 术语知识库"]
        NonokaData[("%APPDATA%\\Nonoka X 共享数据目录")]
        Sidecar --> FineSub
        Sidecar --> NonokaData
    end

    subgraph Tools["4. 媒体与投稿工具层"]
        YTDLP["yt-dlp + PO Token + Node.js"]
        FFmpeg["FFmpeg (h264_nvenc / libx264 兜底)"]
        Pillow["Pillow 封面角标合成"]
        Biliup["biliup-rs B站投稿"]
        Notify["推送通知 (Telegram / Discord / 微信)"]
    end

    WebUI <-->|"HTTP / WS (127.0.0.1)"| API
    Queue -->|"按需拉起 & HTTP REST"| Sidecar
    Queue --> YTDLP
    Queue --> FFmpeg
    Queue --> Pillow
    Queue --> Biliup
    Queue --> Notify
```

### 2.2 任务状态机

```mermaid
stateDiagram-v2
    [*] --> DISCOVERED : 轮询发现新视频
    DISCOVERED --> SKIPPED : 直播中 / 预告 / 会员 / 超长仅归档
    DISCOVERED --> WAITING_COOLDOWN : 刚下播 (等待15~30分钟转码缓冲)
    WAITING_COOLDOWN --> QUEUED_DOWNLOAD : 缓冲结束
    DISCOVERED --> QUEUED_DOWNLOAD : 普通视频直接入队

    QUEUED_DOWNLOAD --> DOWNLOADING : 获取串行锁
    DOWNLOADING --> QUEUED_AI : 下载完成 (mp4 + thumb + info.json)

    QUEUED_AI --> PROCESSING_AI : 探测 Nonoka 就绪并拉起 Sidecar
    PROCESSING_AI --> COLORING_ASS : FineSub final-srt + 分轨完成
    COLORING_ASS --> RENDERING : 生成分色 ASS 样式
    RENDERING --> POST_PROCESSING : FFmpeg 硬压 MP4 完成
    POST_PROCESSING --> PENDING_REVIEW : LLM 翻译文案 + Pillow 封面角标 + 推送通知

    PENDING_REVIEW --> UPLOADING : 人工点击放行 (或开启自动定时投稿)
    PENDING_REVIEW --> COLORING_ASS : 在 Nonoka 精修后重新压制
    UPLOADING --> UPLOADED : biliup 投稿成功 (仅自己可见/定时发布)
    UPLOADED --> CLEANED : 触发磁盘清理策略 (超体积上限 / 超天数 / 手动清理)

    DOWNLOADING --> FAILED : 网络/门禁异常
    PROCESSING_AI --> FAILED : 引擎/显存异常
    RENDERING --> FAILED : 编码异常
    UPLOADING --> FAILED : Cookie 失效/风控
    FAILED --> QUEUED_DOWNLOAD : 手动重试 (断点续跑)
    FAILED --> QUEUED_AI : 从 AI 阶段重试
```

---

## 3. 外部 `Nonoka Sub X` 解耦集成规范

### 3.1 外部安装自动探测（`NonokaDetector`）
基于官方 `Nonoka Sub X`（v0.9.5+）目录规范，启动时按以下顺序探测并校验：

1. **定位数据根目录 (`data_dir`)**：
   - 优先读取用户手动配置路径 → 其次环境变量 `NONOKA_DATA_DIR` → 默认 `%APPDATA%\Nonoka X`。
2. **解析大文件运行时目录 (`install_dir`)**：
   - 读取 `<data_dir>\storage.json` 中的 `runtimeDir`；为空则回退至 `<data_dir>\runtime`。
3. **定位已解压的 Sidecar 脚本与引擎包**：
   - 扫描 `<data_dir>\app-resources\<latest_version>\nonoka_x\`（或用户指定的源码检出目录），验证以下路径存在：
     - `scripts\run_local_sidecar.py`
     - `engines\`（含 `finesub-transcribe`、`finesub-correct`、`finesub-knowledge`）
4. **定位托管 Python 3.12 解释器**：
   - 查找 Nonoka 自身引导的 bootstrap Python 3.12，并执行轻量探针验证 `httpx` / `pydantic` 可导入。
5. **门禁与状态分级**：
   - `NOT_INSTALLED`：未找到数据目录或脚本 → 锁定全部 AI 处理与压制入口，展示独立安装引导卡片。
   - `RUNTIME_INCOMPLETE`：已装本体但未在 Nonoka 内完成模型/运行时初始化 → 提示先打开 Nonoka 完成一次运行时安装。
   - `CONFLICT_DESKTOP_RUNNING`：检测到 `Nonoka` 桌面进程正在运行 → 队列自动暂停等待或提醒用户关闭后再跑本地 GPU 任务。
   - `READY`：一切就绪，可随时按需拉起 Sidecar。

### 3.2 按需生命周期与 HTTP 协议适配（`NonokaExternalAdapter`）
为避免后台常驻占用内存和端口，Sidecar 采用 **按任务拉起、空闲自动回收** 模式：

* **拉起命令**：
  ```text
  <nonoka_python> <run_local_sidecar.py> \
    --data-dir <data_dir> \
    --engines <engines_dir> \
    --install-dir <install_dir> \
    --parent-pid <auto_yaki_pid>
  ```
* **握手协议**：读取子进程 stdout 首行 JSON `{"schema":1,"host":"127.0.0.1","port":<port>,"token":"<token>"}`，后续所有请求携带 `Authorization: Bearer <token>`。
* **核心接口调用链路**：
  1. `GET /v1/capabilities`：启动握手校验，确认引擎版本与可用 ASR/LLM 路由。
  2. `POST /v1/tasks`：提交全流程听译与分轨任务：
     ```json
     {
       "schema": 1,
       "provider": "local",
       "source": {
         "kind": "local_file",
         "path": "E:\\data\\videos\\<video_id>\\source.mp4",
         "video_id": "<video_id>"
       },
       "target": "final-srt",
       "language": "ja",
       "device": "cuda",
       "gpu_tier": "auto",
       "separate": true,
       "diarization": "acoustics",
       "projection": "document",
       "knowledge": "read",
       "knowledge_subjects": ["<vtb_subject>"]
     }
     ```
  3. `GET /v1/tasks/{task_id}` & `GET /v1/tasks/{task_id}/events?after={cursor}`：轮询任务进度与日志，实时推送到前端 WebSocket。
  4. `GET /v1/documents/{video_id}`：拉取已自动分轨的 `EditDocument`（`subtitles`、`tracks`、`track_meta`、`styles`、`rev`）。
  5. `PUT /v1/documents/{video_id}`：将改色后的 `styles` 与各轨道样式绑定带 `rev` 写回（确保在 Nonoka 桌面端打开时与压制效果完全一致）。
  6. `POST /v1/llm/complete`：复用 Nonoka 已配好的 LLM Key / CLI 登录态完成标题与简介翻译。

> **扩展性设计**：所有调用全部收口在 `SubtitleEngineAdapter` 抽象基类之后。若未来上游协议变更只需升级 `NonokaExternalAdapter`；若未来希望接入其他引擎也可无缝扩展。

---

## 4. 核心业务模块设计

### 4.1 YouTube 监控与下载模块
* **监控去重**：
  - 定时轮询频道 RSS（低开销）辅以 `yt-dlp --flat-playlist --dump-json` 核验直播状态。
  - 以 `(platform, video_id)` 作为 SQLite 唯一索引去重。
  - 过滤规则：跳过 `live_status` 为 `is_live`、`is_upcoming` 及会员限定（`availability` 非公开）；刚结束的直播（`was_live`）检查 `release_timestamp` / 结束时间，强制延迟 **15–30 分钟** 再下载以避开 YouTube 转码期。
* **下载防坑（YouTube 四要素支持）**：
  - 支持用户配置代理、导入 Netscape `cookies.txt`、自动检测本机 `node` 与 `bgutil-ytdlp-pot-provider` PO Token。
  - 四要素齐全时启用 `--remote-components ejs:github` 与 `--extractor-args "youtube:player_client=mweb,default"` 绕过 SABR 缺格式问题；不齐时自动回退默认客户端。
  - 下载产物统一落盘：`source.mp4`、`source.info.json`（`--write-info-json`）、`thumbnail.webp/jpg`（`--write-thumbnail`）。

### 4.2 多说话人分色与硬压制模块
* **分色策略一（MVP 标配·主客场分色）**：
  - Nonoka 底层 `split_diarized_tracks` 已按总发言时长降序排列，时长最长的主说话人位于主轨（`subtitles` + `track_meta`），其余客串位于 `diar1`、`diar2`…
  - 读取对应 VTB 的应援色（RGB 自动转换为 ASS BGR 格式 `&H00BBGGRR`），自动在 `[V4+ Styles]` 中生成 `Main_CN` / `Main_JP`（主色描边或主色文字）与 `Guest_CN` / `Guest_JP`（副色），并写回文档及导出 `.ass`。
* **分色策略二（进阶·多人联动声纹精准识别）**：
  - 用户在 VTB 档案中上传 10–30 秒纯人声样本，调用 Nonoka 运行时中的 `WeSpeaker ResNet34` 提取 256 维声纹特征向量存入 `voiceprints` 表。
  - 多人联动视频转录分轨后，截取各轨干净语音片段提取向量，与底库计算余弦相似度（结合 `info.json` 标题/简介中出现的联动嘉宾名单缩小候选集，低置信度片段用 LLM 语境兜底），精准为每条轨道赋予对应 VTB 姓名与专属应援色。
* **FFmpeg 无人值守硬压制**：
  - 复刻 Nonoka 成熟的编码参数栈，优先尝试 `h264_nvenc`（`-preset p5 -tune hq -rc vbr -cq 21 -b:v 0 -spatial-aq 1 -pix_fmt yuv420p`），若驱动不支持或显存受限自动回退 `libx264 -preset medium -crf 21`，音频 `aac 192k`。
  - 通过 `-vf "ass='...'"` 烧录分色字幕并实时解析 stderr `time=` 换算百分比推送 UI。

### 4.3 后处理与 B 站投稿模块
* **文案生成**：解析 `info.json`（原标题、简介、上传日期、频道名、原 URL），经 LLM 翻译润色生成中文标题（带 `【AI熟肉】` 前缀）与标准化简介模板（含原链接、原发布时间、原作者、AI 听译免责声明）。
* **封面角标（Pillow）**：加载下载的原始封面，按预设模板在四角叠加半透明徽章（如「AI熟肉」「中文字幕」「歌回」），支持自动匹配 VTB 应援色，输出 `cover_marked.jpg`。
* **B 站投稿（`biliup-rs`）**：
  - 封装 `biliup` 登录（软件内展示扫码二维码并持久化 `cookies.json`）与上传命令。
  - 强制参数：`copyright = 2`（转载）、`source = <YouTube 原链接>`。
  - **审核缓冲策略**：支持两种安全模式——「仅自己可见（私密稿件）」或「定时发布（延迟 6–12 小时）」，配合审片工作台与手机端推送（Telegram / Discord / Server酱/企微 Webhook）实现人工兜底确认。

### 4.4 灵活磁盘回收策略（可配置）
用户可在「存储与清理」设置中自由选择以下清理模式，且**单条视频或单个 VTB 均支持开启「永久锁定（Pinned）」防误删**：

* **模式 1：永久保留（`keep_forever`）**
  - 不执行任何自动删除，完整保留原片、成品视频与中间缓存；仅支持用户在界面手动勾选清理。
* **模式 2：按体积上限自动回收（`max_size_gb`）**
  - 用户自由设定缓存目录最大占用容量（如 `50 GB`、`100 GB`、`200 GB` 或任意自定义 GB 数值）。
  - 每次任务完成及定时巡检时统计目录占用；当超出上限时，仅针对已完成投稿（`UPLOADED`）且未锁定的条目，按**最早投稿优先（FIFO）**依次删除大体积原片与成品，直至占用回落至安全水位（如上限的 85%）以下。
* **模式 3：按保留天数自动回收（`max_age_days`）**
  - 巡检 `UPLOADED` 状态且距今超过设定天数（如 7 / 30 天）的未锁定记录，自动清理大体积文件。
* **组合模式**：支持同时设定「体积上限 + 保留天数」，满足任一条件即触发清理（均不会删除正在处理中或待审片的任务文件）。
* **清理保护清单**：无论采用何种自动回收策略，仅删除大体积音视频缓存（`source.mp4`、`output.mp4`、Nonoka 中间音频缓存），**永久保留轻量归档**：`final.ass`、`final.srt`、`source.info.json`、`cover_marked.jpg` 与 SQLite 历史记录。

---

## 5. 数据模型设计（SQLite）

所有核心状态存储在用户指定数据目录的 `auto_yaki.db`（开启 WAL 模式防锁）：

| 表名 | 核心字段 | 用途 |
| --- | --- | --- |
| `vtubers` | `id`, `name`, `channel_id`, `channel_url`, `platform`, `primary_color`, `secondary_color`, `knowledge_subject`, `badge_text`, `bili_tid`, `bili_tags_json`, `max_auto_duration_sec`, `allow_repost_confirmed`, `enabled` | VTB 档案、监控开关、应援色、分流阈值与 B 站投稿模板 |
| `voiceprints` | `id`, `vtuber_id`, `sample_path`, `embedding_blob`, `model_version`, `created_at` | VTB 256 维 WeSpeaker 声纹底库（Phase 4） |
| `videos` | `id`, `platform`, `video_id` (UNIQUE), `vtuber_id`, `title_orig`, `title_zh`, `desc_orig`, `desc_zh`, `source_url`, `published_at`, `duration_sec`, `live_status`, `status`, `work_dir`, `nonoka_video_id`, `bvid`, `keep_forever`, `error_msg`, `created_at`, `updated_at` | 视频全生命周期状态机、单条永久保留标记与元数据 |
| `task_runs` | `id`, `video_row_id`, `stage`, `status`, `progress_pct`, `nonoka_task_id`, `started_at`, `finished_at`, `log_path`, `error_detail` | 每次执行记录、断点续跑与错误审计 |
| `app_settings` | `key` (PK), `value_json`, `updated_at` | Nonoka 路径、代理、下载门禁、推送配置、磁盘回收策略（永久保留/体积上限GB/天数）、UI 主题偏好 |

---

## 6. 用户 UI 设计规范（Material Design 3）

前端界面严格遵循 **Google Material Design 3（Material You）** 设计体系，兼顾自动化工具的高信息密度与现代桌面软件的清晰层次。

### 6.1 视觉与主题系统
1. **色彩与动态色阶（MD3 Tonal Palette）**：
   - 默认提供一套沉稳的 **深色 / 浅色自适应主题**（跟随 Windows 系统或手动切换），以低饱和靛蓝 / 暖樱粉为默认 Seed Color 生成完整 MD3 语义色（`primary`、`onPrimary`、`primaryContainer`、`secondaryContainer`、`surface`、`surfaceContainerLow / High / Highest`、`outlineVariant`、`error`）。
   - **VTB 应援色联动**：在 VTB 档案详情页与审片卡片中，依据该 VTB 的应援色动态生成局部 `tonal` 标签与边框高亮，同时自动计算 WCAG AA 对比度保证文字清晰可读。
2. **表面层次与圆角（Elevation & Shape）**：
   - 使用 MD3 **色调表面层级（Surface Tonal Elevation）** 区分区域而非重阴影：底板 `Surface` → 侧边栏 `Surface Container Low` → 卡片 `Surface Container` → 弹窗/悬浮工具栏 `Surface Container High`。
   - 圆角规范：主卡片 `16px`（Medium/Large）、输入框与小组件 `12px`、主按钮/筛选标签/徽章统一全圆角胶囊（`Full / 9999px`）。
3. **字体排版与栅格（Typography & Layout）**：
   - 遵循 MD3 Type Scale：`Headline Small (24px)` 页标题、`Title Medium (16px)` 卡片标题、`Body Medium (14px)` 正文、`Label Medium (12px)` 状态徽章。
   - 中文字体栈：`'Noto Sans SC', 'Microsoft YaHei UI', sans-serif`；时间戳、码率、显存、进度百分比强制 `font-variant-numeric: tabular-nums` 防止数字跳动。
   - 间距严格基于 `4px / 8px` 基准栅格。
4. **图标与动效**：
   - 统一采用 **Material Symbols Rounded**（选中态 `FILL=1`，未选中态 `FILL=0`）。
   - 切换与展开使用 MD3 Empathized Decelerate 曲线（`200ms–300ms`），杜绝生硬跳变。

### 6.2 桌面端整体布局与 6 大核心页面

采用标准 MD3 桌面端骨架：**左侧固定 `Navigation Rail`（宽窗可展开为 `Navigation Drawer`） + 顶部 `Top App Bar`（全局状态胶囊） + 主内容区**。

* **Top App Bar 常驻状态指示器**：
  - **Nonoka 引擎状态 Chip**：绿点「Nonoka 已就绪」/ 黄点「Nonoka 桌面端占用中」/ 红点「未检测到 Nonoka（点击引导）」。
  - **串行队列开关与显存徽章**：显示当前队列状态（空闲 / 运行中 `1/1`）、一键暂停/恢复、当前 GPU 显存占用。

* **6 大页面清单**：

| 页面 | 导航图标 | 核心 MD3 组件与交互 |
| --- | --- | --- |
| **1. 仪表盘 (Dashboard)** | `dashboard` | 顶部 4 张 KPI Tonal 卡片（今日发现 / 处理中 / 待审片 / 已投稿）；中部「当前运行任务大卡」（MD3 水平 Stepper 阶段进度条 + 线性进度条 + 可折叠终端日志区）；底部「待审片快捷队列」。 |
| **2. VTB 档案 (VTubers)** | `groups` | 卡片网格（头像、应援色圆点、监控 Switch、长短视频策略 Chip）；右上角 MD3 `FAB`（`+ 添加 VTB`）；点击卡片滑出右侧 **Side Sheet** 编辑应援色、知识库标签、封面角标样式、投稿模板与声纹样本。 |
| **3. 任务队列 (Queue)** | `playlist_play` | 顶部 `Filter Chips`（全部 / 下载中 / AI处理 / 压制 / 失败）；任务列表行含视频缩略图、状态 Badge、耗时与操作菜单（断点续跑、查看日志 Dialog、打开本地目录、**在 Nonoka 中打开精修**）。 |
| **4. 审片与投稿 (Review)** | `fact_check` | 左右分栏工作台：左侧为「封面加角标实时预览 + 成品视频播放器 + 双语抽样字幕滚动区」；右侧为 MD3 Outlined 表单（中文字幕标题、简介、转载原链接只读核验、B站分区、Tag Chips、发布策略 Segmented Button：`仅自己可见` / `定时发布`）；底部吸底操作栏（打回重压 / 确认投稿）。 |
| **5. 存储与清理 (Storage)** | `hard_drive` | 磁盘占用分段进度条（原片 / 成品 / 字幕归档）；清理策略 Segmented Button（**永久保留** / **自定义体积上限 GB** / **按天数清理**，支持组合）；待回收文件勾选表（带单条防删锁）+ 一键清理确认 Dialog。 |
| **6. 环境与设置 (Settings)** | `settings` | 分区 Card：`Nonoka Sub X` 外部路径探测与健康检查（**未安装时首屏高亮拦截卡片**）；工具链检测（`yt-dlp` / PO Token / `ffmpeg` / `biliup`）；B 站扫码登录 Dialog；YouTube Cookies 粘贴框；代理与推送通知测试按钮；MD3 浅色/深色主题切换。 |

### 6.3 前端技术栈选型
* **框架**：`React 19 + TypeScript + Vite`
* **MD3 组件库**：**MUI v6 + MD3 主题定制（或 `@material/web` + Tailwind CSS MD3 Token）** —— 推荐 **React + Tailwind CSS v4 + 完整 MD3 Design Tokens + Material Symbols Rounded**（或封装轻量 MD3 组件集），打包体积小、动态应援色切换极其丝滑、无重型样式冲突。
* **桌面封装**：
  - **Phase 3 首版**：FastAPI 托管编译后的静态前端 + `pywebview`（Windows 原生 Edge WebView2）+ `pystray` 系统托盘 + Windows 单实例 Mutex。
  - **可选升级**：若后续追求更极致的安装包体积，前端与 FastAPI 后端不动，仅将外层壳切换为 **Tauri v2**。

---

## 7. 项目目录结构规划

```text
auto-yaki/
├─ docs/
│  └─ DEVELOPMENT_PLAN.md          # 本文档
├─ backend/                        # Python 3.12 核心服务 (FastAPI + SQLite)
│  ├─ pyproject.toml
│  └─ app/
│     ├─ main.py                   # FastAPI 入口、生命周期、静态页面托管
│     ├─ config.py                 # 配置加载与路径管理
│     ├─ db/
│     │  ├─ database.py            # SQLite 连接与 WAL 初始化
│     │  └─ models.py              # 表结构与 CRUD
│     ├─ adapters/
│     │  ├─ base.py                # SubtitleEngineAdapter 抽象接口
│     │  ├─ nonoka_detector.py     # 外部 Nonoka Sub X 路径探测与门禁
│     │  └─ nonoka_sidecar.py      # 按需拉起与 HTTP REST 客户端
│     ├─ pipeline/
│     │  ├─ monitor.py             # YouTube RSS / yt-dlp 轮询与去重
│     │  ├─ downloader.py          # yt-dlp 四要素下载封装
│     │  ├─ ass_colorizer.py       # 分轨统计、VTB 应援色 ASS 样式生成
│     │  ├─ voiceprint.py          # WeSpeaker 声纹底库比对 (Phase 4)
│     │  ├─ renderer.py            # FFmpeg 硬压制 (NVENC/x264)
│     │  ├─ metadata.py            # LLM 标题/简介翻译 + Pillow 封面角标
│     │  ├─ uploader.py            # biliup-rs 封装与扫码登录
│     │  ├─ notifier.py            # Telegram / Discord / 微信推送
│     │  └─ cleaner.py             # 过审后 N 天磁盘自动回收
│     ├─ worker/
│     │  ├─ scheduler.py           # APScheduler 定时巡检
│     │  └─ runner.py              # 全局唯一串行任务执行器 (Concurrency=1)
│     └─ api/                      # REST & WebSocket 路由 (vtb / queue / review / system)
├─ frontend/                       # Material Design 3 Web UI (React + TS + Vite)
│  ├─ package.json
│  └─ src/
│     ├─ theme/                    # MD3 Tonal Palette & 动态应援色工具
│     ├─ components/               # MD3 通用组件 (NavigationRail / Cards / Chips / Dialogs)
│     └─ pages/                    # Dashboard / VTubers / Queue / Review / Storage / Settings
├─ desktop/                        # Windows 托盘与 WebView2 封装壳
│  ├─ launcher.py                  # 单实例锁 + 拉起 FastAPI + 系统托盘 + WebView2 窗口
│  └─ build_win.ps1                # PyInstaller 打包脚本 (严格排除 vendor/)
├─ data/                           # 本地运行期数据 (git ignored)
└─ vendor/                         # 仅开发期参考，严禁打入发行包 (git ignored)
   └─ nonoka-sub-x/
```

---

## 8. 分阶段开发里程碑与验收标准

### Phase 0：工程初始化与 Nonoka 外部解耦探测（优先落地）
* **交付物**：
  - 建立 `backend/` 目录、`pyproject.toml`、`.gitignore`（确保 `vendor/` 与 `data/` 不污染仓库）。
  - 实现 `NonokaDetector`（支持自动探测 `%APPDATA%\Nonoka X` 与手动指定路径、`storage.json` 解析、运行时完整性校验、桌面进程互斥检测）。
  - 实现 `NonokaSidecarClient` 握手测试（成功拉起外部 Sidecar → 调用 `GET /v1/capabilities` → 优雅退出）。
* **验收标准**：本机未装 Nonoka 时准确返回 `NOT_INSTALLED` 引导信息；指向已装/本地 Nonoka 目录时可在 5 秒内完成握手并返回可用引擎列表。

### Phase 1：Core Daemon 骨架 + YouTube 监控下载 + `biliup` 投稿封装
* **交付物**：
  - FastAPI 服务 + SQLite 全表初始化 + APScheduler 定时轮询 + 全局串行队列骨架（`Concurrency = 1`）。
  - YouTube 监控去重模块（跳过直播/预告/会员、下播冷却缓冲、长短视频分流）+ `yt-dlp` 下载器（支持代理、Cookies、PO Token 参数与封面/元数据落盘）。
  - `biliup-rs` 封装（强制转载 + `source` 原链 + 私密/定时发布模式）与 Webhook 推送通知。
* **验收标准**：配置 1 个测试频道可自动发现最新公开视频、完成下载去重，并能通过 dry-run / 私密稿件跑通 `biliup` 投稿流程。

### Phase 2：AI 全链路闭环（Sidecar 听译 → 分色 ASS → FFmpeg 压制 → 文案封面）
* **交付物**：
  - 接入 `POST /v1/tasks`（`final-srt` + `diarization` + `projection=document`）与进度事件流转。
  - 实现 `ass_colorizer.py`（主客场自动套用 VTB 应援色/副色并写回 Nonoka 文档 + 导出 `.ass`）。
  - 实现 `renderer.py`（`h264_nvenc` + `libx264` 自动降级硬压制）、`metadata.py`（LLM 翻译标题/简介 + Pillow 封面角标）。
* **验收标准**：输入一条日文 VTB 切片视频，全自动产出带双语彩色硬字幕的 MP4、加角标封面与规范中文标题/简介，且在 RTX 3050 4GB 显卡下无 OOM。

### Phase 3：Material Design 3 桌面 UI 与托盘软件封装
* **交付物**：
  - 完成 React + TS + MD3 全套 6 大核心页面（含浅/深色主题、VTB 应援色动态卡片、实时 WebSocket 日志流、**Nonoka 未安装强引导门禁**、审片工作台与 B 站扫码登录弹窗）。
  - 完成 `desktop/launcher.py`（Windows 单实例互斥 + 系统托盘常驻 + Edge WebView2 窗口）与打包脚本。
* **验收标准**：双击即可作为独立 Windows 软件运行，关闭窗口最小化至托盘继续后台处理；在未安装 Nonoka 的环境打开软件会清晰拦截并展示安装指引。

### Phase 4：进阶能力与长期运维打磨
* **交付物**：
  - 复用 Nonoka 运行时中的 `WeSpeaker ResNet34` 实现多人联动 VTB 声纹底库建库与精准角色配色。
  - 灵活磁盘回收引擎（支持永久保留、自定义体积上限 FIFO 自动回收、保留天数、组合策略及单条锁定防误删）与存储可视化清理页。
  - 崩溃断点续跑、网络异常指数退避重试与开机自启配置。
