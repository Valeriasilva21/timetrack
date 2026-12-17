# syntax=docker/dockerfile:1
FROM python:3.14-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /srv

# Dependencias primero, para aprovechar la caché de capas.
COPY pyproject.toml requirements.lock ./
COPY app ./app
RUN pip install -c requirements.lock .

COPY static ./static

# Usuario sin privilegios.
RUN useradd --create-home --uid 10001 appuser
USER appuser

ENV ENVIRONMENT=production \
    PORT=8000
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8000\")}/health', timeout=4)"

# --proxy-headers + forwarded-allow-ips: la plataforma termina TLS delante del contenedor.
CMD ["sh", "-c", "exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips='*' --no-server-header"]
