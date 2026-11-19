# Desplegar Jubal backend en Render

Render es una alternativa a HF Spaces que **no tiene supervisors intrusivos**:
tú le dices cómo arrancar el proceso (`uvicorn app:app --port $PORT`) y él solo
comprueba que el puerto responda HTTP. Perfecto para FastAPI+Gradio.

Tier **free** (gratuito): 512 MB RAM, CPU compartido, el servicio **se duerme**
tras 15 min sin actividad y **despierta** con la primera petición (~30s de
espera). Suficiente para uso personal con Jubal.

---

## Paso 1 — Preparar el repositorio en GitHub

Necesitas una cuenta de GitHub (gratuita).

1. Crea un repo NUEVO en GitHub (no uses uno con basura encima):
   - https://github.com/new
   - Repository name: `jubal-backend`
   - **Public** o **Private** (ambos sirven para Render)
   - **NO** marques "Add a README", ".gitignore", "license" (los archivos del
     ZIP ya tienen todo lo necesario)
   - Create repository

2. Sube el contenido de la carpeta `jubal-backend/` del ZIP a la raíz de ese
   repo. Dos formas:

   **A) Por la web de GitHub (rápido)**:
   - En tu repo vacío: **Add file → Upload files**
   - Arrastra estos **5 archivos** directamente a la raíz (NO dentro de una subcarpeta):
     - `app.py`
     - `requirements.txt`
     - `render.yaml`
     - `README.md`
     - `.gitignore`
   - Commit changes → "Commit directly to main"

   **B) Por Git** (recomendado si lo vas a mantener):
   ```bash
   cd /ruta/donde/descomprimiste/el/zip/jubal-backend
   git init
   git add .
   git commit -m "backend inicial"
   git branch -M main
   git remote add origin https://github.com/TU_USUARIO/jubal-backend.git
   git push -u origin main
   ```

---

## Paso 2 — Crear el Web Service en Render

1. Entra en https://render.com y créate una cuenta (gratuita; puedes usar tu
   cuenta de GitHub para registrarte).

2. https://dashboard.render.com → **New +** → **Blueprint**

3. Selecciona tu repositorio `jubal-backend` de GitHub. (La primera vez te
   pedirá autorizar a Render a ver tus repos: autoriza solo ese, o "All repos"
   si prefieres.)

4. Render detecta el `render.yaml` y te muestra el servicio `jubal-backend`
   que va a crear. En la pantalla verás:

   - **Name**: `jubal-backend` (puedes cambiarlo)
   - **Branch**: `main`
   - **Plan**: `Free` ← déjalo así
   - **Region**: la más cercana a ti (frankfurt para Europa, oregon para USA, etc.)

5. **Antes de Apply**, baja a "Environment Variables" y rellena:
   - `JUBAL_TOKEN` → pega un token aleatorio largo. Genera uno así en tu
     terminal:
     ```bash
     python3 -c "import secrets; print(secrets.token_hex(24))"
     ```
     (ej: `a3f1c9b8e7d2...` de 48 caracteres)
   - Apunta ese token: lo necesitarás en Jubal.

6. **Apply**. Render empieza a construir:
   - `pip install` de las dependencias (~1-2 min)
   - `uvicorn app:app --port $PORT`
   - Verás los logs en tiempo real.

7. Cuando termine, Render te da una URL pública tipo:
   **`https://jubal-backend-XXXX.onrender.com`**
   (el `XXXX` depende del nombre que pusiste).

---

## Paso 3 — Verificar que funciona

1. Abre en el navegador:
   `https://jubal-backend-XXXX.onrender.com/api/health`
   → debe devolver JSON con `"ok": true, "auth": "activada"`.

2. Prueba búsqueda con token (reemplaza TU_TOKEN y TU-URL):
   ```bash
   curl "https://jubal-backend-XXXX.onrender.com/api/search?q=hillsong&token=TU_TOKEN"
   ```
   → JSON con `"count": 40` y `"results": [...]`.

3. Abre `https://jubal-backend-XXXX.onrender.com/` en el navegador → verás la
   UI de Gradio con "✅ Conectado · motor listo · auth activada".

> La primera vez puede tardar 30-60 s en responder (Render está "despertando"
> el servicio del free tier).

---

## Paso 4 — Apuntar Jubal al backend

1. Abre `Jubal.html` en tu navegador.
2. Botón 🔍 rojo "Buscar en YouTube" del header → icono ⚙ (arriba derecha del
   panel).
3. Rellena:
   - **URL del servidor**: `https://jubal-backend-XXXX.onrender.com` (sin `/` al final)
   - **Token**: el `JUBAL_TOKEN` que pusiste en Render
4. Guardar → "● Conectado · listo · auth OK".

La URL y el token se guardan en `localStorage` del navegador, así que solo se
pide una vez por dispositivo.

---

## Notas sobre el free tier de Render

| | Render Free |
|---|---|
| RAM | 512 MB |
| CPU | compartido |
| **Idle sleep** | se duerme tras 15 min sin peticiones |
| **Cold start** | ~30 s la primera petición tras idle |
| Horas/mes | 750 h (suficiente para uso continuo si hay tráfico) |
| SSL | automático (HTTPS) |
| Custom domain | en plan de pago |

- El "cold start" es lo único molesto: si dejaste Jubal abierto 20 min y
  vuelves a buscar, la primera petición tardará ~30 s. Las siguientes ya van
  rápido. Para uso personal esto es perfectamente asumible.
- Si quieres que no se duerma nunca, sube a plan "Starter" ($7/mes): sin sleep,
  más RAM, más CPU.

---

## Si algo falla

1. **Build falla en Render**: en el dashboard → tu servicio → "Logs" →
   sub-pestaña "Build". Mira el error de `pip install`. Normalmente es una
   versión mal fijada en `requirements.txt`.

2. **Deploy falla con "port not bound"**: Render mata el servicio si no escucha
   en `$PORT` en 60 s. Verifica que `startCommand` sea
   `uvicorn app:app --host 0.0.0.0 --port $PORT` (con `$PORT` literal, no un
   número fijo).

3. **`/api/search` da 502 "Error al consultar YouTube Music"**: YouTube está
   bloqueando temporalmente la IP de Render. Suele pasar a ratos. Si es
   permanente, Render tiene IPs compartidas que a veces entran en listas
   negras de Google. Solución: plan de pago (IP dedicada) o usar ytmusicapi
   con autenticación OAuth (más complejo).

4. **`/api/search` da 401 "Token requerido"**: falta el `?token=xxx` en la
   URL, o el token no coincide con el de Render. Revisa Environment Variables.

5. **El servicio se duerme mucho**: pon un cron-job externo
   (https://cron-job.org, https://uptimerobot.com) que haga `GET /api/health`
   cada 10 min. Eso mantiene el servicio despierto gratis.
