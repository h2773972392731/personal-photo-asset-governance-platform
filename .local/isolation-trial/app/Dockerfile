FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends libimage-exiftool-perl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 photos \
    && useradd --uid 10001 --gid photos --no-create-home photos \
    && install -d -o photos -g photos /var/lib/photo-governance /var/lib/photo-governance/previews

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY manage.py .
COPY config config
COPY catalog catalog

USER photos
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "2", "--threads", "2", "--timeout", "90"]

