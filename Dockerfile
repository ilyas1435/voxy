FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOST=0.0.0.0 \
    PORT=8090

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/* /usr/share/doc/* /usr/share/man/* /usr/share/info/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

RUN groupadd --system voxy \
    && useradd --system --gid voxy --home-dir /app --shell /usr/sbin/nologin voxy \
    && mkdir -p /app/voxy_output /app/voxy_work \
    && chown -R voxy:voxy /app

COPY --chown=voxy:voxy . .

USER voxy

EXPOSE 8090

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python3 -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8090') + '/setup', timeout=5)" || exit 1

STOPSIGNAL SIGTERM

CMD ["sh", "-c", "if [ -f telegram.json ] && [ -s telegram.json ]; then exec python3 bot.py; else exec python3 web.py; fi"]