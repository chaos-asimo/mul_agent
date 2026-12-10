"""Claude API adapter"""
from typing import List, Dict, Optional
from anthropic import Anthropic
from .adapter_base import LLMAdapter, LLMResponse


class ClaudeAdapter(LLMAdapter):
    """Claude API adapter"""

    def __init__(self, api_key: str, model_name: str, api_url: str = "",
                 temperature: float = 0.7, top_p: float = 1.0):
        super().__init__(api_key, model_name, api_url, temperature, top_p)
        self.client = Anthropic(api_key=api_key)

    @staticmethod
    def _convert_content(content):
        """Convert OpenAI multimodal content to Claude format.

        - str -> str (unchanged)
        - list of blocks -> convert image_url blocks to Claude image blocks
        """
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            converted = []
            for item in content:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "image_url":
                    url = (item.get("image_url") or {}).get("url", "")
                    if url.startswith("data:"):
                        # data:image/png;base64,xxxx
                        header, _, data = url.partition(",")
                        media_type = header.split(":")[1].split(";")[0] if ":" in header else "image/png"
                        converted.append({
                            "type": "image",
                            "source": {"type": "base64", "media_type": media_type, "data": data},
                        })
                    elif url:
                        converted.append({
                            "type": "image",
                            "source": {"type": "url", "url": url},
                        })
                else:
                    converted.append(item)
            return converted
        return content

    def chat(self, messages: List[Dict[str, str]], **kwargs) -> LLMResponse:
        """Send chat request to Claude API"""
        import time
        start_time = time.time()
        try:
            # Convert messages format for Claude
            system_prompt = ""
            claude_messages = []

            for msg in messages:
                if msg.get("role") == "system":
                    system_prompt = msg.get("content", "")
                else:
                    claude_messages.append({
                        "role": msg.get("role", "user"),
                        "content": self._convert_content(msg.get("content", ""))
                    })

            response = self.client.messages.create(
                model=self.model_name,
                system=system_prompt,
                messages=claude_messages,
                temperature=self._resolve_temperature(kwargs),
                top_p=self._resolve_top_p(kwargs),
                max_tokens=kwargs.get("max_tokens", 2000),
            )

            content = response.content[0].text if response.content and len(response.content) > 0 else ""

            from .model_call_logger import model_call_logger
            model_call_logger.log_call(
                model_name=self.model_name,
                messages=messages,
                response=content,
                total_tokens=response.usage.input_tokens + response.usage.output_tokens,
                prompt_tokens=response.usage.input_tokens,
                completion_tokens=response.usage.output_tokens,
                duration=time.time() - start_time
            )

            return LLMResponse(
                content=content,
                total_tokens=response.usage.input_tokens + response.usage.output_tokens,
                prompt_tokens=response.usage.input_tokens,
                completion_tokens=response.usage.output_tokens,
                raw_response=response.model_dump() if hasattr(response, 'model_dump') else None
            )
        except Exception as e:
            from .model_call_logger import model_call_logger
            model_call_logger.log_call(
                model_name=self.model_name,
                messages=messages,
                response="",
                total_tokens=0,
                prompt_tokens=0,
                completion_tokens=0,
                duration=time.time() - start_time,
                error=str(e)
            )
            return LLMResponse(
                content=f"Error: {str(e)}",
                total_tokens=0,
                prompt_tokens=0,
                completion_tokens=0
            )

    def chat_stream(self, messages: List[Dict[str, str]], **kwargs):
        """Send streaming chat request to Claude API, yields chunks"""
        import time
        from .model_call_logger import model_call_logger
        start_time = time.time()
        first_token_time = None
        full_response = ""
        total_tokens = 0
        prompt_tokens = 0
        completion_tokens = 0
        _logged = False
        
        try:
            system_prompt = ""
            claude_messages = []

            for msg in messages:
                if msg.get("role") == "system":
                    system_prompt = msg.get("content", "")
                else:
                    claude_messages.append({
                        "role": msg.get("role", "user"),
                        "content": self._convert_content(msg.get("content", ""))
                    })

            stream = self.client.messages.create(
                model=self.model_name,
                system=system_prompt,
                messages=claude_messages,
                temperature=self._resolve_temperature(kwargs),
                top_p=self._resolve_top_p(kwargs),
                max_tokens=kwargs.get("max_tokens", 2000),
                stream=True
            )
            
            for chunk in stream:
                if chunk.type == "content_block_delta" and chunk.delta.text:
                    if first_token_time is None:
                        first_token_time = time.time()
                    content = chunk.delta.text
                    full_response += content
                    yield content
                elif chunk.type == "content_block_start" and chunk.content_block and chunk.content_block.type == "text":
                    if first_token_time is None:
                        first_token_time = time.time()
                    content = chunk.content_block.text
                    full_response += content
                    yield content
                elif chunk.type == "message_delta" and chunk.usage:
                    # 获取token使用统计
                    total_tokens = chunk.usage.output_tokens or 0
                    completion_tokens = chunk.usage.output_tokens or 0
            
            # 流结束后，计算 token 统计
            duration = time.time() - start_time
            
            # 使用字符数估算 prompt tokens
            if messages and not prompt_tokens:
                messages_str = str(messages)
                prompt_tokens = len(messages_str) // 3
            
            if not completion_tokens and full_response:
                completion_tokens = len(full_response) // 3
            
            if not total_tokens:
                total_tokens = prompt_tokens + completion_tokens
            
            # 记录调用日志
            model_call_logger.log_call(
                model_name=self.model_name,
                messages=messages,
                response=full_response,
                total_tokens=total_tokens,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                duration=duration,
                ttft=(first_token_time - start_time) if first_token_time else 0.0,
            )
            _logged = True

            # 发送 token 统计信息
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
                if not prompt_tokens and messages:
                    prompt_tokens = len(str(messages)) // 3
                if not completion_tokens and full_response:
                    completion_tokens = len(full_response) // 3
                model_call_logger.log_call(
                    model_name=self.model_name,
                    messages=messages,
                    response=full_response,
                    total_tokens=prompt_tokens + completion_tokens if not total_tokens else total_tokens,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    duration=duration,
                    ttft=(first_token_time - start_time) if first_token_time else 0.0,
                    error="interrupted: 生成中断（客户端断开或提前取消）"
                )

    def count_tokens(self, text: str) -> int:
        """Count tokens - Claude uses different method"""
        # Rough estimate: Claude tokenizes roughly at 3-4 chars per token
        return len(text) // 4

    def embeddings(self, texts: List[str]) -> List[List[float]]:
        """Generate embeddings - Claude does not support embeddings API"""
        raise NotImplementedError("Claude does not support embeddings API. Please use an OpenAI-compatible model for embedding.")
