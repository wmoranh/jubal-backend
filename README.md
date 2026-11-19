---
title: Jubal
emoji: 🎵
colorFrom: red
colorTo: pink
sdk: docker
app_port: 7860
pinned: false
license: mit
short_description: Jubal
---

# Jubal

Backend de búsqueda en YouTube Music vía `ytmusicapi` (MIT). Sin claves de Google
ni cuotas. Pensado para alimentar el buscador de Jubal.

## Por qué Docker SDK (no Gradio SDK)

El SDK Gradio de HF Spaces tiene un supervisor que mata el proceso si no se
ajusta exactamente a su ciclo de vida esperado (`demo.launch()` + SSR mode),
y eso entraba en conflicto con montar rutas FastAPI personalizadas en `/api/*`
("Stopping Node.js server..." a los pocos segundos).

Con **Docker SDK** controlamos el proceso entero: un `Dockerfile` mínimo que
arranca `uvicorn app:app` en el puerto 7860. El supervisor de Docker Spaces
solo comprueba que el puerto 7860 responda HTTP, sin imponer un ciclo de vida
de Gradio. Es gratis en hardware CPU Basic.

## Cómo funciona

- En `/` se monta una demo visual de Gradio para probar el motor.
- En `/api/*` se monta FastAPI con los endpoints que usa Jubal.html.
- Patrón canónico de la doc de Gradio: `app = FastAPI()` +
  `gr.mount_gradio_app(app, demo, path="/")` + `uvicorn.run(app)`.

## Endpoints

- `GET /api/health` — estado del servidor (público).
- `GET /api/search?q=...` — búsqueda de canciones (requiere token si `JUBAL_TOKEN` está definido).
- `GET /api/search-playlists?q=...` — búsqueda de listas.
- `GET /api/playlist/:id` — pistas de una lista.

## Configuración

Define el *secret* `JUBAL_TOKEN` en Settings → Repository secrets con un valor
aleatorio largo (ej. 32 caracteres). Las peticiones deberán incluir
`?token=TU_TOKEN` o la cabecera `Authorization: Bearer TU_TOKEN`.

Si NO defines `JUBAL_TOKEN`, el servidor queda público (cualquiera con la URL
puede usarlo). No recomendado: HF Spaces es público por defecto.
