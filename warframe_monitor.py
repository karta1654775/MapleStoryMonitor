import os
import sys
import json
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit, unquote

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()

import feedparser
from warframe_summary import summarize_warframe
from discord_sender import send_discord


BASE_URL = "https://forums.warframe.com"
FORUM_LISTING_URL = os.getenv("WARFRAME_FORUM_LISTING_URL", "").strip() or (
    "https://forums.warframe.com/forum/1563-%E6%9B%B4%E6%96%B0%E6%97%A5%E8%AA%8C%EF%BC%88pc%EF%BC%89/"
)
RSS_URL = os.getenv("WARFRAME_RSS_URL", "").strip() or (
    "https://forums.warframe.com/forum/1563-%E6%9B%B4%E6%96%B0%E6%97%A5%E8%AA%8C%EF%BC%88pc%EF%BC%89/.xml"
)
SEEN_FILE = "warframe_seen.json"
DEFAULT_REPLAY_FILE = "warframe_replay.json"
MAX_NEW_PER_RUN = int(os.getenv("WARFRAME_MAX_NEW_PER_RUN", "10"))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,zh-TW;q=0.8",
    "Referer": FORUM_LISTING_URL,
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)


def normalize_url(url):
    if not url:
        return ""
    absolute = urljoin(BASE_URL, str(url).strip())
    parts = urlsplit(absolute)
    # Remove tracking/query fragments while preserving the canonical forum topic path.
    topic_match = re.search(r"(/topic/\d+-[^/?#]+)", parts.path)
    if topic_match:
        path = topic_match.group(1).rstrip("/") + "/"
    else:
        path = parts.path.rstrip("/") + "/"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def load_seen():
    try:
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {normalize_url(x) for x in data if x}
    except Exception as e:
        print(f"讀取 {SEEN_FILE} 失敗，先使用空集合：{e}")
        return set()


def save_seen(seen):
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(seen), f, ensure_ascii=False, indent=2)


def clean_html(html_text):
    """將貼文 HTML 轉為純文字，保留段落、條列與連結。"""
    if not html_text:
        return ""
    soup = BeautifulSoup(str(html_text), "html.parser")
    for tag in soup(["style", "script", "meta", "noscript"]):
        tag.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for a in soup.find_all("a", href=True):
        label = a.get_text(" ", strip=True)
        href = a["href"]
        a.replace_with(f"{label} ({href})" if label else href)
    for li in soup.find_all("li"):
        li.insert_before("\n- ")
    for tag in soup.find_all(["p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol"]):
        tag.insert_before("\n")
        tag.insert_after("\n")
    lines = [line.strip() for line in soup.get_text("\n").splitlines() if line.strip()]
    return "\n".join(lines)


def _topic_title_from_soup(soup, fallback=""):
    for selector in ("h1.ipsType_pageTitle", "h1", "meta[property='og:title']"):
        node = soup.select_one(selector)
        if not node:
            continue
        if node.name == "meta":
            value = node.get("content", "")
        else:
            value = node.get_text(" ", strip=True)
        value = re.sub(r"\s+[-|]\s+Warframe Forums.*$", "", value).strip()
        if value:
            return value
    return fallback


def extract_official_patch_notes(url):
    """從 Warframe 官方網站取得 PC 版本更新／熱修全文，避開論壇文章頁的 403。"""
    response = SESSION.get(url, timeout=40)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")

    for tag in soup(["script", "style", "noscript", "nav", "footer", "header"]):
        tag.decompose()

    selectors = [
        "article", "main", "[class*='patch-note']", "[class*='patchNote']",
        "[class*='content']", "[class*='Content']", ".prose"
    ]
    candidates = []
    for selector in selectors:
        for node in soup.select(selector):
            text = node.get_text("\n", strip=True)
            if len(text) > 300:
                candidates.append((len(text), node))

    # Fallback: JSON-LD / Next data is not required when the official page has a rendered article.
    if not candidates:
        raise RuntimeError("Warframe 官方更新頁找不到正文容器")

    _, article = max(candidates, key=lambda pair: pair[0])
    body = clean_html(str(article))
    if len(body) < 300:
        raise RuntimeError(f"Warframe 官方更新正文太短：{len(body)} 字元")
    title = _topic_title_from_soup(soup, url.rstrip("/").split("/")[-1])
    print(f"  官方網站正文抓取：{len(body)} 字元。")
    return title, body


def extract_topic(url):
    """從官方論壇主題頁取得標題與首篇貼文內容。"""
    url = normalize_url(url)
    response = SESSION.get(url, timeout=35)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    title = _topic_title_from_soup(soup, url.rstrip("/").split("/")[-1])

    # Invision Community 主題頁：優先抓首篇留言，避免把後續玩家回覆併入公告。
    first_post = soup.select_one("article.ipsComment")
    content_node = None
    if first_post:
        content_node = first_post.select_one("[data-role='commentContent'], .ipsType_richText")

    if content_node is None:
        candidates = soup.select("[data-role='commentContent'], .ipsType_richText")
        if candidates:
            content_node = max(candidates, key=lambda el: len(el.get_text(" ", strip=True)))

    if content_node is not None:
        body = clean_html(str(content_node))
    else:
        # 最後備援：只取主內容容器，不直接使用整頁 body。
        candidates = soup.select("main, .ipsLayout_content, #ipsLayout_mainArea, article")
        candidates = [x for x in candidates if len(x.get_text(" ", strip=True)) > 120]
        body = clean_html(str(max(candidates, key=lambda el: len(el.get_text(" ", strip=True))))) if candidates else ""

    print(f"  抓取正文：{len(body)} 字元。")
    return title, body


def _parse_rss_with_html_fallback(raw_xml):
    """feedparser 遇到論壇 RSS 中未跳脫字元時，用寬鬆 HTML parser 取回 item。"""
    soup = BeautifulSoup(raw_xml, "html.parser")
    items = []
    for node in soup.find_all("item"):
        title_node = node.find("title")
        link_node = node.find("link")
        encoded_node = next(
            (tag for tag in node.find_all() if tag.name in ("encoded", "content:encoded")),
            None,
        )
        description_node = node.find("description")
        title = title_node.get_text(" ", strip=True) if title_node else ""
        link = link_node.get_text(" ", strip=True) if link_node else ""
        description = ""
        if encoded_node:
            description = encoded_node.decode_contents()
        elif description_node:
            description = description_node.decode_contents()
        link = normalize_url(link)
        if link and title:
            items.append({
                "title": title,
                "url": link,
                "content": clean_html(description),
            })
    return items


def get_forum_listing_topics():
    """直接讀官方 PC Update Notes 列表，作為 RSS 解析異常時的備援。"""
    response = SESSION.get(FORUM_LISTING_URL, timeout=35)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    items = []
    seen_urls = set()

    for anchor in soup.select('a[href*="/topic/"]'):
        href = anchor.get("href", "")
        if not re.search(r"/topic/\d+-", href):
            continue
        url = normalize_url(href)
        title = anchor.get_text(" ", strip=True)
        if not url or url in seen_urls or not title:
            continue
        # Ignore reply pagination and generic navigation anchors.
        if title.lower() in {"next", "previous", "share", "report"}:
            continue
        seen_urls.add(url)
        items.append({"title": title, "url": url, "content": ""})

    print(f"官方 PC Update Notes 列表抓到 {len(items)} 個主題。")
    return items


def get_new_topics(seen):
    """合併 RSS 與官方論壇列表，去重後只回傳未記錄的主題。"""
    by_url = {}

    try:
        response = SESSION.get(RSS_URL, timeout=35)
        response.raise_for_status()
        raw_xml = response.content
        feed = feedparser.parse(raw_xml)
        if getattr(feed, "bozo", False):
            print(f"RSS 解析警告（仍會保留已解析項目）：{feed.bozo_exception}")
        print(f"繁中 PC 更新日誌 RSS：解析到 {len(feed.entries)} 篇。")

        for entry in feed.entries:
            url = normalize_url(entry.get("link", ""))
            title = str(entry.get("title", "")).strip()
            raw_content = ""
            content_blocks = entry.get("content") or []
            if content_blocks:
                raw_content = str(content_blocks[0].get("value", "") or "")
            if not raw_content:
                raw_content = str(entry.get("description", "") or entry.get("summary", "") or "")
            if url and title:
                by_url[url] = {
                    "title": title,
                    "url": url,
                    "content": clean_html(raw_content),
                }

        if not feed.entries:
            fallback_items = _parse_rss_with_html_fallback(raw_xml)
            print(f"RSS 寬鬆解析備援取得 {len(fallback_items)} 篇。")
            for item in fallback_items:
                by_url[item["url"]] = item
    except Exception as e:
        print(f"RSS 讀取失敗：{e}")

    # Always cross-check the official listing; RSS may parse only part of a malformed feed.
    try:
        for item in get_forum_listing_topics():
            by_url.setdefault(item["url"], item)
    except Exception as e:
        print(f"官方 PC Update Notes 列表備援失敗：{e}")

    new_items = [item for url, item in by_url.items() if url not in seen]
    # Try to process older unseen topics before newer ones.
    return list(reversed(new_items))


def _is_major_update_title(title):
    """大型版本更新若 RSS 只回傳短摘要，不能把摘要誤當完整公告發送。"""
    return bool(re.search(r"(?:更新|update)\s*\d+", title or "", re.IGNORECASE))


# 手動指定時，若論壇被 GitHub Actions 的 IP 阻擋，可改抓 Warframe 官方更新日誌全文。
# 這兩筆對應目前使用者指定的 Update 45 與 Hotfix 45.0.1。
OFFICIAL_PATCH_NOTES_BY_TOPIC_ID = {
    "1534662": "https://www.warframe.com/en/patch-notes/pc/45-0-0",
    "1535663": "https://www.warframe.com/en/patch-notes/pc/45-0-1",
}


def _official_patch_notes_url_for_topic(topic_url):
    """依論壇 Topic ID 或標題中的版本號，找出官方網站 PC 更新日誌。"""
    path = unquote(urlsplit(topic_url).path)
    topic_match = re.search(r"/topic/(\d+)-([^/]+)", path, re.IGNORECASE)
    if not topic_match:
        return ""

    topic_id, slug = topic_match.groups()
    if topic_id in OFFICIAL_PATCH_NOTES_BY_TOPIC_ID:
        return OFFICIAL_PATCH_NOTES_BY_TOPIC_ID[topic_id]

    # 支援標題中含明確分隔符的版本，例如 Hotfix 44.1.4。
    hotfix_match = re.search(
        r"(?:熱修|hotfix)[^\d]*(\d+(?:[.-]\d+){1,3})",
        slug,
        re.IGNORECASE,
    )
    if hotfix_match:
        version_parts = re.split(r"[.-]", hotfix_match.group(1))
        return "https://www.warframe.com/en/patch-notes/pc/" + "-".join(version_parts)

    # 論壇部分舊連結會把版本壓成數字，例如 4501 = 45.0.1。
    compact_match = re.search(
        r"(?:熱修|hotfix)[^\d]*(\d{4,5})(?:$|[^\d])",
        slug,
        re.IGNORECASE,
    )
    if compact_match:
        digits = compact_match.group(1)
        version_parts = [digits[:2], *list(digits[2:])]
        return "https://www.warframe.com/en/patch-notes/pc/" + "-".join(version_parts)

    update_match = re.search(
        r"(?:更新|update)[^\d]*(\d+(?:[.-]\d+){0,2})",
        slug,
        re.IGNORECASE,
    )
    if update_match:
        version_parts = re.split(r"[.-]", update_match.group(1))
        while len(version_parts) < 3:
            version_parts.append("0")
        return "https://www.warframe.com/en/patch-notes/pc/" + "-".join(version_parts[:3])

    return ""


def _process_topic(item, seen, update_seen=True, official_fallback_url=""):
    url = normalize_url(item.get("url", ""))
    title = item.get("title", "") or url
    body = item.get("content", "")

    if official_fallback_url:
        # When an official patch-note page is known, prefer it over a possibly truncated RSS excerpt.
        try:
            print(f"  論壇來源可能受限，改讀官方更新日誌：{official_fallback_url}")
            official_title, official_body = extract_official_patch_notes(official_fallback_url)
            if official_title and (not item.get("title") or title == url):
                title = official_title
            body = official_body
            print(f"  官方網站全文擷取成功：{len(body):,} 字元。")
        except Exception as official_error:
            print(f"  官方網站備援讀取失敗：{official_error}")
            # Do not send a partial RSS excerpt when the selected note has a known official page.
            body = ""
            try:
                page_title, page_body = extract_topic(url)
                if page_title:
                    title = page_title
                body = page_body
            except Exception as forum_error:
                print(f"  論壇主題頁擷取也失敗：{forum_error}")
    else:
        if not body or len(body) < 80:
            try:
                page_title, page_body = extract_topic(url)
                if page_title:
                    title = page_title
                if len(page_body) > len(body):
                    body = page_body
            except Exception as error:
                print(f"  RSS 正文不足，論壇主題頁擷取也失敗：{error}")

        # For major version updates, a short RSS excerpt is not safe to summarize as the full patch.
        if _is_major_update_title(title) and len(body) < 5000:
            try:
                page_title, page_body = extract_topic(url)
                if page_title:
                    title = page_title
                if len(page_body) > len(body):
                    body = page_body
            except Exception as error:
                print(f"  大型更新全文擷取失敗：{error}")

            if len(body) < 5000:
                print(
                    f"  大型版本更新正文只有 {len(body)} 字元，可能是 RSS 節錄；"
                    "為避免漏掉改版內容，本篇暫不發送、不標記已讀。"
                )
                return False

    if not body or len(body) < 80:
        print(f"  正文不足，跳過且不標記已讀：{url}")
        return False

    if _is_major_update_title(title) and len(body) < 5000:
        print(
            f"  大型版本更新正文只有 {len(body)} 字元；"
            "為避免漏掉改版內容，本篇暫不發送、不標記已讀。"
        )
        return False

    print(f"  公告正文：{len(body):,} 字元。")
    print(f"處理：{title}")
    summary = summarize_warframe(title, body, url)
    if not summary:
        print("  Gemini 摘要未通過完整性檢查，跳過且不標記已讀。")
        return False

    if not send_discord("warframe", title, summary, url):
        print("  Discord 發送失敗，跳過且不標記已讀。")
        return False

    if update_seen:
        seen.add(url)
        save_seen(seen)

    print(f"  已成功發送：{title}")
    return True


def run_once():
    seen = load_seen()
    new_items = get_new_topics(seen)
    if not new_items:
        print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 沒有新的更新日誌。")
        return 0

    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 發現 {len(new_items)} 篇未讀主題。")
    success = 0
    for item in new_items:
        if success >= MAX_NEW_PER_RUN:
            print(f"達到單輪上限 {MAX_NEW_PER_RUN} 篇，本輪結束。")
            break
        try:
            topic_url = item.get("url", "")
            official_url = _official_patch_notes_url_for_topic(topic_url)
            if official_url:
                print(f"  已配對官方更新日誌：{official_url}")
            if _process_topic(
                item,
                seen,
                update_seen=True,
                official_fallback_url=official_url,
            ):
                success += 1
        except Exception as e:
            print(f"  處理失敗：{item.get('url')} / {e}")

    print(f"本輪成功發送 {success} 篇；seen 共 {len(seen)} 筆。")
    return success


def run_simulate():
    """從指定的繁中 PC 更新日誌 RSS 取得最新一篇，送出測試但不修改 seen。"""
    print("\n=== 模擬模式：以繁中「更新日誌（PC）」RSS 最新一篇測試（不修改 seen.json） ===")

    try:
        # get_new_topics returns oldest -> newest; the final item is the latest.
        topics = get_new_topics(set())
    except Exception as error:
        print(f"繁中論壇 RSS/列表讀取失敗：{error}")
        topics = []

    if not topics:
        print("繁中論壇沒有抓到可測試的更新日誌。")
        return False

    item = topics[-1]
    print(f"[SIMULATE] {item['title']}\n{item['url']}")
    print(f"RSS 內文長度：{len(item.get('content', '') or '')} 字元。")
    return _process_topic(item, load_seen(), update_seen=False)


def parse_selected_topic_urls(raw_value):
    """解析手動輸入的多篇 Warframe 官方論壇網址（可用換行、空白、逗號或分號分隔）。"""
    if not raw_value:
        return []

    # Accept pasted raw URLs or Markdown link wrappers, then validate only Warframe forum topics.
    candidates = re.findall(
        r"https?://forums\.warframe\.com/topic/\d+-[^\s,;<>]+",
        raw_value,
        flags=re.IGNORECASE,
    )
    if not candidates:
        candidates = re.split(r"[\s,;]+", raw_value.strip())

    urls = []
    seen_urls = set()
    for candidate in candidates:
        candidate = candidate.strip().strip("<>[](){}'").rstrip('"').rstrip(",.;")
        if not candidate:
            continue

        url = normalize_url(candidate)
        parsed = urlsplit(url)
        if parsed.netloc.lower() != "forums.warframe.com":
            print(f"[INVALID] 不是 Warframe 官方論壇網址，略過：{candidate}")
            continue
        if not re.search(r"/topic/\d+-", parsed.path):
            print(f"[INVALID] 無法辨識論壇 Topic 網址，略過：{candidate}")
            continue
        if url not in seen_urls:
            urls.append(url)
            seen_urls.add(url)

    return urls


def run_selected_topics(raw_value):
    """依使用者指定順序強制發送多篇公告；不因 seen 記錄而跳過。"""
    urls = parse_selected_topic_urls(raw_value)
    if not urls:
        print(
            "沒有可發送的指定公告。請在 GitHub Actions 的「topic_urls」欄位貼上"
            "一篇或多篇 https://forums.warframe.com/topic/... 網址。"
        )
        raise SystemExit(2)

    print(f"\n=== 手動指定公告模式：收到 {len(urls)} 篇，依輸入順序發送 ===")
    seen = load_seen()
    success = 0
    failed = 0

    # Fetch the selected topics from the requested Traditional Chinese forum RSS once.
    rss_items = {}
    try:
        response = SESSION.get(RSS_URL, timeout=35)
        response.raise_for_status()
        feed = feedparser.parse(response.content)
        for entry in feed.entries:
            entry_url = normalize_url(entry.get("link", ""))
            if not entry_url:
                continue
            content_blocks = entry.get("content") or []
            raw_content = (
                str(content_blocks[0].get("value", "") or "")
                if content_blocks else ""
            )
            if not raw_content:
                raw_content = str(
                    entry.get("description", "") or entry.get("summary", "") or ""
                )
            rss_items[entry_url] = {
                "title": str(entry.get("title", "")).strip(),
                "url": entry_url,
                "content": clean_html(raw_content),
            }
    except Exception as rss_error:
        print(f"繁中論壇 RSS 讀取失敗，指定公告將直接讀取主題頁：{rss_error}")

    for index, url in enumerate(urls, start=1):
        print(f"\n[{index}/{len(urls)}] 指定公告：{url}")
        item = rss_items.get(url, {"title": "", "url": url, "content": ""})

        try:
            # Explicit manual selection intentionally bypasses the seen check.
            # A successful delivery is added to seen to prevent later scheduled duplicates.
            if _process_topic(item, seen, update_seen=True):
                success += 1
            else:
                failed += 1
        except Exception as error:
            print(f"  指定公告處理失敗：{error}")
            failed += 1

    print(f"\n手動指定發送結果：成功 {success}/{len(urls)} 篇，失敗 {failed} 篇。")
    if failed:
        raise SystemExit(1)


def run_replay_file(path=DEFAULT_REPLAY_FILE):
    """逐篇補發 queue 中的官方主題；成功一篇就同步更新 seen 與 queue。"""
    queue_path = Path(path)
    if not queue_path.exists():
        print(f"找不到補發清單：{path}")
        return False

    try:
        data = json.loads(queue_path.read_text(encoding="utf-8"))
        raw_items = data.get("items")
        if raw_items is None:
            raw_items = [{"url": value} for value in data.get("urls", [])]
        items = []
        seen_queue = set()
        for raw in raw_items:
            if isinstance(raw, str):
                raw = {"url": raw}
            forum_url = normalize_url(raw.get("url", ""))
            if forum_url and forum_url not in seen_queue:
                raw["url"] = forum_url
                items.append(raw)
                seen_queue.add(forum_url)
    except Exception as e:
        print(f"補發清單格式錯誤：{e}")
        return False

    seen = load_seen()
    pending = []
    failed = False

    for index, item in enumerate(items):
        forum_url = item["url"]
        if forum_url in seen:
            print(f"[SEEN] 已經發送過，略過：{forum_url}")
        else:
            try:
                title = str(item.get("title") or "").strip()
                body = str(item.get("body") or "").strip()
                source_url = str(item.get("source_url") or "").strip()

                if source_url:
                    official_title, official_body = extract_official_patch_notes(source_url)
                    title = title or official_title
                    body = official_body
                    # Use the requested Traditional Chinese forum topic as the visible Discord link.
                    # source_url is only the canonical official full-text source for extraction.
                    send_url = str(item.get("send_url") or forum_url)
                elif not body:
                    # Only use this for forum-only announcements. A 403 will be retained for retry.
                    title, body = extract_topic(forum_url)
                    send_url = forum_url
                else:
                    send_url = forum_url

                if not body or len(body) < 80:
                    raise RuntimeError("官方貼文正文抓取為空或長度不足")
                title = title or forum_url
                summary = summarize_warframe(title, body, send_url)
                if not summary:
                    raise RuntimeError("Gemini 摘要失敗")
                if not send_discord("warframe", title, summary, send_url):
                    raise RuntimeError("Discord 發送失敗")

                seen.add(forum_url)
                save_seen(seen)
                print(f"[REPLAY-SENT] {title}")

            except Exception as e:
                print(f"[REPLAY-FAILED] {forum_url} / {e}")
                pending.append(item)
                failed = True

        # Persist the remaining queue after each item so completed posts are never resent.
        remaining = pending + items[index + 1:]
        queue_path.write_text(
            json.dumps({"items": remaining}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    remaining = json.loads(queue_path.read_text(encoding="utf-8")).get("items", [])
    print(f"補發結束：尚待重試 {len(remaining)} 篇。")
    return not failed and not remaining


def main():
    if "--send-selected" in sys.argv:
        raw_value = os.getenv("WARFRAME_SELECTED_TOPICS", "")
        run_selected_topics(raw_value)
        return

    if "--replay-file" in sys.argv:
        try:
            path = sys.argv[sys.argv.index("--replay-file") + 1]
        except (ValueError, IndexError):
            path = DEFAULT_REPLAY_FILE
        ok = run_replay_file(path)
        if not ok:
            raise SystemExit(1)
        return

    if "--scan-once" in sys.argv:
        run_once()
        return

    if "--send-pending" in sys.argv:
        run_once()
        return

    if "--simulate" in sys.argv:
        run_simulate()
        return

    print("請使用 --scan-once 正常掃描、--send-pending 補發未讀公告、--simulate 測試最新一篇、--send-selected 發送指定多篇，或 --replay-file 依清單補發。")


if __name__ == "__main__":
    main()
