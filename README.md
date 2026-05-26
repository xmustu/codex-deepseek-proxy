# Codex DeepSeek Proxy

OpenAI Codex CLI 接入 DeepSeek V4 模型的本地代理服务。

## 背景

[Codex CLI](https://github.com/openai/codex) 是 OpenAI 开源的终端 AI 编程代理，原生使用 OpenAI Responses API 协议与模型通信。DeepSeek 等国产大模型使用的是 OpenAI Chat Completions API 协议，两者在请求格式、流式事件结构上存在差异，无法直接对接。

本项目提供一个轻量的本地 FastAPI 代理，将 Codex 发出的 Responses API 请求转换为 DeepSeek 兼容的 Chat Completions 请求，并将 SSE 流式响应转译回 Responses API 格式，实现 Codex CLI 与 DeepSeek 模型的无缝对接。

## 架构

```
Codex CLI ──(Responses API)──▶ 本地代理 (127.0.0.1:8787) ──(Chat Completions API)──▶ DeepSeek API
           ◀──(SSE 流)─────                            ◀──(SSE 流)──────────────
```

代理负责：

- **请求转换**：Responses API 请求体 → Chat Completions messages 列表
- **Tools 格式适配**：Responses API 平铺格式 → Chat Completions 嵌套格式
- **流式转译**：DeepSeek SSE 事件 → Responses API SSE 事件序列
- **Usage 归一化**：`prompt_tokens` / `completion_tokens` → `input_tokens` / `output_tokens`
- **推理内容过滤**：`deepseek-v4-pro` 的 `reasoning_content` 内部思考不输出给 Codex，仅输出最终回答
- **Function Call 支持**：工具调用场景下的消息格式转换

## 依赖

| 依赖 | 最低版本 | 说明 |
|------|---------|------|
| Node.js | >= 22 | Codex CLI 运行时 |
| Python | >= 3.10 | 代理服务运行时 |
| Codex CLI | >= 0.125.0 | AI 编程代理 |

### Python 依赖

```
fastapi >= 0.115
uvicorn[standard] >= 0.30
httpx >= 0.27
```

## 快速开始

### 1. 安装 Codex CLI

```bash
npm install -g @openai/codex
codex --version  # 确认安装成功
```

### 2. 获取 DeepSeek API Key

访问 [DeepSeek 开放平台](https://platform.deepseek.com/)，注册并创建 API Key。

### 3. 克隆项目 & 安装依赖

```bash
git clone <this-repo> ~/codex-deepseek-proxy
cd ~/codex-deepseek-proxy
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 4. 配置 API Key

编辑 `~/.codex/auto.json`，填入你的 DeepSeek API Key：

```json
{
  "DEEPSEEK_API_KEY": "sk-xxxxxxxxxxxxx",
  "auth_mode": "local"
}
```

### 5. 启动

```bash
# 一键启动（自动拉起代理 + Codex）
~/.codex/scripts/codex-with-auto-json.sh

# 或者分步启动

# 终端 1：启动代理
export DEEPSEEK_API_KEY="sk-xxx"
~/codex-deepseek-proxy/run.sh

# 终端 2：验证代理
curl http://127.0.0.1:8787/health
# {"status":"ok","model":"deepseek-v4-pro","has_key":true}

# 终端 2：启动 Codex
codex
```

## 配置说明

### `~/.codex/config.toml`

```toml
model = "gpt-5.4"                       # Codex 认识的模型名（用于获取元数据）
model_provider = "deepseek_proxy"       # 指向下方自定义 provider
model_reasoning_effort = "medium"

[model_providers.deepseek_proxy]
name = "DeepSeek Local Proxy"
base_url = "http://127.0.0.1:8787/v1"
wire_api = "responses"                  # 使用 Responses API 协议与代理通信
requires_openai_auth = false           # 不要求 OpenAI 认证
```

`model = "gpt-5.4"` 仅用于满足 Codex CLI 的模型元数据查询，实际调用的模型由代理中的 `DEEPSEEK_MODEL` 环境变量决定（默认 `deepseek-v4-pro`）。

### 切换模型

```bash
# 使用 deepseek-v4-flash
export DEEPSEEK_MODEL="deepseek-v4-flash"
~/codex-deepseek-proxy/run.sh

# 使用 deepseek-chat（V3）
export DEEPSEEK_MODEL="deepseek-chat"
~/codex-deepseek-proxy/run.sh
```

### `~/.codex/auto.json`

存放 API Key，由 `codex-with-auto-json.sh` 启动脚本自动加载。

## 目录结构

```
~/codex-deepseek-proxy/          # 代理服务
├── app.py                       # FastAPI 代理主程序
├── requirements.txt             # Python 依赖
├── run.sh                       # 手动启动脚本
├── README.md
└── .venv/                       # Python 虚拟环境

~/.codex/
├── config.toml                  # Codex 主配置
├── auto.json                    # API Key（不提交至版本控制）
├── instructions.md              # 用户级 AI 指令（可选）
└── scripts/
    └── codex-with-auto-json.sh  # 一键启动脚本
```

## 原理

本方案参考了 [Codex CLI 接入国产大模型实战教程](https://blog.csdn.net/qq_43673084/article/details/160631840)，并将上游模型从智谱 GLM 替换为 DeepSeek V4 Pro 系列模型。核心思路：协议适配 + 流式转译 + 字段归一化，可扩展至任何兼容 Chat Completions API 的模型服务。

## License

Apache-2.0
