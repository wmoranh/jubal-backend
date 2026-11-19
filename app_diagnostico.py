"""
App de diagnóstico para Hugging Face Spaces (SDK gradio).

Este archivo NO es el backend real. Es una app Gradio MÍNIMA para diagnosticar
si tu Space funciona con el SDK Gradio. Úsalo así:

1. Renombra tu `app.py` actual a `app.py.bak`
2. Renombra este archivo a `app.py`
3. Sube el cambio al Space (commit en la rama main)
4. Espera a que se reconstruya y mira el container log

Si este app MÍNIMO sobrevive (sin "Stopping Node.js server..."), el problema
es la integración FastAPI+Gradio del backend real, y la solución es migrar
al SDK Docker (ver README.md).

Si incluso este app MÍNIMO muere, el problema es el Space mismo (configuración,
hardware, cuota, etc.) y hay que revisar Settings → Hardware.

Para restaurar el backend real: vuelve a poner tu `app.py` original.
"""

import gradio as gr

with gr.Blocks(title="Jubal — diagnóstico") as demo:
    gr.Markdown("# 🎵 Jubal — diagnóstico del Space")
    gr.Markdown(
        "Si ves esta página y el Space está en estado **Running**, el SDK Gradio "
        "funciona correctamente en tu cuenta. El problema del backend real es la "
        "integración FastAPI+Gradio, y la solución recomendada es migrar al "
        "**SDK Docker** (ver README.md)."
    )
    gr.Markdown(
        "**Estado esperado:** Running (no Runtime error, no 'Stopping Node.js "
        "server...'). Si ves 'Stopping Node.js server...' aquí también, el Space "
        "tiene un problema de configuración."
    )

if __name__ == "__main__":
    demo.launch()
