FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SCRAPER_MODE=daemon \
    SCRAPER_INTERVAL=1800 \
    SCRAPER_FEED_INTERVAL=14400 \
    SCRAPER_INCLUDE_FEEDS=true \
    SCRAPER_HYDRATE_LIMIT=40 \
    SCRAPER_CONCURRENCY=4 \
    SCRAPER_ADAPTIVE_STORAGE_PATH=/app/data/adaptive.db \
    SCRAPER_SERVER_HOST=0.0.0.0 \
    SCRAPER_SERVER_PORT=8090 \
    SCRAPER_ENV=production

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    libxml2 \
    libxslt1.1 \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
RUN mkdir -p src/jobhub_scraper \
    && pip install --no-cache-dir setuptools \
    && pip install --no-cache-dir --no-build-isolation . \
    && rm -rf src

COPY src ./src
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN pip install --no-cache-dir --no-deps --no-build-isolation . \
    && sed -i 's/\r$//' /usr/local/bin/docker-entrypoint.sh \
    && chmod +x /usr/local/bin/docker-entrypoint.sh \
    && useradd --create-home --uid 10001 scraper \
    && mkdir -p /app/data \
    && chown -R scraper:scraper /app

EXPOSE 8090

USER scraper

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/healthz', timeout=3)" || exit 1

STOPSIGNAL SIGINT

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD []
