# jobhub-scraper

Stateless Python vacancy extraction worker for JobHub (`jobhub-api`), powered by shared **`curl_cffi` TLS impersonation + Scrapling adaptive CSS selectors** with HMAC-SHA256 authenticated internal API transport.

## Configuration

Copy `.env.example` to `.env`. Only two environment variables are required:

- `JOBHUB_API_URL` (e.g. `http://host.docker.internal:8000`)
- `SCRAPER_WEBHOOK_SECRET` (must match `jobhub-api` `SCRAPER_WEBHOOK_SECRET`)

## Quickstart (Docker, Python 3.12)

```bash
cp .env.example .env
docker build -t jobhub-scraper .
docker compose up -d
```

Run tests without baking dev dependencies into the production image:

```powershell
docker run --rm --user root -v "${PWD}\tests:/app/tests" jobhub-scraper sh -c "pip install -q --no-cache-dir pytest pytest-asyncio respx && pytest -v"
```

## CLI Commands

- `python -m jobhub_scraper run-once [--include-feeds] [--hydrate-limit 40] [--concurrency 4]`
- `python -m jobhub_scraper hydrate [--limit 60] [--concurrency 4]`
- `python -m jobhub_scraper daemon [--interval 1800] [--feed-interval 14400] [--include-feeds] [--hydrate-limit 40]`
- `python -m jobhub_scraper list-adapters`
