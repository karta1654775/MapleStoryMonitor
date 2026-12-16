import json
import os
import sys
import requests

MODEL = "gemini-3.5-flash-lite"
TARGET = "https://forums.warframe.com/topic/1538532/"
API_KEY = os.environ["GEMINI_API_KEY"]
endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
payload = {
    "contents": [{
        "parts": [{
            "text": (
                "請直接讀取並分析這個指定的官方 Warframe 論壇主題頁："
                + TARGET
                + "\\n請回傳：1. 頁面實際標題；2. 正文開頭三個段落的重點；"
                "3. 正文中一個可核對的具體遊戲改動或修正。"
                "只能根據該網址實際取得的內容回答；若無法讀取，請明確回答無法讀取，不可猜測。"
            )
        }]
    }],
    "tools": [{"url_context": {}}],
    "generationConfig": {"temperature": 0, "maxOutputTokens": 1200},
}
response = requests.post(
    endpoint,
    params={"key": API_KEY},
    json=payload,
    timeout=90,
)
print(f"HTTP_STATUS={response.status_code}")
try:
    data = response.json()
except Exception:
    print("NON_JSON_RESPONSE=" + response.text[:2000])
    raise
if response.status_code != 200:
    print("ERROR_RESPONSE=" + json.dumps(data, ensure_ascii=False))
    sys.exit(1)

for i, candidate in enumerate(data.get("candidates", [])):
    content = candidate.get("content", {})
    text = "\\n".join(
        part.get("text", "") for part in content.get("parts", [])
        if part.get("text")
    )
    metadata = candidate.get("urlContextMetadata") or candidate.get("url_context_metadata") or {}
    print(f"CANDIDATE_{i}_FINISH_REASON={candidate.get('finishReason')}")
    print(f"CANDIDATE_{i}_TEXT={text}")
    print(f"CANDIDATE_{i}_URL_CONTEXT_METADATA=" + json.dumps(metadata, ensure_ascii=False))
    entries = metadata.get("urlMetadata") or metadata.get("url_metadata") or []
    successes = [
        entry for entry in entries
        if "SUCCESS" in str(entry.get("urlRetrievalStatus") or entry.get("url_retrieval_status") or "").upper()
        and "forums.warframe.com/topic/" in str(entry.get("retrievedUrl") or entry.get("retrieved_url") or "")
    ]
    if successes and text.strip():
        print("URL_CONTEXT_VERIFIED_SUCCESS")
        sys.exit(0)

print("URL_CONTEXT_NOT_VERIFIED: HTTP 200 alone is insufficient; no successful official topic retrieval metadata plus answer.")
sys.exit(2)
