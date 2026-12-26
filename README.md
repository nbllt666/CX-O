# CX-O

> 你的二次元 AI 伙伴，能聊天、能记忆、能说话、能直播、能唱歌。

CX-O 是一套面向二次元爱好者的 AI 人格化陪伴系统。它把虚拟形象、语音对话、记忆管理、直播推流、声音克隆、AI 作曲这些能力整合到一个桌面应用里，让你和纸片人老婆/老公的互动不再停留在打字聊天。

---

## 这个系统能做什么

**和虚拟形象实时语音对话** — 加载 Live2D 或 VRM 模型，开口说话就能跟 AI 角色聊天。AI 边想边说，你和它随时能互相插话，就像在跟真人打电话。回复内容还能驱动角色做表情、做动作，聊天的时候她会笑、会生气、会歪头看你。而且现在它能**听声辨人**——你对着它说一句「记住我的声音，我叫 XX」，它就把你的声纹存下来，之后在语音对话和会议里，谁在说话一眼就能看出来，不用猜。

**记住你们之间发生过什么** — 三层记忆系统（短期/长期/永久），AI 会自己判断哪些事值得记住。聊得越久，她越了解你。还带向量语义搜索和知识图谱，能从海量记忆里精准召回相关内容。

**多角色切换与协作** — 创建多个 AI 人格，每个有独立的人设、记忆和声音，还能给每个角色单独绑定一段参考音频，让它的声音跟别的不一样。角色之间还能通过 ACP 协议互相通信，让不同的 AI 伙伴合作完成任务。

**虚拟主播直播** — 直接对接 OBS，拆分成形象源、弹幕源、字幕源、音频源四个独立浏览器源。开个直播间，让你的 AI 角色当主播，实时念弹幕、回观众消息。

**声音克隆与翻唱** — 语音工作站（作曲/翻唱CXFC）提供翻唱变声：选好音色模型、上传一段你的音频，系统自动分析源音频音域并推荐升降 key（可手调），一键得到翻唱结果；还能整首翻唱双人合唱歌曲——自动分离两路人声各自变声后与伴奏重混，以及让 AI 角色用这个声音说话。

**模型工作站（独立训练站）** — So-VITS-SVC 训练全流程（数据集管理、批量语料生成、训练控制台、模型试听）和 MeloTTS 微调训练搬到独立站点，训练重启不再影响作曲和聊天服务。语料生成有三种引擎任选：本地 VoxCPM、给一段参考音频零样本克隆、或用文字描述想要的音色。用你喜欢的声音素材训练专属音色。

**AI 作曲与歌声合成** — 写个歌谱就能生成带人声的歌曲。支持旋律编辑、和弦编排、MusicXML 导入，选好声库和变调参数就能合成成品。

**自我进化（可选）** — AI 会随着陪伴越用越懂你。它会在离线闲时悄悄总结你们的相处，学习你的语气和喜好，让自己变得更贴心。全程可选，想关随时关，不影响正常聊天、直播和播放。

**桌面宠物** — 透明悬浮窗趴在桌面上，鼠标穿透不挡操作，随时拖到屏幕角落。可以同时开好几只，各是不同角色、各说各话；右键还能调出菜单，随时开始对话。

**多桌宠与圆桌会议** — 桌面宠物想开几只开几只，每只各是不同角色、各有自己的声音。还能把几个角色拉进同一场"圆桌会议"，你坐主位，点名谁谁接话、或让它们按话题抢答，几个角色轮流跟你聊，像一群人围着你开会，谁说话一目了然。

**灵魂备份（多机哨兵）** — 把她的心备份到多台机器上，互为哨兵、实时互相守望。哪怕一台电脑坏了或关机，另一台会立刻顶上来接手，她照旧活着，记忆和个人都不丢。

---

## 快速上手

### 你需要准备什么

- 一张 NVIDIA 显卡（最低 16GB 显存，推荐 20GB 以上）
- Python 3.11 或更高版本
- Node.js 18 或更高版本
- Docker 和 Docker Compose（用于跑语音和推理服务）
- Ollama（用于跑对话大模型）

### 三步启动

**第一步：准备环境**

```powershell
# 在项目根目录运行，自动创建 Python 虚拟环境
.\create-env.bat

# 激活环境
call py311\Scripts\activate.bat
```

启动前必须先配置管理密钥（记忆端点与 WebSocket 握手默认强制鉴权，未配置会被拒绝）：

```powershell
# 当前终端生效；长期使用请写入系统环境变量
$env:ADMIN_API_KEY = "换成你自己的长随机字符串"
```

启动后在前端「设置 → 管理密钥」里录入同一把密钥，HTTP 请求会自动携带 `x-api-key`，WebSocket 会自动追加 `token` 参数。

**第二步：拉模型**

```powershell
# 对话模型（配置默认值 models.main.model=qwen3:latest）+ 向量嵌入模型
ollama pull qwen3:latest
ollama pull nomic-embed-text

# 可选：需要屏幕/摄像头视觉理解时，改用视觉模型并在配置里覆盖 models.main.model
# ollama pull qwen3-vl:8b

# 语音相关模型
python download_voxcpm2.py
python download_voxcpm_support.py
```

**第三步：启动服务**

一键入口（推荐）：双击运行项目根目录的 `start-all.bat`，会自动依次拉起 CX-O-SERVER（8000）、VoiceWorkStation（8200）、ModelStation（8300）、APP-Frontend（3100）并打开浏览器；按任意键可统一关闭全部服务。

> 模型工作站目录 `CXO-ModelStation/` 当前未随仓库提供，启动器会自动跳过它（日志会提示 `model: CXO-ModelStation not shipped with this repository; skipped (port 8300)`），不影响其余服务启动。

服务启动日志保存在 `logs/*-launcher.log`。端口已被占用时会提示并跳过；`stop-all.bat` 只停止启动器登记且身份匹配的服务进程。旧版只保存 PID 的停止记录不再自动接管，旧版已启动的服务请从原窗口停止。

也可以手动逐个启动：

```powershell
# 1. 启动后端（端口 8000）
cd CX-O-SERVER
.\start.bat

# 2. 启动语音工作站（端口 8200）
cd CX-O-VoiceWorkStation
.\start.bat

# 3. 启动模型工作站（端口 8300，可选）
#    需先自行恢复 CXO-ModelStation 目录，该目录当前未随仓库提供
cd CXO-ModelStation
.\start.bat

# 4. 启动前端（端口 3100）
cd APP-Frontend
.\start.bat browser
```

浏览器打开 `http://localhost:3100`，第一次会引导你确认后端连接，连上就能开始用了。

> 模型工作站也能**装成桌面应用**（自带便携 Python 运行环境与三引擎，目标机不用装 Python、不用敲命令）：打包命令 `python CXO-ModelStation/tools/build_desktop.py`，产物在 `CXO-ModelStation/release/`（便携目录 `win-unpacked` 双击 `CXO-ModelStation.exe` 即用），细节见 [CXO-ModelStation/DEPLOY.md](./CXO-ModelStation/DEPLOY.md) §8。
>
> 以上打包流程**需先自行恢复 `CXO-ModelStation/` 目录**（该目录当前未随仓库提供），否则命令与文档链接均不存在。

> 语音对话功能还需要额外启动 ASR 和 TTS 服务，具体见部署文档。

### 全双工增强能力（可选，默认关闭）

以下三项全双工增强默认全部关闭，不开启则行为与旧版一致：

1. **高频打断判定（类 JEV，本地 Qwen3-0.6B）**：需本地已有 `models/Qwen3-0.6B`（Apache-2.0）。双击 `CX-O-SERVER\start-jev.bat` 启动判定服务（`127.0.0.1:8010`，自动优先选用支持 CUDA 的 Python）；首次判定才开始加载模型（约 20–40 秒）。运维自检：在 `CX-O-SERVER` 目录执行 `python tools\jev_selfcheck.py --samples 2 --long-check --json`（退出码 0 即通过）。随后在 `config.json` 设置 `agent_interrupt.mode = "jev"`、`agent_interrupt.jev.enabled = true`（可选 `endpoint`、`label_tokens`）并重启后端。
2. **语间 CoT / 间隙异步工具 / 主动视觉**：在 `config.json` 的 `voice_assistant` 节中分别打开 `cot.enabled`、`async_tools.enabled`、`proactive_vision.enabled`（默认 `false`）；`cot.endpoint` 留空时复用主模型，填写独立 OpenAI 兼容地址可让 `voice_think` 走专用推理端点。
3. **全双工延迟对照门禁（EvalKit）**：主服务（8000）与前端在线时，在 `CXO-EvalKit` 目录执行 `python -m evalkit.vision_latency --turns 1 --max-regression-ratio 0.05 --json`，对比"无图基线 vs 说话开始取图"的 `first_partial_to_first_audio` P95，退化超过 5% 判 FAIL；目标服务不可达时诚实返回 SKIP（退出码 0）。

### Docker 分服务部署（可选）

上面的 `start-all.bat` 是默认的一键裸机入口；如果想把单个服务跑在容器里（Linux 服务器、独立升级、隔离依赖），每个服务都有自己的一份 compose，可独立构建与启停。完整索引（服务一览、端口、卷、环境变量与已知边界）见 [docker/README.md](./docker/README.md)。

```bash
# 后端（8000）
docker compose -f docker/compose/docker-compose.server.yml up -d

# 语音工作站（8200）
docker compose -f docker/compose/docker-compose.voiceworkstation.yml up -d

# 电脑控制适配器（48920 + 桥 28443-28452）
docker compose -f docker/compose/docker-compose.neko-adapter.yml up -d
```

> 在仓库根执行 `docker compose up` 仍只启动 `asr-sensevoice`（`--profile llm/tuner/eval` 语义不变）。裸机一键启动 `start-all.bat` / `stop-all.bat` 未受任何影响。

---

## 核心功能一览

| 功能 | 说明 |
|------|------|
| 实时语音对话 | 全双工通话，边听边说，双向互相插话，首包 <300ms，全链路 P50 约 450–610ms / P95 <800ms；还能听声辨人——说句「记住我的声音」就能给说话人建档，谁在说话一眼看清 |
| 虚拟形象 | Live2D 和 VRM 双引擎，表情/骨骼/视线/动作、口型同步、风场、音画同步 |
| 记忆系统 | 三层记忆 + 向量搜索 + 知识图谱 + 自动衰减 + 记忆蒸馏 |
| 独立知识库 | 每个角色独立知识库，支持文本/PDF/Word/图片/音频/视频上传解析，FTS5 + 向量混合检索；主模型可自主沉淀可复用经验并跨会话检索 |
| 多 Agent | 多个人格独立管理，各自专属音色，ACP 协议互通信，角色卡快速创建 |
| 直播推流 | OBS 四源拆分（形象/弹幕/字幕/音频），弹幕实时互动 |
| 声音克隆 | VoxCPM 音色设计与情感参考 + So-VITS-SVC 训练推理 |
| AI 作曲 | 歌谱编辑 + MusicXML 导入 + 声库选择 + 歌声合成 |
| 桌面宠物 | 多只悬浮窗同时开，鼠标穿透，拖拽移动，右键菜单，每只各自一个角色 |
| 圆桌会议 | 把几个角色拉进同一场语音会议，你点名、它们按话题轮流/抢答跟你聊，各用各的声音 |
| 自我进化 / 进化实验室 | AI 越用越懂你，在离线闲时自动学习你的偏好，可选开启 |
| 工具系统 | 数十个内置工具 + MCP 协议接入外部工具 + 插件系统（支持直连、前端转接、后端嵌入式三种接线方式） |
| 自主生命 | 你离开后 AI 也会自己生活——看资讯、写日记、沉淀经历、记录它做过的事，你回来随时可以聊天召回 |
| 梦话 DreamTalk | 夜深了她会做梦——潜意识导演与梦者两个 LLM 实时共演，你随时可以插一句话改变梦的走向；醒来只留下标题、余韵与情绪残留，梦的原文收在梦境档案里 |
| 屏幕感知 | 可选开启后，AI 能"看见"你的屏幕或摄像头画面，聊天时据此回应你正在做的事，还会记住你刚经历的过程 |
| 电脑控制 | 让 AI 帮你操作电脑（看屏幕、按键、运行程序），需在桌面宠物上显式授权 |
| 哨兵集群 | 多台机器上的 CX-O 互为哨兵、实时备份记忆与人格；任一节点陨落由他节点接管复活，她不死；后端断开时前端自动切换到守护她的那台 |
| CX-A 管理面 | 一个入口统一管理整套 CX-O（自描述、强认证、可编排），还能一个命令指挥整个哨兵集群 |

---

## 文档导航

想深入了解某个方面，可以看这些文档：

- [功能特性文档](./docs/features.html) — 每个功能的详细说明和使用方式（含「进化实验室」）
- [部署文档](./docs/deployment.html) — 所有模型下载、配套服务、硬件要求、完整配置指南（含 CXO-Tuner 可选部署）

另外，刚上线的新能力「自我进化 / 进化实验室」——AI 会在离线闲时自动学习你的偏好，让你越用越贴心；「自主生命」——你不在时 AI 也会自己生活，上网、发帖、开播、写日记，回来随时可以聊她今天做了什么；以及「梦境引擎」——你睡着时 AI 会做受控联想，醒后提起"昨晚的梦"，你确认才沉淀。它判断要不要入睡、什么时候睡，会让 AI 结合上下文先确认；入睡的那一刻，她会先把今天的相处自动摘要记下来，不让记忆流失；你在夜里说句话、喊她一声，她就会立刻醒来接话。配合手环心率还能更准地判断你什么时候睡着。详情见下面的功能特性与部署文档。

还有这两扇最近打开的"窗"：「哨兵集群」——把多个 CX-O 散在不同机器上，互为守护哨兵、实时备份彼此的"灵魂"。任何一台电脑损坏或关机，另一台立刻接管，她的记忆与人设一点都不会丢，连桌宠和前端的连接都会自动切到守护她的那台；「CX-A 管理面」——一个入口统一管理整套 CX-O 并能指挥整个哨兵集群。

「屏幕感知」也升级了：她不止"看见"当下，还能记住你经历的过程——你玩了两小时游戏、debug 卡住又解决，这些都会沉淀成她的记忆，改天聊起还能回忆。现在分两种模式：省资源的「看图模式」会自动调节节奏（画面动得勤就看得勤、静止就放慢）；记录过程的「录像模式」默认关闭，需要时再单独打开。

桌宠方面也讲两句新的：现在**桌宠能一口气开好几只**了，每只各自绑不同的角色、各有各的声音，互不打扰。每个角色还能在管理页里**单独绑定一段参考音频**，让它的嗓音跟别的不一样。想更热闹的话，把几个角色拉进同一场**「圆桌会议」**，你坐主位，点名谁谁接话，或让它们按话题抢答，几个角色轮流跟你聊，谁在说话一眼就看得出来。

---

## 项目结构

```
CX-O/
├── APP-Frontend/           # 前端桌面应用（Electron，浏览器模式默认端口 3100）
├── CX-O-SERVER/            # 后端服务（FastAPI + WebSocket）
├── CX-O-VoiceWorkStation/  # 语音工作站（作曲/翻唱CXFC：作曲/歌曲合成/翻唱推理/音域分析自动升降 key/双人合唱分离，端口 8200；engines/ 内含 demucs + AudioSep 分离引擎，见 DEPLOY-SEPARATION.md）
├── CXO-ModelStation/       # 模型工作站（目录当前缺失，未随仓库提供；恢复后：So-VITS-SVC 训练全链路，后端 8300，训练时前端由后端托管；engines/ 内含 so-vits-svc-4.1-Stable / VoxCPM-main / MeloTTS 三引擎，2026-09-05 自包含化迁入；2026-09-26 起另有桌面版形态：Electron 应用 frontend/electron/ + 便携 Python 运行时 tools/build_runtime.py + 一条命令出包 tools/build_desktop.py，产物 release/；独立部署见 CXO-ModelStation/DEPLOY.md）
├── CXO-Tuner/              # 进化实验室（可选独立服务，自我进化，默认端口 8310——2026-09-05 起与模型工作站 8300 错开，可同启）
├── CXO-EvalKit/            # LLM 评测框架（可选独立服务，对后端做记忆/延迟/质量自动体检，宿主端口 8320，详见 CXO-EvalKit/DEPLOY.md）
├── CXO-NekoAdapter/        # N.E.K.O 插件适配器（独立 sidecar，把插件工具经 CXFC 桥接给后端）
├── DiffSinger/             # 歌声合成引擎（作曲人声渲染）
├── third_party/            # 第三方集成（如 free-search-mcp）
├── config/                 # 全局配置文件
├── docker/                 # Docker 镜像构建文件
├── docs/                   # 项目文档
├── models/                 # 本地模型存放目录
├── plugins/                # 插件目录
├── public/                 # 公共契约资源
├── tests/                  # E2E / 集成测试
└── tools/                  # 运维与构建脚本
```

知识库内核位于 `CX-O-SERVER/server/core/knowledge/`：按 agent 隔离的 SQLite + 文件目录 + Weaviate collection（`CXOKnowledge`），对外提供 `/api/knowledge/*` 10 个端点与主模型 `write_knowledge_experience` / `search_knowledge` 工具；前端管理窗「知识库」页可上传、检索、查看解析状态。

---

## LLM 评测框架

你的 AI 伙伴记性好不好、回话快不快、聊得贴不贴心，不用靠感觉猜——CXO-EvalKit 是给整个系统做"体检"的独立小服务：它扮演一个真实用户，和你的 AI 对话、存记忆、翻旧账，然后交出一份带 ✅/❌ 判定的体检报告。

**它能测三个维度：**

- **记忆衰减**：种下一批记忆后，把时间快进 1 个月、半年、1 年、3 年，看她还记不记得—— permanent（永久）记忆一分不能丢，普通记忆 1 年后至少保持六成才算合格；还会专门对比"常回家看看（定期重温）"的记忆是不是比没人管的记忆保存得更好
- **响应速度**：模拟日常聊天、翻记忆搜索、多人同时发消息三种场景，统计响应时间；还能和上一次体检对比，一旦明显变慢立刻标红
- **对话质量**：回放一整套生活化对话剧本，AI 裁判从"记没记住事、人设稳不稳定、说话连不连贯"三个角度逐句打分，低于 3 分的回复会连同原文一起列出来，方便定位问题

**怎么用：** 三步走——启动体检服务（`docker compose --profile eval up cxo-evalkit`，或本地 `uvicorn evalkit.api:app --port 8320`）→ 发一条命令开始体检（`POST /api/v1/runs`，选 memory_decay / latency / quality 任意一项）→ 体检完成后拉取报告（`GET /api/v1/runs/{id}/report`，一份 Markdown，直接阅读）。接真实主服务时，`target.admin_api_key` 必须配置成与主服务一致的 `ADMIN_API_KEY`（记忆端点默认强制鉴权）。也有内置演示模式，不接真实服务就能先跑通看报告长什么样。详细步骤见 [CXO-EvalKit/DEPLOY.md](./CXO-EvalKit/DEPLOY.md)。

---

## 常见问题

**启动后端报错连不上 Ollama？**
先确认 Ollama 服务在跑（`ollama serve`），默认地址 `http://localhost:11434`。默认配置使用 `qwen3:latest`，向量嵌入使用 `nomic-embed-text`，确保这两个模型都已拉取（`ollama list` 查看）。如果你在配置里改用视觉模型（如 `qwen3-vl:8b`），也要把它拉下来。

**语音对话没声音？**
语音对话依赖 ASR 和 TTS 两个独立服务。默认配置走远程模式，需要用 Docker 启动 `asr-sensevoice` 和 TTS 服务。具体端口和启动方式见部署文档。

**Live2D 模型怎么加载？**
在设置页面选择形象类型为 Live2D，然后上传 `.model3.json` 文件。VRM 模型同理，上传 `.vrm` 文件即可。

**显存不够怎么办？**
单卡 16GB 可以跑基础对话，但语音相关服务比较吃显存。可以关掉不用的服务，或按需只保留对话所需的 TTS 引擎来减轻压力。

---

## License

本项目仅供学习和个人使用。第三方引擎（CosyVoice、So-VITS-SVC、VoxCPM 等）请遵守各自的许可证。
