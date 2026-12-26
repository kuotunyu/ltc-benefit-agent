"""雲端診斷用 API key slot；只暴露標籤，不暴露秘密。"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from pydantic import SecretStr

from .evaluator import ScenarioTrace


@dataclass(frozen=True, slots=True)
class CloudApiKeySlot:
    label: str
    api_key: SecretStr = field(repr=False)


def load_cloud_api_key_slots(
    environ: Mapping[str, str] | None = None,
) -> tuple[CloudApiKeySlot, ...]:
    """Use GOOGLE_API_KEY first, then GEMINI_API_KEY. Never load legacy backups."""
    values = os.environ if environ is None else environ
    primary = (values.get("GOOGLE_API_KEY") or "").strip() or (
        values.get("GEMINI_API_KEY") or ""
    ).strip()
    if not primary:
        return ()
    return (CloudApiKeySlot("primary", SecretStr(primary)),)


_QUOTA_ERROR = re.compile(
    r"\bRESOURCE_EXHAUSTED\b|\b429\s+Too Many Requests\b"
    r"|(?:^\s*|\bHTTP(?:/\d(?:\.\d)?)?\s+|\bstatus(?:_code)?\s*[:=]\s*"
    r"|\bClientError:\s*)429\b",
    re.IGNORECASE,
)


def is_quota_or_rate_limit_error(error: str | None) -> bool:
    return bool(error and _QUOTA_ERROR.search(error))


def may_failover_without_repeating_progress(trace: ScenarioTrace) -> bool:
    """只允許在 quota 錯誤且尚無任何模型／工具進度時換 key。"""
    return bool(
        is_quota_or_rate_limit_error(trace.error)
        and not trace.model_completed
        and not trace.turn_outputs
        and not trace.tools
        and trace.pending_preview is None
        and trace.final_report is None
        and not trace.hitl_triggered
    )
