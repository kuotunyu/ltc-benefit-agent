"""台灣常見 PII 的防禦性遮蔽與最小化稽核紀錄。"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from threading import Lock
from typing import Any, Mapping, Sequence

from langchain.agents.middleware import PIIMiddleware


# 身分證、新式居留證（第二碼 8、9）與舊式居留證（第二碼 A–D）。
TAIWAN_ID_PATTERN = (
    r"(?i)(?<![A-Z0-9])[A-Z](?:[-\s]?[1289]|[A-D])\d{8}(?!\d)"
)
# 手機、市話與兩者的 +886 寫法；各段數字之間可以有一個分隔符號。
PHONE_PATTERN = (
    r"(?<!\d)(?:"
    r"(?:\+?886[-\s]?|0)9\d{2}[-\s.]?\d{2,4}[-\s.]?\d{2,4}|"
    r"(?:\(0[2-8]\d{0,2}\)|0[2-8]\d{0,2}|\+?886[-\s]?[2-8]\d?)"
    r"[-\s]?\d{3,4}[-\s]?\d{3,4}"
    r")(?!\d)"
)
LABELED_NAME_PATTERN = (
    r"(?:姓名|名字(?:是|叫)?|我叫)\s*[:：]?\s*[\u3400-\u9fff]{2,4}"
)

_REDACTION_RULES = (
    (re.compile(TAIWAN_ID_PATTERN), "[REDACTED_TAIWAN_ID]"),
    (re.compile(PHONE_PATTERN), "[REDACTED_PHONE]"),
    (re.compile(LABELED_NAME_PATTERN), "[REDACTED_LABELED_NAME]"),
)


# 全形數字、英文字母與＋－（）逐字換成半形，只用來比對；其他標點不動。
_FULLWIDTH_TO_HALFWIDTH = {
    code: code - 0xFEE0
    for code in (
        *range(ord("０"), ord("９") + 1),
        *range(ord("Ａ"), ord("Ｚ") + 1),
        *range(ord("ａ"), ord("ｚ") + 1),
        *map(ord, "＋－（）"),
    )
}
# report_id 是 20 碼十六進位字串；其中的片段若被當成證號或電話遮掉，報告會無法發布。
_HEX_TOKEN = re.compile(r"[0-9A-Fa-f]{20,}")


def _find_pii(pattern: re.Pattern[str], text: str) -> Iterator[re.Match[str]]:
    """在等長的半形副本上比對，回傳的位置可以直接用在原文。"""

    comparable = _HEX_TOKEN.sub(
        lambda token: "#" * len(token.group()),
        text.translate(_FULLWIDTH_TO_HALFWIDTH),
    )
    return pattern.finditer(comparable)


def redact_text(text: str) -> str:
    if not isinstance(text, str):
        raise TypeError("text 必須是字串")
    redacted = text
    for pattern, replacement in _REDACTION_RULES:
        parts: list[str] = []
        position = 0
        for match in _find_pii(pattern, redacted):
            parts.extend((redacted[position : match.start()], replacement))
            position = match.end()
        parts.append(redacted[position:])
        redacted = "".join(parts)
    return redacted


def redact_value(value: Any) -> Any:
    """遞迴遮蔽 model、tool、log 可能接觸的結構。"""

    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): redact_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return tuple(redact_value(item) for item in value)
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return [redact_value(item) for item in value]
    return value


def _detector(pattern: str) -> Callable[[str], list[dict[str, Any]]]:
    """讓 middleware 與 redact_text 使用同一套比對，包含全形字。"""

    compiled = re.compile(pattern)

    def detect(content: str) -> list[dict[str, Any]]:
        return [
            {
                "value": content[match.start() : match.end()],
                "start": match.start(),
                "end": match.end(),
            }
            for match in _find_pii(compiled, content)
        ]

    return detect


def build_pii_middleware() -> tuple[PIIMiddleware, ...]:
    common = {
        "strategy": "redact",
        "apply_to_input": True,
        "apply_to_output": True,
        "apply_to_tool_results": True,
    }
    return (
        PIIMiddleware("taiwan_id", detector=_detector(TAIWAN_ID_PATTERN), **common),
        PIIMiddleware("phone", detector=_detector(PHONE_PATTERN), **common),
        PIIMiddleware(
            "labeled_name", detector=_detector(LABELED_NAME_PATTERN), **common
        ),
    )


@dataclass(frozen=True, slots=True)
class AuditEvent:
    timestamp: str
    event: str
    tool_name: str | None
    payload: Any


class SafeAuditLogger:
    """只保留事件與遮蔽後摘要；不保存原始對話。"""

    def __init__(self) -> None:
        self._events: list[AuditEvent] = []
        self._lock = Lock()

    def record(
        self, event: str, *, tool_name: str | None = None, payload: Any = None
    ) -> None:
        item = AuditEvent(
            timestamp=datetime.now(UTC).isoformat(),
            event=event,
            tool_name=tool_name,
            payload=redact_value(payload),
        )
        with self._lock:
            self._events.append(item)

    def snapshot(self) -> tuple[AuditEvent, ...]:
        with self._lock:
            return tuple(self._events)
