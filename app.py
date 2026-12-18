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

Límites e interruptor (v3.1, dic-2026):
  - Por usuario: LIMITE_RAFAGA búsquedas cada LIMITE_VENTANA_MIN minutos (30 / 10) y
    LIMITE_DIA al día (200). Total del servidor: LIMITE_TOTAL_DIA al día (1500).
    Pasado el límite responde 429 con un mensaje. El root no tiene límite.
    Abrir una lista cuenta como una búsqueda; /api/health no cuenta.
    Los contadores viven en memoria (se reinician si el servidor se apaga): son un freno,
    el tope de dinero lo pone Google Cloud (límite de inversión) / Render gratis.
  - Interruptor del root en Firestore configuracion/musicflow (se revisa cada minuto):
      buscador_apagado: true            → este servidor y el otro dejan de buscar (423)
      buscador_respaldo_apagado: true   → solo el servidor con SERVIDOR=respaldo
    El root siempre pasa (para poder probar).
  - SERVIDOR (variable de entorno): "principal" (Render) o "respaldo" (Cloud Run).

v3.2: el root lo controla todo desde Jubal (⚙️ del buscador), sin tocar código ni variables:
  configuracion/musicflow
    buscador_principal_apagado / buscador_respaldo_apagado   → apaga solo ese servidor
    buscador_limites_principal / buscador_limites_respaldo     → { rafaga, ventanaMin, dia, totalDia }
  (si no están, se usan las variables de entorno LIMITE_*). Se aplican en ~1 minuto.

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
SERVIDOR = os.environ.get("SERVIDOR", "principal").strip().lower()      # principal | respaldo


def _ent(nombre, defecto):
    try:
        return max(0, int(os.environ.get(nombre, str(defecto))))
    except ValueError:
        return defecto


LIMITE_RAFAGA = _ent("LIMITE_RAFAGA", 30)          # búsquedas por usuario…
LIMITE_VENTANA_MIN = max(1, _ent("LIMITE_VENTANA_MIN", 10))   # …cada tantos minutos
LIMITE_DIA = _ent("LIMITE_DIA", 200)               # por usuario al día
LIMITE_TOTAL_DIA = _ent("LIMITE_TOTAL_DIA", 1500)  # todo el servidor al día (0 = sin tope)
VERSION = "3.2.0"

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
_permisos = {}   # uid -> (permitido, mensaje, vence_epoch, es_root)
_rafaga = {}     # uid -> [epoch, …] dentro de la ventana
_diario = {}     # (uid, día) -> n
_total = {"dia": "", "n": 0}
_interruptor = {"vence": 0.0, "apagado": False, "resp_apagado": False, "prin_apagado": False}
_lim = {"rafaga": LIMITE_RAFAGA, "ventanaMin": LIMITE_VENTANA_MIN, "dia": LIMITE_DIA, "totalDia": LIMITE_TOTAL_DIA}
INTERRUPTOR_SEG = 60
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
    """(permitido, mensaje, es_root). Mismas reglas que Jubal.html al iniciar sesión."""
    ahora = time.time()
    with _lock:
        c = _permisos.get(uid)
        if c and c[2] > ahora:
            return c[0], c[1], c[3]
    dura = PERMISO_SEG
    root = False
    try:
        st, u = _leer_doc("usuarios/" + uid, pase)
        if st == 404:
            res = (False, "Tu cuenta no tiene acceso a Jubal.")
        elif st == 200:
            root = _texto(u, "rol").lower().strip() == "root"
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
        _permisos[uid] = (res[0], res[1], ahora + dura, root)
    return res[0], res[1], root


def _dia() -> str:
    """Día en hora de El Salvador (UTC-6), para que el contador diario cambie a medianoche de allá."""
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() - 6 * 3600))


def _num(v):
    """Número de un valor de Firestore REST (integerValue / doubleValue / stringValue)."""
    if not isinstance(v, dict):
        return None
    for k in ("integerValue", "doubleValue", "stringValue"):
        if k in v:
            try:
                return max(0, int(float(v[k])))
            except (TypeError, ValueError):
                return None
    return None


def _limites_de(c):
    """Límites de ESTE servidor desde configuracion/musicflow (los que falten, de las variables)."""
    m = ((c.get("buscador_limites_" + SERVIDOR) or {}).get("mapValue") or {}).get("fields") or {}
    base = {"rafaga": LIMITE_RAFAGA, "ventanaMin": LIMITE_VENTANA_MIN, "dia": LIMITE_DIA, "totalDia": LIMITE_TOTAL_DIA}
    for k in base:
        n = _num(m.get(k))
        if n is not None:
            base[k] = n
    base["ventanaMin"] = max(1, base["ventanaMin"])
    return base


def _revisar_interruptor(pase: str):
    """(apagado, mensaje) según configuracion/musicflow. Se lee como mucho 1 vez por minuto
    (y de paso se toman los límites de este servidor)."""
    ahora = time.time()
    with _lock:
        if _interruptor["vence"] > ahora:
            return _msg_interruptor(_interruptor["apagado"], _interruptor["resp_apagado"], _interruptor["prin_apagado"])
    ap = rap = pap = False
    lim = None
    try:
        st, c = _leer_doc("configuracion/musicflow", pase)
        if st == 200:
            ap, rap, pap = _bool(c, "buscador_apagado"), _bool(c, "buscador_respaldo_apagado"), _bool(c, "buscador_principal_apagado")
            lim = _limites_de(c)
    except Exception as e:
        print(f"[interruptor] no se pudo leer: {e}", flush=True)
    with _lock:
        _interruptor.update(vence=ahora + INTERRUPTOR_SEG, apagado=ap, resp_apagado=rap, prin_apagado=pap)
        if lim:
            _lim.update(lim)
    return _msg_interruptor(ap, rap, pap)


def _msg_interruptor(ap: bool, rap: bool, pap: bool = False):
    if ap:
        return True, "El administrador pausó el buscador por un momento. Intenta más tarde."
    if rap and SERVIDOR == "respaldo":
        return True, "El servidor de respaldo está pausado por el administrador."
    if pap and SERVIDOR == "principal":
        return True, "El servidor principal está pausado por el administrador."
    return False, ""


def _contar(uid: str):
    """Cuenta una búsqueda. Devuelve un mensaje si pasó algún límite (y entonces no la cuenta)."""
    ahora, dia = time.time(), _dia()
    with _lock:
        L = dict(_lim)
        ventana = L["ventanaMin"] * 60
        if _total["dia"] != dia:
            _total.update(dia=dia, n=0)
            _diario.clear()
        if L["totalDia"] and _total["n"] >= L["totalDia"]:
            return "El buscador llegó a su límite de hoy. Vuelve a intentar mañana."
        if L["dia"] and _diario.get((uid, dia), 0) >= L["dia"]:
            return f"Llegaste al límite de {L['dia']} búsquedas de hoy. Vuelve a intentar mañana."
        r = [t for t in _rafaga.get(uid, []) if ahora - t < ventana]
        if L["rafaga"] and len(r) >= L["rafaga"]:
            espera = max(1, int((ventana - (ahora - r[0])) // 60) + 1)
            _rafaga[uid] = r
            return f"Hiciste muchas búsquedas seguidas. Espera unos {espera} minuto(s) y vuelve a intentar."
        r.append(ahora)
        _rafaga[uid] = r
        _diario[(uid, dia)] = _diario.get((uid, dia), 0) + 1
        _total["n"] += 1
        if len(_rafaga) > 5000:
            for k in [k for k, v in _rafaga.items() if not v or ahora - v[-1] >= ventana]:
                _rafaga.pop(k, None)
    return ""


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
            ok, msg, root = _revisar_cuenta(uid, bearer)
            if not ok:
                raise HTTPException(status_code=403, detail=msg)
            if root:
                return True
            apagado, msg = _revisar_interruptor(bearer)
            if apagado:
                raise HTTPException(status_code=423, detail=msg)
            msg = _contar(uid)
            if msg:
                raise HTTPException(status_code=429, detail=msg)
            return True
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
        "servidor": SERVIDOR,
        "limites": dict(_lim),
        "hoy": _total["n"] if _total["dia"] == _dia() else 0,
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
