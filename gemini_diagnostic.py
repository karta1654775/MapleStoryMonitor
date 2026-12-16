import json
import os
import requests

MODEL = "gemini-3.5-flash-lite"
API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
URL = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
HEADERS = {"x-goog-api-key": API_KEY, "Content-Type": "application/json"}


def run_test(name, prompt, tools=None):
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0, "maxOutputTokens": 32},
    }
    if tools:
        payload["tools"] = tools
    response = requests.post(URL, headers=HEADERS, json=payload, timeout=60)
    try:
        data = response.json()
    except ValueError:
        data = {"raw": response.text}
    print(f"[GEMINI-DIAG] {name}: HTTP {response.status_code}", flush=True)
    if response.ok:
        candidate = (data.get("candidates") or [{}])[0]
        parts = candidate.get("content", {}).get("parts", [])
        output = " ".join(str(p.get("text", "")) for p in parts if p.get("text"))
        print(f"[GEMINI-DIAG] {name}: SUCCESS; output={output[:160]!r}", flush=True)
        metadata = candidate.get("urlContextMetadata") or {}
        if metadata:
            print("[GEMINI-DIAG] URL_CONTEXT_METADATA=" + json.dumps(metadata, ensure_ascii=False), flush=True)
    else:
        print("[GEMINI-DIAG] " + name + " ERROR_JSON=" + json.dumps(data, ensure_ascii=False, separators=(",", ":")), flush=True)
    return response.status_code


def main():
    if not API_KEY:
        raise SystemExit("GEMINI_API_KEY is missing")
    print(f"[GEMINI-DIAG] Testing model={MODEL}; API key value is never printed.", flush=True)
    text_status = run_test("TEXT_ONLY", "Reply with exactly: TEXT_ONLY_OK")
    url_status = run_test(
        "URL_CONTEXT_ONLY",
        "Use URL Context to read this official Warframe forum topic. Reply with its exact title: "
        "https://forums.warframe.com/topic/1538532-%E3%80%8A%E4%B8%96%E5%A4%96%E6%A1%83%E3%80%8B%E2%94%80%E2%94%80%E7%86%B1%E4%BF%AE-4503/",
        tools=[{"url_context": {}}],
    )
    print(f"[GEMINI-DIAG] RESULT text_only={text_status}; url_context_only={url_status}", flush=True)
    if text_status != 200:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
