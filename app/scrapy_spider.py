"""
Minimal Scrapy-spider til "runspider" workflow.

Kør (når Scrapy er installeret):
  python -m scrapy runspider app/scrapy_spider.py -a url=https://example.com -O out.json
"""

from __future__ import annotations

import scrapy


class SimpleSpider(scrapy.Spider):
    name = "simple"

    def __init__(self, url: str, **kwargs):
        super().__init__(**kwargs)
        self.start_urls = [url]

    def parse(self, response):
        title = response.css("title::text").get()
        links = response.css("a::attr(href)").getall()[:50]
        yield {
            "url": response.url,
            "status": response.status,
            "title": title,
            "links": links,
        }

