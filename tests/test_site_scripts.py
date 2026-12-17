"""The home page keeps all of its behaviour (languages, the order form, the upload) in one inline script, so a
single stray quote in a translation stops the whole form. Every inline script of every copy must parse."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SITE = Path(__file__).resolve().parents[1] / "src" / "tpf" / "site"
NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("page", sorted(p.name for p in SITE.glob("index*.html")))
def test_inline_scripts_parse(page, tmp_path):
    html = (SITE / page).read_text(encoding="utf-8")
    for i, code in enumerate(re.findall(r"<script>(.*?)</script>", html, re.S)):
        path = tmp_path / f"{i}.js"
        path.write_text(code, encoding="utf-8")
        done = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True)
        assert done.returncode == 0, f"{page}, script {i}: {done.stderr[:500]}"


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_order_attribution_strips_url_queries_and_is_sent(tmp_path):
    html = (SITE / "index.html").read_text(encoding="utf-8")
    code = re.search(r"(function orderAttribution\(\) \{.*?\n\})", html, re.S).group(1)
    expected = {
        "page": "https://tpf-technology.com/en",
        "referrer": "https://referrer.example/article",
        "source": "newsletter",
        "medium": "email",
        "campaign": "spring",
        "content": "hero",
        "term": "website",
    }
    runner = tmp_path / "attribution.js"
    runner.write_text(f"""
const location = {{ search: '?utm_source=newsletter&utm_medium=email&utm_campaign=spring&utm_content=hero&utm_term=website&email=private%40example.com',
  origin: 'https://tpf-technology.com', pathname: '/en', href: 'https://tpf-technology.com/en?token=secret' }};
const document = {{ referrer: 'https://referrer.example/article?token=secret#fragment' }};
{code}
require('assert').deepStrictEqual(orderAttribution(), {json.dumps(expected)});
""", encoding="utf-8")
    done = subprocess.run([NODE, str(runner)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr[:500]
    assert "attribution: orderAttribution()" in html
