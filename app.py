#!/usr/bin/env python3
"""
Codex CLI → DeepSeek 本地代理服务

将 Codex 发出的 OpenAI Responses API 请求转换为 DeepSeek Chat Completions API 格式，
并将 DeepSeek 的 SSE 响应流转译回 Responses API 格式。
"""

import json
import os
import time
import uuid
import logging
from typing import Optional

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("deepseek-proxy")

# ---- 配置 ----
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro")
THROTTLE_INTERVAL = float(os.getenv("PROXY_THROTTLE_S", "0.05"))

# 工具调用注册表：记录 function_call 的元数据，供后续 function_call_output 使用
_CALL_REGISTRY: dict[str, dict] = {}

app = FastAPI(title="codex-deepseek-proxy")


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def _flatten_text(content) -> str:
    """将 OpenAI Responses API 的多段 content 展开为纯文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                t = block.get("type", "")
                if t == "input_text":
                    parts.append(block.get("text", ""))
                elif t == "output_text":
                    parts.append(block.get("text", ""))
                elif t == "text":
                    parts.append(block.get("text", ""))
        if not parts:
            parts.append(str(content))
        return "\n".join(parts)
    return str(content)


def _extract_tool_defs(tools: list) -> list[dict]:
    """提取并标准化 tools 定义。"""
    result = []
    for tool in tools or []:
        if "function" in tool:
            fn = tool["function"]
            result.append({
                "type": "function",
                "function": {
                    "name": fn.get("name", ""),
                    "description": fn.get("description", ""),
                    "parameters": fn.get("parameters", {}),
                },
            })
        elif tool.get("type") == "function":
            # Responses API 平铺格式 → Chat Completions 嵌套格式
            result.append({
                "type": "function",
                "function": {
                    "name": tool.get("name", ""),
                    "description": tool.get("description", ""),
                    "parameters": tool.get("parameters", {}),
                },
            })
    return result


def to_chat_messages(input_field, instructions: Optional[str] = None) -> list[dict]:
    """将 Responses API 的 input 字段转换为 Chat Completions 的 messages 列表。"""
    messages: list[dict] = []

    if instructions:
        messages.append({"role": "system", "content": instructions})

    if isinstance(input_field, str):
        messages.append({"role": "user", "content": input_field})
        return messages

    if isinstance(input_field, list):
        for item in input_field:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")

            if item_type == "message":
                role = item.get("role", "user")
                if role == "developer":
                    role = "system"
                content = item.get("content", "")
                if isinstance(content, list):
                    text_parts = []
                    image_parts = []
                    for part in content:
                        if part.get("type") == "input_text":
                            text_parts.append(part.get("text", ""))
                        elif part.get("type") == "input_image":
                            image_parts.append({
                                "type": "image_url",
                                "image_url": {
                                    "url": part.get("image_url", ""),
                                    "detail": part.get("detail", "auto"),
                                },
                            })
                    if image_parts and text_parts:
                        msg_content = [{"type": "text", "text": "\n".join(text_parts)}] + image_parts
                        messages.append({"role": role, "content": msg_content})
                    elif image_parts:
                        messages.append({"role": role, "content": image_parts})
                    else:
                        messages.append({"role": role, "content": "\n".join(text_parts)})
                else:
                    messages.append({"role": role, "content": _flatten_text(content)})

            elif item_type == "function_call":
                call_id = item.get("call_id", item.get("id", ""))
                fn_name = item.get("name", "")
                fn_args = item.get("arguments", "{}")
                if isinstance(fn_args, dict):
                    fn_args = json.dumps(fn_args, ensure_ascii=False)
                _CALL_REGISTRY[call_id] = {"name": fn_name, "arguments": fn_args}
                messages.append({
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": call_id,
                        "type": "function",
                        "function": {"name": fn_name, "arguments": fn_args},
                    }],
                })

            elif item_type == "function_call_output":
                call_id = item.get("call_id", "")
                output = item.get("output", "")
                call_meta = _CALL_REGISTRY.get(call_id)
                if call_meta and call_id:
                    existing_tc = any(
                        m.get("role") == "assistant" and m.get("tool_calls")
                        and any(tc.get("id") == call_id for tc in m.get("tool_calls", []))
                        for m in messages
                    )
                    if not existing_tc:
                        messages.append({
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [{
                                "id": call_id,
                                "type": "function",
                                "function": {
                                    "name": call_meta.get("name", ""),
                                    "arguments": call_meta.get("arguments", "{}"),
                                },
                            }],
                        })
                messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": str(output) if output else "",
                })

            elif item_type == "reasoning":
                reasoning_text = _flatten_text(item.get("summary", ""))
                if reasoning_text:
                    messages.append({"role": "assistant", "content": reasoning_text})

    return messages


def _normalize_usage_for_responses(usage: dict) -> dict:
    """将 DeepSeek 返回的 usage 字段归一化为 Responses API 格式。"""
    if not isinstance(usage, dict):
        usage = {}
    out = dict(usage)
    inp = out.get("input_tokens") or out.get("prompt_tokens")
    outp = out.get("output_tokens") or out.get("completion_tokens")
    inp_i = int(inp) if inp is not None else 0
    outp_i = int(outp) if outp is not None else 0
    tot = out.get("total_tokens")
    tot_i = int(tot) if tot is not None else inp_i + outp_i
    out["input_tokens"] = inp_i
    out["output_tokens"] = outp_i
    out["total_tokens"] = tot_i
    return out


def _build_response_object(resp_id: str, model: str, status: str, usage: dict, text: str) -> dict:
    return {
        "id": resp_id,
        "object": "response",
        "model": model,
        "status": status,
        "output": [{
            "id": f"msg_{resp_id}",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text}],
        }],
        "usage": _normalize_usage_for_responses(usage),
    }


# ---------------------------------------------------------------------------
# API 端点
# ---------------------------------------------------------------------------

@app.get("/health")
async def health():
    return {
        "status": "ok",
        "model": DEEPSEEK_MODEL,
        "has_key": bool(DEEPSEEK_API_KEY.strip()),
        "base_url": DEEPSEEK_BASE_URL,
    }


@app.post("/v1/responses")
async def responses_api(request: Request):
    """Codex Responses API → DeepSeek Chat Completions API"""
    body = await request.json()
    logger.info("Received request: model=%s stream=%s", body.get("model"), body.get("stream", True))

    instructions = body.get("instructions", "")
    input_field = body.get("input", "")
    stream = body.get("stream", True)
    tools = body.get("tools", [])
    max_tokens = body.get("max_output_tokens")
    temperature = body.get("temperature")

    messages = to_chat_messages(input_field, instructions)
    tool_defs = _extract_tool_defs(tools)

    # 从 Reasoning 中获取 effort 配置
    reasoning = body.get("reasoning", {}) or {}
    reasoning_effort = reasoning.get("effort", "")

    upstream_payload = {
        "model": DEEPSEEK_MODEL,
        "messages": messages,
        "stream": True,
    }

    if tool_defs:
        upstream_payload["tools"] = tool_defs

    if max_tokens is not None:
        upstream_payload["max_tokens"] = int(max_tokens)

    if temperature is not None:
        upstream_payload["temperature"] = float(temperature)

    # DeepSeek 不支持 reasoning_effort 参数，但保留以备将来
    if reasoning_effort:
        upstream_payload["reasoning_effort"] = reasoning_effort

    logger.info("→ DeepSeek request: model=%s messages=%d tools=%d",
                DEEPSEEK_MODEL, len(messages), len(tool_defs))
    logger.debug("→ Payload keys: %s", list(upstream_payload.keys()))
    # 记录首条消息预览用于调试
    if messages:
        first_msg = messages[0]
        logger.info("→ First message role=%s content_preview=%.100s", first_msg.get("role"), str(first_msg.get("content", "")))

    headers = {
        "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
    }

    # ------------------------------------------------------------------
    # 非流式
    # ------------------------------------------------------------------
    if not stream:
        async with httpx.AsyncClient(timeout=300) as client:
            resp = await client.post(
                f"{DEEPSEEK_BASE_URL}/chat/completions",
                json=upstream_payload,
                headers=headers,
            )
            data = resp.json()
            choice = (data.get("choices") or [{}])[0]
            content = choice.get("message", {}).get("content", "")
            usage = data.get("usage", {})
            resp_id = data.get("id", f"resp_{uuid.uuid4().hex[:16]}")

        response_obj = _build_response_object(resp_id, DEEPSEEK_MODEL, "completed", usage, content)
        return response_obj

    # ------------------------------------------------------------------
    # 流式 (SSE)
    # ------------------------------------------------------------------
    resp_id = f"resp_{uuid.uuid4().hex[:16]}"
    msg_id = f"msg_{resp_id}"
    item_id = f"item_{resp_id}"

    async def event_stream():
        collected_text = ""
        collected_reasoning = ""
        final_usage: dict = {}

        try:
            # 1. response.created
            yield _sse({"type": "response.created", "response": _build_response_object(resp_id, DEEPSEEK_MODEL, "in_progress", {}, "")})
            # 2. response.in_progress
            yield _sse({"type": "response.in_progress", "response": {"id": resp_id, "object": "response", "status": "in_progress"}})
            # 3. response.output_item.added
            yield _sse({"type": "response.output_item.added", "output_index": 0, "item": {"id": item_id, "type": "message", "role": "assistant", "status": "in_progress", "content": []}})
            # 4. response.content_part.added
            yield _sse({"type": "response.content_part.added", "item_id": item_id, "output_index": 0, "content_index": 0, "part": {"type": "output_text", "text": ""}})

            async with httpx.AsyncClient(timeout=600) as client:
                async with client.stream(
                    "POST",
                    f"{DEEPSEEK_BASE_URL}/chat/completions",
                    json=upstream_payload,
                    headers=headers,
                ) as upstream_resp:
                    if upstream_resp.status_code != 200:
                        error_body = await upstream_resp.aread()
                        logger.error("DeepSeek API error %s: %s", upstream_resp.status_code, error_body.decode()[:500])
                        # 如果状态码不允许重试，返回错误事件而不是静默失败
                        error_obj = {
                            "type": "error",
                            "error": {
                                "type": "server_error",
                                "message": f"DeepSeek API returned {upstream_resp.status_code}: {error_body.decode()[:200]}",
                            },
                        }
                        yield _sse(error_obj)
                        yield "data: [DONE]\n\n"
                        return

                    async for line in upstream_resp.aiter_lines():
                        if not line or not line.startswith("data:"):
                            continue

                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break

                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue

                        choices = chunk.get("choices", [])
                        if not choices:
                            continue

                        choice = choices[0]
                        delta = choice.get("delta", {})

                        # 处理思考内容 (deepseek-v4-pro 推理阶段) — 仅收集，不发送给 Codex
                        reasoning_content = delta.get("reasoning_content", "")
                        if reasoning_content:
                            collected_reasoning += reasoning_content
                            # 推理阶段不发 delta，等 content 阶段才开始输出
                            continue

                        # 处理工具调用
                        tool_calls = delta.get("tool_calls", [])
                        if tool_calls:
                            for tc in tool_calls:
                                tc_id = tc.get("id", "")
                                fn = tc.get("function", {})
                                fn_name = fn.get("name", "")
                                fn_args = fn.get("arguments", "")
                                if tc_id:
                                    _CALL_REGISTRY[tc_id] = {"name": fn_name, "arguments": fn_args}

                            yield _sse({
                                "type": "response.output_item.done",
                                "output_index": 0,
                                "item": {
                                    "id": item_id,
                                    "type": "function_call",
                                    "call_id": tool_calls[0].get("id", ""),
                                    "name": tool_calls[0].get("function", {}).get("name", ""),
                                    "arguments": tool_calls[0].get("function", {}).get("arguments", ""),
                                    "status": "completed",
                                },
                            })
                            continue

                        # 处理文本内容 — 每个 delta 都发送，不做节流
                        content = delta.get("content", "")
                        if content:
                            collected_text += content
                            yield _sse({"type": "response.output_text.delta", "item_id": item_id, "output_index": 0, "content_index": 0, "delta": content})

                        # 收集 usage
                        if "usage" in chunk:
                            final_usage = chunk["usage"]

            # 5. response.output_text.done
            yield _sse({"type": "response.output_text.done", "item_id": item_id, "output_index": 0, "content_index": 0, "text": collected_text})
            # 6. response.content_part.done
            yield _sse({"type": "response.content_part.done", "item_id": item_id, "output_index": 0, "content_index": 0, "part": {"type": "output_text", "text": collected_text}})
            # 7. response.output_item.done
            yield _sse({"type": "response.output_item.done", "output_index": 0, "item": {"id": item_id, "type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": collected_text}]}})
            # 8. response.completed
            response_obj = _build_response_object(resp_id, DEEPSEEK_MODEL, "completed", final_usage, collected_text)
            yield _sse({"type": "response.completed", "response": response_obj})
            # 9. [DONE]
            yield "data: [DONE]\n\n"

            logger.info("Completed response: id=%s tokens=%s", resp_id, final_usage)

        except Exception as exc:
            logger.error("Stream error: %s", exc)
            error_obj = {
                "type": "error",
                "error": {"type": "server_error", "message": str(exc)},
            }
            yield _sse(error_obj)
            yield "data: [DONE]\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _sse(data: dict) -> str:
    """将 dict 序列化为 SSE 格式。"""
    return "data: " + json.dumps(data, ensure_ascii=False) + "\n\n"


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8787, log_level="info")
