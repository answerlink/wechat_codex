FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

ARG PIP_INDEX_URL=https://pypi.org/simple
COPY requirements.txt .
RUN pip install --no-cache-dir --index-url "$PIP_INDEX_URL" -r requirements.txt
RUN sed -i \
        -e 's|deb.debian.org/debian|mirrors.cloud.tencent.com/debian|g' \
        -e 's|security.debian.org/debian-security|mirrors.cloud.tencent.com/debian-security|g' \
        /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/*

COPY app.py configure_codex.py manage_robot.py dashboard.html docker-entrypoint.sh ./
RUN chmod +x docker-entrypoint.sh && mkdir -p /data /workspaces

EXPOSE 8000

ENTRYPOINT ["sh", "/app/docker-entrypoint.sh"]
