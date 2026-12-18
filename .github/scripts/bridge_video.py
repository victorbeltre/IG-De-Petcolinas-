#!/usr/bin/env python3
"""
bridge_video.py — Lado servidor del puente de VIDEO (corre en GitHub Actions).

Lee video_requests/pending.json y genera un video con Gemini Omni Flash
(gemini-omni-1.1-flash) usando el secret GOOGLE_AI_KEY. El resultado se guarda en
video_requests/output/<id>/ junto con meta.json.

Tope de gasto: cuenta cada intento antes de llamar a la API en
video_requests/usage.json. Si el mes ya llego al limite, no llama a la API.
La API key se lee del entorno y NUNCA se imprime.
"""

import base64
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

PENDING = Path("video_requests/pending.json")
OUTPUT_ROOT = Path("video_requests/output")
USAGE = Path("video_requests/usage.json")

MODELO = "gemini-omni-1.1-flash"
ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/interactions"

# Tope mensual de videos: 30 (aprobado por Victor el 17 dic 2026). El precio
# de Omni Flash no esta en la pagina de precios; el tope va por cantidad.
MAX_VIDEOS_POR_MES = int(os.environ.get("MAX_VIDEOS_POR_MES", "30"))

ASPECTOS = {"9:16", "16:9"}
RESOLUCIONES = {"360p", "720p", "1080p"}


def mes_actual() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def leer_uso() -> dict:
    if USAGE.exists():
        return json.loads(USAGE.read_text(encoding="utf-8"))
    return {}


def guardar_uso(uso: dict) -> None:
    USAGE.parent.mkdir(parents=True, exist_ok=True)
    USAGE.write_text(json.dumps(uso, indent=2), encoding="utf-8")


def buscar_video(obj):
    """Busca bytes de video (base64) o una URI dentro de la respuesta, sin importar la forma exacta."""
    if isinstance(obj, dict):
        mime = str(obj.get("mime_type") or obj.get("mimeType") or "")
        if mime.startswith("video/") and obj.get("data"):
            return ("b64", obj["data"])
        if isinstance(obj.get("output_video"), dict) and obj["output_video"].get("data"):
            return ("b64", obj["output_video"]["data"])
        if mime.startswith("video/") and obj.get("uri"):
            return ("uri", obj["uri"])
        for v in obj.values():
            hallado = buscar_video(v)
            if hallado:
                return hallado
    elif isinstance(obj, list):
        for v in obj:
            hallado = buscar_video(v)
            if hallado:
                return hallado
    return None


def main() -> None:
    if not PENDING.exists():
        print("No hay pending.json; nada que generar.")
        return

    try:
        req = json.loads(PENDING.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        sys.exit(f"ERROR: pending.json invalido: {e}")

    req_id = str(req.get("id", "")).strip()
    if req.get("engine") == "veo":
        generar_veo(req, req_id)
        return
    prompt = str(req.get("prompt", "")).strip()
    if not req_id or not prompt:
        sys.exit("ERROR: el pedido necesita 'id' y 'prompt'.")

    aspect = req.get("aspect", "9:16")
    if aspect not in ASPECTOS:
        aspect = "9:16"
    resolucion = req.get("resolution", "720p")
    if resolucion not in RESOLUCIONES:
        resolucion = "720p"

    out_dir = OUTPUT_ROOT / req_id
    if out_dir.exists() and any(out_dir.glob("*.mp4")):
        print(f"El pedido {req_id} ya tiene video; se omite.")
        return

    # Tope mensual, contado antes de llamar a la API.
    uso = leer_uso()
    clave = mes_actual()
    usados = int(uso.get(clave, 0))
    if usados >= MAX_VIDEOS_POR_MES:
        out_dir.mkdir(parents=True, exist_ok=True)
        meta = {"id": req_id, "status": "cap_reached", "usados_mes": usados,
                "limite_mes": MAX_VIDEOS_POR_MES, "prompt": prompt}
        (out_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Tope mensual alcanzado ({usados}/{MAX_VIDEOS_POR_MES}); no se llamo a la API.")
        return

    uso[clave] = usados + 1
    guardar_uso(uso)

    key = os.environ.get("GOOGLE_AI_KEY", "").strip()
    if not key:
        sys.exit("ERROR: falta GOOGLE_AI_KEY en el entorno.")

    import requests

    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    payload = {
        "model": MODELO,
        "input": prompt,
        "response_format": {"type": "video", "aspect_ratio": aspect, "resolution": resolucion},
    }

    print(f"Generando video {req_id}: aspect={aspect} resolution={resolucion} (mes {clave}: {usados + 1}/{MAX_VIDEOS_POR_MES})")
    try:
        resp = requests.post(ENDPOINT, headers=headers, json=payload, timeout=600)
    except requests.RequestException as e:
        sys.exit(f"ERROR de red: {type(e).__name__}")
    if resp.status_code != 200:
        # Sin headers ni URL en el mensaje, para no filtrar la key.
        sys.exit(f"ERROR (HTTP {resp.status_code}): {resp.text[:400]}")

    data = resp.json()
    hallado = buscar_video(data)
    if not hallado:
        print("Claves de la respuesta:", list(data.keys()))
        sys.exit("ERROR: la respuesta no trae video (posible filtro de seguridad o formato nuevo).")

    tipo, valor = hallado
    if tipo == "b64":
        video_bytes = base64.b64decode(valor)
    else:
        r = requests.get(valor, headers={"x-goog-api-key": key}, timeout=600)
        if r.status_code != 200:
            sys.exit(f"ERROR al bajar el video (HTTP {r.status_code}).")
        video_bytes = r.content

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "video.mp4").write_bytes(video_bytes)
    meta = {
        "id": req_id,
        "prompt": prompt,
        "model": MODELO,
        "aspect": aspect,
        "resolution": resolucion,
        "files": ["video.mp4"],
        "status": "done",
    }
    (out_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"OK: video en {out_dir / 'video.mp4'}")


# ---------------------------------------------------------------------------
# Modo VEO: varias escenas en un pedido, cada una con su fotograma inicial.
# Pedido: {"id", "engine": "veo", "aspect", "items": [{"name", "prompt", "first_frame"}]}
# first_frame es una ruta del repo (p. ej. image_requests/output/<id>/s1.png).
# Cada escena cuenta 1 en el tope mensual, igual que el modo Omni.
VEO_MODELOS = ["veo-3.1-fast-generate-preview", "veo-3.1-generate-preview", "veo-3.0-fast-generate-001"]
API = "https://generativelanguage.googleapis.com/v1beta"


def _payloads(prompt, img_b64, mime, aspect):
    params = {"aspectRatio": aspect, "durationSeconds": 8, "personGeneration": "allow_adult"}
    if img_b64:
        yield {"instances": [{"prompt": prompt, "image": {"bytesBase64Encoded": img_b64, "mimeType": mime}}], "parameters": params}
        yield {"instances": [{"prompt": prompt, "image": {"inlineData": {"mimeType": mime, "data": img_b64}}}], "parameters": params}
        p2 = dict(params); p2.pop("personGeneration")
        yield {"instances": [{"prompt": prompt, "image": {"bytesBase64Encoded": img_b64, "mimeType": mime}}], "parameters": p2}
    else:
        yield {"instances": [{"prompt": prompt}], "parameters": params}


def generar_veo(req, req_id):
    import time
    import requests
    key = os.environ.get("GOOGLE_AI_KEY", "").strip()
    if not key:
        sys.exit("ERROR: falta GOOGLE_AI_KEY en el entorno.")
    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    aspect = req.get("aspect", "9:16")
    if aspect not in ASPECTOS:
        aspect = "9:16"
    out_dir = OUTPUT_ROOT / req_id
    out_dir.mkdir(parents=True, exist_ok=True)
    meta = {"id": req_id, "engine": "veo", "aspect": aspect, "items": {}, "status": "running"}
    # Descubrir que modelos de video tiene esta clave (los nombres fijos dieron 404).
    disponibles = []
    try:
        lm = requests.get(f"{API}/models?pageSize=1000", headers=headers, timeout=60)
        for mdl in lm.json().get("models", []):
            nombre = mdl["name"].split("/")[-1]
            if "predictLongRunning" in mdl.get("supportedGenerationMethods", []) or "veo" in nombre or "omni" in nombre:
                disponibles.append(nombre)
    except Exception as e:
        print("No se pudo listar modelos:", type(e).__name__)
    meta["modelos_video_disponibles"] = disponibles
    print("Modelos de video disponibles:", disponibles)
    veos = [m for m in disponibles if "veo" in m]
    veos.sort(key=lambda n: ("fast" not in n, "3.1" not in n, "preview" in n))
    modelos = [req["model"]] if req.get("model") else (veos or [])
    if not modelos:
        # Sin Veo en esta clave: usar Omni Flash con la imagen como entrada.
        return generar_omni_con_imagen(req, req_id, out_dir, meta, headers, aspect)

    pendientes = []
    for item in req.get("items", [])[:8]:
        name = "".join(c for c in str(item.get("name", "clip")) if c.isalnum() or c in "-_") or "clip"
        if (out_dir / f"{name}.mp4").exists():
            meta["items"][name] = {"status": "done", "file": f"{name}.mp4"}
            continue
        uso = leer_uso()
        clave = mes_actual()
        usados = int(uso.get(clave, 0))
        if usados >= MAX_VIDEOS_POR_MES:
            meta["items"][name] = {"status": "cap_reached", "usados_mes": usados}
            continue
        img_b64, mime = None, "image/png"
        ff = item.get("first_frame")
        if ff and Path(ff).is_file():
            img_b64 = base64.b64encode(Path(ff).read_bytes()).decode()
            mime = "image/png" if ff.lower().endswith(".png") else "image/jpeg"
        op_name, usado_modelo, ultimo = None, None, ""
        for m in modelos:
            for body in _payloads(item["prompt"], img_b64, mime, aspect):
                r = requests.post(f"{API}/models/{m}:predictLongRunning", headers=headers, json=body, timeout=120)
                if r.status_code == 200 and r.json().get("name"):
                    op_name, usado_modelo = r.json()["name"], m
                    break
                ultimo = f"{m} HTTP {r.status_code}: {r.text[:300]}"
                print("Rechazado:", ultimo)
                if r.status_code == 404:
                    break
            if op_name:
                break
        if not op_name:
            meta["items"][name] = {"status": "error", "error": ultimo}
            continue
        uso[clave] = usados + 1
        guardar_uso(uso)
        print(f"Enviada {name} con {usado_modelo} (mes {clave}: {usados + 1}/{MAX_VIDEOS_POR_MES})")
        pendientes.append((name, op_name, usado_modelo))

    for name, op_name, m in pendientes:
        fin = time.time() + 900
        data = {}
        while time.time() < fin:
            r = requests.get(f"{API}/{op_name}", headers=headers, timeout=60)
            data = r.json() if r.status_code == 200 else {}
            if data.get("done"):
                break
            time.sleep(10)
        if not data.get("done"):
            meta["items"][name] = {"status": "timeout", "model": m}
            continue
        if data.get("error"):
            meta["items"][name] = {"status": "error", "model": m, "error": str(data["error"])[:300]}
            continue
        samples = (data.get("response", {}).get("generateVideoResponse", {}) or {}).get("generatedSamples") or []
        uri = samples[0].get("video", {}).get("uri") if samples else None
        if not uri:
            filtro = data.get("response", {}).get("generateVideoResponse", {}).get("raiMediaFilteredReasons")
            meta["items"][name] = {"status": "filtered", "model": m, "reason": str(filtro)[:300]}
            continue
        v = requests.get(uri, headers={"x-goog-api-key": key}, timeout=300, allow_redirects=True)
        if v.status_code != 200:
            meta["items"][name] = {"status": "error", "model": m, "error": f"descarga HTTP {v.status_code}"}
            continue
        (out_dir / f"{name}.mp4").write_bytes(v.content)
        meta["items"][name] = {"status": "done", "model": m, "file": f"{name}.mp4"}
        print("OK", name)

    meta["status"] = "done" if any(i.get("status") == "done" for i in meta["items"].values()) else "error"
    (out_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")


def generar_omni_con_imagen(req, req_id, out_dir, meta, headers, aspect):
    """Omni Flash (Interactions API) con el fotograma inicial como entrada de imagen."""
    import requests
    for item in req.get("items", [])[:8]:
        name = "".join(c for c in str(item.get("name", "clip")) if c.isalnum() or c in "-_") or "clip"
        if (out_dir / f"{name}.mp4").exists():
            meta["items"][name] = {"status": "done", "file": f"{name}.mp4"}
            continue
        uso = leer_uso(); clave = mes_actual(); usados = int(uso.get(clave, 0))
        if usados >= MAX_VIDEOS_POR_MES:
            meta["items"][name] = {"status": "cap_reached", "usados_mes": usados}
            continue
        ff = item.get("first_frame")
        partes = []
        if ff and Path(ff).is_file():
            mime = "image/png" if ff.lower().endswith(".png") else "image/jpeg"
            partes.append({"type": "image", "data": base64.b64encode(Path(ff).read_bytes()).decode(), "mime_type": mime})
        partes.append({"type": "text", "text": "Animate this exact starting image into a video. " + item["prompt"]})
        payload = {"model": MODELO, "input": partes,
                   "response_format": {"type": "video", "aspect_ratio": aspect, "resolution": "720p"}}
        uso[clave] = usados + 1
        guardar_uso(uso)
        print(f"Omni {name} (mes {clave}: {usados + 1}/{MAX_VIDEOS_POR_MES})")
        try:
            r = requests.post(ENDPOINT, headers=headers, json=payload, timeout=600)
        except requests.RequestException as e:
            meta["items"][name] = {"status": "error", "error": type(e).__name__}
            continue
        if r.status_code != 200:
            meta["items"][name] = {"status": "error", "error": f"HTTP {r.status_code}: {r.text[:300]}"}
            if r.status_code == 400:
                # Peticion mal formada: no se genero nada; devolver el conteo.
                uso[clave] = usados; guardar_uso(uso)
            continue
        hallado = buscar_video(r.json())
        if not hallado:
            meta["items"][name] = {"status": "filtered", "keys": list(r.json().keys())}
            continue
        tipo, valor = hallado
        if tipo == "b64":
            vb = base64.b64decode(valor)
        else:
            v = requests.get(valor, headers={"x-goog-api-key": headers["x-goog-api-key"]}, timeout=600)
            vb = v.content if v.status_code == 200 else b""
        if not vb:
            meta["items"][name] = {"status": "error", "error": "descarga fallida"}
            continue
        (out_dir / f"{name}.mp4").write_bytes(vb)
        meta["items"][name] = {"status": "done", "model": MODELO, "file": f"{name}.mp4"}
        print("OK", name)
    meta["status"] = "done" if any(i.get("status") == "done" for i in meta["items"].values()) else "error"
    (out_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
