from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlparse

from .db import add_page_with_links, add_shipping_providers
from .scrape import ProductResult, scrape_url

if TYPE_CHECKING:
    from playwright.sync_api import Page as BrowserPage
else:
    BrowserPage = Any


SHIPPING_PROVIDER_RE = re.compile(
    r"\b(PostNord|DAO|GLS|Bring|Instabox|Burd|Matas(?:\s+butik)?)\b",
    re.IGNORECASE,
)
SHIPPING_SUPPLIER_RE = re.compile(r'"Shipping_([A-Za-z]+)"')
DELIVERY_METHOD_RE = re.compile(
    r'"shippingSupplierName":"([^"]+)".{0,800}?"price":\{[^}]*"price":"([^"]*)"',
    re.DOTALL,
)
DELIVERY_METHOD_PRICE_FIRST_RE = re.compile(
    r'"price":\{[^}]*"price":"([^"]*)".{0,800}?"shippingSupplierName":"([^"]+)"',
    re.DOTALL,
)
DELIVERY_PAGE_MODEL_RE = re.compile(
    r"React\.createElement\(Components\.DeliveryPage,\s*",
)
PRICE_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(kr\.?|DKK)", re.IGNORECASE)
PRODUCT_URL_RE = re.compile(r'"url":"(/[^"]+)"')
SHIPPING_NAME_ALIASES = {
    "bring": "Bring",
    "burd": "Burd",
    "burd home": "Burd",
    "dao": "DAO",
    "gls": "GLS",
    "instabox": "Instabox",
    "matas": "Matas",
    "matas butik": "Matas butik",
    "postnord": "PostNord",
}


@dataclass(frozen=True)
class MatasCheckoutResult:
    product_id: int | None
    page_id: int
    product_url: str
    shipping_providers: list[dict]
    checkout_url: str
    debug_dir: str | None


@dataclass(frozen=True)
class MatasCheckoutAddress:
    name: str
    address: str
    zip_code: str
    email: str
    phone: str
    city: str | None = None


def _parse_price(text: str) -> tuple[Decimal | None, str | None]:
    match = PRICE_RE.search(text)
    if not match:
        return None, None

    try:
        return Decimal(match.group(1).replace(",", ".")), "DKK"
    except InvalidOperation:
        return None, "DKK"


def _canonical_shipping_name(name: str) -> str:
    cleaned_name = name.replace("Shipping_", "").strip()
    key = " ".join(cleaned_name.split()).lower()
    return SHIPPING_NAME_ALIASES.get(key, cleaned_name)


def _append_shipping_provider(
    providers: list[dict],
    seen: set[str],
    name: str,
    price: Decimal | None = None,
    currency: str | None = None,
) -> None:
    canonical_name = _canonical_shipping_name(name)
    key = canonical_name.lower()
    if key in seen:
        return

    providers.append(
        {"name": canonical_name, "price": price, "currency": currency}
    )
    seen.add(key)


def _extract_delivery_model(content: str) -> dict | None:
    match = DELIVERY_PAGE_MODEL_RE.search(content)
    if not match:
        return None

    try:
        model, _ = json.JSONDecoder().raw_decode(content[match.end() :])
    except json.JSONDecodeError:
        return None

    if isinstance(model, dict):
        return model.get("model", model)
    return None


def _walk_json(value: Any) -> list[Any]:
    values = [value]
    if isinstance(value, dict):
        for child in value.values():
            values.extend(_walk_json(child))
    elif isinstance(value, list):
        for child in value:
            values.extend(_walk_json(child))
    return values


def _extract_shipping_providers_from_content(content: str) -> list[dict]:
    providers: list[dict] = []
    seen: set[str] = set()
    model = _extract_delivery_model(content)

    if model is not None:
        for value in _walk_json(model):
            if not isinstance(value, dict) or "shippingSupplierName" not in value:
                continue

            price_text = ""
            price_info = value.get("price") or value.get("deliveryPrice")
            if isinstance(price_info, dict):
                price_text = str(price_info.get("price") or "")

            price, currency = _parse_price(price_text)
            _append_shipping_provider(
                providers,
                seen,
                str(value["shippingSupplierName"]),
                price,
                currency,
            )

        if providers:
            return providers

    for match in DELIVERY_METHOD_PRICE_FIRST_RE.finditer(content):
        price, currency = _parse_price(match.group(1))
        _append_shipping_provider(providers, seen, match.group(2), price, currency)

    for match in DELIVERY_METHOD_RE.finditer(content):
        price, currency = _parse_price(match.group(2))
        _append_shipping_provider(providers, seen, match.group(1), price, currency)

    if providers:
        return providers

    for match in SHIPPING_SUPPLIER_RE.finditer(content):
        _append_shipping_provider(providers, seen, match.group(1))

    return providers


def _click_first(page: BrowserPage, selectors: list[str], timeout_ms: int = 3000) -> bool:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    for selector in selectors:
        locator = page.locator(selector)
        for index in range(min(locator.count(), 10)):
            try:
                candidate = locator.nth(index)
                if not candidate.is_visible(timeout=500):
                    continue
                candidate.click(timeout=timeout_ms)
                return True
            except (PlaywrightError, PlaywrightTimeoutError):
                continue
    return False


def _fill_first(page: BrowserPage, selectors: list[str], value: str) -> bool:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    for selector in selectors:
        locator = page.locator(selector)
        for index in range(min(locator.count(), 10)):
            try:
                candidate = locator.nth(index)
                if not candidate.is_visible(timeout=500) or not candidate.is_enabled(
                    timeout=500
                ):
                    continue
                candidate.fill(value)
                return True
            except (PlaywrightError, PlaywrightTimeoutError):
                continue
    return False


def _save_debug(page: BrowserPage, debug_dir: Path | None, name: str) -> None:
    if debug_dir is None:
        return

    debug_dir.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=debug_dir / f"{name}.png", full_page=True)
    (debug_dir / f"{name}.html").write_text(page.content(), encoding="utf-8")


def _accept_cookies(page: BrowserPage) -> None:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    selectors = [
        "#onetrust-accept-btn-handler",
        "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",
        "#CybotCookiebotDialogBodyButtonAccept",
        ".coi-accept-all",
        "button#accept",
        "button[data-testid*='accept']",
        "button:has-text('Accepter alle')",
        "button:has-text('Acceptér alle')",
        "button:has-text('Tillad alle')",
        "button:has-text('Accepter')",
        "button:has-text('Accept')",
        "button:has-text('OK')",
    ]
    if _click_first(page, selectors, timeout_ms=2500):
        try:
            page.wait_for_timeout(500)
        except PlaywrightTimeoutError:
            pass


def _first_product_url(page: BrowserPage) -> str:
    urls = list(PRODUCT_URL_RE.findall(page.content()))
    urls.extend(
        page.locator("a[href]").evaluate_all(
            """els => els.map(a => a.getAttribute('href')).filter(Boolean)"""
        )
    )

    for url in urls:
        parsed = urlparse(url)
        path = parsed.path if parsed.scheme else url.split("?", 1)[0]
        if _looks_like_product_path(path):
            return urljoin(page.url, url)

    raise RuntimeError("No product candidate links found on Matas page")


def _looks_like_product_path(path: str) -> bool:
    if not path.startswith("/"):
        return False
    blocked_parts = (
        "/gruppe/",
        "/maerker/",
        "/mit-matas/",
        "/stories",
        "/client/",
        "/images/",
        "/handelsbetingelser",
        "/persondatapolitik",
        "/cookies",
        "/find-butik",
    )
    if any(part in path for part in blocked_parts):
        return False
    if path.count("/") != 1:
        return False
    slug = path.strip("/")
    if not slug or slug in {"matas-striber", "sportstriber"}:
        return False
    product_tokens = ("ml", "stk", "kaps", "tabl", "spf", "_")
    return any(token in slug.lower() for token in product_tokens)


def _extract_shipping_providers(page: BrowserPage) -> list[dict]:
    content = page.content()
    providers = _extract_shipping_providers_from_rendered_content(content)

    if providers:
        return providers

    providers = _extract_shipping_providers_from_rendered_page(page)

    if providers:
        return providers

    providers = _extract_shipping_providers_from_content(content)

    if providers:
        return providers

    seen: set[str] = set()
    text = page.locator("body").inner_text(timeout=5000)
    for match in SHIPPING_PROVIDER_RE.finditer(text):
        snippet_start = max(0, match.start() - 80)
        snippet_end = min(len(text), match.end() + 120)
        price, currency = _parse_price(text[snippet_start:snippet_end])
        _append_shipping_provider(providers, seen, match.group(1), price, currency)

    return providers


def _extract_shipping_providers_from_rendered_content(content: str) -> list[dict]:
    from lxml import html

    document = html.fromstring(content)
    cards = document.xpath(
        "//li[starts-with(@data-testid, 'delivery-method-') "
        "or contains(normalize-space(.), 'Hjemmelevering') "
        "or contains(normalize-space(.), 'Pakkeshop') "
        "or contains(normalize-space(.), 'Erhvervslevering')]"
    )

    providers: list[dict] = []
    seen: set[str] = set()
    for card in cards:
        card_text = " ".join(
            text.strip() for text in card.itertext() if text.strip()
        )
        provider_name = _provider_name_from_delivery_card(card_text)
        if provider_name is None:
            continue

        price, currency = _parse_price(card_text)
        _append_shipping_provider(providers, seen, provider_name, price, currency)

    return providers


def _extract_shipping_providers_from_rendered_page(page: BrowserPage) -> list[dict]:
    from playwright.sync_api import Error as PlaywrightError

    try:
        card_texts = page.locator(
            "[data-testid^='delivery-method-'], "
            "li:has-text('Hjemmelevering'), "
            "li:has-text('Pakkeshop'), "
            "li:has-text('Erhvervslevering')"
        ).evaluate_all(
            """cards => cards
                .map(card => card.innerText)
                .filter(text => text && text.trim())"""
        )
    except PlaywrightError:
        return []

    providers: list[dict] = []
    seen: set[str] = set()
    for card_text in card_texts:
        provider_name = _provider_name_from_delivery_card(card_text)
        if provider_name is None:
            continue

        price, currency = _parse_price(card_text)
        _append_shipping_provider(providers, seen, provider_name, price, currency)

    return providers


def _provider_name_from_delivery_card(card_text: str) -> str | None:
    normalized_text = " ".join(card_text.split())
    if "Hent i Matas" in normalized_text:
        return "Matas"

    for provider_name in ("PostNord", "Instabox", "Bring", "Burd Home", "Burd", "DAO", "GLS"):
        if re.search(rf"\b{re.escape(provider_name)}\b", normalized_text, re.IGNORECASE):
            return provider_name

    return None


def _ensure_delivery_page(page: BrowserPage, timeout_ms: int) -> None:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    delivery_url = urljoin(page.url, "/levering")
    if "/levering" in urlparse(page.url).path:
        return

    _click_first(
        page,
        [
            "a[data-testid='go-to-checkout']",
            "button[data-testid='go-to-checkout']",
            "a[href='/levering']",
            "a:has-text('Gå til kassen')",
            "button:has-text('Gå til kassen')",
            "a:has-text('Fortsæt til kassen')",
            "button:has-text('Fortsæt til kassen')",
            "a:has-text('Fortsæt')",
            "button:has-text('Fortsæt')",
            "a:has-text('Nej tak')",
            "button:has-text('Nej tak')",
        ],
        timeout_ms=timeout_ms,
    )

    try:
        page.wait_for_url("**/levering**", timeout=min(timeout_ms, 5000))
    except PlaywrightTimeoutError:
        if "/levering" not in urlparse(page.url).path:
            page.goto(delivery_url, wait_until="domcontentloaded")


def _fill_checkout_address(
    page: BrowserPage,
    address: MatasCheckoutAddress | None,
    timeout_ms: int,
) -> None:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    if address is None:
        return

    fields = [
        (
            [
                "input[name='name']",
                "input[autocomplete='name']",
            ],
            address.name,
        ),
        (
            [
                "input[name='address']",
                "input[autocomplete='address-line1']",
            ],
            address.address,
        ),
        (
            [
                "input[name='zipCode']",
                "input[autocomplete='postal-code']",
            ],
            address.zip_code,
        ),
        (
            [
                "input[name='mobile']",
                "input[autocomplete='tel']",
                "input[type='tel']",
            ],
            address.phone,
        ),
        (
            [
                "input[name='email']",
                "input[autocomplete='email']",
                "input[type='email']",
            ],
            address.email,
        ),
    ]

    missing_fields: list[str] = []
    for selectors, value in fields:
        if not _fill_first(page, selectors, value):
            missing_fields.append(selectors[0])

    if address.city:
        _fill_first(page, ["input[name='city']:not([disabled])"], address.city)

    if missing_fields:
        raise RuntimeError(
            "Could not fill Matas checkout address fields: "
            + ", ".join(missing_fields)
        )

    page.wait_for_timeout(750)
    try:
        page.wait_for_selector(
            "button[data-testid='invoice-address-continue']:not([aria-disabled='true'])",
            timeout=min(timeout_ms, 10000),
        )
    except PlaywrightTimeoutError:
        pass

    clicked_continue = _click_first(
        page,
        [
            "button[data-testid='invoice-address-continue']",
            "button:has-text('Fortsæt til levering')",
        ],
        timeout_ms=timeout_ms,
    )
    if not clicked_continue:
        button_state = page.locator(
            "button[data-testid='invoice-address-continue']"
        ).evaluate(
            """button => ({
                text: button.innerText,
                ariaDisabled: button.getAttribute('aria-disabled'),
                disabled: button.disabled,
                validationText: Array.from(
                    document.querySelectorAll('input[name]')
                ).map(input => ({
                    name: input.name,
                    value: input.value,
                    validationMessage: input.validationMessage
                })).filter(input => input.validationMessage)
            })"""
        )
        raise RuntimeError(
            "Could not submit Matas checkout address. "
            f"Button state: {button_state}"
        )

    try:
        page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 10000))
    except PlaywrightTimeoutError:
        page.wait_for_timeout(1500)

    try:
        page.wait_for_function(
            """() =>
                document.querySelectorAll('[data-testid^="delivery-method-"]').length > 1
                || document.documentElement.innerHTML.includes('"deliveryMethodCategories":[{')
                || document.body.innerText.includes('Pakkeshop')
                || document.body.innerText.includes('Hjemmelevering')
            """,
            timeout=min(timeout_ms, 10000),
        )
    except PlaywrightTimeoutError as exc:
        raise RuntimeError(
            "Matas did not load concrete delivery methods after address submission"
        ) from exc

    _click_first(
        page,
        [
            "button:has-text('Se flere leveringsmuligheder')",
        ],
        timeout_ms=2500,
    )
    page.wait_for_timeout(500)


def run_matas_checkout_flow(
    start_url: str = "https://www.matas.dk/",
    headless: bool = True,
    timeout_ms: int = 15000,
    debug_dir: str | None = None,
    checkout_address: MatasCheckoutAddress | None = None,
) -> MatasCheckoutResult:
    from playwright.sync_api import sync_playwright

    debug_path = Path(debug_dir) if debug_dir else None

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless)
        context = browser.new_context(locale="da-DK")
        page = context.new_page()
        page.set_default_timeout(timeout_ms)

        page.goto(start_url, wait_until="domcontentloaded")
        page.wait_for_load_state("networkidle")
        _accept_cookies(page)
        _save_debug(page, debug_path, "01-start")

        product_url = start_url
        if "matas.dk" in start_url and "/kurv" not in start_url:
            product_url = _first_product_url(page)
            page.goto(product_url, wait_until="domcontentloaded")
            page.wait_for_load_state("networkidle")
            _accept_cookies(page)
            _save_debug(page, debug_path, "02-product")

        scrape_result = scrape_url(product_url)
        page_id = add_page_with_links(
            scrape_result.url,
            scrape_result.status_code,
            scrape_result.title,
            scrape_result.links,
            products=scrape_result.products,
        )

        added_to_cart = _click_first(
            page,
            [
                "button:has-text('Læg i kurv')",
                "button:has-text('Læg i indkøbskurv')",
                "button:has-text('Køb')",
                "button[data-testid='add-to-basket']",
                "button[data-testid*='basket']",
                "button[aria-label='Læg i kurv']",
                "[data-testid*='add'][data-testid*='cart']",
            ],
        )
        _save_debug(page, debug_path, "03-after-add-to-cart")
        if not added_to_cart:
            raise RuntimeError("Could not click Matas add-to-cart button")
        _accept_cookies(page)

        opened_cart = _click_first(
            page,
            [
                "a:has-text('Kurv')",
                "button:has-text('Kurv')",
                "a:has-text('Gå til kurv')",
                "button:has-text('Gå til kurv')",
                "a[href*='kurv']",
            ],
        )
        _save_debug(page, debug_path, "04-cart")
        if not opened_cart:
            raise RuntimeError("Could not open Matas cart")

        opened_checkout = _click_first(
            page,
            [
                "a:has-text('Gå til checkout')",
                "button:has-text('Gå til checkout')",
                "a:has-text('Til checkout')",
                "button:has-text('Til checkout')",
                "button:has-text('Gå til kassen')",
                "button[data-testid='go-to-checkout']",
                "a[data-testid='go-to-checkout']",
                "a[href='/levering']",
                "a:has-text('Gå til betaling')",
                "button:has-text('Gå til betaling')",
                "a:has-text('Bestil')",
                "button:has-text('Bestil')",
            ],
        )
        _save_debug(page, debug_path, "05-checkout")
        if not opened_checkout:
            raise RuntimeError("Could not open Matas checkout")

        page.wait_for_load_state("domcontentloaded")
        _ensure_delivery_page(page, timeout_ms)
        page.wait_for_load_state("domcontentloaded")
        _accept_cookies(page)
        _fill_checkout_address(page, checkout_address, timeout_ms)
        _save_debug(page, debug_path, "06-shipping")
        checkout_url = page.url
        shipping_providers = _extract_shipping_providers(page)
        browser.close()

    product_id = _store_shipping_against_product(
        page_id,
        scrape_result.products[0] if scrape_result.products else None,
        scrape_result.title,
        shipping_providers,
    )

    return MatasCheckoutResult(
        product_id=product_id,
        page_id=page_id,
        product_url=product_url,
        shipping_providers=shipping_providers,
        checkout_url=checkout_url,
        debug_dir=str(debug_path) if debug_path else None,
    )


def _store_shipping_against_product(
    page_id: int,
    product: ProductResult | None,
    fallback_name: str | None,
    shipping_providers: list[dict],
) -> int | None:
    from .db import engine
    from .models import Product
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    with Session(engine()) as session:
        stmt = select(Product).where(Product.page_id == page_id)
        if product is not None and product.product_name:
            stored_product = session.scalars(
                select(Product)
                .where(Product.product_name == product.product_name)
                .order_by(Product.id.asc())
            ).first()
        else:
            stored_product = None

        if stored_product is None:
            stored_product = session.scalars(stmt.order_by(Product.id.desc())).first()

        if stored_product is None and fallback_name:
            stored_product = Product(
                page_id=page_id,
                product_name=fallback_name,
                price=product.price if product else None,
                currency=product.currency if product else None,
            )
            session.add(stored_product)
            session.commit()
            session.refresh(stored_product)

        if stored_product is None:
            return None

        product_id = int(stored_product.id)

    add_shipping_providers(product_id, shipping_providers)
    return product_id
