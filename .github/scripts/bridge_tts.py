"""Puente de voz (Gemini TTS). Lee tts_requests/pending.json y escribe
tts_requests/output/<id>/line_XX.wav + meta.json. La key viene de GOOGLE_AI_KEY."""
import base64, json, os, sys, time, wave
import requests

KEY = os.environ["GOOGLE_AI_KEY"]
API = "https://generativelanguage.googleapis.com/v1beta"
H = {"x-goog-api-key": KEY, "Content-Type": "application/json"}

req = json.load(open("tts_requests/pending.json", encoding="utf-8"))
rid = req["id"]; out = f"tts_requests/output/{rid}"; os.makedirs(out, exist_ok=True)
meta = {"id": rid, "status": "running", "lines": []}

def pick_models():
    try:
        r = requests.get(f"{API}/models?pageSize=200", headers=H, timeout=60); r.raise_for_status()
        names = [m["name"].split("/")[-1] for m in r.json().get("models", [])
                 if "tts" in m["name"] and "generateContent" in m.get("supportedGenerationMethods", [])]
    except Exception as e:
        print("No se pudo listar modelos:", e); names = []
    pref = [n for n in names if "lite" not in n] + [n for n in names if "lite" in n]
    pref.sort(key=lambda n: ("lite" in n, "preview" in n, [-int(x) if x.isdigit() else 0 for x in n.replace("-", ".").split(".")]))
    return pref + ["gemini-2.5-pro-preview-tts", "gemini-2.5-flash-preview-tts"]

models = req.get("models") or pick_models()
print("Modelos candidatos:", models[:6])
voice = req.get("voice", "Sulafat"); style = req.get("style", "")

def synth(text):
    prompt = f"{style}\n{text}" if style else text
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseModalities": ["AUDIO"],
                                 "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}}}
    last = None
    for m in models:
        for attempt in range(3):
            r = requests.post(f"{API}/models/{m}:generateContent", headers=H, json=body, timeout=180)
            if r.status_code == 200:
                parts = r.json()["candidates"][0]["content"]["parts"]
                data = next(p["inlineData"] for p in parts if "inlineData" in p)
                rate = 24000
                mt = data.get("mimeType", "")
                if "rate=" in mt: rate = int(mt.split("rate=")[1].split(";")[0])
                return base64.b64decode(data["data"]), rate, m
            last = f"{m} {r.status_code} {r.text[:300]}"
            if r.status_code in (429, 500, 503): time.sleep(8 * (attempt + 1)); continue
            break
        print("Fallo con", last)
    raise RuntimeError(last)

try:
    for i, text in enumerate(req["lines"]):
        pcm, rate, m = synth(text)
        f = f"{out}/line_{i:02d}.wav"
        with wave.open(f, "w") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(pcm)
        meta["lines"].append({"i": i, "file": os.path.basename(f), "model": m})
        print("ok", i, m)
    meta["status"] = "done"
except Exception as e:
    meta["status"] = "error"; meta["error"] = str(e)[:500]; print("ERROR", e)
json.dump(meta, open(f"{out}/meta.json", "w"), indent=1, ensure_ascii=False)
os.remove("tts_requests/pending.json")
sys.exit(0 if meta["status"] == "done" else 1)
