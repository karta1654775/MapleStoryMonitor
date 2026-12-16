#!/usr/bin/env python3
"""Recover missed game-monitor runs with quota-aware retries and dispatch cooldowns."""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

API_ROOT = "https://api.github.com"
MAX_ATTEMPTS = 3
MAX_RATE_LIMIT_WAIT_SECONDS = 90
DISPATCH_COOLDOWN_MINUTES = 30

MONITORS = (
    {"name": "MapleStory", "file": "monitor.yml", "stale_minutes": 25},
    {"name": "VALORANT", "file": "valorant_monitor.yml", "stale_minutes": 35},
    {"name": "Warframe", "file": "warframe_monitor.yml", "stale_minutes": 40},
    {"name": "LoL", "file": "lol_monitor.yml", "stale_minutes": 50},
)


def _retry_delay(headers, body: str) -> float | None:
    retry_after = headers.get("Retry-After")
    if retry_after:
        try:
            return max(0.0, float(retry_after))
        except ValueError:
            try:
                return max(0.0, (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError):
                pass

    reset = headers.get("X-RateLimit-Reset")
    remaining = headers.get("X-RateLimit-Remaining")
    if reset and (remaining == "0" or "rate limit" in body.lower()):
        try:
            return max(0.0, float(reset) - time.time()) + 2
        except ValueError:
            pass
    return None


def github_request(method: str, url: str, token: str, payload: dict | None = None):
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = Request(
        url,
        data=body,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "MapleStoryMonitor-Watchdog",
            **({"Content-Type": "application/json"} if body is not None else {}),
        },
    )

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            with urlopen(request, timeout=20) as response:
                response_body = response.read()
                if not response_body:
                    return None
                return json.loads(response_body.decode("utf-8"))
        except HTTPError as exc:
            details = exc.read().decode("utf-8", errors="replace")
            is_rate_limited = exc.code == 429 or (
                exc.code == 403
                and (exc.headers.get("X-RateLimit-Remaining") == "0" or "rate limit" in details.lower())
            )
            delay = _retry_delay(exc.headers, details) if is_rate_limited else None
            retryable = is_rate_limited or (method == "GET" and 500 <= exc.code < 600)

            if retryable and attempt < MAX_ATTEMPTS:
                if is_rate_limited:
                    if delay is None:
                        delay = min(5 * attempt, 15)
                    if delay > MAX_RATE_LIMIT_WAIT_SECONDS:
                        raise RuntimeError(
                            f"GitHub API rate limit reached; reset/retry in {delay:.0f}s, "
                            "exceeds this run's safe wait budget. Next Watchdog cycle will retry."
                        ) from exc
                else:
                    delay = min(2 ** attempt, 10)
                print(f"API {method} 暫時失敗（HTTP {exc.code}），{delay:.0f} 秒後重試 "
                      f"({attempt}/{MAX_ATTEMPTS - 1})。")
                time.sleep(delay)
                continue

            raise RuntimeError(
                f"GitHub API {method} {url} failed: HTTP {exc.code}: {details}"
            ) from exc
        except URLError as exc:
            if method == "GET" and attempt < MAX_ATTEMPTS:
                delay = min(2 ** attempt, 10)
                print(f"API 連線暫時失敗，{delay} 秒後重試 ({attempt}/{MAX_ATTEMPTS - 1})：{exc}")
                time.sleep(delay)
                continue
            raise RuntimeError(f"GitHub API connection failed: {exc}") from exc

    raise RuntimeError(f"GitHub API {method} failed after {MAX_ATTEMPTS} attempts.")


def log_api_quota(token: str, stage: str) -> None:
    """Log the REST API core quota used by workflow-run listing and dispatch."""
    try:
        payload = github_request("GET", f"{API_ROOT}/rate_limit", token)
        core = (payload or {}).get("resources", {}).get("core", {})
        remaining = core.get("remaining", "unknown")
        limit = core.get("limit", "unknown")
        reset = core.get("reset")
        reset_text = (
            datetime.fromtimestamp(reset, timezone.utc).isoformat()
            if isinstance(reset, (int, float)) else "unknown"
        )
        print(f"[API 額度/{stage}] Core 剩餘 {remaining}/{limit}；重置時間 {reset_text}。")
    except Exception as exc:
        # Quota visibility must not prevent the actual watchdog checks.
        print(f"[API 額度/{stage}] 無法讀取額度資訊：{exc}", file=sys.stderr)


def parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def inspect_monitor(repo: str, branch: str, token: str, monitor: dict, now: datetime):
    workflow = quote(monitor["file"], safe="")
    runs_base_url = (
        f"{API_ROOT}/repos/{repo}/actions/workflows/{workflow}/runs"
        f"?branch={quote(branch, safe='')}"
    )

    # Query each event separately. A busy workflow (especially Warframe, where
    # many push-triggered maintenance/test runs can occur) must not crowd
    # scheduled executions out of the first page and make the watchdog think
    # the schedule has stopped.
    scheduled_payload = github_request(
        "GET", f"{runs_base_url}&event=schedule&per_page=20", token
    )
    dispatch_payload = github_request(
        "GET", f"{runs_base_url}&event=workflow_dispatch&per_page=20", token
    )
    scheduled_runs = (
        scheduled_payload.get("workflow_runs", [])
        if isinstance(scheduled_payload, dict) else []
    )
    dispatch_runs = (
        dispatch_payload.get("workflow_runs", [])
        if isinstance(dispatch_payload, dict) else []
    )

    # Only normal-mode workflow_dispatch runs count as real monitor executions.
    # Each monitor workflow sets run-name with [mode=<input mode>].
    # Older dispatches without this marker and all test/replay modes are ignored.
    normal_dispatch_runs = [
        run for run in dispatch_runs
        if run.get("created_at")
        and "[mode=normal]" in str(run.get("display_title") or "")
    ]

    # Cooldown applies only to genuine normal-mode manual/Watchdog dispatches.
    if normal_dispatch_runs:
        last_dispatch = max(normal_dispatch_runs, key=lambda run: run["created_at"])
        dispatch_age = (now - parse_timestamp(last_dispatch["created_at"])).total_seconds() / 60
        if dispatch_age < DISPATCH_COOLDOWN_MINUTES:
            print(
                f"[{monitor['name']}] 最近一次正常模式補跑/手動觸發距今 "
                f"{max(dispatch_age, 0):.1f} 分鐘，仍在 {DISPATCH_COOLDOWN_MINUTES} 分鐘冷卻期，跳過。"
            )
            return

    # Scheduled runs are normal scans; only explicitly labelled normal dispatches count.
    # Warframe push-triggered replay and dedicated one-off sends are excluded.
    runs = scheduled_runs + normal_dispatch_runs
    runs.sort(key=lambda run: run.get("created_at", ""), reverse=True)

    latest = runs[0] if runs else None
    if latest is None:
        age_minutes = None
        print(f"[{monitor['name']}] 找不到既有執行紀錄，準備補觸發。")
    else:
        created_at = parse_timestamp(latest["created_at"])
        age_minutes = (now - created_at).total_seconds() / 60
        status = latest.get("status", "unknown")
        conclusion = latest.get("conclusion")
        run_number = latest.get("run_number", "?")
        print(
            f"[{monitor['name']}] 最近執行 #{run_number}，狀態={status}，"
            f"結果={conclusion or '尚未結束'}，距今 {max(age_minutes, 0):.1f} 分鐘；"
            f"補跑門檻 {monitor['stale_minutes']} 分鐘。"
        )

        # A failed run is not a healthy heartbeat, but do not immediately
        # hammer a still-failing announcement. The 30-minute dispatch cooldown
        # plus per-URL exponential backoff in each monitor bounds repeat work.
        failed_completion = (
            status == "completed"
            and conclusion not in (None, "success", "neutral", "skipped")
        )
        if failed_completion:
            print(
                f"[{monitor['name']}] 最近一次執行未成功（{conclusion}），"
                "不視為有效排程心跳，準備補跑。"
            )
        elif age_minutes < monitor["stale_minutes"]:
            print(f"[{monitor['name']}] 尚未逾期，不補跑。")
            return

    dispatch_url = f"{API_ROOT}/repos/{repo}/actions/workflows/{workflow}/dispatches"
    github_request("POST", dispatch_url, token, {"ref": branch})
    print(f"[{monitor['name']}] 已送出 workflow_dispatch 補跑請求。")


def main() -> int:
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GH_TOKEN", "").strip()
    branch = os.environ.get("WATCHDOG_REF", "main").strip() or "main"

    if not repo or "/" not in repo:
        print("GITHUB_REPOSITORY 未設定或格式錯誤。", file=sys.stderr)
        return 2
    if not token:
        print("GH_TOKEN 未設定；請確認 workflow 有傳入 github.token。", file=sys.stderr)
        return 2

    now = datetime.now(timezone.utc)
    print(
        f"監控排程補漏檢查開始：{now.isoformat()}；"
        f"repository={repo}；branch={branch}"
    )
    log_api_quota(token, "開始")

    failures = []
    for monitor in MONITORS:
        try:
            inspect_monitor(repo, branch, token, monitor, now)
        except Exception as exc:
            failures.append(f"{monitor['name']}: {exc}")
            print(f"[{monitor['name']}] 檢查失敗：{exc}", file=sys.stderr)

    log_api_quota(token, "結束")

    if failures:
        print("部分監控補漏失敗：", file=sys.stderr)
        for failure in failures:
            print(f"- {failure}", file=sys.stderr)
        return 1

    print("監控排程補漏檢查完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
