FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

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
RUN pip install --no-cache-dir --no-deps --no-build-isolation . \
    && useradd --create-home --uid 10001 scraper \
    && mkdir -p /app/data \
    && chown -R scraper:scraper /app

USER scraper

CMD ["python", "-m", "jobhub_scraper", "run-once", "--include-feeds"]
