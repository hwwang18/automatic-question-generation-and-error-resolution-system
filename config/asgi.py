"""ASGI 入口（预留；首版生产使用 WSGI + Gunicorn）。"""

from __future__ import annotations

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

application = get_asgi_application()
