"""ASGI entrypoint: ``uvicorn main:app`` (Dockerfile, tox and CI rely on this path).

The application lives in the ``xgpu`` package; see xgpu/app.py.
"""

import logging

from xgpu.app import create_app

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

app = create_app()
