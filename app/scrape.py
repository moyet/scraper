from __future__ import annotations

import json
import re
import urllib.request
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from urllib.parse import urldefrag, urljoin

from lxml import html


@dataclass(frozen=True)
class ProductResult:
    product_name: str | None
    price: Decimal | None
    currency: str | None


@dataclass(frozen=True)
class ScrapeResult:
    url: str
    status_code: int | None
    title: str | None
    links: list[str]
    products: list[ProductResult]


_CHARSET_RE = re.compile(r"charset=([^\s;]+)", re.IGNORECASE)
_PRICE_RE = re.compile(r"\d+(?:[.,]\d+)?")
_LOWER = "abcdefghijklmnopqrstuvwxyz"
_UPPER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _parse_decimal(value: object) -> Decimal | None:
    if value is None:
        return None

    match = _PRICE_RE.search(str(value).replace(" ", ""))
    if not match:
        return None

    try:
        return Decimal(match.group(0).replace(",", "."))
    except InvalidOperation:
        return None


def _clean_text(value: object) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text or None


def _as_list(value: object) -> list[object]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _walk_json(value: object) -> list[dict]:
    found: list[dict] = []
    if isinstance(value, dict):
        found.append(value)
        for child in value.values():
            found.extend(_walk_json(child))
    elif isinstance(value, list):
        for child in value:
            found.extend(_walk_json(child))
    return found


def _is_product(node: dict) -> bool:
    type_value = node.get("@type")
    types = [str(t).lower() for t in _as_list(type_value)]
    return "product" in types


def _extract_offer(product: dict) -> tuple[Decimal | None, str | None]:
    for offer in _as_list(product.get("offers")):
        if not isinstance(offer, dict):
            continue
        price = _parse_decimal(
            offer.get("price")
            or offer.get("lowPrice")
            or offer.get("highPrice")
        )
        currency = offer.get("priceCurrency")
        return price, str(currency) if currency else None
    return None, None


def _extract_json_ld_products(doc: html.HtmlElement) -> list[ProductResult]:
    products: list[ProductResult] = []
    scripts = doc.xpath("//script[@type='application/ld+json']/text()")

    for script in scripts:
        try:
            data = json.loads(script)
        except json.JSONDecodeError:
            continue

        for node in _walk_json(data):
            if not _is_product(node):
                continue

            price, currency = _extract_offer(node)
            name = node.get("name")
            products.append(
                ProductResult(
                    product_name=str(name).strip() if name else None,
                    price=price,
                    currency=currency,
                )
            )

    return products


def _first_xpath_text(node: html.HtmlElement, *selectors: str) -> str | None:
    for selector in selectors:
        for value in node.xpath(selector):
            if isinstance(value, html.HtmlElement):
                value = value.text_content()
            cleaned = _clean_text(value)
            if cleaned:
                return cleaned
    return None


def _extract_microdata_products(doc: html.HtmlElement) -> list[ProductResult]:
    products: list[ProductResult] = []

    for node in doc.xpath("//*[@itemtype]"):
        itemtype = " ".join(node.xpath("./@itemtype")).lower()
        if "product" not in itemtype:
            continue

        name = _first_xpath_text(
            node,
            ".//*[@itemprop='name']/@content",
            ".//*[@itemprop='name']/text()",
            ".//*[@itemprop='name']",
        )
        price_text = _first_xpath_text(
            node,
            ".//*[@itemprop='price']/@content",
            ".//*[@itemprop='price']/text()",
            ".//*[@itemprop='lowPrice']/@content",
            ".//*[@itemprop='lowPrice']/text()",
        )
        currency = _first_xpath_text(
            node,
            ".//*[@itemprop='priceCurrency']/@content",
            ".//*[@itemprop='priceCurrency']/text()",
        )

        if name is None and price_text is None:
            continue

        products.append(
            ProductResult(
                product_name=name,
                price=_parse_decimal(price_text),
                currency=currency,
            )
        )

    return products


def _meta_content(doc: html.HtmlElement, *names: str) -> str | None:
    selectors = []
    for name in names:
        selectors.append(f"//meta[@property='{name}']/@content")
        selectors.append(f"//meta[@name='{name}']/@content")

    for selector in selectors:
        values = [v.strip() for v in doc.xpath(selector) if v.strip()]
        if values:
            return values[0]
    return None


def _extract_meta_product(doc: html.HtmlElement) -> ProductResult | None:
    name = _meta_content(doc, "og:title", "twitter:title")
    price = _parse_decimal(
        _meta_content(doc, "product:price:amount", "og:price:amount")
    )
    currency = _meta_content(
        doc,
        "product:price:currency",
        "og:price:currency",
    )

    if name is None and price is None:
        return None

    return ProductResult(product_name=name, price=price, currency=currency)


def _extract_visible_price_product(doc: html.HtmlElement) -> ProductResult | None:
    title = _first_xpath_text(doc, "//h1/text()", "//title/text()")
    price_text = _first_xpath_text(
        doc,
        f"//*[contains(translate(@class, '{_UPPER}', '{_LOWER}'), 'price')]/@content",
        f"//*[contains(translate(@class, '{_UPPER}', '{_LOWER}'), 'price')]/text()",
        f"//*[contains(translate(@id, '{_UPPER}', '{_LOWER}'), 'price')]/@content",
        f"//*[contains(translate(@id, '{_UPPER}', '{_LOWER}'), 'price')]/text()",
        "//*[@data-price]/@data-price",
    )
    price = _parse_decimal(price_text)

    if title is None or price is None:
        return None

    return ProductResult(product_name=title, price=price, currency=None)


def _extract_products(doc: html.HtmlElement) -> list[ProductResult]:
    for extractor in (
        _extract_json_ld_products,
        _extract_microdata_products,
    ):
        products = extractor(doc)
        if products:
            return products

    meta_product = _extract_meta_product(doc)
    if meta_product:
        return [meta_product]

    visible_product = _extract_visible_price_product(doc)
    return [visible_product] if visible_product else []


def scrape_url(url: str, timeout_s: int = 15) -> ScrapeResult:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "python_project/1.0 (lxml scraper)",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )

    status_code: int | None = None
    html_text = ""
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        status_code = getattr(resp, "status", None)
        raw = resp.read()
        content_type = resp.headers.get("content-type", "")
        m = _CHARSET_RE.search(content_type)
        encoding = (m.group(1) if m else "utf-8").strip("\"' ")
        html_text = raw.decode(encoding, errors="replace")

    doc = html.fromstring(html_text, base_url=url)
    titles = [t.strip() for t in doc.xpath("//title/text()") if t.strip()]
    hrefs = [h.strip() for h in doc.xpath("//a/@href") if h.strip()]
    links = sorted(
        {
            urldefrag(urljoin(url, link)).url
            for link in hrefs
            if not link.lower().startswith(("mailto:", "tel:", "javascript:"))
        }
    )

    return ScrapeResult(
        url=url,
        status_code=status_code,
        title=titles[0] if titles else None,
        links=links,
        products=_extract_products(doc),
    )
