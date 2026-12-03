"""The site names no prices: every project is priced by an estimate, free and before any payment. No amount of
money may come back on a page, in the blog or in the articles the blog is built from."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "src" / "tpf" / "site"
# An amount as the site has written one: 700 €, €2,150, $780, 65 000 ₽, 1,700 EUR, 700 欧元.
PRICE = re.compile(r"(?:€|\$|₽)\s?\d|\d[\d\s .,]*\s?(?:€|₽|EUR\b|USD\b|руб|欧元|美元)")


def _text(html: str) -> str:
    return re.sub(r"<style.*?</style>|<[^>]+>", " ", html, flags=re.S)


def test_no_amounts_in_the_articles():
    for path in sorted((ROOT / "content" / "articles").glob("*.md")):
        found = PRICE.search(path.read_text(encoding="utf-8"))
        assert not found, (path.name, found.group(0))


def test_no_amounts_on_the_published_pages():
    pages = [*SITE.glob("index.*.html"), *SITE.glob("services/*/*.html"), *SITE.glob("blog/**/*.html"), SITE / "llms.txt"]
    assert len(pages) > 50
    for path in pages:
        found = PRICE.search(_text(path.read_text(encoding="utf-8")))
        assert not found, (str(path.relative_to(SITE)), found.group(0))
