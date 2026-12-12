#!/usr/bin/env python3
"""Recover missed game-monitor runs by dispatching stale workflows."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


API_ROOT = "https://api.github.com"
MONITORS = (
    # Thresholds are longer than the workflows' configured maximum run times.
    {"name": "MapleStory", "file": "monitor.yml", "stale_minutes": 25},
    {"name": "VALORANT", "file": "valorant_monitor.yml", "stale_minutes": 35},
    {"name": "Warframe", "file": "warframe_monitor.yml", "stale_minutes": 40},
    {"name": "LoL", "file": "lol_monitor.yml", "stale_minutes": 50},
)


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
            **({"Content-Type": "application/json"} if body is not None else {}),
        },
    )

    try:
        with urlopen(request, timeout=20) as response:
            response_body = response.read()
            if not response_body:
                return None
            return json.loads(response_body.decode("utf-8"))
    except HTTPError as exc:
        details = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"GitHub API {method} {url} failed: HTTP {exc.code}: {details}"
        ) from exc
    except URLError as exc:
        raise RuntimeError(f"GitHub API connection failed: {exc}") from exc


def parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def inspect_monitor(repo: str, branch: str, token: str, monitor: dict, now: datetime):
    workflow = quote(monitor["file"], safe="")
    runs_url = (
        f"{API_ROOT}/repos/{repo}/actions/workflows/{workflow}/runs"
        f"?branch={quote(branch, safe='')}&per_page=20"
    )
    payload = github_request("GET", runs_url, token)
    runs = payload.get("workflow_runs", []) if isinstance(payload, dict) else []
    # Warframe's push-triggered replay job does not perform a normal scan.
    # Count only scheduled/manual runs when deciding whether a monitor is stale.
    runs = [run for run in runs if run.get("event") in {"schedule", "workflow_dispatch"}]
    runs.sort(key=lambda run: run.get("created_at", ""), reverse=True)

    latest = runs[0] if runs else None
    if latest is None:
        age_minutes = None
        print(f"[{monitor['name']}] 找不到既有執行紀錄，立即補觸發。")
    else:
        created_at = parse_timestamp(latest["created_at"])
        age_minutes = (now - created_at).total_seconds() / 60
        status = latest.get("status", "unknown")
        run_number = latest.get("run_number", "?")
        age_text = f"{max(age_minutes, 0):.1f} 分鐘"
        print(
            f"[{monitor['name']}] 最近執行 #{run_number}，"
            f"狀態={status}，距今 {age_text}；補跑門檻 "
            f"{monitor['stale_minutes']} 分鐘。"
        )

        if age_minutes < monitor["stale_minutes"]:
            print(f"[{monitor['name']}] 尚未逾期，不補跑。")
            return

    dispatch_url = (
        f"{API_ROOT}/repos/{repo}/actions/workflows/{workflow}/dispatches"
    )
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

    failures = []
    for monitor in MONITORS:
        try:
            inspect_monitor(repo, branch, token, monitor, now)
        except Exception as exc:  # Keep checking the remaining monitors.
            failures.append(f"{monitor['name']}: {exc}")
            print(f"[{monitor['name']}] 檢查失敗：{exc}", file=sys.stderr)

    if failures:
        print("部分監控補漏失敗：", file=sys.stderr)
        for failure in failures:
            print(f"- {failure}", file=sys.stderr)
        return 1

    print("監控排程補漏檢查完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
