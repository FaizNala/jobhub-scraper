#!/bin/sh
set -eu

storage_path="${SCRAPER_ADAPTIVE_STORAGE_PATH:-/app/data/adaptive.db}"
storage_dir="$(dirname "$storage_path")"

if ! mkdir -p "$storage_dir" 2>/dev/null || [ ! -w "$storage_dir" ]; then
  echo "Warning: adaptive storage dir '$storage_dir' is not writable; falling back to /tmp/jobhub_adaptive.db" >&2
  export SCRAPER_ADAPTIVE_STORAGE_PATH="/tmp/jobhub_adaptive.db"
else
  export SCRAPER_ADAPTIVE_STORAGE_PATH="$storage_path"
fi

is_truthy() {
  case "$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')" in
    1|true|yes|on) return 0 ;;
    *) return 1 ;;
  esac
}

if [ "$#" -gt 0 ]; then
  case "$1" in
    run-once|hydrate|daemon|list-adapters)
      exec python -m jobhub_scraper "$@"
      ;;
    *)
      exec "$@"
      ;;
  esac
fi

mode="${SCRAPER_MODE:-daemon}"
interval="${SCRAPER_INTERVAL:-1800}"
feed_interval="${SCRAPER_FEED_INTERVAL:-14400}"
include_feeds="${SCRAPER_INCLUDE_FEEDS:-true}"
hydrate_limit="${SCRAPER_HYDRATE_LIMIT:-40}"
concurrency="${SCRAPER_CONCURRENCY:-4}"

case "$mode" in
  daemon)
    set -- daemon \
      --interval "$interval" \
      --feed-interval "$feed_interval" \
      --hydrate-limit "$hydrate_limit" \
      --concurrency "$concurrency"
    if is_truthy "$include_feeds"; then
      set -- "$@" --include-feeds
    fi
    exec python -m jobhub_scraper "$@"
    ;;
  run-once)
    set -- run-once \
      --hydrate-limit "$hydrate_limit" \
      --concurrency "$concurrency"
    if is_truthy "$include_feeds"; then
      set -- "$@" --include-feeds
    fi
    exec python -m jobhub_scraper "$@"
    ;;
  hydrate)
    exec python -m jobhub_scraper hydrate \
      --limit "$hydrate_limit" \
      --concurrency "$concurrency"
    ;;
  *)
    echo "Unknown SCRAPER_MODE '$mode' (expected daemon, run-once, or hydrate)" >&2
    exit 1
    ;;
esac
