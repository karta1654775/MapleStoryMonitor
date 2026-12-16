"""Persistent exponential backoff for announcements that failed summarization or delivery.

Failed announcements remain unseen, but are not retried on every scan.
Each monitor uses its own state file to avoid cross-workflow write races.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DELAY_MINUTES = 30
MAX_DELAY_MINUTES = 720


def _load(path: str) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _save(path: str, data: dict) -> None:
    Path(path).write_text(
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )


def is_deferred(url: str, path: str, now: datetime | None = None) -> bool:
    entry = _load(path).get(url)
    if not isinstance(entry, dict):
        return False
    try:
        retry_at = datetime.fromisoformat(entry["retry_at"])
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
    except (KeyError, TypeError, ValueError):
        return False
    now = now or datetime.now(timezone.utc)
    if retry_at > now:
        remaining = int((retry_at - now).total_seconds() // 60) + 1
        print(f"[RETRY-BACKOFF] 暫緩重試，約 {remaining} 分鐘後再試：{url}")
        return True
    return False


def record_failure(url: str, path: str, error: str = "") -> None:
    data = _load(path)
    previous = data.get(url, {})
    attempts = int(previous.get("attempts", 0)) + 1 if isinstance(previous, dict) else 1
    delay = min(BASE_DELAY_MINUTES * (2 ** min(attempts - 1, 5)), MAX_DELAY_MINUTES)
    retry_at = datetime.now(timezone.utc) + timedelta(minutes=delay)
    data[url] = {
        "attempts": attempts,
        "last_failed_at": datetime.now(timezone.utc).isoformat(),
        "retry_at": retry_at.isoformat(),
        "last_error": str(error)[:500],
    }
    _save(path, data)
    print(f"[RETRY-BACKOFF] 第 {attempts} 次失敗；{delay} 分鐘後再重試：{url}")


def clear_failure(url: str, path: str) -> None:
    data = _load(path)
    if url in data:
        del data[url]
        _save(path, data)
