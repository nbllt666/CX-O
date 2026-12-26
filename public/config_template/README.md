# public/config_template/ — 配置契约（JSON Schema）

> 配置契约层，rules-3 §三定义。所有配置文件结构以 JSON Schema 定义，包含参数取值范围与默认值。禁止业务代码硬编码配置参数。

## 当前状态：机器生成（4 份）+ 种子（无）

`unified_config` / `settings_json` / `default_yaml` 三份已由 `UnifiedConfig.model_json_schema()` 机器生成（`_seedStage: false`，`properties` 完整，`@version 2.0.0`，见 CHANGELOG 1.22.0）——**后续字段变更必须先改 `server/config.py` 再重新生成，禁止手改 properties**。`env.schema.json` **2.0.0** 亦转为机器生成：由 `c:/CX-O/.env.example` 的 `KEY=VALUE` 逐键解析（python-dotenv 风格），`properties` 39 项、`required: ["ADMIN_API_KEY"]`、`_seedStage: false`——**后续变更必须先改 `.env.example` 再重新生成，禁止手改 properties**。

## Schema 清单与源真理

| Schema 文件 | 源真理（真实配置源） | 优先级 |
|-------------|---------------------|--------|
| `unified_config.schema.json` | `c:/CX-O/CX-O-SERVER/server/config.py` UnifiedConfig（机器生成：35 顶层节 + 81 `$defs`） | P0 |
| `default_yaml.schema.json` | `server/config.py` UnifiedConfig 顶层节视图（原 `config/default.yaml` 已并入；机器生成） | P0 |
| `settings_json.schema.json` | `c:/CX-O/CX-O-SERVER/config/settings.json`（`services` + `tts` 子集，机器生成） | P1 |
| `env.schema.json` | `c:/CX-O/.env.example`（LLM 推理服务 + ASR + Tuner + CX-O-SERVER 连接 + 图库/嵌入 + 管理密钥等变量组，机器生成）；`c:/CX-O/config/env.py` 的 CXHMS_ 前缀别名未纳入（见 `_todo`） | P1 |
| `computer_control_config.schema.json` | 电脑控制插件配置契约（spec `add-computer-control-cxfc` 冻结决策；APP-Frontend Electron 本地配置，含授权/令牌/TLS/run_command 护栏/自启动/管理员权限） | P1 |
| `qwen3_tts_config.schema.json` | 统一 Qwen3 TTS 配置契约（spec `cosyvoice2-primary-qwen3tts-base-fallback` 冻结决策 + s0601 契约变更 v1.5.0；runtime vllm 首选，无 refs→VoiceDesign(voicedesign)/带 refs→CosyVoice3(cosyvoice)/降级→Qwen3-TTS Base(qwen3_base)，含默认值/范围/auto_fill；旧引擎配置映射 LEGACY_ENGINE_REMOVED） | P0 |
| `firewall_v3.schema.json` | 弹幕防火墙 v3 配置契约（spec `harden-danmaku-firewall-honeybadger` Task 7A；源真理 `c:/CX-O/CX-O-SERVER/server/services/firewall_v3.py` `_default_config()` + `normalize_v3_config()`，`interrupt`/`bite`/`canary`/`suspect` 四段默认值与钳制区间逐键一致；落点 `config/settings.json#services.firewall_v3`） | P0 |

## 配置契约强制要求（rules-3 §三）

- **默认值**：配置契约必须包含默认值
- **自动填充**：配置加载时自动补充缺失字段（auto_fill）
- **禁止硬编码**：禁止业务代码硬编码配置参数
- **配置入口**：默认 `config/config.json`，支持 `AC_CONFIG_PATH` 覆盖（Pipeline 约定）；CX-O 后端使用 `server/config.py` 的 `get_settings()`/`get_config()`/`reload_config()`

## CX-O 配置体系现状

CX-O 存在多套配置体系，s0201 阶段需统一对齐：
1. **Pydantic UnifiedConfig**（`server/config.py`）：后端运行时配置，30+ BaseModel，最终汇聚为 `UnifiedConfig`
2. **YAML 配置**（`config/*.yaml`）：default/firewall/firewall_v3/vad/danmaku/hidden_prompt
3. **JSON 配置**（`config/settings.json`）：服务运行时设置
4. **环境变量**（`.env.example` + `config/env.py`）：CXHMS_ 前缀 + LLM 推理服务/CX-O-SERVER 连接变量（F5-TTS/Orpheus 组已随 spec unify-qwen3-tts-migration Task 7 移除）
5. **config/validation.py**：ConfigValidator 含 REQUIRED_FIELDS + VALID_VALUES 枚举集

## 契约可验证性（rules-3 §五）

- **测试套件**：未闭合，待 s0201 生成完整 Schema 后补配置契约默认值填充用例
- **合规 rubric**：未闭合，待 s0201 生成后补默认值覆盖判据
- **auto_fill 校验**：待 s0201 补配置加载自动补充缺失字段测试
