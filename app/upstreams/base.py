"""上游统一接口。

每个上游实现 `handle_chat(body) -> (result_or_stream)`：

- 非流式：返回 dict（OpenAI chat.completion）
- 流式：返回异步生成器，逐条 yield `data: {...}\\n\\n` 字符串

网关只负责：鉴权、路由、限流、把两边拼起来。
"""
from __future__ import annotations

import time
import uuid
from typing import Any, AsyncIterator, Dict, List, Optional, Union

from .. import auth  # noqa: F401  (占位，避免循环导入)


class UpstreamError(Exception):
    """上游明确失败（4xx/额度）。"""

    def __init__(self, message: str, status: int = 502, kind: str = "upstream_error") -> None:
        super().__init__(message)
        self.status = status
        self.kind = kind


class Upstream:
    name: str = "base"
    models: List[str] = []

    async def list_models(self) -> List[Dict[str, Any]]:
        return [{"id": m, "object": "model", "owned_by": self.name} for m in self.models]

    def owns(self, model: str) -> bool:
        return model in self.models

    async def handle_chat(self, body: Dict[str, Any]) -> Union[Dict[str, Any], AsyncIterator[str]]:
        raise NotImplementedError


def openai_chunk(cid: str, model: str, created: int, delta: Dict[str, Any],
                 finish: Optional[str] = None, usage: Optional[Dict[str, Any]] = None) -> str:
    payload: Dict[str, Any] = {
        "id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    if usage:
        payload["usage"] = usage
    import json
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def openai_done() -> str:
    return "data: [DONE]\n\n"


def new_completion(model: str, text: str, usage: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {
        "id": "chatcmpl-" + uuid.uuid4().hex[:20],
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                     "finish_reason": "stop"}],
        "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(x.get("text", "")) for x in content if isinstance(x, dict))
    return ""
