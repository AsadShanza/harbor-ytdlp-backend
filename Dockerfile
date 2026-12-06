FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    POT_PORT=4416 \
    POT_PROVIDER_URL=http://127.0.0.1:4416 \
    MAX_CONCURRENT_DOWNLOADS=1 \
    MAX_FILESIZE_MB=350

# Install ffmpeg, curl, git, ca-certificates, and Node.js 20 LTS
# Node.js serves both as yt-dlp's JS challenge runtime (EJS) and runtime for bgutil PO Token server.
RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg \
      curl \
      ca-certificates \
      git \
      gnupg \
    && mkdir -p /etc/apt/keyrings \
    && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg \
    && echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_20.x nodistro main" > /etc/apt/sources.list.d/nodesource.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends nodejs \
    && apt-get purge -y --auto-remove gnupg \
    && rm -rf /var/lib/apt/lists/*

# Build bgutil-ytdlp-pot-provider HTTP server in /opt/bgutil-pot
RUN git clone --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil-pot \
    && cd /opt/bgutil-pot/server \
    && npm ci \
    && npx tsc \
    && npm prune --omit=dev \
    && npm cache clean --force \
    && rm -rf /opt/bgutil-pot/.git

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py start.sh ./
RUN chmod +x /app/start.sh \
    && useradd --create-home --shell /bin/bash appuser \
    && chown -R appuser:appuser /app /opt/bgutil-pot

USER appuser

EXPOSE 8080

CMD ["/app/start.sh"]
