# Dockerfile para Jubal backend en Hugging Face Spaces (SDK docker)
# Con Docker SDK controlamos el ciclo de vida: uvicorn arranca y bloquea.
# El supervisor de HF Spaces solo comprueba que el puerto 7860 responda HTTP.

FROM python:3.12-slim

# Dependencias del sistema: ffmpeg (para ytmusicapi), git (útil), curl (debug)
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        git \
        curl \
        libgl1 \
        libsm6 \
        libxext6 \
    && rm -rf /var/lib/apt/lists/*

# Crear usuario no-root (HF Spaces exige UID 1000)
RUN useradd -m -u 1000 user
USER user
ENV HOME=/home/user \
    PATH=/home/user/.local/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR $HOME/app

# Copiar requirements y instalar (antes del código para aprovechar cache)
COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# Copiar el resto del código
COPY --chown=user . .

# Exponer el puerto que usa el supervisor de HF Spaces
EXPOSE 7860

# Arrancar uvicorn apuntando al objeto `app` de app.py.
# `app` es la FastAPI que ya tiene Gradio montado en "/" vía gr.mount_gradio_app.
# HF Spaces inyecta automáticamente la variable de entorno PORT=7860.
CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${PORT:-7860}"]
