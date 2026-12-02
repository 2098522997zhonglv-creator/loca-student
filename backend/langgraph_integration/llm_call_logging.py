"""网关 LLM 调用结构化日志：每次 chat/completions 打 start/end/error。

不落 API Key、不落完整 prompt；只记模型、网关 host、消息规模、耗时与 token。
在 app.log 中搜索：``LLM_GATEWAY``
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import BaseMessage
from langchain_core.outputs import LLMResult

logger = logging.getLogger("langgraph_integration.llm_gateway")

_MAX_PREVIEW = 160


def gateway_host(base_url: str = "") -> str:
    raw = (base_url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw if "://" in raw else f"https://{raw}")
        return (parsed.netloc or parsed.path or "").split("/")[0]
    except Exception:
        return raw[:80]


def _role_of(msg: Any) -> str:
    if isinstance(msg, BaseMessage):
        return str(getattr(msg, "type", "") or msg.__class__.__name__)
    if isinstance(msg, dict):
        return str(msg.get("role") or msg.get("type") or "msg")
    return type(msg).__name__


def _content_len(msg: Any) -> int:
    content = getattr(msg, "content", None)
    if content is None and isinstance(msg, dict):
        content = msg.get("content")
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        n = 0
        for part in content:
            if isinstance(part, str):
                n += len(part)
            elif isinstance(part, dict):
                n += len(str(part.get("text") or ""))
        return n
    return len(str(content or ""))


def _preview_last_human(messages: List[Any]) -> str:
    for msg in reversed(messages or []):
        role = _role_of(msg).lower()
        if role in {"human", "user"}:
            content = getattr(msg, "content", None)
            if content is None and isinstance(msg, dict):
                content = msg.get("content")
            text = content if isinstance(content, str) else str(content or "")
            text = " ".join(text.split())
            if len(text) > _MAX_PREVIEW:
                return text[:_MAX_PREVIEW] + "…"
            return text
    return ""


def _usage_from_response(response: Any) -> Dict[str, int]:
    out = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    if response is None:
        return out
    try:
        llm_output = getattr(response, "llm_output", None) or {}
        usage = llm_output.get("token_usage") or llm_output.get("usage") or {}
        if usage:
            out["input_tokens"] = int(
                usage.get("prompt_tokens") or usage.get("input_tokens") or 0
            )
            out["output_tokens"] = int(
                usage.get("completion_tokens") or usage.get("output_tokens") or 0
            )
            out["total_tokens"] = int(
                usage.get("total_tokens")
                or (out["input_tokens"] + out["output_tokens"])
            )
            return out
    except Exception:
        pass
    try:
        gens = getattr(response, "generations", None) or []
        for gen_list in gens:
            for gen in gen_list or []:
                msg = getattr(gen, "message", None)
                usage = getattr(msg, "usage_metadata", None) or {}
                if usage:
                    out["input_tokens"] = int(usage.get("input_tokens") or 0)
                    out["output_tokens"] = int(usage.get("output_tokens") or 0)
                    out["total_tokens"] = int(
                        usage.get("total_tokens")
                        or (out["input_tokens"] + out["output_tokens"])
                    )
                    return out
    except Exception:
        pass
    return out


def _model_from_serialized(serialized: Dict[str, Any], fallback: str = "") -> str:
    if not isinstance(serialized, dict):
        return fallback or ""
    kwargs = (
        serialized.get("kwargs")
        if isinstance(serialized.get("kwargs"), dict)
        else {}
    )
    for key in ("model", "model_name", "model_id"):
        if kwargs.get(key):
            return str(kwargs.get(key))
        if serialized.get(key):
            return str(serialized.get(key))
    return fallback or ""


class GatewayLLMCallLogger(BaseCallbackHandler):
    """每次模型调用打 LLM_GATEWAY 日志。"""

    raise_error: bool = False

    def __init__(
        self,
        *,
        model: str = "",
        base_url: str = "",
        provider: str = "",
    ) -> None:
        super().__init__()
        self.model = model or ""
        self.base_url = base_url or ""
        self.host = gateway_host(base_url)
        self.provider = provider or ""
        self._started: Dict[str, float] = {}

    @property
    def ignore_chain(self) -> bool:
        return True

    @property
    def ignore_agent(self) -> bool:
        return True

    @property
    def ignore_retriever(self) -> bool:
        return True

    def _run_key(self, run_id: UUID) -> str:
        return str(run_id)

    def _mark_start(
        self,
        *,
        run_id: UUID,
        messages: Optional[List[Any]] = None,
        model: str = "",
    ) -> None:
        key = self._run_key(run_id)
        self._started[key] = time.monotonic()
        msgs = messages or []
        roles: Dict[str, int] = {}
        chars = 0
        for m in msgs:
            r = _role_of(m)
            roles[r] = roles.get(r, 0) + 1
            chars += _content_len(m)
        logger.info(
            "LLM_GATEWAY phase=start provider=%s model=%s host=%s "
            "msgs=%s roles=%s chars=%s preview=%r run=%s",
            self.provider or "-",
            model or self.model or "-",
            self.host or "-",
            len(msgs),
            dict(roles),
            chars,
            _preview_last_human(msgs),
            key[:8],
        )

    def _mark_end(
        self,
        *,
        run_id: UUID,
        response: Any = None,
        error: Any = None,
        model: str = "",
    ) -> None:
        key = self._run_key(run_id)
        started = self._started.pop(key, None)
        ms = (time.monotonic() - started) * 1000.0 if started is not None else -1.0
        if error is not None:
            logger.warning(
                "LLM_GATEWAY phase=error provider=%s model=%s host=%s "
                "ms=%.0f err=%s:%s run=%s",
                self.provider or "-",
                model or self.model or "-",
                self.host or "-",
                ms,
                type(error).__name__,
                str(error)[:240],
                key[:8],
            )
            return
        usage = _usage_from_response(response)
        logger.info(
            "LLM_GATEWAY phase=end provider=%s model=%s host=%s "
            "ms=%.0f ok=True in=%s out=%s total=%s run=%s",
            self.provider or "-",
            model or self.model or "-",
            self.host or "-",
            ms,
            usage.get("input_tokens") or 0,
            usage.get("output_tokens") or 0,
            usage.get("total_tokens") or 0,
            key[:8],
        )

    def on_chat_model_start(
        self,
        serialized: Dict[str, Any],
        messages: List[List[BaseMessage]],
        *,
        run_id: UUID,
        **kwargs: Any,
    ) -> None:
        flat = messages[0] if messages else []
        self._mark_start(
            run_id=run_id,
            messages=list(flat or []),
            model=_model_from_serialized(serialized, self.model),
        )

    def on_llm_start(
        self,
        serialized: Dict[str, Any],
        prompts: List[str],
        *,
        run_id: UUID,
        **kwargs: Any,
    ) -> None:
        fake_msgs = [{"role": "user", "content": p} for p in (prompts or [])[:3]]
        self._mark_start(
            run_id=run_id,
            messages=fake_msgs,
            model=_model_from_serialized(serialized, self.model),
        )

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        self._mark_end(run_id=run_id, response=response)

    def on_llm_error(
        self, error: BaseException, *, run_id: UUID, **kwargs: Any
    ) -> None:
        self._mark_end(run_id=run_id, error=error)


def attach_gateway_llm_logger(
    llm: Any,
    *,
    model: str = "",
    base_url: str = "",
    provider: str = "",
) -> Any:
    """把网关调用日志 handler 挂到 LLM 实例（幂等）。"""
    if llm is None:
        return llm
    handler = GatewayLLMCallLogger(
        model=model, base_url=base_url or "", provider=provider or ""
    )
    try:
        existing = list(getattr(llm, "callbacks", None) or [])
        if any(isinstance(c, GatewayLLMCallLogger) for c in existing):
            return llm
        existing.append(handler)
        if hasattr(llm, "callbacks"):
            try:
                llm.callbacks = existing
                return llm
            except Exception:
                pass
        return llm.with_config(callbacks=existing)
    except Exception as err:
        logger.debug("attach_gateway_llm_logger skipped: %s", err)
        return llm
