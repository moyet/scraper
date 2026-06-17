from __future__ import annotations

import argparse
import json
import re
import sys

from .crawl import crawl_site, run_crawl_workers
from .db import (
    add_item,
    add_page_with_links,
    init_db,
    list_items,
    list_links,
    list_pages,
    list_products,
    list_shipping_providers,
)
from .matas import MatasCheckoutAddress, run_matas_checkout_flow
from .scrape import scrape_url


def _normalize_danish_phone(phone: str) -> str:
    normalized = re.sub(r"\D", "", phone)
    if normalized.startswith("45") and len(normalized) == 10:
        normalized = normalized[2:]
    return normalized


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="Opret tabeller")

    add_p = sub.add_parser("add", help="Indsæt en række")
    add_p.add_argument("text")

    sub.add_parser("list", help="List rækker (JSON)")

    scrape_p = sub.add_parser("scrape", help="Scrape en URL med lxml og gem i DB")
    scrape_p.add_argument("url")
    scrape_p.add_argument("--timeout", type=int, default=15)

    crawl_p = sub.add_parser("crawl", help="Crawl et helt site via Redis-koe")
    crawl_p.add_argument("url")
    crawl_p.add_argument("--max-pages", type=int, default=100)
    crawl_p.add_argument("--timeout", type=int, default=15)
    crawl_p.add_argument("--reset", action="store_true")

    worker_p = sub.add_parser("worker", help="Start crawler threads der poller Redis")
    worker_p.add_argument("url")
    worker_p.add_argument("--threads", type=int, default=1)
    worker_p.add_argument("--timeout", type=int, default=15)
    worker_p.add_argument("--poll-timeout", type=int, default=5)
    worker_p.add_argument("--reset", action="store_true")

    pages_p = sub.add_parser("pages", help="List seneste scraped pages (JSON)")
    pages_p.add_argument("--limit", type=int, default=20)

    links_p = sub.add_parser("links", help="List gemte links (JSON)")
    links_p.add_argument("--page-id", type=int)
    links_p.add_argument("--limit", type=int, default=100)

    products_p = sub.add_parser("products", help="List fundne produkter (JSON)")
    products_p.add_argument("--limit", type=int, default=100)

    shipping_p = sub.add_parser("shipping", help="List fundne shipping providers (JSON)")
    shipping_p.add_argument("--limit", type=int, default=100)

    matas_p = sub.add_parser("matas-checkout", help="Find Matas shipping providers")
    matas_p.add_argument("--url", default="https://www.matas.dk/")
    matas_p.add_argument("--headed", action="store_true")
    matas_p.add_argument("--timeout-ms", type=int, default=15000)
    matas_p.add_argument("--debug-dir", default="debug/matas")
    matas_p.add_argument("--name")
    matas_p.add_argument("--address")
    matas_p.add_argument("--zip-code")
    matas_p.add_argument("--city")
    matas_p.add_argument("--email")
    matas_p.add_argument("--phone")

    args = parser.parse_args(argv)

    if args.cmd == "init":
        init_db()
        print("ok")
        return 0

    if args.cmd == "add":
        init_db()
        item_id = add_item(args.text)
        print(item_id)
        return 0

    if args.cmd == "list":
        init_db()
        print(json.dumps(list_items(), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "scrape":
        result = scrape_url(args.url, timeout_s=args.timeout)
        page_id = add_page_with_links(
            result.url,
            result.status_code,
            result.title,
            result.links,
            products=result.products,
        )
        print(
            json.dumps(
                {
                    "page_id": page_id,
                    "url": result.url,
                    "status_code": result.status_code,
                    "title": result.title,
                    "links": result.links,
                    "products": [
                        {
                            "product_name": product.product_name,
                            "price": str(product.price)
                            if product.price is not None
                            else None,
                            "currency": product.currency,
                        }
                        for product in result.products
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.cmd == "crawl":
        stats = crawl_site(
            args.url,
            max_pages=args.max_pages,
            timeout_s=args.timeout,
            reset=args.reset,
        )
        print(
            json.dumps(
                {
                    "scraped": stats.scraped,
                    "queued": stats.queued,
                    "skipped": stats.skipped,
                    "failed": stats.failed,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.cmd == "worker":
        stats = run_crawl_workers(
            args.url,
            threads=args.threads,
            timeout_s=args.timeout,
            poll_timeout_s=args.poll_timeout,
            reset=args.reset,
        )
        print(
            json.dumps(
                {
                    "scraped": stats.scraped,
                    "queued": stats.queued,
                    "skipped": stats.skipped,
                    "failed": stats.failed,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.cmd == "pages":
        init_db()
        print(json.dumps(list_pages(limit=args.limit), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "links":
        init_db()
        print(
            json.dumps(
                list_links(page_id=args.page_id, limit=args.limit),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.cmd == "products":
        init_db()
        print(
            json.dumps(
                list_products(limit=args.limit),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.cmd == "shipping":
        init_db()
        print(
            json.dumps(
                list_shipping_providers(limit=args.limit),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.cmd == "matas-checkout":
        address_values = [
            args.name,
            args.address,
            args.zip_code,
            args.city,
            args.email,
            args.phone,
        ]
        checkout_address = None
        if any(address_values):
            missing_address_args = [
                name
                for name, value in [
                    ("--name", args.name),
                    ("--address", args.address),
                    ("--zip-code", args.zip_code),
                    ("--email", args.email),
                    ("--phone", args.phone),
                ]
                if not value
            ]
            if missing_address_args:
                parser.error(
                    "matas-checkout address requires "
                    + ", ".join(missing_address_args)
                )

            phone = _normalize_danish_phone(args.phone)
            if len(phone) != 8 or phone.startswith(("0", "1")):
                parser.error(
                    "--phone must be a valid Danish 8-digit phone number, "
                    "for example 20123456"
                )

            checkout_address = MatasCheckoutAddress(
                name=args.name,
                address=args.address,
                zip_code=args.zip_code,
                city=args.city,
                email=args.email,
                phone=phone,
            )

        init_db()
        result = run_matas_checkout_flow(
            start_url=args.url,
            headless=not args.headed,
            timeout_ms=args.timeout_ms,
            debug_dir=args.debug_dir,
            checkout_address=checkout_address,
        )
        print(
            json.dumps(
                {
                    "page_id": result.page_id,
                    "product_id": result.product_id,
                    "product_url": result.product_url,
                    "checkout_url": result.checkout_url,
                    "debug_dir": result.debug_dir,
                    "shipping_providers": [
                        {
                            "name": provider["name"],
                            "price": str(provider["price"])
                            if provider.get("price") is not None
                            else None,
                            "currency": provider.get("currency"),
                        }
                        for provider in result.shipping_providers
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
