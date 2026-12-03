"""Base class for LLM adapters"""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import List, Dict, Optional, Tuple
import tiktoken


@dataclass
class LLMResponse:
    """LLM response container"""
    content: str
    total_tokens: int
    prompt_tokens: int
    completion_tokens: int
    raw_response: Optional[Dict] = None


def _coerce_float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class LLMAdapter(ABC):
    """Abstract base class for LLM adapters"""

    def __init__(self, api_key: str, model_name: str, api_url: str = "",
                 temperature: float = 0.7, top_p: float = 1.0):
        self.api_key = api_key
        self.model_name = model_name
        self.api_url = api_url
        self.temperature = _coerce_float(temperature, 0.7)
        self.top_p = _coerce_float(top_p, 1.0)
        self._tokenizer = None

    def _resolve_temperature(self, kwargs: Dict) -> float:
        """取本次调用的 temperature：显式传入优先，否则用模型配置的默认值。

        显式传 0 必须生效，因此不能用 `or` 兜底。
        """
        t = kwargs.get("temperature")
        return self.temperature if t is None else float(t)

    def _resolve_top_p(self, kwargs: Dict) -> float:
        """取本次调用的 top_p：显式传入优先，否则用模型配置的默认值。"""
        p = kwargs.get("top_p")
        return self.top_p if p is None else float(p)

    @abstractmethod
    def chat(self, messages: List[Dict[str, str]], **kwargs) -> LLMResponse:
        """Send chat request to LLM"""
        pass

    @abstractmethod
    def chat_stream(self, messages: List[Dict[str, str]], **kwargs):
        """Send streaming chat request to LLM, yields chunks"""
        pass

    def supports_tools(self) -> bool:
        """是否支持原生 function calling。默认 False，子类按需覆盖。"""
        return False

    def chat_stream_with_tools(self, messages, tools, **kwargs):
        """带工具的流式调用。

        子类若支持需覆盖；默认抛出 NotImplementedError，上层据此回落标记路径。
        返回可迭代对象，每个元素形如：
          {"type": "content", "content": "..."}
          {"type": "stats", "stats": {...}}
          {"type": "tool_calls", "tool_calls": [{"id","name","arguments"}]}
        并且可迭代对象需带 .tool_calls 属性（聚合后的工具调用列表）供循环读取。
        """
        raise NotImplementedError

    @abstractmethod
    def count_tokens(self, text: str) -> int:
        """Count tokens in text"""
        pass

    @abstractmethod
    def embeddings(self, texts: List[str]) -> List[List[float]]:
        """Generate embeddings for a list of texts"""
        pass

    def embed_query(self, text: str) -> List[float]:
        """Generate embedding for a search query.

        Default implementation delegates to ``embeddings``. Subclasses may
        override to add model-specific query prefixes (e.g. BGE models).
        """
        return self.embeddings([text])[0]

    def count_messages_tokens(self, messages: List[Dict[str, str]]) -> int:
        """Count tokens in messages"""
        total = 0
        for msg in messages:
            total += 3  # overhead per message
            total += len(msg.get("content", ""))
        return total

    def summarize_context(self, messages: List[Dict[str, str]], max_tokens: int = 2000) -> List[Dict[str, str]]:
        """Summarize context to fit within token limit"""
        if not messages:
            return []

        # Simple summarization: keep system message and last few user messages
        system_msg = None
        other_messages = []

        for msg in messages:
            if msg.get("role") == "system":
                system_msg = msg
            else:
                other_messages.append(msg)

        # Keep last 2 messages if too many
        if len(other_messages) > 2:
            other_messages = other_messages[-2:]

        result = []
        if system_msg:
            result.append(system_msg)

        # Add summary instruction
        summary_instruction = {
            "role": "system",
            "content": "[注意：之前的对话已被摘要精简以节省上下文空间]"
        }
        result.append(summary_instruction)
        result.extend(other_messages)

        return result

    def create_prompt(self, system_prompt: str, user_input: str, context: List[Dict[str, str]] = None) -> List[Dict[str, str]]:
        """Create prompt with context"""
        messages = []

        if context:
            for msg in context:
                if msg.get("role") != "system":
                    messages.append(msg)

        messages.insert(0, {"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_input})
        return messages

    def create_prompt_with_images(self, system_prompt: str, user_input: str, context: List[Dict[str, str]] = None, images: List[Dict[str, str]] = None) -> List[Dict]:
        """Create multimodal prompt with image support (OpenAI format).

        images: list of dicts with key 'data_url' (data:image/xxx;base64,...) or 'url'.
        """
        messages = []
        if context:
            for msg in context:
                if msg.get("role") != "system":
                    messages.append(msg)
        messages.insert(0, {"role": "system", "content": system_prompt})

        if images:
            content_parts = [{"type": "text", "text": user_input}]
            for img in images:
                if isinstance(img, dict):
                    url = img.get("data_url") or img.get("url") or ""
                else:
                    url = str(img)
                if url:
                    content_parts.append({"type": "image_url", "image_url": {"url": url}})
            messages.append({"role": "user", "content": content_parts})
        else:
            messages.append({"role": "user", "content": user_input})
        return messages
