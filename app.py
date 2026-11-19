"""
Jubal backend — FastAPI + Gradio para Hugging Face Spaces (SDK docker).

Mantiene exactamente el mismo contrato JSON que el backend Node.js original,
así que Jubal.html no necesita ningún cambio.

Arquitectura (patrón canónico de la doc de Gradio, SDK docker):
  - Se crea una FastAPI propia y se le añaden las rutas /api/*.
  - Se construye una `gr.Blocks()` con UI mínima (estado + demo de búsqueda).
  - Se monta la UI Gradio dentro de la FastAPI con
    `gr.mount_gradio_app(app, demo, path="/")`. Gradio sirve "/" y la FastAPI
    sirve "/api/*" en el mismo proceso y puerto.
  - El Dockerfile arranca `uvicorn app:app --port 7860`. El supervisor de
    Docker Spaces solo comprueba que el puerto 7860 responda HTTP.

Por qué Docker SDK y no Gradio SDK:
  - El SDK Gradio de HF Spaces impone `gradio==5.0.0` y un supervisor que mata
    el proceso si no se ajusta exactamente a su ciclo de vida esperado
    (demo.launch() + SSR mode). Eso entraba en conflicto con montar rutas
    FastAPI personalizadas en /api/* ("Stopping Node.js server...").
  - Docker SDK deja el control al usuario: uvicorn arranca y bloquea, sin
    supervisors intrusivos. Es gratis en hardware CPU Basic.

Endpoints:
  GET /                            → UI Gradio (estado del backend)
  GET /api/health                  → estado del servidor (público)
  GET /api/search?q=...            → resultados de canciones (token)
  GET /api/search-playlists?q=... → resultados de listas (token)
  GET /api/playlist/:id            → pistas de una lista (token)

Autenticación: si la variable de entorno JUBAL_TOKEN está definida, todas las
peticiones (excepto /api/health) deben llevar ?token=xxx o la cabecera
Authorization: Bearer xxx. Si no está definida, el servidor es público.

Importante: JUBAL_TOKEN debe definirse como *secret* en Settings del Space,
NO en este archivo. Hardcodearlo aquí lo expone públicamente en el código.

Licencia: MIT.
"""

import os
import re
import time
from typing import Optional

import gradio as gr
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from ytmusicapi import YTMusic

# --- Configuración ---
PORT = int(os.environ.get("PORT", "7860"))
HOST = os.environ.get("HOST", "0.0.0.0")
# Token: leer SOLO de variable de entorno (secret en HF Spaces).
# Si el valor por defecto está vacío, el servidor es público.
TOKEN = os.environ.get("JUBAL_TOKEN", "").strip()
MAX_RESULTS = min(int(os.environ.get("MAX_RESULTS", "40")), 100)
VERSION = "2.0.0"

# --- Cliente YTMusic (singleton) ---
_yt = None


def get_yt() -> YTMusic:
    global _yt
    if _yt is None:
        _yt = YTMusic()
    return _yt


# --- App FastAPI propia (dueña; Gradio se monta dentro) ---
app = FastAPI(title="Jubal backend", version=VERSION)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
    max_age=86400,
)


# --- Autenticación ---
def check_auth(
    token: Optional[str] = Query(default=None),
    authorization: Optional[str] = Header(default=None),
) -> bool:
    """Dependencia que verifica el token si JUBAL_TOKEN está configurado."""
    if not TOKEN:
        return True  # servidor público
    if token and token == TOKEN:
        return True
    if authorization and authorization.startswith("Bearer "):
        if authorization[7:] == TOKEN:
            return True
    raise HTTPException(
        status_code=401,
        detail="Token requerido. Pasa ?token=xxx o Authorization: Bearer xxx.",
    )


# --- Utilidades de conversión ---
def pick_thumb(thumbs):
    if not thumbs:
        return ""
    if isinstance(thumbs, dict):
        thumbs = thumbs.get("thumbnails") or []
    if not thumbs:
        return ""
    return (thumbs[-1] or {}).get("url", "")


def artists_to_str(artists):
    if not artists:
        return ""
    names = []
    for a in artists:
        if isinstance(a, dict):
            n = a.get("name") or ""
        else:
            n = str(a)
        if n:
            names.append(n)
    return ", ".join(names)


# --- Endpoints FastAPI (en la app propia, NO en demo.app) ---
@app.get("/api/health")
def health():
    engine = "sin iniciar"
    try:
        get_yt()
        engine = "listo"
    except Exception as e:
        engine = "error: " + str(e)[:200]
    return {
        "ok": True,
        "service": "jubal-backend",
        "version": VERSION,
        "engine": engine,
        "auth": "activada" if TOKEN else "desactivada",
        "maxResults": MAX_RESULTS,
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


@app.get("/api/search")
def search(q: str, _: bool = Depends(check_auth)):
    q = (q or "").strip()
    if not q:
        return JSONResponse(status_code=400, content={"error": "Falta el parámetro q"})
    try:
        yt = get_yt()
        raw = yt.search(q, filter="songs", limit=MAX_RESULTS)
    except Exception as e:
        return JSONResponse(
            status_code=502,
            content={
                "error": "Error al consultar YouTube Music",
                "detail": str(e)[:300],
                "hint": "Si persiste, suele ser un bloqueo temporal de YouTube a la IP del servidor.",
            },
        )
    results = []
    for s in raw or []:
        vid = s.get("videoId")
        if not vid:
            continue
        results.append(
            {
                "id": vid,
                "title": s.get("title") or "Sin título",
                "artist": artists_to_str(s.get("artists")) or "YouTube Music",
                "thumbnail": pick_thumb(s.get("thumbnails")),
                "duration": s.get("duration_seconds") or 0,
                "durationText": s.get("duration") or "",
                "type": "song",
            }
        )
    return {"q": q, "count": len(results), "results": results}


@app.get("/api/search-playlists")
def search_playlists(q: str, _: bool = Depends(check_auth)):
    q = (q or "").strip()
    if not q:
        return JSONResponse(status_code=400, content={"error": "Falta el parámetro q"})
    try:
        yt = get_yt()
        raw = yt.search(q, filter="playlists", limit=MAX_RESULTS)
    except Exception as e:
        return JSONResponse(
            status_code=502,
            content={"error": "Error al consultar YouTube Music", "detail": str(e)[:300]},
        )
    playlists = []
    for p in raw or []:
        bid = p.get("browseId") or ""
        if bid.startswith("VL"):
            bid = bid[2:]
        if not bid:
            continue
        count = p.get("itemCount")
        if isinstance(count, int):
            count_text = f"{count} pistas"
        elif count:
            count_text = str(count)
        else:
            count_text = ""
        playlists.append(
            {
                "id": bid,
                "title": p.get("title") or "Lista",
                "owner": p.get("author") or "",
                "countText": count_text,
                "count": count if isinstance(count, int) else 0,
                "thumbnail": pick_thumb(p.get("thumbnails")),
            }
        )
    return {"q": q, "count": len(playlists), "playlists": playlists}


@app.get("/api/playlist/{playlist_id}")
def get_playlist(playlist_id: str, _: bool = Depends(check_auth)):
    pid = (playlist_id or "").strip()
    if not pid:
        return JSONResponse(status_code=400, content={"error": "Falta el id de la lista"})
    m = re.search(r"[?&]list=([\w-]+)", pid)
    if m:
        pid = m.group(1)
    pid = re.sub(r"^VL", "", pid, flags=re.IGNORECASE)
    pid = re.sub(r"[^\w-]", "", pid)
    try:
        yt = get_yt()
        pl = yt.get_playlist(pid, limit=200)
    except Exception as e:
        return JSONResponse(
            status_code=502,
            content={
                "error": "No se pudo abrir la lista",
                "detail": str(e)[:300],
                "hint": "Las listas PRIVADAS no se pueden abrir sin login. Cámbiala a Pública u Oculta.",
            },
        )
    tracks = []
    for t in pl.get("tracks") or []:
        vid = t.get("videoId")
        if not vid:
            continue
        tracks.append(
            {
                "id": vid,
                "title": t.get("title") or "Sin título",
                "artist": artists_to_str(t.get("artists")) or "YouTube Music",
                "thumbnail": pick_thumb(t.get("thumbnails")),
                "duration": t.get("duration_seconds") or 0,
                "durationText": t.get("duration") or "",
                "type": "song",
            }
        )
    author = pl.get("author")
    if isinstance(author, dict):
        owner = author.get("name", "") or ""
    else:
        owner = author or ""
    count = len(tracks)
    return {
        "id": pid,
        "title": pl.get("title") or "Lista",
        "owner": owner,
        "countText": f"{count} pistas",
        "thumbnail": pick_thumb(pl.get("thumbnails")),
        "count": count,
        "tracks": tracks,
    }


# --- UI Gradio mínima ---
def gradio_estado() -> str:
    """Devuelve el estado del backend para mostrarlo en la UI Gradio."""
    try:
        get_yt()
        auth = "activada" if TOKEN else "desactivada"
        return (
            f"✅ Conectado · motor listo · auth {auth} · max {MAX_RESULTS} resultados · "
            f"versión {VERSION}"
        )
    except Exception as e:
        return f"❌ Error iniciando motor: {e}"


def gradio_buscar(q: str, tipo: str) -> str:
    """Demo funcional de búsqueda (sin usar token en la UI)."""
    if not q or not q.strip():
        return "Escribe algo para buscar."
    try:
        yt = get_yt()
        if tipo == "Canciones":
            raw = yt.search(q, filter="songs", limit=10)
            lines = []
            for s in raw:
                vid = s.get("videoId", "")
                title = s.get("title", "?")
                art = artists_to_str(s.get("artists"))
                dur = s.get("duration", "")
                lines.append(f"**{title}** — {art} · {dur} · `{vid}`")
            return "\n\n".join(lines) if lines else "Sin resultados."
        else:
            raw = yt.search(q, filter="playlists", limit=10)
            lines = []
            for p in raw:
                bid = p.get("browseId", "").replace("VL", "")
                title = p.get("title", "?")
                author = p.get("author", "")
                lines.append(f"**{title}** — {author} · `{bid}`")
            return "\n\n".join(lines) if lines else "Sin resultados."
    except Exception as e:
        return f"❌ Error: {e}"


with gr.Blocks(title="Jubal backend") as demo:
    gr.Markdown("# 🎵 Jubal backend")
    gr.Markdown(
        "Backend de búsqueda en YouTube Music vía `ytmusicapi` (MIT). "
        "Sin claves de Google ni cuotas."
    )
    estado_box = gr.Textbox(value=gradio_estado(), label="Estado del servidor", interactive=False)
    gr.Button("🔄 Actualizar estado").click(fn=gradio_estado, outputs=estado_box)

    gr.Markdown("### Prueba rápida (sin tocar Jubal.html)")
    q_in = gr.Textbox(label="Buscar", placeholder="hillsong, olor fragante, etc.")
    tipo_in = gr.Radio(["Canciones", "Listas"], value="Canciones", label="Tipo")
    out = gr.Markdown()
    gr.Button("🔍 Buscar").click(fn=gradio_buscar, inputs=[q_in, tipo_in], outputs=out)

    gr.Markdown(
        """
### Endpoints (los que usa Jubal.html)
- `GET /api/health` — estado (público)
- `GET /api/search?q=...` — canciones (token)
- `GET /api/search-playlists?q=...` — listas (token)
- `GET /api/playlist/:id` — pistas de una lista (token)

Si `JUBAL_TOKEN` está definido como *secret* en Settings, las peticiones
deben llevar `?token=xxx` o la cabecera `Authorization: Bearer xxx`.
"""
    )

# --- Montar Gradio en la raíz, FastAPI sigue sirviendo /api/* ---
app = gr.mount_gradio_app(app, demo, path="/")


# --- Arrancar uvicorn (patrón canónico, sin threads ni Event) ---
# Con SDK docker, el Dockerfile ejecuta `uvicorn app:app --port 7860` y la
# variable `app` de este módulo ya tiene Gradio montado. El bloque __main__
# solo se usa para ejecutar `python app.py` en local.
if __name__ == "__main__":
    print("=" * 42, flush=True)
    print("  Jubal backend (Python · FastAPI + Gradio)", flush=True)
    print(f"  Escuchando en http://{HOST if HOST != '0.0.0.0' else 'localhost'}:{PORT}", flush=True)
    print(f"  Auth: {'activada' if TOKEN else 'desactivada'}", flush=True)
    print(f"  Max resultados: {MAX_RESULTS}", flush=True)
    print("=" * 42, flush=True)
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")
