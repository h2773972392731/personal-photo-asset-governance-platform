import os

import django
from fastapi import FastAPI


def create_app() -> FastAPI:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    django.setup()

    from .routes import api

    return api
