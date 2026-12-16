"""Warframe 官方論壇更新日誌摘要。

短公告使用單次摘要；大型改版先分段盤點，再合併成最終懶人包。
避免單一超長 Prompt 導致 Gemini 忽略後段內容或輸出被截斷。
"""

import re
import time
from urllib.parse import urlsplit
from concurrent.futures import ThreadPoolExecutor, as_completed

from ai_summary import _api_key, _summarize_with_fallback


REQUIRED_SECTIONS = [
    "📌 重點摘要",
    "⚖️ 改動與調整",
    "🐛 修正的問題",
    "🔗 更多資訊",
]

def _is_major_update_title(title):
    """判斷是否為需要大型更新完整性門檻的主線更新標題。"""
    return bool(re.search(r"(?:更新|update)\s*\d+", title or "", re.IGNORECASE))


# 文章分段大小；大型改版每段獨立讀取，再彙整。
CHUNK_SIZE_CHARS = 52000
MULTI_PASS_THRESHOLD = 65000
CHUNK_OUTPUT_TOKENS = 6000
FINAL_OUTPUT_TOKENS = 8192
SINGLE_OUTPUT_TOKENS = 6500
MAX_PARALLEL_CHUNKS = 1
GEMINI_REQUEST_TIMEOUT = 45

# [deploy-scan] 重跑 45.0.0 驗證較長 5xx 退避；只作用於 Warframe 分段摘要。
# [deploy-scan] 再驗證大型主線改動區塊的第一層條列完整性。
# [deploy-scan] 修復大型主線分區整合遇到 503 時重試次數不足；只作用於 Warframe。
# Warframe 單次大型公告的分段摘要會重複呼叫同一組模型。
# 記住本次 Workflow 已成功的模型，後續分段直接從該模型開始，避免反覆掃描已耗盡額度的前序模型。
_WARFRAME_PREFERRED_MODEL = None

# 官方繁中論壇已提供譯名的術語，摘要不得退回英文版名稱。
# 長詞組先替換，避免短詞組先命中造成部分替換。
LOCALIZED_TERM_REPLACEMENTS = [
    ("Mainline 主線更新", "主線更新"),
    ("Mainline update", "主線更新"),
    ("Update 45", "更新 45"),
    ("TennoGen: 桃源", "TennoGen：桃源"),
    ("佩麗塔 Rebellion", "佩麗塔叛亂"),
    ("Perita Rebellion", "佩麗塔叛亂"),
    ("Initiative Fragments", "先機碎片"),
    ("Worldseeders' Oasis", "種世者綠洲"),
    ("Archgun", "Archwing 槍械"),
    ("Archmelee", "Archwing 近戰武器"),
    ("Ante", "前注"),
    ("Rank 5 (Blockbuster)", "等級 5（巨星）"),
    ("桃源 Brysko Bundle", "桃源 Brysko 組合包"),
    ("桃源 Arsenal Bundle", "桃源軍械庫組合包"),
    ("桃源 Complete Collection", "桃源完整組合包"),
    ("Koumei Enshoujo Collection", "Koumei 緣障女組合包"),
    ("TennoGen: Tau", "TennoGen：桃源"),
    ("Operator／Drifter", "指揮官／漂泊者"),
    ("Operator/Drifter", "指揮官／漂泊者"),
    ("Operator", "指揮官"),
    ("Drifter", "漂泊者"),
    ("Dojo", "道場"),
    ("桃源傷害傷害", "桃源傷害"),
    ("Omnia 裂縫", "全紀裂縫"),
    ("Jeldrin 與 Zoff", "潔琳與卓芙"),
    ("鋼鐵之道", "鋼韌之道"),
    ("Rank 5", "等級 5"),
    ("Sensate Tau", "桃源傷害"),
    ("IPS Mods", "衝擊、穿刺、切割（IPS）Mod"),
    ("IPS Mod", "衝擊、穿刺、切割（IPS）Mod"),
    ("Nightwalk 夜間漫步", "夜間漫步"),
    ("Ringway 環道", "環道"),
    ("Kuva Siphon", "赤毒虹吸器"),
    ("Kuva Flood", "赤毒洪潮"),
    ("Kuva Survival", "赤毒生存"),
    ("Fornax Alliance Syndicate", "焚市聯盟集團"),
    ("Cleaving Glaive Syndicate", "劈裂戟集團"),
    ("Sandstorm Survival", "沙暴生存"),
    ("Engineer Defense", "工程防禦"),
    ("Ancient Thumper", "遠古重擊者"),
    ("Jeldrin & Zoff", "潔琳與卓芙"),
    ("Omnia Fissures", "全紀裂縫"),
    ("Origin System", "始源星系"),
    ("Steel Path", "鋼韌之道"),
    ("Prime Legends", "Prime 傳奇"),
    ("Jade Shadows Arcane Collection", "《翠玉遺影》賦能收藏"),
    ("On Call Crew", "隨叫隨到的船員"),
    ("Hunter Synergy", "獵者 協力"),
    ("Primary Compression", "主要壓縮"),
    ("Dual Zoren Prime", "佐倫雙斧 Prime"),
    ("Cedo Prime", "席多 Prime"),
    ("Dabormu Tonfas", "達伯穆拐刃"),
    ("Rain & Shine", "雨晴"),
    ("Three-Eyed Jester", "三眼小丑"),
    ("Jordas Golem", "Jordas 魔像"),
    ("Tau Star Chart", "桃源星圖"),
    ("Tau System", "桃源星系"),
    ("Tau Steel Path", "桃源鋼韌之道"),
    ("Tau damage", "桃源傷害"),
    ("Tau Mods", "桃源傷害 Mod"),
    ("K-Drive", "K 式懸浮板"),
    ("Necramech", "亡骸機甲"),
    ("Atomicycle", "原拓密重機"),
    ("Somachord", "身心和弦琴"),
    ("Moonflesh", "月肉體"),
    ("Nightwalk", "夜間漫步"),
    ("Ringway", "環道"),
    ("Fornax Alliance", "焚市聯盟"),
    ("Cleaving Glaive", "劈裂戟"),
    ("Racket", "追討"),
    ("Mayhem", "搗毀"),
    ("Void Cascade", "虛空連崩"),
    ("Exterminate", "殲滅"),
    ("Harvest", "花粉採收"),
    ("Convoy", "車隊護送"),
    ("Survival", "生存"),
    ("Spy", "間諜"),
    ("Bits", "位元幣"),
    ("Bind", "束縛"),
    ("Marrow", "鑽鑿"),
    ("Rend", "撕裂"),
    ("Riven", "裂罅"),
    ("Vondar", "萬達"),
    ("Dabormu", "達伯穆"),
    ("Natahgasa", "娜塔咖薩"),
    ("Credits", "現金"),
    ("Kuva", "赤毒"),
    ("Mainline", "主線"),
    ("Impact", "衝擊"),
    ("Puncture", "穿刺"),
    ("Slash", "切割"),
    ("Blockbuster", "巨星"),
    ("Fornax", "焚市"),
    ("Perita", "佩麗塔"),
    ("Tau", "桃源"),
]

TRADITIONAL_CHINESE_LANGUAGE_RULES = """【摘要規則：依來源語言處理】
- 若來源是 forums.warframe.com 官方繁體中文論壇：只做濃縮、分類、整理，不翻譯；所有專有名詞、戰甲／武器／Mod／任務／地區／集團／道具／活動名稱，必須照抄論壇原文，不可自行改名、音譯或替換成其他版本譯名。
- 若來源是 warframe.com 官方 PC 更新日誌備援，且正文為英文：必須將公告敘述完整翻譯、濃縮並整理為繁體中文，不可整段保留英文敘述。
- 英文備援來源的專有名詞，優先使用本程式已知的繁體中文官方用語對照；沒有可靠對照時保留英文正式名稱，不得自行臆造譯名。Wiki 詞庫尚未整合前，不得宣稱已完成 Wiki 校對。
- 無論來源語言為何，保留原文中的數字、百分比、倍率、持續時間、消耗、冷卻、條件、物品名稱與適用範圍。
- 敘述可以為了易讀而縮短，但不得改變原意；不要補充外部資料或猜測。
- 不可把官方繁體中文論壇已經使用的專有名詞替換成英文或其他版本譯名。
"""


def normalize_warframe_summary_language(summary):
    """把已知官方繁中譯名套回摘要，避免模型／人工摘要退回英文任務或系統名稱。"""
    result = str(summary or "")
    for source, target in sorted(
        LOCALIZED_TERM_REPLACEMENTS, key=lambda pair: len(pair[0]), reverse=True
    ):
        pattern = r"(?<![A-Za-z])" + re.escape(source) + r"(?![A-Za-z])"
        result = re.sub(pattern, target, result, flags=re.IGNORECASE)
    # 修正中英混寫常見的重複譯名與術語空格。
    result = re.sub(r"焚市（焚市）|焚市\(焚市\)", "焚市", result)
    result = re.sub(r"佩麗塔（佩麗塔）|佩麗塔\(佩麗塔\)", "佩麗塔", result)
    result = re.sub(r"位元幣貨幣", "位元幣", result)
    result = re.sub(r"桃源傷害傷害", "桃源傷害", result)
    result = re.sub(r"世界播種者綠洲", "種世者綠洲", result)
    # 中文句子不需要在中文字詞之間保留英文空格。
    result = re.sub(r"(?<=[\u3400-\u4dbf\u4e00-\u9fff])\s+(?=[\u3400-\u4dbf\u4e00-\u9fff])", "", result)
    return result


def _has_untranslated_english_prose(summary):
    """攔截英文敘述句；英文專有名稱可保留，但不得整段照抄英文內容。"""
    markers = {
        "a", "an", "the", "and", "or", "but", "is", "are", "was", "were",
        "be", "been", "being", "to", "of", "for", "from", "with", "without",
        "in", "on", "at", "by", "as", "this", "that", "these", "those",
        "you", "your", "they", "their", "we", "our", "can", "could", "will",
        "would", "should", "must", "now", "new", "added", "fixed", "increased",
        "decreased", "available", "when", "while", "after", "before", "also",
    }
    for raw_line in (summary or "").splitlines():
        line = re.sub(r"https?://\S+", "", raw_line)
        line = re.sub(r"\[[^\]]+\]\([^)]+\)", "", line)
        words = re.findall(r"\b[A-Za-z]+(?:['’][A-Za-z]+)?\b", line.lower())
        cjk_count = len(re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]", line))
        common_words = len(set(words) & markers)
        # 第一條攔截完整英文句；第二條也攔截「中文開頭 + 大段英文敘述」，
        # 但不會因 Brysko、Prime Resurgence、Sentient 等專有名稱而誤判。
        looks_like_english_prose = (
            (len(words) >= 4 and common_words >= 1 and cjk_count < 8)
            or (len(words) >= 6 and common_words >= 2 and cjk_count < 12)
        )
        if looks_like_english_prose:
            print(f"摘要含有未整理的英文敘述：{raw_line[:120]}", flush=True)
            return True
    return False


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
{TRADITIONAL_CHINESE_LANGUAGE_RULES}

【貼文資訊】
標題：{title}
來源網址（僅供辨識；摘要正文不要輸出）：{url}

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
- 只列出原文實際提到的已知問題、回報討論串、補償代碼或其他重要資訊；若完全沒有，僅保留本標題，不要寫「本次沒有相關更新」或其他填充句。
- 不要在摘要正文附上官方來源網址；Discord 發送器會在結尾統一附加一次。

【完整性規則】
1. 重要玩法、功能、機制、數值、獎勵、限制與重大修正不可漏掉。
2. 若「更多資訊」沒有原文可引用的已知問題、回報討論串、補償代碼或其他重要資訊，保留「🔗 更多資訊」標題即可，不要輸出佔位條列或「本次沒有相關更新」；其他區塊仍須整理實際內容。
3. 不要把同一項內容重複放進多個區塊。
4. 不要自行推測更新效果、強弱或玩家影響。
5. 不要輸出開場白、分析過程、工作筆記或聊天式結語。
"""


def build_chunk_inventory_prompt(title, url, chunk, index, total):
    return f"""你是 Warframe 官方更新日誌的「逐段資訊盤點」助手。
這是一篇大型更新公告的第 {index}/{total} 段。你只負責完整摘錄本段實際出現的更新項目，之後會把所有段落合併整理。
只依據本段，不推測、不補充外部知識。
{TRADITIONAL_CHINESE_LANGUAGE_RULES}

【公告】
{title}
來源網址（僅供辨識；摘要正文不要輸出）：{url}

【原文第 {index}/{total} 段】
{chunk}

【快速盤點規則】
- 這是中間盤點，不是最終懶人包；必須完整盤點本段實際出現的玩家可感知變更，不可只選最吸睛的前幾項。
- 依本段內容分門別類盤點：任務與解鎖條件、星圖／區域／樞紐、任務類型與賞金、玩法系統與小遊戲、集團／聲望／貨幣／資源、戰甲／武器／Prime Access、傷害／Mod／賦能／增幅器、商店／外觀／裝飾、品質改善、效能最佳化及 Bug 修正。
- 大型主線更新要特別注意：不同區域、每種新任務、每個新系統、各集團的解鎖／聲望方式、全部新增裝備類別、傷害機制、經濟與限制條件，都不可被「新增大量內容」一筆帶過。
- 有明確名稱的戰甲、武器、敵人、任務、集團、Mod、賦能、貨幣、獎勵及商店組合包，盡量逐項保留名稱；可以分類，但不能遺漏整個類別。
- 數字、百分比、倍率、等級、持續時間、成本、冷卻、掉落來源、解鎖階級、觸發條件、適用範圍與例外必須保留。
- 修正項目要保留「問題情境＋修正結果」；任務流程、主機遷移、獎勵、進度、崩潰、卡死、效能、連線、技能／裝備異常不可合併成空泛一句。相似的純視覺／文字小修正才可合併。
- 只根據本段原文；未出現的分類不要自行補內容。不可把同一項重複盤點。
- 不要輸出來源網址；最終 Discord 發送器會統一附上一條官方公告連結。
"""


def _section_bullet_count(summary, heading):
    """計算指定區塊的第一層條列數，不把第二層子項目灌入數量。"""
    start = summary.find(heading)
    if start < 0:
        return 0
    start += len(heading)
    next_positions = [
        summary.find(next_heading, start)
        for next_heading in REQUIRED_SECTIONS
        if next_heading != heading and summary.find(next_heading, start) >= 0
    ]
    end = min(next_positions) if next_positions else len(summary)
    return sum(1 for line in summary[start:end].splitlines() if line.startswith("- "))


def _validate_warframe_summary(summary, title="", source_length=0):
    if not summary:
        return False
    if not all(section in summary for section in REQUIRED_SECTIONS):
        return False
    if len(summary.strip()) < 180:
        return False
    if _has_untranslated_english_prose(summary):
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
        # 「更多資訊」可合法為空：保留標題即可，不強迫模型製造佔位條列。
        if heading != "🔗 更多資訊" and not any(
            line.strip().startswith(("-", "•", "・")) for line in section_text.splitlines()
        ):
            return False

    # 大型 Mainline 不能只靠四個標題及少量條列就被判定完整。
    if title and _is_major_update_title(title) and source_length >= MULTI_PASS_THRESHOLD:
        required_bullets = {
            "📌 重點摘要": 8,
            "⚖️ 改動與調整": 12,
            "🐛 修正的問題": 8,
        }
        if len(summary.strip()) < 4800:
            print(f"大型更新摘要過短：{len(summary.strip())}/4800 字元。", flush=True)
            return False
        for heading, minimum in required_bullets.items():
            actual = _section_bullet_count(summary, heading)
            if actual < minimum:
                print(f"大型更新區塊條列不足：{heading} {actual}/{minimum}。", flush=True)
                return False

    return True


def _build_final_from_inventory(title, inventory, url):
    return f"""你是 Warframe 繁體中文官方論壇「更新日誌（PC）」的 Discord 懶人包總編輯。
以下資料是同一篇大型更新公告逐段讀取後的完整資訊盤點。請把所有段落整合成一份完整懶人包。
不可只挑前面幾段；必須同時檢查後段資料，將所有重要變更、數值與修正納入。
{TRADITIONAL_CHINESE_LANGUAGE_RULES}

【公告】
{title}
官方論壇原文：{url}

【全文逐段盤點資料】
{inventory}

【大型 Mainline 更新專用覆蓋清單】
若標題為「更新 N」或 Mainline 主線更新，請逐項對照盤點資料，確認原文有提及的類別都已整理，不能因篇幅長而略過後半篇：
1. 主線任務：前置條件、任務長度、開始方式、完成獎勵及解鎖內容。
2. 新星圖與區域：每個可玩區域、樞紐、移動方式、任務、解鎖階級、敵人等級、鋼鐵之路、裂縫任務及進入限制。
3. 新任務與玩法：逐區整理任務類型、刺殺頭目、賞金、調查／偵探系統、挑戰／升級系統、夜間漫步及卡牌／小遊戲。
4. 集團與經濟：集團名稱、聲望取得與用途、商人、貨幣、資源、兌換、掉落、舊資源處理及限制。
5. 戰甲與裝備：新戰甲、所有新武器種類、Prime Access、武器／戰甲改動及取得方式。
6. 戰鬥系統：新傷害類型、組合方式、異常狀態效果、Mod、賦能、增幅器及 IPS／傷害 Mod 重製。
7. 其他新增：Honoria、Captura、Somachord、TennoGen、商城組合包、裝飾、外觀與其他新增。
8. 品質改善與修正：效能、連線、配對、任務流程、獎勵、戰甲技能、武器、Mod、同伴、介面、外觀及崩潰／指令碼錯誤。

【大型更新篇幅要求】
- 重點摘要至少 7 個具體要點。
- 改動與調整至少 8 個第一層條列，可用粗體子標題分組。
- 修正的問題至少 6 個具體條列，依任務、戰甲／裝備、效能、介面等分類。
- 大型更新摘要可以較長；Discord 發送器會自動分段，不要為了塞進單則訊息刪除重要資訊。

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
- 只列出原文實際提到的重要回報／已知問題／補償代碼／官方相關資訊；若沒有，僅保留標題，不要添加佔位條列。
- 不要在摘要正文附上官方來源網址；Discord 發送器會在結尾統一附加一次。

【硬性要求】
1. 只使用上方逐段盤點提供的內容；不得新增未出現的資訊。
2. 不可忽略最後幾段的內容，也不可只整理前半篇。
3. 同類項目可以整理在一起，但數字與不同效果不可省略。
4. 前三個區塊必須整理實際條列；「🔗 更多資訊」若沒有原文支持的資訊，只保留標題，不得產生佔位文字。
5. 不要輸出開場白、分析、檢查報告或結語。
"""


def _build_final_section_prompt(title, inventory, url, section):
    """大型主線分區整合：避免一次總結把後段或次要系統壓縮掉。"""
    common = f"""你是 Warframe 官方 PC 更新日誌的繁體中文整理編輯。
你正在整理一篇大型主線更新。下方是全文逐段盤點結果，必須以它為唯一依據。
{TRADITIONAL_CHINESE_LANGUAGE_RULES}

【公告】
{title}
官方原文：{url}

【全文逐段盤點】
{inventory}

【共同完整性規則】
- 只整理盤點中確實存在的內容，不推測、不補充外部知識。
- 不可只挑最重要或最前面的段落；必須檢查第 1 段到最後 1 段。
- 保留所有可辨識的名稱、數字、百分比、倍率、持續時間、成本、解鎖條件、適用範圍、取得方式與例外。
- 不要把不同區域、任務、集團、裝備、系統或修正合併成「新增多項內容」等空泛句。
- 以清楚的第一層「- 」條列分開不同主題；每點說明具體內容及玩家需要知道的條件。
- 不可為了達到條列數或篇幅而捏造內容；「🔗 更多資訊」若沒有來源支持的內容，只保留標題，不得輸出佔位條列。
- 只輸出指定區塊，不要輸出其他區塊、開場白、分析或結語。
"""
    specs = {
        "summary": """【本次只生成：📌 重點摘要】
- 至少 8 個第一層條列；若盤點中有更多不同的重要主題，應繼續列出，不要硬限制 8 點。
- 每點需交代具體新增內容、玩法、區域、任務、系統或重要限制，避免只有標題式短句。
- 優先涵蓋主線任務、新區域／星圖、新玩法、集團與經濟、新裝備、戰鬥系統及重要品質改善。
- 目標約 1,200～1,800 個中文字元，完整性優先。
輸出標題必須是：📌 重點摘要""",
        "changes": """【本次只生成：⚖️ 改動與調整】
- 至少 12 個第一層條列；不同區域、任務、玩法、集團、貨幣、戰甲、武器、Mod、傷害機制、商店／外觀及其他系統必須分開整理。
- 每個第一層條列要有具體名稱與說明；重要項目需保留數值、條件、取得方式、解鎖階級、成本及適用範圍。
- 若某個主題包含多個具體子項目，可在該條下使用子項目補充，但不可用子項目取代不同主題的第一層條列。
- 不可只整理前半篇，也不可把同一類不同項目濃縮成一條。
- 目標至少 4,800 個字元；若盤點資訊更多，繼續完整整理。
輸出標題必須是：⚖️ 改動與調整""",
        "fixes": """【本次生成以下兩個區塊，且不可缺少其中任何一個】
🐛 修正的問題
- 至少 8 個第一層條列；優先保留任務流程、進度、獎勵、崩潰、卡死、效能、連線、戰甲技能、武器、Mod、同伴、介面及可利用漏洞等具體修正。
- 每項盡量保留「問題情境＋修正結果」；只有純視覺、文字或高度相似的小型修正可以合併。
- 盤點中有更多重要修正時，不得因條列數或篇幅限制而省略。

🔗 更多資訊
- 只列出原文確實提及的已知問題、回報討論串、補償代碼及其他重要資訊；若沒有，保留標題即可，不要輸出佔位條列。
- 目標合計至少 1,500 個中文字元，完整性優先。
輸出必須包含以上兩個標題，順序不可更動。"""
    }
    if section not in specs:
        raise ValueError(f"未知的大型更新摘要區塊：{section}")
    return common + "\n\n" + specs[section] + "\n"


def _repair_prompt(title, source_text, url, previous):
    return f"""請重新整理以下 Warframe 官方更新日誌摘要。上一版未通過完整性檢查。
必須保留四個區塊標題；前三區須有實際內容。「🔗 更多資訊」若原文沒有相關資料，只保留標題，不可用佔位句湊條列。不可輸出不完整的半成品。
{TRADITIONAL_CHINESE_LANGUAGE_RULES}

標題：{title}
來源網址（僅供辨識；摘要正文不要輸出）：{url}

【原始依據／逐段盤點】
{source_text}

【上一版僅供辨認遺漏，不可當作唯一依據】
{(previous or "")[:8000]}

大型主線更新須比熱修更完整：最終摘要至少 4,800 個字元；重點摘要至少 8 點、改動與調整至少 12 個「第一層」條列、修正至少 8 點。涵蓋任務解鎖、新星圖與區域、各任務類型、集團與經濟、戰甲／武器、傷害／Mod／賦能、商店外觀、效能與各類修正。保留名稱、數字、限制及取得方式；Discord 會自動分段，不要刻意壓短。
【特別注意第一層條列數與篇幅】
- 「⚖️ 改動與調整」不可把多個不同系統／區域／裝備的改動塞進同一個第一層條列，再用子項目代替；每個不同的改動主題都要各自使用以「- 」開頭的第一層條列。
- 若原文有 8 個以上不同改動主題，必須至少列出 8 個第一層條列；可在每條下方補充子項目，但不能用子項目取代第一層項目。
- 不可把多個地區、任務、集團、裝備或系統統稱為「新增內容」；應拆成具體且可獨立理解的項目。
- 摘要不能以剛好達到條列數為目標而過度濃縮；每個要點需保留具體名稱、玩法／機制及必要限制，整體至少 4,800 字元。
- 請在輸出前自行逐行計算四個區塊的第一層條列數與摘要字數，確認「重點摘要至少 7、改動與調整至少 8、修正至少 6、總長至少 4,800 字元」再輸出。不得為湊數加入原文沒有的內容。

格式：
📌 重點摘要
- 主要新增與本次最重要內容

⚖️ 改動與調整
- 具體機制、數值、裝備、任務與系統調整

🐛 修正的問題
- 重要功能性修正；純視覺同類項目可合併

🔗 更多資訊
- 只列出原文實際提及的已知問題或其他重要資訊；若沒有，僅保留標題，不要輸出「本次沒有相關更新」等佔位句。不要在摘要正文貼官方來源網址。

完整性比短字數重要；不要捏造，不要只列前幾項。
"""


def _summarize_warframe_fast(prompt, max_output_tokens, max_models=None, tools=None):
    """Warframe 專用呼叫；對暫時性 5xx 重試，額度錯誤仍立即交由模型備援處理。"""
    global _WARFRAME_PREFERRED_MODEL
    # 大型主線分區整合可能在高負載時連續遇到 503；延長退避窗口。
    # 只重試明確的暫時性 5xx，不重試每日額度耗盡或其他永久錯誤。
    retry_delays = (8, 16, 32, 60, 90, 120)
    for attempt in range(len(retry_delays) + 1):
        try:
            result, model_used = _summarize_with_fallback(
                prompt,
                max_output_tokens=max_output_tokens,
                max_models=max_models,
                timeout=GEMINI_REQUEST_TIMEOUT,
                tools=tools,
                start_from_model=_WARFRAME_PREFERRED_MODEL,
            )
            # 只有成功取得有效摘要才更新模型起點。
            if model_used:
                _WARFRAME_PREFERRED_MODEL = model_used
            return result, model_used
        except Exception as error:
            message = str(error)
            transient_5xx = bool(
                re.search(r"(?:Gemini\\s+)?HTTP\\s+(?:500|502|503|504)\\b", message, re.IGNORECASE)
            )
            if not transient_5xx or attempt >= len(retry_delays):
                raise
            wait_seconds = retry_delays[attempt]
            print(
                "Warframe 摘要整合遇到 Gemini 暫時性 5xx；"
                f"{wait_seconds} 秒後重試（第 {attempt + 2}/{len(retry_delays) + 1} 次）。",
                flush=True,
            )
            time.sleep(wait_seconds)


def _inventory_one_chunk(title, url, chunk, index, total, max_output_tokens=CHUNK_OUTPUT_TOKENS):
    started = time.monotonic()
    print(f"盤點第 {index}/{total} 段（{len(chunk):,} 字元）開始...", flush=True)
    prompt = build_chunk_inventory_prompt(title, url, chunk, index, total)
    note, model_used = _summarize_warframe_fast(
        prompt, max_output_tokens=max_output_tokens
    )
    if not note or len(note.strip()) < 60:
        raise RuntimeError(f"第 {index} 段盤點內容不足")
    elapsed = time.monotonic() - started
    print(
        f"第 {index}/{total} 段盤點完成：{len(note)} 字元；模型 {model_used}；耗時 {elapsed:.1f} 秒。",
        flush=True,
    )
    return index, f"【第 {index}/{total} 段盤點】\n{note}"


# 僅供 Warframe 長篇英文官網備援的分段摘要使用；不影響其他遊戲或一般摘要流程。
# 重新部署時由 Warframe monitor push path 觸發正常掃描；其他設定維持原樣。
def _inventory_one_chunk_with_transient_retry(
    title, url, chunk, index, total, max_output_tokens=CHUNK_OUTPUT_TOKENS
):
    """只對 Gemini 暫時性 5xx 重試單一分段；不重試每日額度或其他永久錯誤。"""
    # Lite 偶發 503 可能持續數十秒；保留每日額度／永久錯誤的立即停止，
    # 但對暫時性 5xx 採漸進退避，避免單一分段失敗使整篇大型公告作廢。
    delays = (8, 16, 32, 60)
    for attempt in range(len(delays) + 1):
        try:
            return _inventory_one_chunk(
                title, url, chunk, index, total,
                max_output_tokens=max_output_tokens,
            )
        except Exception as error:
            message = str(error)
            transient_5xx = bool(re.search(r"Gemini HTTP 5(?:00|02|03|04)", message))
            if not transient_5xx or attempt >= len(delays):
                raise
            wait_seconds = delays[attempt]
            print(
                f"第 {index}/{total} 段遇到 Gemini 暫時性 5xx；"
                f"{wait_seconds} 秒後重試分段（第 {attempt + 2}/{len(delays) + 1} 次）。",
                flush=True,
            )
            time.sleep(wait_seconds)


def summarize_warframe(title, body, url, source_language="zh-TW"):
    if not _api_key():
        print("Gemini 摘要失敗：未設定 GEMINI_API_KEY", flush=True)
        return None

    body = (body or "").strip()
    if not body:
        print("Warframe 摘要失敗：官方論壇正文為空。", flush=True)
        return None

    started = time.monotonic()
    try:
        print(f"Warframe 原文長度：{len(body):,} 字元。", flush=True)

        # 英文備援公告即使只有中等長度，也先分段翻譯盤點，避免單次摘要被 MAX_TOKENS 截斷。
        large_mainline = bool(
            title and _is_major_update_title(title) and len(body) >= MULTI_PASS_THRESHOLD
        )
        english_fallback_multipass = source_language == "en" and len(body) > 8000
        use_multipass = len(body) > MULTI_PASS_THRESHOLD or english_fallback_multipass
        if use_multipass:
            chunk_limit = 12000 if english_fallback_multipass else CHUNK_SIZE_CHARS
            chunk_output_tokens = 3600 if english_fallback_multipass else CHUNK_OUTPUT_TOKENS
            chunks = split_source_into_chunks(body, limit=chunk_limit)
            print(
                f"{'英文備援公告' if english_fallback_multipass else '大型更新'}啟用分段盤點：共 {len(chunks)} 段，"
                f"每段最多 {chunk_limit:,} 字元，同時處理 {MAX_PARALLEL_CHUNKS} 段。",
                flush=True,
            )
            results = {}

            # Two concurrent requests reduce wall-clock time while avoiding an excessive burst.
            with ThreadPoolExecutor(max_workers=MAX_PARALLEL_CHUNKS) as executor:
                futures = [
                    executor.submit(
                        _inventory_one_chunk_with_transient_retry,
                        title, url, chunk, index, len(chunks),
                        max_output_tokens=chunk_output_tokens,
                    )
                    for index, chunk in enumerate(chunks, start=1)
                ]
                for future in as_completed(futures):
                    try:
                        index, inventory = future.result()
                        results[index] = inventory
                    except Exception as error:
                        print(f"Warframe 分段盤點失敗：{error}", flush=True)

            if len(results) != len(chunks):
                print("大型更新有分段盤點未完成，暫不發送，避免遺漏內容。", flush=True)
                return None

            source_for_final = "\n\n".join(results[index] for index in range(1, len(chunks) + 1))
            if large_mainline:
                print(
                    "大型主線啟用三階段分區整合：重點摘要、改動與調整、修正與更多資訊。",
                    flush=True,
                )
                section_specs = (
                    ("summary", 3000, "📌 重點摘要"),
                    ("changes", 6500, "⚖️ 改動與調整"),
                    ("fixes", 7600, "🐛 修正的問題／🔗 更多資訊"),
                )
                section_results = {}
                for section_key, output_tokens, label in section_specs:
                    section_prompt = _build_final_section_prompt(
                        title, source_for_final, url, section_key
                    )
                    section_text, section_model = _summarize_warframe_fast(
                        section_prompt, max_output_tokens=output_tokens
                    )
                    if not section_text or len(section_text.strip()) < 100:
                        raise RuntimeError(f"大型主線分區整合失敗：{label}")
                    section_results[section_key] = section_text.strip()
                    print(
                        f"大型主線分區完成：{label}；{len(section_text)} 字元；模型 {section_model}",
                        flush=True,
                    )
                result = "\n\n".join(
                    section_results[key] for key in ("summary", "changes", "fixes")
                )
                print(
                    f"大型主線分區整合完成：合計 {len(result)} 字元；"
                    "不再用單次總結壓縮全部盤點內容。",
                    flush=True,
                )

                # 若單一區塊未達第一層條列門檻，只重做該區塊；
                # 保留已合格區塊，避免整份重整時把摘要大幅縮短。
                section_heading_map = {
                    "summary": "📌 重點摘要",
                    "changes": "⚖️ 改動與調整",
                    "fixes": "🐛 修正的問題",
                }
                section_minimums = {"summary": 8, "changes": 12, "fixes": 8}
                for section_key in ("summary", "changes", "fixes"):
                    heading = section_heading_map[section_key]
                    current_section = section_results[section_key]
                    current_count = _section_bullet_count(current_section, heading)
                    if current_count >= section_minimums[section_key]:
                        continue
                    print(
                        f"大型主線區塊 {heading} 第一層條列不足 "
                        f"{current_count}/{section_minimums[section_key]}，只重整此區塊。",
                        flush=True,
                    )
                    targeted_prompt = _build_final_section_prompt(
                        title, source_for_final, url, section_key
                    ) + (
                        f"\\n【本區塊修正要求】\\n上一版只有 {current_count} 個第一層條列，"
                        f"至少需要 {section_minimums[section_key]} 個。請保留正確內容，"
                        "把不同主題拆成獨立的「- 」第一層條列；不可用子項目取代。"
                        "只根據逐段盤點，不得為湊數捏造內容。"
                    )
                    targeted_text, targeted_model = _summarize_warframe_fast(
                        targeted_prompt,
                        max_output_tokens=3000 if section_key == "summary" else (
                            6500 if section_key == "changes" else 7600
                        ),
                    )
                    targeted_count = _section_bullet_count(targeted_text or "", heading)
                    if targeted_text and targeted_count >= section_minimums[section_key]:
                        section_results[section_key] = targeted_text.strip()
                        print(
                            f"大型主線區塊定向修整通過：{heading}；"
                            f"{len(targeted_text)} 字元；模型 {targeted_model}",
                            flush=True,
                        )
                    else:
                        print(
                            f"大型主線區塊定向修整未達標：{heading}；"
                            f"{targeted_count}/{section_minimums[section_key]}；保留原區塊。",
                            flush=True,
                        )
                result = "\\n\\n".join(
                    section_results[key] for key in ("summary", "changes", "fixes")
                )
            else:
                final_prompt = _build_final_from_inventory(title, source_for_final, url)
                print("所有分段盤點完成，開始整合最終懶人包...", flush=True)
                result, model_used = _summarize_warframe_fast(
                    final_prompt, max_output_tokens=FINAL_OUTPUT_TOKENS
                )
                print(f"Warframe 大型改版整合摘要模型：{model_used}", flush=True)
        else:
            source_for_final = body
            prompt = build_warframe_prompt(title, body, url)
            result, model_used = _summarize_warframe_fast(
                prompt, max_output_tokens=SINGLE_OUTPUT_TOKENS
            )
            print(f"Warframe 摘要使用模型：{model_used}", flush=True)

        if source_language == "en":
            result = normalize_warframe_summary_language(result)

        if _validate_warframe_summary(result, title=title, source_length=len(body)):
            print(
                f"Warframe 摘要完整性檢查通過：{len(result)} 字元；"
                f"總耗時 {time.monotonic() - started:.1f} 秒。",
                flush=True,
            )
            return result

        print("Warframe 摘要未通過完整性檢查，進行一次快速重整...", flush=True)
        repair = _repair_prompt(title, source_for_final, url, result)
        repaired, repair_model = _summarize_warframe_fast(
            repair,
            max_output_tokens=FINAL_OUTPUT_TOKENS if len(body) > MULTI_PASS_THRESHOLD else SINGLE_OUTPUT_TOKENS,
        )
        print(f"Warframe 重整摘要模型：{repair_model}", flush=True)

        if source_language == "en":
            repaired = normalize_warframe_summary_language(repaired)

        if _validate_warframe_summary(repaired, title=title, source_length=len(body)):
            print(
                f"Warframe 重整後完整性檢查通過：{len(repaired)} 字元；"
                f"總耗時 {time.monotonic() - started:.1f} 秒。",
                flush=True,
            )
            return repaired

        # 大型主線若第一次重整仍未通過，追加一次帶有具體缺失項目的定向修補；
        # 不降低完整性門檻，也不把不完整摘要送到 Discord。
        if title and _is_major_update_title(title) and len(body) >= MULTI_PASS_THRESHOLD:
            issues = []
            if len((repaired or "").strip()) < 4800:
                issues.append(
                    f"摘要只有 {len((repaired or '').strip())} 字元，至少需要 4,800 字元"
                )
            for heading, minimum in {
                "📌 重點摘要": 8,
                "⚖️ 改動與調整": 12,
                "🐛 修正的問題": 8,
            }.items():
                actual = _section_bullet_count(repaired or "", heading)
                if actual < minimum:
                    issues.append(f"{heading} 只有 {actual} 個第一層條列，至少需要 {minimum} 個")
            print(
                "大型主線第一次重整仍未通過，啟動最後一次定向修補："
                + "；".join(issues or ["格式或其他完整性條件未通過"]),
                flush=True,
            )
            final_repair = _repair_prompt(title, source_for_final, url, repaired)
            final_repair += (
                "\n【上一輪具體未通過項目】\n- "
                + "\n- ".join(issues or ["請重新檢查四個區塊、條列數與總字數"])
                + "\n請直接修正以上問題。尤其「改動與調整」必須拆成至少 12 個以「- 」開頭的第一層條列；"
                "最終摘要至少 4,800 字元。不要刪減原有正確內容，不要添加原文沒有的資訊。"
            )
            final_repaired, final_repair_model = _summarize_warframe_fast(
                final_repair, max_output_tokens=FINAL_OUTPUT_TOKENS
            )
            print(f"Warframe 最後定向修補模型：{final_repair_model}", flush=True)
            if source_language == "en":
                final_repaired = normalize_warframe_summary_language(final_repaired)
            if _validate_warframe_summary(
                final_repaired, title=title, source_length=len(body)
            ):
                print(
                    f"Warframe 最後定向修補通過完整性檢查：{len(final_repaired)} 字元；"
                    f"總耗時 {time.monotonic() - started:.1f} 秒。",
                    flush=True,
                )
                return final_repaired

        print(
            f"Warframe 摘要仍未通過完整性檢查，暫不發送；"
            f"總耗時 {time.monotonic() - started:.1f} 秒。",
            flush=True,
        )
        return None

    except Exception as e:
        print(
            f"Warframe 摘要失敗：{e}；總耗時 {time.monotonic() - started:.1f} 秒。",
            flush=True,
        )
        return None
