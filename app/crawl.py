from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from urllib.parse import urlparse

from redis import Redis

from .db import add_page_with_links
from .scrape import ScrapeResult, scrape_url


DEFAULT_REDIS_URL = "redis://localhost:6379/0"


@dataclass(frozen=True)
class CrawlStats:
    scraped: int
    queued: int
    skipped: int
    failed: int


@dataclass
class CrawlWorkerStats:
    scraped: int = 0
    queued: int = 0
    skipped: int = 0
    failed: int = 0


def redis_client() -> Redis:
    return Redis.from_url(
        os.environ.get("REDIS_URL", DEFAULT_REDIS_URL),
        decode_responses=True,
    )


def _site_key(start_url: str) -> str:
    parsed = urlparse(start_url)
    return f"{parsed.scheme}:{parsed.netloc}".lower()


def _queue_name(site_key: str) -> str:
    return f"crawl:{site_key}:pending"


def _queued_name(site_key: str) -> str:
    return f"crawl:{site_key}:queued"


def _visited_name(site_key: str) -> str:
    return f"crawl:{site_key}:visited"


def _failed_name(site_key: str) -> str:
    return f"crawl:{site_key}:failed"


def _same_site(start_url: str, candidate_url: str) -> bool:
    start = urlparse(start_url)
    candidate = urlparse(candidate_url)
    return candidate.scheme in {"http", "https"} and candidate.netloc == start.netloc


def enqueue_start_url(start_url: str) -> int:
    redis = redis_client()
    site_key = _site_key(start_url)
    queued_name = _queued_name(site_key)

    if redis.sadd(queued_name, start_url):
        redis.rpush(_queue_name(site_key), start_url)
        return 1
    return 0


def clear_crawl(start_url: str) -> None:
    redis = redis_client()
    site_key = _site_key(start_url)
    redis.delete(
        _queue_name(site_key),
        _queued_name(site_key),
        _visited_name(site_key),
        _failed_name(site_key),
    )


def _enqueue_discovered_links(
    start_url: str,
    result: ScrapeResult,
    max_new_links: int | None,
) -> int:
    redis = redis_client()
    site_key = _site_key(start_url)
    queue_name = _queue_name(site_key)
    queued_name = _queued_name(site_key)
    visited_name = _visited_name(site_key)
    queued = 0

    for link in result.links:
        if max_new_links is not None and queued >= max_new_links:
            break
        if not _same_site(start_url, link):
            continue
        if redis.sismember(visited_name, link):
            continue
        if redis.sadd(queued_name, link):
            redis.rpush(queue_name, link)
            queued += 1

    return queued


def _process_url(
    start_url: str,
    url: str,
    timeout_s: int,
    max_new_links: int | None = None,
) -> CrawlStats:
    redis = redis_client()
    site_key = _site_key(start_url)
    visited_name = _visited_name(site_key)
    failed_name = _failed_name(site_key)

    if redis.sismember(visited_name, url):
        return CrawlStats(scraped=0, queued=0, skipped=1, failed=0)

    try:
        result = scrape_url(url, timeout_s=timeout_s)
        add_page_with_links(
            result.url,
            result.status_code,
            result.title,
            result.links,
            products=result.products,
        )
        redis.sadd(visited_name, url)
        queued = _enqueue_discovered_links(start_url, result, max_new_links)
        return CrawlStats(scraped=1, queued=queued, skipped=0, failed=0)
    except Exception as exc:
        redis.sadd(failed_name, f"{url}\t{type(exc).__name__}: {exc}")
        return CrawlStats(scraped=0, queued=0, skipped=0, failed=1)


def crawl_site(
    start_url: str,
    max_pages: int = 100,
    timeout_s: int = 15,
    reset: bool = False,
) -> CrawlStats:
    if reset:
        clear_crawl(start_url)

    enqueue_start_url(start_url)

    redis = redis_client()
    site_key = _site_key(start_url)
    queue_name = _queue_name(site_key)

    scraped = 0
    queued = 0
    skipped = 0
    failed = 0

    while scraped < max_pages:
        url = redis.lpop(queue_name)
        if url is None:
            break

        stats = _process_url(
            start_url,
            url,
            timeout_s=timeout_s,
            max_new_links=max_pages - scraped,
        )
        scraped += stats.scraped
        queued += stats.queued
        skipped += stats.skipped
        failed += stats.failed

    return CrawlStats(
        scraped=scraped,
        queued=queued,
        skipped=skipped,
        failed=failed,
    )


def _worker_loop(
    start_url: str,
    timeout_s: int,
    poll_timeout_s: int,
    stop_event: threading.Event,
    stats: CrawlWorkerStats,
    stats_lock: threading.Lock,
) -> None:
    redis = redis_client()
    queue_name = _queue_name(_site_key(start_url))

    while not stop_event.is_set():
        item = redis.blpop(queue_name, timeout=poll_timeout_s)
        if item is None:
            continue

        _, url = item
        result = _process_url(start_url, url, timeout_s=timeout_s)
        with stats_lock:
            stats.scraped += result.scraped
            stats.queued += result.queued
            stats.skipped += result.skipped
            stats.failed += result.failed


def run_crawl_workers(
    start_url: str,
    threads: int = 1,
    timeout_s: int = 15,
    poll_timeout_s: int = 5,
    reset: bool = False,
) -> CrawlWorkerStats:
    if threads < 1:
        raise ValueError("threads must be at least 1")

    if reset:
        clear_crawl(start_url)

    enqueue_start_url(start_url)

    stop_event = threading.Event()
    stats = CrawlWorkerStats()
    stats_lock = threading.Lock()
    workers = [
        threading.Thread(
            target=_worker_loop,
            args=(
                start_url,
                timeout_s,
                poll_timeout_s,
                stop_event,
                stats,
                stats_lock,
            ),
            name=f"crawler-{i + 1}",
        )
        for i in range(threads)
    ]

    for worker in workers:
        worker.start()

    try:
        for worker in workers:
            worker.join()
    except KeyboardInterrupt:
        stop_event.set()
        for worker in workers:
            worker.join()

    return stats
