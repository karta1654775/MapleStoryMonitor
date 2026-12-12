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
from warframe_summary import (
    summarize_warframe,
    normalize_warframe_summary_language,
    _has_untranslated_english_prose,
)
from discord_sender import send_discord, test_discord_webhook


BASE_URL = "https://forums.warframe.com"

OFFICIAL_PATCH_NOTES_INDEX_URL = "https://www.warframe.com/en/patch-notes/pc"
def _localize_official_patch_title(title):
    """將官網英文頁標題轉成繁中論壇慣用標題；公告正文仍由 Gemini 摘要翻譯。"""
    value = re.sub(r"^Warframe:\s*", "", (title or "").strip(), flags=re.I)
    match = re.match(r"^Tau:\s*Hotfix\s+(.+)$", value, re.I)
    if match:
        return f"《世外桃源》──熱修 {match.group(1).strip()}"
    match = re.match(r"^Update\s+(\d+):\s*Tau$", value, re.I)
    if match:
        return f"《世外桃源》──更新 {match.group(1)}"
    return title


OFFICIAL_PATCH_NOTES_FORUM_URLS = {
    "45-0-0": "https://forums.warframe.com/topic/1534662-%E3%80%8A%E4%B8%96%E5%A4%96%E6%A1%90%E6%BA%90%E3%80%8B%E2%94%80%E2%94%80%E6%9B%B4%E6%96%B0-45/",
    "45-0-1": "https://forums.warframe.com/topic/1535663-%E3%80%8A%E4%B8%96%E5%A4%96%E6%A1%90%E6%BA%90%E3%80%8B%E2%94%80%E2%94%80%E7%86%B1%E4%BF%AE-4501/",
}


def _parse_official_patch_notes_page(url, html=None):
    """讀取 Digital Extremes 官方網站 PC 更新日誌；正文可能是英文，交由 Gemini 翻譯。"""
    if html is None:
        response = SESSION.get(url, timeout=60)
        response.raise_for_status()
        html = response.text
    soup = BeautifulSoup(html, "html.parser")
    title = ""
    og_title = soup.select_one("meta[property='og:title']")
    if og_title:
        title = og_title.get("content", "").strip()
    if not title:
        for selector in ("main h3", "main h2", "h1", "h2", "h3"):
            node = soup.select_one(selector)
            if node:
                title = node.get_text(" ", strip=True)
                if title:
                    break
    candidates = []
    for selector in ("article", "main", "[class*='patch-note']", "[class*='patchNote']", "[class*='content']"):
        for node in soup.select(selector):
            if len(node.get_text(" ", strip=True)) > 300:
                candidates.append((len(node.get_text(" ", strip=True)), node))
    if not candidates:
        raise RuntimeError(f"官方更新日誌頁找不到有效正文：{url}")
    _, node = max(candidates, key=lambda pair: pair[0])
    body = clean_html(str(node))
    if len(body) < 300 or _is_forum_challenge_page(title, body):
        raise RuntimeError(f"官方更新日誌正文無效：{url}；正文 {len(body)} 字元")
    discussion_url = ""
    for anchor in soup.select("a[href]"):
        href = anchor.get("href", "")
        label = anchor.get_text(" ", strip=True).lower()
        if "forums.warframe.com/topic/" in href and (
            "discuss in our forums" in label or "在論壇討論" in label
        ):
            discussion_url = normalize_url(href)
            break
    return title or url.rstrip("/").split("/")[-1], body, discussion_url


def get_official_patch_notes_topics():
    """以 Digital Extremes 官網 PC 更新日誌索引作為論壇失效時的正式備援。"""
    response = SESSION.get(OFFICIAL_PATCH_NOTES_INDEX_URL, timeout=60)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    urls = []
    for anchor in soup.select("a[href*='/patch-notes/pc/']"):
        absolute = urljoin("https://www.warframe.com", anchor.get("href", ""))
        parts = urlsplit(absolute)
        if parts.netloc.lower() != "www.warframe.com":
            continue
        if not re.search(r"/(?:en|zh-hant)/patch-notes/pc/[^/]+/?$", parts.path, re.I):
            continue
        canonical = urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))
        if canonical not in urls:
            urls.append(canonical)
    # 只掃描最新主線更新及其後續熱修，避免論壇長期封鎖期間把舊版本歷史紀錄整批補發。
    latest_main_index = next(
        (
            index for index, official_url in enumerate(urls)
            if re.search(r"/\d+-\d+-0$", urlsplit(official_url).path)
        ),
        None,
    )
    urls = urls[:latest_main_index + 1] if latest_main_index is not None else urls[:20]
    items = []
    seen = load_seen()
    for official_url in urls:
        try:
            title, body, discussion_url = _parse_official_patch_notes_page(official_url)
            slug = urlsplit(official_url).path.rstrip("/").split("/")[-1]
            version_digits = re.sub(r"\D", "", slug)
            previously_seen_url = next(
                (seen_url for seen_url in seen if version_digits and version_digits in unquote(seen_url)),
                "",
            )
            forum_key = OFFICIAL_PATCH_NOTES_FORUM_URLS.get(slug) or previously_seen_url
            items.append({
                "title": title,
                "url": forum_key or official_url,
                "source_url": official_url,
                "content": "",
            })
        except Exception as error:
            print(f"官方網站更新日誌項目讀取失敗：{official_url} / {error}")
    if not items:
        raise RuntimeError("官方網站 PC 更新日誌索引未解析到可用公告")
    print(f"Digital Extremes 官方網站 PC 更新日誌備援取得 {len(items)} 篇。")
    return items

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


def _traditional_chinese_char_count(value):
    return len(re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]", value or ""))


def _is_forum_challenge_page(title, body):
    sample = f"{title or ''}\n{(body or '')[:1200]}".lower()
    markers = (
        "請稍候", "请稍候", "please wait", "just a moment",
        "checking your browser", "verify you are human",
        "enable javascript", "javascript is disabled", "cloudflare",
    )
    return any(marker in sample for marker in markers)


def _validate_traditional_forum_content(title, body, min_chars=350, min_cjk=80):
    body = (body or "").strip()
    cjk = _traditional_chinese_char_count(body)
    if _is_forum_challenge_page(title, body):
        raise RuntimeError(f"偵測到防護／等待頁，不是公告正文；標題={title!r}，正文={len(body)} 字元")
    if len(body) < min_chars or cjk < min_cjk:
        raise RuntimeError(
            f"繁中論壇正文未達門檻：{len(body)} 字元、繁中字數 {cjk}"
        )
    return cjk


def _parse_topic_html(url, html):
    soup = BeautifulSoup(html, "html.parser")
    title = _topic_title_from_soup(soup, url.rstrip("/").split("/")[-1])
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
        candidates = soup.select("main, .ipsLayout_content, #ipsLayout_mainArea, article")
        candidates = [x for x in candidates if len(x.get_text(" ", strip=True)) > 120]
        body = clean_html(str(max(candidates, key=lambda el: len(el.get_text(" ", strip=True))))) if candidates else ""
    return title, body


def _reader_text_to_title_body(raw):
    raw = (raw or "").replace("\r\n", "\n").strip()
    if not raw:
        raise RuntimeError("Reader 回傳空白內容")
    title = ""
    title_match = re.search(r"(?im)^Title:\s*(.+)$", raw)
    if title_match:
        title = title_match.group(1).strip()
    marker = re.search(r"(?im)^Markdown Content:\s*$", raw)
    if marker:
        raw = raw[marker.end():].strip()
    else:
        raw = re.sub(r"(?im)^(Title|URL|Published Time|Description):.*\n?", "", raw).strip()
    heading = re.search(r"(?m)^#{1,2}\s+(.+)$", raw)
    if not title and heading:
        title = heading.group(1).strip()
    if heading and heading.start() < 300:
        raw = raw[heading.end():].strip()
    return title, raw.strip()


def _read_forum_page_via_reader(url):
    """用多種 Reader 引擎讀取同一篇繁中論壇頁，且拒絕 Cloudflare 等待頁。"""
    errors = []
    for engine in ("browser", "cf-browser-rendering", "direct"):
        try:
            reader_url = "https://r.jina.ai/" + url
            headers = {
                "Accept": "text/plain",
                "X-Engine": engine,
                "X-Timeout": "120",
                "X-Respond-With": "markdown",
                "X-Cache-Tolerance": "0",
                "X-Locale": "zh-TW",
            }
            response = requests.get(reader_url, headers=headers, timeout=150)
            response.raise_for_status()
            title, body = _reader_text_to_title_body(response.text)
            cjk = _validate_traditional_forum_content(title, body)
            print(
                f"  Jina Reader 引擎 {engine} 取得繁中論壇正文："
                f"{len(body):,} 字元，繁中字數 {cjk:,}。"
            )
            return title, body
        except Exception as error:
            errors.append(f"{engine}: {error}")
            print(f"  Jina Reader 引擎 {engine} 未取得有效正文：{error}")

    raise RuntimeError("所有 Reader 引擎均未取得可驗證的繁中論壇正文；" + " | ".join(errors))


def _read_forum_page_via_google_translate(url):
    """最後備援仍讀取同一篇 forums.warframe.com 頁面，透過 Google 網頁翻譯代理取回。"""
    parsed = urlsplit(url)
    translated_url = (
        f"https://{parsed.netloc.replace('.', '-')}.translate.goog{parsed.path}"
        "?_x_tr_sl=auto&_x_tr_tl=zh-TW&_x_tr_hl=zh-TW"
    )
    response = requests.get(translated_url, headers=HEADERS, timeout=90)
    response.raise_for_status()
    title, body = _parse_topic_html(url, response.text)
    cjk = _validate_traditional_forum_content(title, body)
    print(
        f"  Google 翻譯代理取得論壇正文：{len(body):,} 字元，繁中字數 {cjk:,}。"
    )
    return title, body


TRADITIONAL_OFFICIAL_PATCH_NOTES_BY_TOPIC_ID = {
    "1534662": "https://www.warframe.com/zh-hant/patch-notes/pc/45-0-0",
    "1535663": "https://www.warframe.com/zh-hant/patch-notes/pc/45-0-1",
}


def _read_official_traditional_patch_notes(topic_url):
    """論壇被封鎖時，測試官方 zh-Hant 版本頁是否提供同版繁中正文。"""
    path = unquote(urlsplit(topic_url).path)
    match = re.search(r"/topic/(\d+)-", path)
    if not match or match.group(1) not in TRADITIONAL_OFFICIAL_PATCH_NOTES_BY_TOPIC_ID:
        raise RuntimeError("這篇論壇主題沒有對應的官方繁中更新頁")
    localized_url = TRADITIONAL_OFFICIAL_PATCH_NOTES_BY_TOPIC_ID[match.group(1)]
    response = SESSION.get(localized_url, timeout=60)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    for tag in soup(["script", "style", "noscript", "nav", "footer", "header"]):
        tag.decompose()

    candidates = []
    for selector in (
        "article", "main", "[class*='patch-note']", "[class*='patchNote']",
        "[class*='content']", "[class*='Content']", ".prose"
    ):
        for node in soup.select(selector):
            text = node.get_text("\n", strip=True)
            if len(text) > 300:
                candidates.append((len(text), node))
    if not candidates:
        raise RuntimeError(f"官方繁中更新頁找不到正文容器：{localized_url}")

    _, article = max(candidates, key=lambda pair: pair[0])
    body = clean_html(str(article))
    title = _topic_title_from_soup(soup, localized_url.rstrip("/").split("/")[-1])
    cjk = _traditional_chinese_char_count(body)
    if len(body) < 350 or cjk < 80 or _is_forum_challenge_page(title, body):
        raise RuntimeError(
            f"官方 zh-Hant 更新頁未回傳有效繁中正文：標題={title!r}，"
            f"正文={len(body)} 字元，繁中字數 {cjk}"
        )
    print(
        f"  官方 zh-Hant 更新頁備援成功：{len(body):,} 字元，繁中字數 {cjk:,}。"
    )
    return title, body


def _read_forum_page_via_public_proxy(url):
    """嘗試公開 HTML 代理讀取原始繁中論壇主題；只接受通過繁中正文驗證的回應。"""
    proxies = [
        (
            "AllOrigins",
            "https://api.allorigins.win/raw",
            {"url": url},
        ),
        (
            "CorsProxy",
            "https://corsproxy.io/",
            {"url": url},
        ),
        (
            "CodeTabs",
            "https://api.codetabs.com/v1/proxy",
            {"quest": url},
        ),
    ]
    errors = []
    for name, endpoint, params in proxies:
        try:
            response = requests.get(
                endpoint,
                params=params,
                headers=HEADERS,
                timeout=90,
            )
            response.raise_for_status()
            title, body = _parse_topic_html(url, response.text)
            cjk = _validate_traditional_forum_content(title, body)
            print(
                f"  {name} 取得繁中論壇正文：{len(body):,} 字元，繁中字數 {cjk:,}。"
            )
            return title, body
        except Exception as error:
            errors.append(f"{name}: {error}")
            print(f"  {name} 未取得有效繁中正文：{error}")
    raise RuntimeError("公開代理均未取得可驗證正文；" + " | ".join(errors))


def extract_topic(url):
    """以指定繁中論壇主題頁為唯一內容來源；封鎖頁與短節錄一律拒絕。"""
    url = normalize_url(url)
    direct_error = ""
    try:
        response = SESSION.get(url, timeout=35)
        response.raise_for_status()
        title, body = _parse_topic_html(url, response.text)
        cjk = _validate_traditional_forum_content(title, body)
        print(f"  直接取得繁中論壇正文：{len(body):,} 字元；繁中字數 {cjk:,}。")
        return title, body
    except Exception as error:
        direct_error = str(error)

    print(f"  直接讀取繁中論壇失敗，改用代讀方式：{direct_error}")
    reader_error = ""
    try:
        return _read_forum_page_via_reader(url)
    except Exception as error:
        reader_error = str(error)
        print(f"  Reader 無法取得有效內容，嘗試論壇頁代理：{reader_error}")

    google_error = ""
    try:
        return _read_forum_page_via_google_translate(url)
    except Exception as error:
        google_error = str(error)
        print(f"  Google 代理讀取失敗，測試官方 zh-Hant 更新頁：{google_error}")

    localized_error = ""
    try:
        return _read_official_traditional_patch_notes(url)
    except Exception as error:
        localized_error = str(error)
        print(f"  官方 zh-Hant 更新頁不合格，測試公開論壇代理：{localized_error}")

    try:
        return _read_forum_page_via_public_proxy(url)
    except Exception as error:
        raise RuntimeError(
            f"繁中論壇頁無法取得可驗證正文。直接讀取：{direct_error}；"
            f"Reader：{reader_error}；Google 代理：{google_error}；"
            f"官方 zh-Hant：{localized_error}；公開代理：{error}"
        )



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
    """優先讀繁中論壇分類頁；論壇被 Cloudflare 阻擋時改讀官方網站 PC 更新日誌索引。"""
    try:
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
            if title.lower() in {"next", "previous", "share", "report"}:
                continue
            seen_urls.add(url)
            items.append({"title": title, "url": url, "content": ""})
        if items:
            print(f"繁中官方 PC 更新日誌分類頁抓到 {len(items)} 個主題。")
            return items
    except Exception as direct_error:
        print(f"繁中分類頁直接讀取失敗：{direct_error}")
    try:
        _, markdown = _read_forum_page_via_reader(FORUM_LISTING_URL)
        items = []
        seen_urls = set()
        link_pattern = re.compile(
            r"\[([^\]]{2,180})\]\((https?://forums\.warframe\.com/topic/\d+-[^)\s]+)\)"
        )
        for match in link_pattern.finditer(markdown):
            title = match.group(1).strip()
            url = normalize_url(match.group(2))
            if title and url and url not in seen_urls:
                seen_urls.add(url)
                items.append({"title": title, "url": url, "content": ""})
        if items:
            print(f"繁中官方 PC 更新日誌分類頁（Reader）抓到 {len(items)} 個主題。")
            return items
    except Exception as reader_error:
        print(f"Reader 無法讀取繁中分類頁：{reader_error}")
    print("論壇來源不可用，改讀 Digital Extremes 官方網站更新日誌索引。")
    return get_official_patch_notes_topics()



def get_new_topics(seen):
    """合併 RSS 與官方論壇列表，去重後只回傳未記錄的主題。"""
    by_url = {}
    rss_ok = False
    listing_ok = False

    try:
        response = SESSION.get(RSS_URL, timeout=35)
        response.raise_for_status()
        rss_ok = True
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
            listing_ok = True
            by_url.setdefault(item["url"], item)
    except Exception as e:
        print(f"官方 PC Update Notes 列表備援失敗：{e}")

    if not rss_ok and not listing_ok:
        raise RuntimeError("RSS、官方論壇分類頁及官方網站更新日誌索引均無法讀取；本輪視為來源失敗，不得判定為沒有新公告。")

    new_items = [item for url, item in by_url.items() if url not in seen]
    # Try to process older unseen topics before newer ones.
    return list(reversed(new_items))


def _is_major_update_title(title):
    """大型版本更新若 RSS 只回傳短摘要，不能把摘要誤當完整公告發送。"""
    return bool(re.search(r"(?:更新|update)\s*\d+", title or "", re.IGNORECASE))


def _process_topic(item, seen, update_seen=True, official_fallback_url=""):
    """只以使用者指定的繁中論壇主題頁作摘要來源；英文官方頁不再作備援。"""
    url = normalize_url(item.get("url", ""))
    source_url = normalize_url(item.get("source_url") or url)
    title = item.get("title", "") or url
    try:
        if urlsplit(source_url).netloc.lower() == "www.warframe.com":
            page_title, body, _ = _parse_official_patch_notes_page(source_url)
            page_title = _localize_official_patch_title(page_title)
        else:
            page_title, body = extract_topic(source_url)
        if page_title:
            title = page_title
    except Exception as error:
        print(f"  繁中論壇主題正文讀取失敗；不改抓英文來源、不發送：{error}")
        return False

    chinese_count = _traditional_chinese_char_count(body)
    if not body or len(body) < 300 or _is_forum_challenge_page(title, body):
        print(f"  官方更新日誌正文不足或來源回傳防護頁，跳過且不標記已讀：{source_url}")
        return False

    if _is_major_update_title(title) and len(body) < 5000:
        print(
            f"  大型版本更新正文只有 {len(body)} 字元；"
            "未達完整公告門檻，跳過且不標記已讀。"
        )
        return False

    source_label = (
        "Digital Extremes 官方網站 PC 更新日誌"
        if urlsplit(source_url).netloc.lower() == "www.warframe.com"
        else "繁中官方論壇主題頁"
    )
    print(f"  摘要來源：{source_label}；正文 {len(body):,} 字元。")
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
    failed = 0
    for item in new_items:
        if success >= MAX_NEW_PER_RUN:
            print(f"達到單輪上限 {MAX_NEW_PER_RUN} 篇，本輪結束。")
            break
        try:
            if _process_topic(item, seen, update_seen=True):
                success += 1
            else:
                failed += 1
        except Exception as error:
            failed += 1
            print(f"  處理失敗：{item.get('url')} / {error}")

    print(f"本輪成功發送 {success} 篇、失敗 {failed} 篇；seen 共 {len(seen)} 筆。")
    if failed:
        raise SystemExit(f"本輪有 {failed} 篇公告未能完成摘要／發送，Workflow 標記失敗以便 Watchdog 察覺。")
    return success



def run_simulate():
    """優先從繁中 PC 更新日誌分類頁取得最新公告，成功發送測試但不修改 seen。"""
    print("\n=== 模擬模式：以繁中「更新日誌（PC）」分類頁最新公告測試（不修改 seen.json） ===")

    item = None
    try:
        # Invision 論壇分類頁預設依最新發文排序，第一個主題即最新公告。
        topics = get_forum_listing_topics()
        if topics:
            item = topics[0]
            print(f"[SIMULATE-SOURCE] 使用繁中官方分類頁，解析到 {len(topics)} 篇主題。")
    except Exception as error:
        print(f"繁中官方分類頁讀取失敗，改用 RSS 備援：{error}")

    if item is None:
        try:
            topics = get_new_topics(set())
            if topics:
                # get_new_topics returns oldest -> newest; the final item is latest.
                item = topics[-1]
                print("[SIMULATE-SOURCE] 分類頁不可用，改用繁中 RSS 備援。")
        except Exception as error:
            print(f"繁中論壇 RSS/列表讀取失敗：{error}")

    if item is None:
        print("[SIMULATE-FAILED] 分類頁與 RSS 均無法取得公告；本次沒有發送。")
        return False

    print(f"[SIMULATE] {item['title']}\\n{item['url']}")
    print(f"列表摘要長度：{len(item.get('content', '') or '')} 字元。")
    sent = _process_topic(item, load_seen(), update_seen=False)
    if not sent:
        print("[SIMULATE-FAILED] 公告讀取、摘要或 Discord 發送未成功。")
    else:
        print("[SIMULATE-SENT] 測試公告已發送；seen.json 未修改。")
    return sent



def run_discord_test():
    """獨立驗證 Discord Webhook；不讀取公告、不呼叫 Gemini、不修改 seen。"""
    timestamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    message = (
        "🧪 **Warframe Discord Webhook 測試**\\n"
        "這是一則由 GitHub Actions 觸發的連線測試訊息。\\n"
        "用途：確認 Discord 是否成功建立訊息；不代表官方公告來源或 simulate 已修復。\\n"
        f"執行時間：{timestamp}"
    )
    ok = test_discord_webhook("warframe", message)
    if ok:
        print("[WEBHOOK-TEST-SENT] Discord 已確認建立測試訊息。")
    else:
        print("[WEBHOOK-TEST-FAILED] Discord 未確認建立測試訊息。")
    return ok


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


def _validate_manual_summary(summary, source_basis):
    """驗證人工核對摘要，並套用繁中官方譯名後才可發送。"""
    summary = normalize_warframe_summary_language((summary or "").strip())
    source_basis = (source_basis or "").strip()
    required_sections = ("📌 重點摘要", "⚖️ 改動與調整", "🐛 修正的問題", "🔗 更多資訊")
    if not all(section in summary for section in required_sections):
        raise RuntimeError("人工摘要缺少必要區塊")
    cjk = _traditional_chinese_char_count(summary)
    if len(summary) < 250 or cjk < 160:
        raise RuntimeError(f"人工摘要繁中內容不足：{len(summary)} 字元、繁中字數 {cjk}")
    if _has_untranslated_english_prose(summary):
        raise RuntimeError("人工摘要仍含未翻譯的英文敘述，拒絕發送")
    if not source_basis:
        raise RuntimeError("人工摘要未標示來源依據")
    return summary, source_basis, cjk


def _topic_id_from_url(url):
    match = re.search(r"/topic/(\d+)-", urlsplit(normalize_url(url)).path)
    return match.group(1) if match else ""


def _load_manual_summary_overrides():
    """讀取已人工核對的繁中摘要；以官方主題 ID 精準對應，不受網址 slug 差異影響。"""
    path = Path("warframe_manual_summaries.json")
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        result = {}
        for item in data.get("items", []):
            if not isinstance(item, dict) or not item.get("summary_override"):
                continue
            topic_id = _topic_id_from_url(item.get("url", ""))
            if topic_id:
                result[topic_id] = item
        return result
    except Exception as error:
        print(f"人工核對摘要清單讀取失敗，將改走原文讀取：{error}")
        return {}


def run_selected_topics(raw_value, manual_summary="", manual_source_basis="", manual_title=""):
    """依指定網址發送；可使用精確主題 ID 對應的核對摘要或單篇人工摘要覆寫。"""
    urls = parse_selected_topic_urls(raw_value)
    if not urls:
        print(
            "沒有可發送的指定公告。請在 GitHub Actions 的「topic_urls」欄位貼上"
            "一篇或多篇 https://forums.warframe.com/topic/... 網址。"
        )
        raise SystemExit(2)

    manual_summary = (manual_summary or "").strip()
    manual_source_basis = (manual_source_basis or "").strip()
    manual_title = (manual_title or "").strip()
    if manual_summary and len(urls) != 1:
        raise SystemExit("人工摘要覆寫一次只能搭配一篇指定公告，避免摘要套用到錯誤網址。")

    overrides = _load_manual_summary_overrides()
    if manual_summary:
        overrides[_topic_id_from_url(urls[0])] = {
            "url": urls[0],
            "title": manual_title or urls[0],
            "summary_override": manual_summary,
            "source_basis": manual_source_basis,
        }

    print(f"\n=== 手動指定公告模式：收到 {len(urls)} 篇，依輸入順序發送 ===")
    seen = load_seen()
    success = 0
    failed = 0

    # 不先讀取 RSS：指定網址應獨立處理，不應因分類頁/RSS 403 而受影響。
    for index, url in enumerate(urls, start=1):
        print(f"\n[{index}/{len(urls)}] 指定公告：{url}")
        override = overrides.get(_topic_id_from_url(url))

        try:
            if override:
                title = str(override.get("title") or manual_title or url).strip()
                summary, source_basis, cjk = _validate_manual_summary(
                    override.get("summary_override", ""),
                    override.get("source_basis", ""),
                )
                print(
                    f"[SELECTED-SOURCE] 使用已核對繁中摘要；"
                    f"依據={source_basis}；{len(summary):,} 字元、繁中字數 {cjk:,}"
                )
                if not send_discord("warframe", title, summary, url):
                    raise RuntimeError("Discord 發送失敗")
                seen.add(url)
                save_seen(seen)
                print(f"[SELECTED-MANUAL-SENT] {title}")
                success += 1
                continue

            item = {"title": "", "url": url, "content": ""}
            # No matching override: attempt to fetch this specific official topic only.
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
    """逐篇補發指定公告；支援經人工核對的繁中摘要覆寫。"""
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
    except Exception as error:
        print(f"補發清單格式錯誤：{error}")
        return False

    seen = load_seen()
    pending = []
    failed = False
    required_sections = ("📌 重點摘要", "⚖️ 改動與調整", "🐛 修正的問題", "🔗 更多資訊")

    for index, item in enumerate(items):
        forum_url = item["url"]
        force = bool(item.get("force", False))
        if forum_url in seen and not force:
            print(f"[SEEN] 已經發送過，略過：{forum_url}")
        else:
            try:
                title = str(item.get("title") or forum_url).strip()
                summary = str(item.get("summary_override") or "").strip()
                source_basis = str(item.get("source_basis") or "").strip()

                if summary:
                    # 人工摘要也套用繁中官方術語正規化，避免舊資料再次以英文任務名稱發送。
                    summary = normalize_warframe_summary_language(summary)
                    if not all(section in summary for section in required_sections):
                        raise RuntimeError("人工摘要缺少必要區塊")
                    cjk = _traditional_chinese_char_count(summary)
                    if len(summary) < 250 or cjk < 160:
                        raise RuntimeError(
                            f"人工摘要繁中內容不足：{len(summary)} 字元、繁中字數 {cjk}"
                        )
                    if _has_untranslated_english_prose(summary):
                        raise RuntimeError("補發摘要仍含未翻譯的英文敘述，拒絕發送")
                    if not source_basis:
                        raise RuntimeError("人工摘要未標示來源依據")
                    print(
                        f"[REPLAY-SOURCE] 使用核對後繁中摘要；"
                        f"依據={source_basis}；{len(summary):,} 字元、繁中字數 {cjk:,}"
                    )
                else:
                    # Default replay path: read the actual Traditional Chinese forum page.
                    title, body = extract_topic(forum_url)
                    cjk = _validate_traditional_forum_content(title, body)
                    if _is_major_update_title(title) and len(body) < 5000:
                        raise RuntimeError(f"大型更新正文不完整：僅 {len(body)} 字元")
                    print(
                        f"[REPLAY-SOURCE] 繁中論壇原文 {len(body):,} 字元；"
                        f"繁中字數 {cjk:,}；標題={title}"
                    )
                    summary = summarize_warframe(title, body, forum_url)
                    if not summary:
                        raise RuntimeError("Gemini 摘要失敗")

                if not send_discord("warframe", title, summary, forum_url):
                    raise RuntimeError("Discord 發送失敗")

                seen.add(forum_url)
                save_seen(seen)
                print(f"[REPLAY-SENT] {title}")

            except Exception as error:
                print(f"[REPLAY-FAILED] {forum_url} / {error}")
                pending.append(item)
                failed = True

        remaining = pending + items[index + 1:]
        queue_path.write_text(
            json.dumps({"items": remaining}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    remaining = json.loads(queue_path.read_text(encoding="utf-8")).get("items", [])
    print(f"補發結束：尚待重試 {len(remaining)} 篇。")
    return not failed and not remaining



def main():
    if "--test-discord" in sys.argv:
        if not run_discord_test():
            raise SystemExit(1)
        return

    if "--send-selected" in sys.argv:
        raw_value = os.getenv("WARFRAME_SELECTED_TOPICS", "")
        run_selected_topics(
            raw_value,
            manual_summary=os.getenv("WARFRAME_SELECTED_SUMMARY_OVERRIDE", ""),
            manual_source_basis=os.getenv("WARFRAME_SELECTED_SOURCE_BASIS", ""),
            manual_title=os.getenv("WARFRAME_SELECTED_TITLE", ""),
        )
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
        if not run_simulate():
            raise SystemExit(1)
        return

    print("請使用 --scan-once 正常掃描、--send-pending 補發未讀公告、--simulate 測試最新一篇、--send-selected 發送指定多篇，或 --replay-file 依清單補發。")


if __name__ == "__main__":
    main()
