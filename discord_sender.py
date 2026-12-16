import os
import re
import html
import time
from urllib.parse import unquote, urlsplit

import requests


def get_webhook(category):
    names = {
        "general": "DISCORD_GENERAL_WEBHOOK",
        "shop": "DISCORD_SHOP_WEBHOOK",
        "maintenance": "DISCORD_MAINTENANCE_WEBHOOK",
        "warframe": "DISCORD_WARFRAME_WEBHOOK",
        "lol": "DISCORD_LOL_WEBHOOK",
        "valorant": "DISCORD_VALORANT_WEBHOOK",
    }
    return os.getenv(names.get(category, ""), "").strip()


DISCORD_CONTENT_LIMIT = 2000
# Leave a safety margin for Unicode supplementary characters and Discord's validation.
DISCORD_SAFETY_MARGIN = 32


def _source_url_identity(url, category=""):
    """Build a comparison key that ignores tracking params and URL percent-encoding."""
    value = html.unescape((url or "").strip().strip("<>"))
    try:
        parsed = urlsplit(value)
        host = (parsed.netloc or "").lower().removeprefix("www.")
        path = unquote(parsed.path or "").rstrip("/")
        if category == "warframe" and host.endswith("warframe.com"):
            match = re.search(r"/topic/(\d+)-", path, flags=re.IGNORECASE)
            if match:
                return ("warframe-topic", match.group(1))
        return (host, path)
    except Exception:
        return ("", value)


def _is_same_source_url(candidate, official_url, category=""):
    candidate_key = _source_url_identity(candidate, category)
    official_key = _source_url_identity(official_url, category)
    return bool(candidate_key[0]) and candidate_key == official_key


def _remove_duplicate_official_link(summary, official_url, category=""):
    """Remove only links to this announcement; preserve unrelated helpful links."""
    text = (summary or "").strip()
    if not text or not official_url:
        return text

    removed = 0
    markdown_pattern = re.compile(
        r"\[([^\]]*)\]\((https?://[^)\s]+)(?:\s+[^)]*)?\)",
        flags=re.IGNORECASE,
    )

    def replace_markdown(match):
        nonlocal removed
        if _is_same_source_url(match.group(2), official_url, category):
            removed += 1
            return ""
        return match.group(0)

    text = markdown_pattern.sub(replace_markdown, text)

    def replace_plain(match):
        nonlocal removed
        candidate = match.group(0).rstrip(".,;，。！？、")
        if _is_same_source_url(candidate, official_url, category):
            removed += 1
            return ""
        return match.group(0)

    text = re.sub(r"https?://[^\s<>()\]]+", replace_plain, text, flags=re.IGNORECASE)

    def replace_angle(match):
        nonlocal removed
        if _is_same_source_url(match.group(1), official_url, category):
            removed += 1
            return ""
        return match.group(0)

    text = re.sub(r"<(https?://[^>]+)>", replace_angle, text, flags=re.IGNORECASE)

    lines = []
    source_only_labels = {
        "官方公告", "官方公告原文", "官方公告連結", "官方論壇", "官方論壇原文",
        "官方論壇來源", "官方來源", "來源", "來源網址", "來源連結", "原文連結",
        "官方連結", "官方論壇連結", "完整公告", "source", "official announcement",
    }
    for line in text.splitlines():
        label = line.strip()
        label = re.sub(r"^[\s>*•\-🔗📎]+", "", label)
        label = re.sub(r"[*_\x60]", "", label)
        label = label.strip(" \t:：-")
        if label.lower() in source_only_labels:
            continue
        lines.append(line.rstrip())

    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if removed:
        print(f"已從 {category} 摘要移除 {removed} 個重複的官方來源連結；保留訊息結尾單一連結。")
    return cleaned


def _discord_length(text):
    """保守估算 Discord 長度；補充平面字元按 UTF-16 兩個 code units 計。"""
    return len((text or "").encode("utf-16-le")) // 2


def _hard_split(line, limit):
    """單行過長時盡量在標點後切開，且依 Discord 的 Unicode 長度計算。"""
    parts = []
    remaining = line or ""
    punctuation = "。！？；，、：)]}〉》」』）】"

    while _discord_length(remaining) > limit:
        units = 0
        cut = 0
        for index, char in enumerate(remaining):
            char_units = 2 if ord(char) > 0xFFFF else 1
            if units + char_units > limit:
                break
            units += char_units
            cut = index + 1

        if cut <= 0:
            # A single Unicode character should never exceed the limit, but avoid an infinite loop.
            cut = 1

        # Prefer a natural punctuation boundary within the last 120 characters.
        lower = max(0, cut - 120)
        for index in range(cut, lower, -1):
            if remaining[index - 1] in punctuation:
                cut = index
                break

        parts.append(remaining[:cut])
        remaining = remaining[cut:]

    if remaining:
        parts.append(remaining)
    return parts


def _split_text(text, limit):
    """依段落與 Discord Unicode 字數上限分割，不丟棄任何文字。"""
    text = text or ""
    if _discord_length(text) <= limit:
        return [text]

    parts = []
    current = ""

    for line in text.splitlines():
        if _discord_length(line) > limit:
            if current:
                parts.append(current)
                current = ""
            parts.extend(_hard_split(line, limit))
            continue

        candidate = f"{current}\n{line}" if current else line
        if _discord_length(candidate) <= limit:
            current = candidate
        else:
            if current:
                parts.append(current)
            current = line

    if current:
        parts.append(current)

    # If input is a single whitespace-only line or splitlines removed all parts, use hard split.
    if not parts and text:
        parts = _hard_split(text, limit)

    return parts


def _split_text_balanced(text, limit):
    """依原始行順序做近似等長分段，避免最後一則只剩少量尾段。"""
    text = text or ""
    if _discord_length(text) <= limit:
        return [text]

    # Keep explicit blank lines and all source characters; split only overlong lines.
    lines = []
    for line in text.split("\\n"):
        if _discord_length(line) > limit:
            # Split a long line toward the average size of its required pieces,
            # rather than filling every earlier message to the hard limit.
            piece_count = max(2, (_discord_length(line) + limit - 1) // limit)
            target = max(1, (_discord_length(line) + piece_count - 1) // piece_count)
            lines.extend(_hard_split(line, target))
        else:
            lines.append(line)

    if not lines:
        return _hard_split(text, limit)

    # Find the minimum number of contiguous messages needed without breaking lines.
    message_count = 1
    current_length = 0
    has_current = False
    for line in lines:
        line_length = _discord_length(line)
        candidate_length = current_length + (1 if has_current else 0) + line_length
        if has_current and candidate_length > limit:
            message_count += 1
            current_length = line_length
        else:
            current_length = candidate_length
        has_current = True

    # Dynamic programming chooses boundaries that minimize length imbalance.
    # Prefix sums count one newline after each line; subtract one per segment.
    prefix = [0]
    for line in lines:
        prefix.append(prefix[-1] + _discord_length(line) + 1)
    total_length = _discord_length(text)
    target_length = total_length / message_count
    infinity = float("inf")
    dp = [[infinity] * (len(lines) + 1) for _ in range(message_count + 1)]
    previous = [[-1] * (len(lines) + 1) for _ in range(message_count + 1)]
    dp[0][0] = 0

    for part_index in range(1, message_count + 1):
        for end in range(part_index, len(lines) + 1):
            if len(lines) - end < message_count - part_index:
                continue
            for start in range(part_index - 1, end):
                segment_length = prefix[end] - prefix[start] - 1
                if segment_length > limit:
                    continue
                cost = dp[part_index - 1][start] + (segment_length - target_length) ** 2
                if cost < dp[part_index][end]:
                    dp[part_index][end] = cost
                    previous[part_index][end] = start

    if previous[message_count][len(lines)] < 0:
        # Defensive fallback; the original splitter still preserves every character.
        return _split_text(text, limit)

    result = []
    end = len(lines)
    for part_index in range(message_count, 0, -1):
        start = previous[part_index][end]
        result.append("\\n".join(lines[start:end]))
        end = start
    result.reverse()

    print(
        "Warframe 平衡分段："
        + " / ".join(str(_discord_length(part)) for part in result)
        + " 字元；保留原始順序與全部文字。"
    )
    return result


def _post_to_discord(webhook, content, embeds=None):
    length = _discord_length(content)
    if length > DISCORD_CONTENT_LIMIT:
        print(f"Discord 發送中止：訊息長度 {length}，超過 {DISCORD_CONTENT_LIMIT} 上限。")
        return False

    payload = {
        "content": content,
        "allowed_mentions": {"parse": []},
    }
    if embeds:
        payload["embeds"] = embeds

    for attempt in range(1, 4):
        try:
            # wait=true returns the created message so a successful HTTP response is explicit.
            response = requests.post(
                webhook,
                params={"wait": "true"},
                json=payload,
                timeout=35,
            )

            if response.status_code in (200, 204):
                return True

            if response.status_code == 429:
                try:
                    retry_after = float(response.json().get("retry_after", 1))
                except Exception:
                    retry_after = float(response.headers.get("Retry-After", 1))
                if attempt < 3:
                    wait_for = min(max(retry_after, 1), 20)
                    print(f"Discord 遇到 Rate Limit，{wait_for:.1f} 秒後重試（{attempt}/3）。")
                    time.sleep(wait_for)
                    continue

            elif response.status_code >= 500 and attempt < 3:
                wait_for = 2 ** (attempt - 1)
                print(f"Discord 伺服器暫時錯誤 HTTP {response.status_code}，{wait_for} 秒後重試。")
                time.sleep(wait_for)
                continue

            print(f"Discord 發送失敗：HTTP {response.status_code} {response.text[:500]}")
            return False

        except requests.RequestException as error:
            if attempt < 3:
                wait_for = 2 ** (attempt - 1)
                print(f"Discord 網路錯誤，{wait_for} 秒後重試（{attempt}/3）：{error}")
                time.sleep(wait_for)
                continue
            print(f"Discord 發送失敗：{error}")
            return False

    return False


def send_discord(category, title, summary, url, image_url=None):
    webhook = get_webhook(category)
    if not webhook:
        print(f"未設定 {category} Discord Webhook")
        return False

    labels = {
        "general": "📢 一般公告",
        "shop": "🛒 商城公告",
        "maintenance": "🔧 維護公告",
        "warframe": "🎮 Warframe 更新日誌",
        "lol": "⚔️ 英雄聯盟版更公告",
        "valorant": "🎯 特戰英豪版本更新",
    }
    label = labels.get(category, "📢 新公告")
    title = (title or "未命名公告").strip()
    summary = _remove_duplicate_official_link(summary, url, category)
    if not summary:
        print(f"{category} 摘要為空，取消 Discord 發送。")
        return False

    header = f"{label}\n\n**{title}**\n\n"
    continuation_header = f"{label}（續）\n\n**{title}**\n\n"
    footer = f"\n\n🔗 [官方公告]({url})"

    # Reserve room for title, part counters and the final official link.
    largest_header = max(_discord_length(header), _discord_length(continuation_header))
    body_limit = (
        DISCORD_CONTENT_LIMIT
        - largest_header
        - _discord_length(footer)
        - DISCORD_SAFETY_MARGIN
    )
    if body_limit < 200:
        print("Discord 標題或連結過長，無法安全分割訊息。")
        return False

    parts = (
        _split_text_balanced(summary, body_limit)
        if category == "warframe"
        else _split_text(summary, body_limit)
    )
    total = len(parts)
    first_embeds = [{"image": {"url": image_url}}] if image_url else None

    print(
        f"Discord 準備發送：{category}，摘要 {len(summary)} 字元，"
        f"拆成 {total} 則（每則上限 {DISCORD_CONTENT_LIMIT}）。"
    )

    sent = 0
    for index, part in enumerate(parts, start=1):
        if total == 1:
            content = header + part + footer
        else:
            prefix = header if index == 1 else continuation_header
            content = prefix + f"（第 {index}/{total} 則）\n" + part
            if index == total:
                content += footer

        message_length = _discord_length(content)
        print(f"  Discord 訊息 {index}/{total}：{message_length}/{DISCORD_CONTENT_LIMIT} 字元。")

        if message_length > DISCORD_CONTENT_LIMIT:
            print(f"Discord 內部長度檢查失敗：第 {index}/{total} 則超過上限，停止發送。")
            return False

        ok = _post_to_discord(
            webhook,
            content,
            embeds=first_embeds if index == 1 else None,
        )
        if not ok:
            print(f"Discord 發送中止：第 {index}/{total} 則失敗；已送出 {sent}/{total} 則。")
            return False

        sent += 1

    print(f"Discord 發送完成：{sent}/{total} 則全部成功。")
    return True



def test_discord_webhook(category, message):
    """Send one clearly labeled diagnostic message and confirm Discord created it."""
    webhook = get_webhook(category)
    if not webhook:
        print(f"未設定 {category} Discord Webhook")
        return False

    message = (message or "").strip()
    if not message:
        print("Webhook 測試訊息不可為空。")
        return False

    if _discord_length(message) > DISCORD_CONTENT_LIMIT:
        print("Webhook 測試訊息超過 Discord 2000 字元上限。")
        return False

    print(f"Discord Webhook 連線測試：{category}。")
    ok = _post_to_discord(webhook, message)
    if ok:
        print("Discord Webhook 測試訊息已由 Discord 成功建立。")
    else:
        print("Discord Webhook 測試訊息未成功建立。")
    return ok

def test_webhooks():
    results = {}
    for category in ("general", "shop", "maintenance", "warframe", "lol", "valorant"):
        webhook = get_webhook(category)
        if not webhook:
            results[category] = False
            continue
        try:
            response = requests.get(webhook, timeout=15)
            results[category] = response.status_code == 200
            if response.status_code != 200:
                print(f"{category} Webhook 測試 HTTP {response.status_code}: {response.text[:300]}")
        except Exception as error:
            print(f"{category} Webhook 測試失敗：{error}")
            results[category] = False
    return results
