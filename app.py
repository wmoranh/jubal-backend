"""
Jubal backend — FastAPI para Render / Hugging Face Spaces.

Mantiene el mismo contrato JSON de siempre (Jubal.html usa los mismos endpoints).

Endpoints:
  GET /                            → página de estado (sin buscador)
  GET /api/health                  → estado del servidor (público)
  GET /api/search?q=...            → resultados de canciones   (requiere login)
  GET /api/search-playlists?q=... → resultados de listas      (requiere login)
  GET /api/playlist/:id            → pistas de una lista       (requiere login)

Protección (v3):
  - Solo usuarios con sesión iniciada en Firebase (proyecto FIREBASE_PROJECT_ID,
    por defecto "transpositor-pro"). Jubal manda en cada petición la cabecera
    Authorization: Bearer <ID token de Firebase>. El servidor verifica la firma
    con las claves públicas de Google: no se guarda ninguna credencial aquí.
  - Además revisa en Firestore, con el mismo pase del usuario (aplican tus
    reglas), que la cuenta exista y no esté bloqueada:
      usuarios/{uid}.bloqueado, usuarios/{uid}/musicflow/perfil.bloqueadoJubal
      y configuracion/mantenimiento.activo (el root siempre pasa).
    El resultado se guarda 10 minutos por usuario.
  - JUBAL_TOKEN (opcional, variable de entorno) sigue sirviendo mientras haces
    la transición. Cuando todo funcione, bórralo en Render.
  - Sin la UI de Gradio: antes la página principal traía un buscador que
    funcionaba SIN token. Ya no existe (y el servidor arranca más rápido).

Licencia: MIT.
"""

import os
import re
import threading
import time
from typing import Optional

import requests
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from google.auth.transport import requests as g_requests
from google.oauth2 import id_token as g_id_token
from ytmusicapi import YTMusic

# --- Configuración ---
PORT = int(os.environ.get("PORT", "7860"))
HOST = os.environ.get("HOST", "0.0.0.0")
# Token fijo (transición). Leer SOLO de variable de entorno.
TOKEN = os.environ.get("JUBAL_TOKEN", "").strip()
# Proyecto de Firebase cuyos usuarios pueden buscar. No es secreto.
# Pon FIREBASE_PROJECT_ID="" (vacío) solo para pruebas locales sin login.
PROJECT_ID = os.environ.get("FIREBASE_PROJECT_ID", "transpositor-pro").strip()
MAX_RESULTS = min(int(os.environ.get("MAX_RESULTS", "40")), 100)
VERSION = "3.0.0"

# --- Cliente YTMusic (singleton) ---
_yt = None


def get_yt() -> YTMusic:
    global _yt
    if _yt is None:
        _yt = YTMusic()
    return _yt


# --- App FastAPI ---
app = FastAPI(title="Jubal backend", version=VERSION)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
    max_age=86400,
)


# --- Autenticación ---
_http = requests.Session()
_g_req = g_requests.Request(session=_http)
_lock = threading.Lock()
_pases = {}      # id_token -> (uid, vence_epoch)      (evita verificar la firma en cada búsqueda)
_permisos = {}   # uid -> (permitido, mensaje, vence_epoch)
PERMISO_SEG = 600          # 10 min
PERMISO_ERROR_SEG = 60     # si Firestore no respondió, reintenta al minuto
FS = "https://firestore.googleapis.com/v1/projects/{}/databases/(default)/documents/"


def _modo_auth() -> str:
    if PROJECT_ID:
        return "firebase" + (" + token" if TOKEN else "")
    return "token" if TOKEN else "desactivada"


def _verificar_firebase(pase: str) -> str:
    """Devuelve el uid si el ID token de Firebase es válido para PROJECT_ID; si no, None."""
    ahora = time.time()
    with _lock:
        c = _pases.get(pase)
        if c and c[1] > ahora:
            return c[0]
    try:
        claims = g_id_token.verify_firebase_token(
            pase, _g_req, audience=PROJECT_ID, clock_skew_in_seconds=10
        )
    except Exception:
        return None
    if not claims or claims.get("iss") != "https://securetoken.google.com/" + PROJECT_ID:
        return None
    uid = claims.get("sub") or claims.get("user_id")
    if not uid:
        return None
    with _lock:
        if len(_pases) > 2000:
            _pases.clear()
        _pases[pase] = (uid, float(claims.get("exp", ahora + 300)))
    return uid


def _leer_doc(ruta: str, pase: str):
    """Lee un documento de Firestore con el pase del usuario. (status, fields)"""
    r = _http.get(FS.format(PROJECT_ID) + ruta,
                  headers={"Authorization": "Bearer " + pase}, timeout=6)
    if r.status_code == 200:
        return 200, (r.json().get("fields") or {})
    return r.status_code, {}


def _bool(fields, k):
    return bool((fields.get(k) or {}).get("booleanValue", False))


def _texto(fields, k):
    return str((fields.get(k) or {}).get("stringValue", ""))


def _revisar_cuenta(uid: str, pase: str):
    """(permitido, mensaje). Mismas reglas que Jubal.html al iniciar sesión."""
    ahora = time.time()
    with _lock:
        c = _permisos.get(uid)
        if c and c[2] > ahora:
            return c[0], c[1]
    dura = PERMISO_SEG
    try:
        st, u = _leer_doc("usuarios/" + uid, pase)
        if st == 404:
            res = (False, "Tu cuenta no tiene acceso a Jubal.")
        elif st == 200:
            root = _texto(u, "rol").lower() == "root"
            if _bool(u, "bloqueado"):
                res = (False, "Tu cuenta está bloqueada.")
            elif root:
                res = (True, "")
            else:
                res = (True, "")
                st2, p = _leer_doc("usuarios/" + uid + "/musicflow/perfil", pase)
                if st2 == 200 and _bool(p, "bloqueadoJubal"):
                    res = (False, "Tu acceso a Jubal está suspendido.")
                else:
                    st3, m = _leer_doc("configuracion/mantenimiento", pase)
                    if st3 == 200 and _bool(m, "activo"):
                        res = (False, "Jubal está en mantenimiento.")
        else:
            # Las reglas no dejaron leer (403) u otro problema: el pase ya es válido,
            # se deja pasar pero se vuelve a intentar pronto.
            print(f"[auth] Firestore respondió {st} para {uid}; se permite", flush=True)
            res, dura = (True, ""), PERMISO_ERROR_SEG
    except Exception as e:
        print(f"[auth] no se pudo revisar la cuenta {uid}: {e}", flush=True)
        res, dura = (True, ""), PERMISO_ERROR_SEG
    with _lock:
        if len(_permisos) > 2000:
            _permisos.clear()
        _permisos[uid] = (res[0], res[1], ahora + dura)
    return res


def check_auth(
    token: Optional[str] = Query(default=None),
    authorization: Optional[str] = Header(default=None),
) -> bool:
    """Deja pasar solo a usuarios logueados (Firebase) o, en transición, al token fijo."""
    if not PROJECT_ID and not TOKEN:
        return True  # servidor público (solo pruebas locales)
    bearer = authorization[7:].strip() if authorization and authorization.startswith("Bearer ") else ""
    if TOKEN and (token == TOKEN or bearer == TOKEN):
        return True
    if PROJECT_ID and bearer:
        uid = _verificar_firebase(bearer)
        if uid:
            ok, msg = _revisar_cuenta(uid, bearer)
            if ok:
                return True
            raise HTTPException(status_code=403, detail=msg)
        raise HTTPException(status_code=401, detail="Sesión vencida o inválida. Vuelve a iniciar sesión en Jubal.")
    raise HTTPException(status_code=401, detail="Inicia sesión en Jubal para buscar.")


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


# --- Endpoints ---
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
        "auth": _modo_auth(),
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


# --- Página de estado (sin buscador: buscar requiere sesión) ---
@app.get("/", response_class=HTMLResponse)
def inicio():
    return (
        "<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>Jubal backend</title><body style='font-family:system-ui;background:#111;color:#eee;padding:24px'>"
        f"<h2>🎵 Jubal backend</h2><p>Versión {VERSION} · funcionando.</p>"
        "<p style='color:#999'>La búsqueda solo está disponible desde Jubal con sesión iniciada.</p></body>"
    )


if __name__ == "__main__":
    print("=" * 42, flush=True)
    print("  Jubal backend (Python · FastAPI)", flush=True)
    print(f"  Escuchando en http://{HOST if HOST != '0.0.0.0' else 'localhost'}:{PORT}", flush=True)
    print(f"  Auth: {_modo_auth()}", flush=True)
    print(f"  Max resultados: {MAX_RESULTS}", flush=True)
    print("=" * 42, flush=True)
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")
