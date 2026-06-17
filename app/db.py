from __future__ import annotations

import os

from sqlalchemy import create_engine, func, select, text as sql_text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import Session

from .models import Base, Item, Link, Page, Product, ShippingProvider
from .scrape import ProductResult


DEFAULT_DATABASE_URL = "mssql+pymssql://sa:YourStrong!Passw0rd@localhost:1433/app"


def database_url() -> URL:
    return make_url(os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL))


def engine(database: str | None = None):
    url = database_url()
    if database is not None:
        url = url.set(database=database)
    return create_engine(url)


def _quote_identifier(identifier: str) -> str:
    return f"[{identifier.replace(']', ']]')}]"


def ensure_database_exists() -> None:
    url = database_url()
    if url.get_backend_name() != "mssql" or not url.database:
        return

    db_name = url.database
    master_engine = engine(database="master")
    create_database_sql = (
        "IF DB_ID(:database_name) IS NULL "
        f"EXEC('CREATE DATABASE {_quote_identifier(db_name)}')"
    )
    with master_engine.connect().execution_options(
        isolation_level="AUTOCOMMIT"
    ) as conn:
        conn.execute(sql_text(create_database_sql), {"database_name": db_name})


def init_db() -> None:
    ensure_database_exists()
    Base.metadata.create_all(engine())


def add_item(item_text: str) -> int:
    init_db()
    with Session(engine()) as session:
        item = Item(text=item_text)
        session.add(item)
        session.commit()
        session.refresh(item)
        return int(item.id)


def list_items() -> list[dict]:
    init_db()
    with Session(engine()) as session:
        items = session.scalars(select(Item).order_by(Item.id.asc())).all()
        return [
            {
                "id": int(i.id),
                "text": i.text,
                "created_at": i.created_at.isoformat(sep=" ", timespec="seconds")
                if i.created_at
                else None,
            }
            for i in items
        ]


def add_page_with_links(
    url: str,
    status_code: int | None,
    title: str | None,
    links: list[str],
    products: list[ProductResult] | None = None,
) -> int:
    init_db()
    with Session(engine()) as session:
        page = Page(url=url, status_code=status_code, title=title)
        session.add(page)
        session.flush()
        session.add_all(Link(page_id=page.id, url=link) for link in links)
        session.add_all(
            Product(
                page_id=page.id,
                price=product.price,
                currency=product.currency,
                product_name=product.product_name,
            )
            for product in products or []
        )
        session.commit()
        session.refresh(page)
        return int(page.id)


def list_products(limit: int = 100) -> list[dict]:
    init_db()
    with Session(engine()) as session:
        products = session.scalars(
            select(Product).order_by(Product.id.desc()).limit(limit)
        ).all()
        return [
            {
                "id": int(product.id),
                "page_id": int(product.page_id),
                "product_name": product.product_name,
                "price": str(product.price) if product.price is not None else None,
                "currency": product.currency,
                "created_at": product.created_at.isoformat(
                    sep=" ",
                    timespec="seconds",
                )
                if product.created_at
                else None,
            }
            for product in products
        ]


def add_shipping_providers(
    product_id: int,
    providers: list[dict],
) -> None:
    init_db()
    with Session(engine()) as session:
        for provider in providers:
            name = str(provider.get("name") or "").strip()
            if not name:
                continue

            existing_provider = session.scalars(
                select(ShippingProvider).where(
                    ShippingProvider.product_id == product_id,
                    func.lower(ShippingProvider.name) == name.lower(),
                )
            ).first()

            if existing_provider is None:
                session.add(
                    ShippingProvider(
                        product_id=product_id,
                        name=name,
                        price=provider.get("price"),
                        currency=provider.get("currency"),
                    )
                )
                continue

            existing_provider.name = name
            existing_provider.price = provider.get("price")
            existing_provider.currency = provider.get("currency")

        session.commit()


def list_shipping_providers(limit: int = 100) -> list[dict]:
    init_db()
    with Session(engine()) as session:
        providers = session.scalars(
            select(ShippingProvider).order_by(ShippingProvider.id.desc()).limit(limit)
        ).all()
        return [
            {
                "id": int(provider.id),
                "product_id": int(provider.product_id),
                "name": provider.name,
                "price": str(provider.price) if provider.price is not None else None,
                "currency": provider.currency,
                "created_at": provider.created_at.isoformat(
                    sep=" ",
                    timespec="seconds",
                )
                if provider.created_at
                else None,
            }
            for provider in providers
        ]


def list_pages(limit: int = 20) -> list[dict]:
    init_db()
    with Session(engine()) as session:
        pages = session.scalars(
            select(Page).order_by(Page.id.desc()).limit(limit)
        ).all()
        return [
            {
                "id": int(p.id),
                "url": p.url,
                "status_code": p.status_code,
                "title": p.title,
                "fetched_at": p.fetched_at.isoformat(sep=" ", timespec="seconds")
                if p.fetched_at
                else None,
            }
            for p in pages
        ]


def list_links(page_id: int | None = None, limit: int = 100) -> list[dict]:
    init_db()
    with Session(engine()) as session:
        stmt = select(Link).order_by(Link.id.asc()).limit(limit)
        if page_id is not None:
            stmt = (
                select(Link)
                .where(Link.page_id == page_id)
                .order_by(Link.id.asc())
                .limit(limit)
            )

        links = session.scalars(stmt).all()
        return [
            {
                "id": int(link.id),
                "page_id": int(link.page_id),
                "url": link.url,
                "created_at": link.created_at.isoformat(sep=" ", timespec="seconds")
                if link.created_at
                else None,
            }
            for link in links
        ]
