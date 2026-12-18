#!/usr/bin/env python3
"""
bridge_generate.py — Lado servidor del puente de imagenes (corre en GitHub Actions).

Lee image_requests/pending.json y genera la(s) imagen(es) con Imagen 4 usando
el secret GOOGLE_AI_KEY (inyectado como variable de entorno por el workflow).
Guarda el resultado en image_requests/output/<id>/ junto con un meta.json.

La API key se lee del entorno y NUNCA se imprime.
"""

import base64
import json
import os
import sys
import time
from pathlib import Path

PENDING = Path("image_requests/pending.json")
OUTPUT_ROOT = Path("image_requests/output")

# Nota: esta cuenta no tiene acceso a Imagen 4 (:predict, HTTP 404 en todos
# los modelos imagen-4.x). Usamos los modelos Gemini de imagen (:generateContent),
# confirmados disponibles para esta API key.
MODELOS = {
    "fast": "gemini-3.1-flash-image",
    "standard": "gemini-3-pro-image",
    "ultra": "gemini-3-pro-image",
}
TAMANOS = {
    "fast": "1K",
    "standard": "2K",
    "ultra": "4K",
}
ASPECTOS = {"1:1", "3:4", "4:3", "9:16", "16:9"}


def main() -> None:
    if not PENDING.exists():
        print("No hay pending.json; nada que generar.")
        return

    try:
        req = json.loads(PENDING.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        sys.exit(f"ERROR: pending.json invalido: {e}")

    req_id = str(req.get("id", "")).strip()
    if not req_id:
        sys.exit("ERROR: el pedido necesita 'id'.")

    key_env = os.environ.get("GOOGLE_AI_KEY", "").strip()

    # Modo AFICHE de marca PetColinas: fondo Imagen + composicion con Pillow.
    if req.get("type") == "afiche":
        out_dir = OUTPUT_ROOT / req_id
        if out_dir.exists() and any(out_dir.glob("*.png")):
            print(f"El pedido {req_id} ya tiene imagenes; se omite.")
            return
        if not key_env:
            sys.exit("ERROR: falta GOOGLE_AI_KEY en el entorno.")
        import bridge_afiche
        bridge_afiche.render(req, out_dir, key_env)
        meta = {
            "id": req_id, "type": "afiche",
            "titulo": req.get("titulo", ""), "files": ["image.png"], "status": "done",
        }
        (out_dir / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"OK: afiche listo en {out_dir}")
        return

    # Modo LOTE con imagenes de referencia: varios prompts en un solo pedido.
    if req.get("items"):
        generar_lote(req, req_id, key_env)
        return

    prompt = str(req.get("prompt", "")).strip()
    if not prompt:
        sys.exit("ERROR: el pedido necesita 'prompt'.")

    n = max(1, min(4, int(req.get("n", 1))))
    aspect = req.get("aspect", "1:1")
    if aspect not in ASPECTOS:
        aspect = "1:1"
    model = req.get("model", "standard")
    model_id = MODELOS.get(model, MODELOS["standard"])
    image_size = TAMANOS.get(model, "2K")

    out_dir = OUTPUT_ROOT / req_id
    # Si ya existe una imagen para este id, no regeneramos (idempotente).
    if out_dir.exists() and any(out_dir.glob("*.png")):
        print(f"El pedido {req_id} ya tiene imagenes; se omite.")
        return

    key = os.environ.get("GOOGLE_AI_KEY", "").strip()
    if not key:
        sys.exit("ERROR: falta GOOGLE_AI_KEY en el entorno.")

    import requests

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent"
    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseModalities": ["IMAGE"],
            "imageConfig": {"aspectRatio": aspect, "imageSize": image_size},
        },
    }

    print(f"Generando pedido {req_id}: n={n} aspect={aspect} model={model}")

    imagenes_b64 = []
    for _ in range(n):
        data = None
        ultimo = ""
        for intento in range(3):
            try:
                resp = requests.post(url, headers=headers, json=payload, timeout=120)
                if resp.status_code == 200:
                    data = resp.json()
                    break
                ultimo = f"HTTP {resp.status_code}"
                # No imprimimos headers/URL para no filtrar la key.
                if resp.status_code in (400, 403):
                    sys.exit(f"ERROR ({ultimo}): {resp.text[:400]}")
            except requests.RequestException as e:
                ultimo = type(e).__name__
            if intento < 2:
                time.sleep(6)
        if data is None:
            sys.exit(f"ERROR: no se pudo generar tras 3 intentos ({ultimo}).")
        for cand in data.get("candidates", []):
            for part in cand.get("content", {}).get("parts", []):
                inline = part.get("inlineData")
                if inline and inline.get("data"):
                    imagenes_b64.append(inline["data"])
                    break

    if not imagenes_b64:
        sys.exit("ERROR: la API no devolvio imagenes (posible filtro de seguridad).")

    out_dir.mkdir(parents=True, exist_ok=True)
    guardadas = []
    for i, b64 in enumerate(imagenes_b64, 1):
        nombre = "image.png" if len(imagenes_b64) == 1 else f"image_{i}.png"
        (out_dir / nombre).write_bytes(base64.b64decode(b64))
        guardadas.append(nombre)

    meta = {
        "id": req_id,
        "prompt": prompt,
        "n": n,
        "aspect": aspect,
        "model": model,
        "no_people": bool(req.get("no_people")),
        "files": guardadas,
        "status": "done",
    }
    (out_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"OK: {len(guardadas)} imagen(es) en {out_dir}")


def partes_referencia(paths):
    """Convierte rutas del repo en partes inlineData para generateContent."""
    partes = []
    for ruta in paths or []:
        f = Path(ruta)
        if not f.is_file():
            print(f"Aviso: no existe la referencia {ruta}")
            continue
        mime = "image/png" if f.suffix.lower() == ".png" else "image/jpeg"
        partes.append({"inlineData": {"mimeType": mime, "data": base64.b64encode(f.read_bytes()).decode()}})
    return partes


def generar_lote(req, req_id, key):
    """Pedido con 'items' [{name, prompt, reference_images opcional}] y 'reference_images' comunes a todos."""
    import requests
    if not key:
        sys.exit("ERROR: falta GOOGLE_AI_KEY en el entorno.")
    aspect = req.get("aspect", "9:16")
    if aspect not in ASPECTOS:
        aspect = "9:16"
    model = req.get("model", "standard")
    model_id = MODELOS.get(model, MODELOS["standard"])
    image_size = TAMANOS.get(model, "2K")
    refs = partes_referencia(req.get("reference_images"))
    out_dir = OUTPUT_ROOT / req_id
    out_dir.mkdir(parents=True, exist_ok=True)
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent"
    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    hechos, errores = [], {}
    for item in req["items"][:8]:
        name = "".join(c for c in str(item.get("name", "img")) if c.isalnum() or c in "-_") or "img"
        destino = out_dir / f"{name}.png"
        if destino.exists():
            hechos.append(destino.name)
            continue
        payload = {
            "contents": [{"parts": partes_referencia(item.get("reference_images")) + refs + [{"text": str(item["prompt"])}]}],
            "generationConfig": {"responseModalities": ["IMAGE"],
                                 "imageConfig": {"aspectRatio": aspect, "imageSize": image_size}},
        }
        b64 = None
        for intento in range(3):
            try:
                resp = requests.post(url, headers=headers, json=payload, timeout=180)
            except requests.RequestException as e:
                errores[name] = type(e).__name__
                time.sleep(6)
                continue
            if resp.status_code == 200:
                for cand in resp.json().get("candidates", []):
                    for part in cand.get("content", {}).get("parts", []):
                        if part.get("inlineData", {}).get("data"):
                            b64 = part["inlineData"]["data"]
                            break
                    if b64:
                        break
                if not b64:
                    errores[name] = "sin imagen (posible filtro)"
                break
            errores[name] = f"HTTP {resp.status_code}: {resp.text[:300]}"
            if resp.status_code in (400, 403):
                break
            time.sleep(6)
        if b64:
            destino.write_bytes(base64.b64decode(b64))
            hechos.append(destino.name)
            errores.pop(name, None)
            print("OK", name)
        else:
            print("FALLO", name, errores.get(name))
    meta = {"id": req_id, "mode": "lote", "model": model, "aspect": aspect,
            "reference_images": req.get("reference_images", []),
            "items": req["items"], "files": hechos, "errors": errores,
            "status": "done" if hechos else "error"}
    (out_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
