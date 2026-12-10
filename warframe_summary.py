"""Warframe 官方論壇更新日誌摘要。

短公告使用單次摘要；大型改版先分段盤點，再合併成最終懶人包。
避免單一超長 Prompt 導致 Gemini 忽略後段內容或輸出被截斷。
"""

import re

from ai_summary import _api_key, _summarize_with_fallback


REQUIRED_SECTIONS = [
    "📌 重點摘要",
    "⚖️ 改動與調整",
    "🐛 修正的問題",
    "🔗 更多資訊",
]

# 文章分段大小；大型改版每段獨立讀取，再彙整。
CHUNK_SIZE_CHARS = 18000
MULTI_PASS_THRESHOLD = 28000
CHUNK_OUTPUT_TOKENS = 3000
FINAL_OUTPUT_TOKENS = 9000
SINGLE_OUTPUT_TOKENS = 6000


def _split_long_text(text, limit):
    parts = []
    remaining = text
    separators = "\n。！？；"
    while len(remaining) > limit:
        cut = limit
        lower = max(1, limit - 700)
        for i in range(limit, lower, -1):
            if remaining[i - 1] in separators:
                cut = i
                break
        parts.append(remaining[:cut])
        remaining = remaining[cut:]
    if remaining:
        parts.append(remaining)
    return parts


def split_source_into_chunks(body, limit=CHUNK_SIZE_CHARS):
    """依段落分割全文；單一超長段落再依標點切開，不丟棄尾端文字。"""
    lines = (body or "").splitlines()
    if not lines:
        return _split_long_text(body or "", limit)

    chunks = []
    current = ""

    for line in lines:
        if len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(_split_long_text(line, limit))
            continue

        candidate = f"{current}\n{line}" if current else line
        if len(candidate) <= limit:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = line

    if current:
        chunks.append(current)

    # Preserve any whitespace-only or unusual source remainder safely.
    return [chunk for chunk in chunks if chunk.strip()]


def build_warframe_prompt(title, body, url):
    return f"""你是 Warframe 繁體中文官方論壇「更新日誌（PC）」的 Discord 懶人包整理助手。
請把公告整理成玩家容易閱讀、資訊完整的懶人包。只根據原文，不推測、不加入外部資料。

【貼文資訊】
標題：{title}
官方論壇來源：{url}

【官方論壇原文】
{body}

【固定輸出格式：四個區塊都必須存在】

📌 重點摘要
- 先整理本次最重要的 3～8 項；大型改版可依資訊量增加。
- 優先說明新增內容、主要玩法、任務／地圖／系統、重要平衡與玩家必須知道的限制。

⚖️ 改動與調整
- 列出實際數值、機制、平衡、武器、戰甲、Mod、敵人、任務、掉落、獎勵、經濟與平台相關調整。
- 保留原文中的數字、百分比、倍率、持續時間、消耗、冷卻、條件、物品名稱與適用範圍。
- 同一類型可整合，但不可把多項不同數值改動濃縮成「數值平衡調整」。

🐛 修正的問題
- 重要功能性修正必須保留具體影響，例如：任務無法完成、進度遺失、獎勵未發放、物品消失、崩潰、卡死、連線、效能、敵人／技能／裝備異常。
- 多項純視覺、文字或相似 UI 修正可以依系統合併；但不可把所有修正只寫成「修復多項問題」。
- 大型更新的修正項目可以超過 10 點；完整度優先，不要硬限制條數。

🔗 更多資訊
- 列出原文提到的已知問題、回報討論串、補償代碼或其他重要連結。
- 至少附上本篇官方論壇來源：{url}

【完整性規則】
1. 重要玩法、功能、機制、數值、獎勵、限制與重大修正不可漏掉。
2. 若某一區沒有相關內容，明確寫「- 本次沒有相關更新。」
3. 不要把同一項內容重複放進多個區塊。
4. 不要自行推測更新效果、強弱或玩家影響。
5. 不要輸出開場白、分析過程、工作筆記或聊天式結語。
"""


def build_chunk_inventory_prompt(title, url, chunk, index, total):
    return f"""你是 Warframe 官方更新日誌的「逐段資訊盤點」助手。
這是一篇大型更新公告的第 {index}/{total} 段。你只負責完整摘錄本段實際出現的更新項目，之後會把所有段落合併整理。
只依據本段，不推測、不補充外部知識。

【公告】
{title}
官方論壇來源：{url}

【原文第 {index}/{total} 段】
{chunk}

【盤點規則】
- 逐一記錄本段中具體的新內容、玩法、任務、地圖、系統、戰甲、武器、Mod、敵人、掉落、獎勵、活動及平台改動。
- 所有數字、百分比、倍率、持續時間、範圍、成本、冷卻、觸發條件與適用對象都要保留。
- 修正項目要記錄「修正了什麼、影響哪個系統／物品／任務」；崩潰、卡死、進度、獎勵、任務流程、效能、連線與可利用漏洞等問題不可省略。
- 只有純視覺或同類型微小修正才能合併；不同功能問題不可籠統合併。
- 重要英文專有名詞照原文保留，避免自行翻譯錯誤。
- 本段沒有的類型可省略，不要填「沒有」。
- 不要因為其他段落可能有同類項目，就忽略本段的新數值或個別修正。
- 輸出精簡盤點條列，不要寫總結、開場白或結語。
"""


def _validate_warframe_summary(summary):
    if not summary:
        return False
    if not all(section in summary for section in REQUIRED_SECTIONS):
        return False
    if len(summary.strip()) < 180:
        return False

    for index, heading in enumerate(REQUIRED_SECTIONS):
        start = summary.find(heading)
        if start < 0:
            return False
        start += len(heading)
        next_positions = [
            summary.find(next_heading, start)
            for next_heading in REQUIRED_SECTIONS[index + 1:]
            if summary.find(next_heading, start) >= 0
        ]
        end = min(next_positions) if next_positions else len(summary)
        section_text = summary[start:end]
        if not any(line.strip().startswith(("-", "•", "・")) for line in section_text.splitlines()):
            return False
    return True


def _build_final_from_inventory(title, inventory, url):
    return f"""你是 Warframe 繁體中文官方論壇「更新日誌（PC）」的 Discord 懶人包總編輯。
以下資料是同一篇大型更新公告逐段讀取後的完整資訊盤點。請把所有段落整合成一份完整懶人包。
不可只挑前面幾段；必須同時檢查後段資料，將所有重要變更、數值與修正納入。

【公告】
{title}
官方論壇原文：{url}

【全文逐段盤點資料】
{inventory}

【固定輸出格式：四個區塊不可缺少】

📌 重點摘要
- 3～10 點，列出玩家最需要先知道的主要內容；資訊很多可超過 10 點。

⚖️ 改動與調整
- 完整整理所有重要新增內容、任務／玩法／地圖／系統、戰甲、武器、Mod、敵人、數值與機制調整。
- 保留具體數字、百分比、倍率、條件、適用對象與名稱。
- 不同項目不要合併成空泛一句。

🐛 修正的問題
- 依類別分組，但重要功能性修正要逐項保留其問題與修正結果。
- 任務流程、獎勵、進度、崩潰、卡死、效能、連線、可利用漏洞、裝備技能等問題不可省略。
- 只有純視覺、文字或同類型小型修正可以合併。
- 不限制 5～10 點；大型更新可列出更多項目。

🔗 更多資訊
- 列出重要回報／已知問題／補償代碼／官方相關連結。
- 附上官方論壇原文：{url}

【硬性要求】
1. 只使用上方逐段盤點提供的內容；不得新增未出現的資訊。
2. 不可忽略最後幾段的內容，也不可只整理前半篇。
3. 同類項目可以整理在一起，但數字與不同效果不可省略。
4. 四個區塊都必須至少有一個條列；沒有相關內容就明確寫「本次沒有相關更新」。
5. 不要輸出開場白、分析、檢查報告或結語。
"""


def _repair_prompt(title, source_text, url, previous):
    return f"""請重新整理以下 Warframe 官方更新日誌摘要。上一版未通過完整性檢查。
必須完整輸出四個區塊，並讓每區至少有一個條列；不可輸出不完整的半成品。

標題：{title}
官方論壇來源：{url}

【原始依據／逐段盤點】
{source_text}

【上一版僅供辨認遺漏，不可當作唯一依據】
{(previous or "")[:8000]}

格式：
📌 重點摘要
- 主要新增與本次最重要內容

⚖️ 改動與調整
- 具體機制、數值、裝備、任務與系統調整

🐛 修正的問題
- 重要功能性修正；純視覺同類項目可合併

🔗 更多資訊
- 重要連結與官方論壇原文：{url}

完整性比短字數重要；不要捏造，不要只列前幾項。
"""


def summarize_warframe(title, body, url):
    if not _api_key():
        print("Gemini 摘要失敗：未設定 GEMINI_API_KEY")
        return None

    body = (body or "").strip()
    if not body:
        print("Warframe 摘要失敗：官方論壇正文為空。")
        return None

    try:
        print(f"Warframe 原文長度：{len(body):,} 字元。")

        if len(body) > MULTI_PASS_THRESHOLD:
            chunks = split_source_into_chunks(body)
            print(f"大型更新啟用分段盤點：共 {len(chunks)} 段，每段最多 {CHUNK_SIZE_CHARS:,} 字元。")
            inventories = []

            for index, chunk in enumerate(chunks, start=1):
                print(f"盤點第 {index}/{len(chunks)} 段（{len(chunk):,} 字元）...")
                prompt = build_chunk_inventory_prompt(title, url, chunk, index, len(chunks))
                note, model_used = _summarize_with_fallback(
                    prompt, max_output_tokens=CHUNK_OUTPUT_TOKENS
                )
                if not note or len(note.strip()) < 60:
                    print(f"Warframe 第 {index} 段盤點未成功，暫不發送，避免漏掉內容。")
                    return None
                print(f"  第 {index} 段盤點完成：{len(note)} 字元（{model_used}）。")
                inventories.append(f"【第 {index}/{len(chunks)} 段盤點】\n{note}")

            source_for_final = "\n\n".join(inventories)
            final_prompt = _build_final_from_inventory(title, source_for_final, url)
            result, model_used = _summarize_with_fallback(
                final_prompt, max_output_tokens=FINAL_OUTPUT_TOKENS
            )
            print(f"Warframe 大型改版整合摘要模型：{model_used}")
        else:
            source_for_final = body
            prompt = build_warframe_prompt(title, body, url)
            result, model_used = _summarize_with_fallback(
                prompt, max_output_tokens=SINGLE_OUTPUT_TOKENS
            )
            print(f"Warframe 摘要使用模型：{model_used}")

        if _validate_warframe_summary(result):
            print(f"Warframe 摘要完整性檢查通過：{len(result)} 字元。")
            return result

        print("Warframe 摘要未通過完整性檢查，進行一次完整重整...")
        repair = _repair_prompt(title, source_for_final, url, result)
        repaired, repair_model = _summarize_with_fallback(
            repair, max_output_tokens=FINAL_OUTPUT_TOKENS if len(body) > MULTI_PASS_THRESHOLD else SINGLE_OUTPUT_TOKENS
        )
        print(f"Warframe 重整摘要模型：{repair_model}")

        if _validate_warframe_summary(repaired):
            print(f"Warframe 重整後完整性檢查通過：{len(repaired)} 字元。")
            return repaired

        print("Warframe 摘要仍未通過完整性檢查，暫不發送；保留未讀狀態供下次重試。")
        return None

    except Exception as e:
        print(f"Warframe 摘要失敗：{e}")
        return None
