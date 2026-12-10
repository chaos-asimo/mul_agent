"""OpenAI API adapter"""
import os
import time
from typing import List, Dict, Optional, Tuple
from openai import OpenAI
from .adapter_base import LLMAdapter, LLMResponse
from .model_call_logger import model_call_logger


def _chunk_usage(chunk) -> Optional[Tuple[int, int, int]]:
    """从流式 chunk 提取真实 usage（需 stream_options.include_usage=True）。"""
    u = getattr(chunk, "usage", None)
    if not u:
        return None
    return (u.prompt_tokens or 0, u.completion_tokens or 0, u.total_tokens or 0)


def _create_stream(client, create_kwargs: dict):
    """优先带 stream_options.include_usage 创建流（获取真实 token 用量）；
    个别 OpenAI 兼容端点不支持该参数时自动降级为普通流。"""
    try:
        return client.chat.completions.create(
            **create_kwargs, stream=True, stream_options={"include_usage": True}
        )
    except Exception:
        return client.chat.completions.create(**create_kwargs, stream=True)


class _ToolStreamIter:
    """懒加载流式迭代器：__iter__ 时实时从 OpenAI stream 读取并逐 chunk yield，
    实现真正的流式输出。消费完后在对象上设置 .tool_calls 属性，
    供 ReActLoop 提取工具调用结果。"""

    def __init__(self, adapter, messages, tools, kwargs):
        self._adapter = adapter
        self._messages = messages
        self._tools = tools
        self._kwargs = kwargs
        self.tool_calls = None  # 流消费完后设置
        self._full_content = ""
        self._tool_calls_buf = []

    def __iter__(self):
        start = time.time()
        first_token_time = None
        include_reasoning = bool(self._kwargs.get("include_reasoning"))
        usage = None
        _logged = False
        try:
            stream = _create_stream(self._adapter.client, dict(
                model=self._adapter.model_name,
                messages=self._messages,
                tools=self._tools,
                tool_choice="auto",
                temperature=self._adapter._resolve_temperature(self._kwargs),
                top_p=self._adapter._resolve_top_p(self._kwargs),
            ))
            for chunk in stream:
                u = _chunk_usage(chunk)
                if u:
                    usage = u
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                # 思考模型的推理内容（deepseek-reasoner / o1 等）：独立通道转发，不计入正文
                rc = getattr(delta, "reasoning_content", None)
                if rc and include_reasoning:
                    yield {"type": "reasoning", "content": rc}
                if delta.content:
                    if first_token_time is None:
                        first_token_time = time.time()
                    self._full_content += delta.content
                    yield {"type": "content", "content": delta.content}
                if delta.tool_calls:
                    for tc in delta.tool_calls:
                        idx = tc.index
                        while len(self._tool_calls_buf) <= idx:
                            self._tool_calls_buf.append({"id": "", "name": "", "arguments": ""})
                        if tc.id:
                            self._tool_calls_buf[idx]["id"] = tc.id
                        if tc.function and tc.function.name:
                            self._tool_calls_buf[idx]["name"] = tc.function.name
                        if tc.function and tc.function.arguments:
                            self._tool_calls_buf[idx]["arguments"] += tc.function.arguments
            # 流正常结束
            self.tool_calls = [tc for tc in self._tool_calls_buf if tc.get("name")]
            duration = time.time() - start
            if usage:
                pt, ct = usage[0], usage[1]
            else:
                pt = len(str(self._messages)) // 3
                ct = len(self._full_content) // 3
            model_call_logger.log_call(
                model_name=self._adapter.model_name,
                messages=self._messages,
                response=self._full_content,
                total_tokens=pt + ct, prompt_tokens=pt, completion_tokens=ct,
                duration=duration,
                ttft=(first_token_time - start) if first_token_time else 0.0,
            )
            _logged = True
            yield {"type": "stats", "stats": {
                "prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct,
            }}
        except Exception as e:
            _logged = True
            self.tool_calls = []
            duration = time.time() - start
            model_call_logger.log_call(
                model_name=self._adapter.model_name,
                messages=self._messages, response="",
                total_tokens=0, prompt_tokens=0, completion_tokens=0,
                duration=duration, error=str(e),
            )
            yield {"type": "content", "content": f"⚠️ 模型调用失败：{str(e)[:200]}"}
        finally:
            # 生成器被提前关闭（客户端断开/取消）时也要入账，避免漏统计
            if not _logged:
                duration = time.time() - start
                if usage:
                    pt, ct = usage[0], usage[1]
                else:
                    pt = len(str(self._messages)) // 3
                    ct = len(self._full_content) // 3
                model_call_logger.log_call(
                    model_name=self._adapter.model_name,
                    messages=self._messages,
                    response=self._full_content,
                    total_tokens=pt + ct, prompt_tokens=pt, completion_tokens=ct,
                    duration=duration,
                    ttft=(first_token_time - start) if first_token_time else 0.0,
                    error="interrupted: 生成中断（客户端断开或提前取消）",
                )


class OpenAIAdapter(LLMAdapter):
    """OpenAI API adapter"""

    def __init__(self, api_key: str, model_name: str, api_url: str = "",
                 temperature: float = 0.7, top_p: float = 1.0):
        super().__init__(api_key, model_name, api_url, temperature, top_p)
        url = api_url or "https://api.openai.com/v1"
        self.client = OpenAI(api_key=api_key, base_url=url)

    def chat(self, messages: List[Dict[str, str]], **kwargs) -> LLMResponse:
        """Send chat request to OpenAI API"""
        start_time = time.time()
        
        try:
            # 不限制max_tokens，让模型最大化输出
            response = self.client.chat.completions.create(
                model=self.model_name,
                messages=messages,
                temperature=self._resolve_temperature(kwargs),
                # max_tokens不设置，让模型根据上下文自动决定输出长度
                top_p=self._resolve_top_p(kwargs),
            )

            content = response.choices[0].message.content or ""
            duration = time.time() - start_time

            # 记录调用日志
            model_call_logger.log_call(
                model_name=self.model_name,
                messages=messages,
                response=content,
                total_tokens=response.usage.total_tokens if response.usage else 0,
                prompt_tokens=response.usage.prompt_tokens if response.usage else 0,
                completion_tokens=response.usage.completion_tokens if response.usage else 0,
                duration=duration
            )

            return LLMResponse(
                content=content,
                total_tokens=response.usage.total_tokens if response.usage else 0,
                prompt_tokens=response.usage.prompt_tokens if response.usage else 0,
                completion_tokens=response.usage.completion_tokens if response.usage else 0,
                raw_response=response.model_dump() if hasattr(response, 'model_dump') else None
            )
        except Exception as e:
            duration = time.time() - start_time
            
            # 记录错误日志
            model_call_logger.log_call(
                model_name=self.model_name,
                messages=messages,
                response="",
                total_tokens=0,
                prompt_tokens=0,
                completion_tokens=0,
                duration=duration,
                error=str(e)
            )
            
            return LLMResponse(
                content=f"Error: {str(e)}",
                total_tokens=0,
                prompt_tokens=0,
                completion_tokens=0
            )

    def chat_stream(self, messages: List[Dict[str, str]], **kwargs):
        """Send streaming chat request to OpenAI API, yields chunks"""
        import time
        import json
        start_time = time.time()
        first_token_time = None
        full_response = ""
        total_tokens = 0
        prompt_tokens = 0
        completion_tokens = 0
        usage = None
        _logged = False

        try:
            create_kwargs = dict(
                model=self.model_name,
                messages=messages,
                temperature=self._resolve_temperature(kwargs),
                top_p=self._resolve_top_p(kwargs),
            )
            # 默认不限制 max_tokens；调用方显式传入时生效（如 PPT 大纲生成需要更长输出）
            if kwargs.get("max_tokens"):
                create_kwargs["max_tokens"] = kwargs["max_tokens"]
            stream = _create_stream(self.client, create_kwargs)

            include_reasoning = bool(kwargs.get("include_reasoning"))
            for chunk in stream:
                u = _chunk_usage(chunk)
                if u:
                    usage = u
                if chunk.choices and len(chunk.choices) > 0:
                    delta = chunk.choices[0].delta
                    # 思考模型的推理内容：以 __think__ 旁路 chunk 输出（仅显式开启时）
                    rc = getattr(delta, "reasoning_content", None)
                    if rc and include_reasoning:
                        yield json.dumps({"__think__": rc}, ensure_ascii=False)
                    if delta.content is not None:
                        if first_token_time is None:
                            first_token_time = time.time()
                        content = delta.content
                        full_response += content
                        yield content
            
            # 流结束后，获取完整的token使用统计
            duration = time.time() - start_time

            # 优先使用 API 返回的真实 usage；不支持时回退为字符估算
            if usage:
                prompt_tokens, completion_tokens, total_tokens = usage
            else:
                if messages:
                    prompt_tokens = len(str(messages)) // 3
                if full_response:
                    completion_tokens = len(full_response) // 3
                total_tokens = prompt_tokens + completion_tokens
            
            # 记录调用日志
            ttft = (first_token_time - start_time) if first_token_time else 0.0
            model_call_logger.log_call(
                model_name=self.model_name,
                messages=messages,
                response=full_response,
                total_tokens=total_tokens,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                duration=duration,
                ttft=ttft
            )
            _logged = True

            # 发送 token 统计信息（作为特殊的 chunk）
            yield f"{{\"__stats__\": true, \"prompt_tokens\": {prompt_tokens}, \"completion_tokens\": {completion_tokens}, \"total_tokens\": {total_tokens}, \"duration\": {duration}}}"

        except Exception as e:
            # 记录错误日志
            _logged = True
            duration = time.time() - start_time
            model_call_logger.log_call(
                model_name=self.model_name,
                messages=messages,
                response="",
                total_tokens=0,
                prompt_tokens=0,
                completion_tokens=0,
                duration=duration,
                error=str(e)
            )
            yield f"Error: {str(e)}"
        finally:
            # 生成器被提前关闭（客户端断开/取消）时也要入账，避免漏统计
            if not _logged:
                duration = time.time() - start_time
                if usage:
                    prompt_tokens, completion_tokens, total_tokens = usage
                else:
                    prompt_tokens = len(str(messages)) // 3 if messages else 0
                    completion_tokens = len(full_response) // 3
                    total_tokens = prompt_tokens + completion_tokens
                model_call_logger.log_call(
                    model_name=self.model_name,
                    messages=messages,
                    response=full_response,
                    total_tokens=total_tokens,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    duration=duration,
                    error="interrupted: 生成中断（客户端断开或提前取消）"
                )

    def supports_tools(self) -> bool:
        return True

    def chat_stream_with_tools(self, messages, tools, **kwargs):
        """OpenAI function calling：真正的流式输出 + 工具调用收集。
        返回 _ToolStreamIter 对象，其 __iter__ 是懒加载生成器——
        调用方 for chunk in resp 时实时从 OpenAI stream 读取并逐 chunk yield，
        流结束后对象上设置 .tool_calls 属性供 ReActLoop 提取。"""
        return _ToolStreamIter(self, messages, tools, kwargs)

    def count_tokens(self, text: str) -> int:
        """Count tokens using tiktoken"""
        try:
            encoding = tiktoken.encoding_for_model(self.model_name)
            return len(encoding.encode(text))
        except Exception:
            # Fallback: rough estimate
            return len(text) // 4

    def embeddings(self, texts: List[str]) -> List[List[float]]:
        """Generate embeddings using OpenAI API"""
        try:
            response = self.client.embeddings.create(
                model=self.model_name,
                input=texts
            )
            return [data.embedding for data in response.data]
        except Exception as e:
            print(f"Embedding API error: {e}")
            raise
