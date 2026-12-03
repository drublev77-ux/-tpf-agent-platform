"""The home page keeps all of its behaviour (languages, the order form, the upload) in one inline script, so a
single stray quote in a translation stops the whole form. Every inline script of every copy must parse."""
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
