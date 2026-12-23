FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app:/app/fastapi
WORKDIR /app
COPY requirements.txt /app/requirements.txt
COPY fastapi/requirements.txt /app/fastapi/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt -r /app/fastapi/requirements.txt \
    && useradd --system --uid 10001 --no-create-home api

COPY manage.py .
COPY config config
COPY catalog catalog
COPY fastapi/photo_api fastapi/photo_api

USER 10001
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "photo_api.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
