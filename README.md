# Python scraper-projekt (MSSQL + SQLAlchemy + Docker)

Python-app til scraping/crawling og et Matas-specifikt checkout-flow, der finder konkrete shipping providers og priser.

## Lokal kørsel (venv)

Hvis `lxml` skal bygges fra source, skal native dependencies installeres først:

```bash
sudo dnf install gcc python3-devel libxml2-devel libxslt-devel
```

```bash
cd python_project
make venv
source .venv/bin/activate
python -m playwright install chromium
docker compose up -d db redis
python -m app init
python -m app add "Hej verden"
python -m app list
```

Appen bruger som standard `DATABASE_URL=mssql+pymssql://sa:YourStrong!Passw0rd@localhost:1433/app` lokalt. `python -m app init` opretter databasen `app`, hvis den ikke findes.
Crawleren bruger som standard `REDIS_URL=redis://localhost:6379/0`.

## Kørsel i Docker

```bash
cd python_project
docker compose up --build
```

MSSQL-data persist'es i Docker-volumet `python_project_mssql_data`.

## Kommandoer

- `python -m app init` opretter tabeller
- `python -m app add "<tekst>"` indsætter en række
- `python -m app list` viser rækker
- `python -m app scrape "<url>"` scraper en side med `lxml` og gemmer metadata, links og produkter i DB
- `python -m app crawl "<url>" --max-pages 100 --reset` crawler interne links via Redis-koe
- `python -m app worker "<url>" --threads 2 --reset` starter crawler threads, der loebende poller Redis
- `python -m app pages --limit 20` viser seneste scrapes
- `python -m app links --page-id 1 --limit 100` viser gemte links fra en scrape
- `python -m app products --limit 100` viser produkter fundet paa scraped sider
- `python -m app matas-checkout --headed` finder shipping providers fra Matas checkout-flow
- `python -m app shipping --limit 100` viser gemte shipping providers

## Crawl worker

Redis bruges som koe og state for crawleren. Selve data gemmes i MSSQL:

- `pages` gemmer scraped sider
- `links` gemmer alle links fundet paa siderne
- `products` gemmer produktnavn, pris og valuta, naar scraperen kan finde produktdata

Start services og worker:

```bash
docker compose up -d db redis
python -m app init
python -m app worker https://example.com --threads 2 --reset
```

Worker stopper med `Ctrl+C`.

## Matas checkout-flow

Matas-flowet bruger Playwright, fordi add-to-cart og checkout typisk kraever browser-session og JavaScript.

```bash
docker compose up -d db redis
python -m app init
python -m app matas-checkout --headed --debug-dir debug/matas
python -m app shipping --limit 100
```

Hvis du vil have konkrete leveringsmetoder efter faktureringsadresse er udfyldt:

```bash
python -m app matas-checkout --headed --debug-dir debug/matas \
  --name "Test User" \
  --address "Nørrebrogade 1" \
  --zip-code "2200" \
  --city "København N" \
  --email "test@example.com" \
  --phone "20123456"
```

Flowet:

- Aabner `https://www.matas.dk/`
- Finder en produktkandidat
- Aabner produktsiden
- Forsoeger at laegge produktet i kurv
- Forsoeger at gaa videre til checkout
- Udfylder faktureringsadresse, hvis adresse-args er angivet
- Udtraekker konkrete shipping providers og priser fra den renderede checkout-side
- Gemmer produkt og shipping providers i MSSQL via upsert

Shipping providers upsertes for samme produktnavn, saa gentagne Matas-runs opdaterer eksisterende provider-rækker i stedet for at oprette dubletter.

Kendte begrænsninger:

- Matas checkout-flowet er site-specifikt og afhænger af Matas' aktuelle UI.
- Konkrete leveringspriser kræver en gyldig dansk adresse.
- Hvis Matas ændrer knapper, cookie-popup eller checkout-flow, skal selectors i `app/matas.py` justeres.
- Debug-output gemmes som screenshots og HTML i `debug/matas`.

## Afleveringscheck

Kør disse kommandoer før aflevering:

```bash
docker compose up -d db redis
python -m app init
python -m app matas-checkout --headed --debug-dir debug/matas \
  --name "Test User" \
  --address "Nørrebrogade 1" \
  --zip-code "2200" \
  --city "København N" \
  --email "test@example.com" \
  --phone "20123456"
python -m app shipping --limit 20
python -m py_compile app/*.py app/models/*.py
```

Hvis du vil starte med tomme Docker-volumes under lokal test, kan du stoppe services og slette volumes med:

```bash
docker compose down -v
```

## Scrapy (valgfrit)

Hvis du vil bruge Scrapy direkte kan du køre en minimal spider:

```bash
cd python_project
python -m scrapy runspider app/scrapy_spider.py -a url=https://example.com -O out.json
```
