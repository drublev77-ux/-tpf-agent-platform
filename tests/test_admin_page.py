"""Operator console pages: the referrer policy must let browsers send a real Origin with the console's forms."""
from tpf.api.admin import _page


def test_console_pages_keep_the_origin_on_their_form_posts():
    # With "no-referrer" a browser posts the console's forms with "Origin: null", which _require refuses
    # as cross-site: every button (cancel, resume, budget, payment) answered 403. "same-origin" keeps the
    # Origin for our own posts and still sends nothing to other sites.
    r = _page("Заказ", "<p>ok</p>")
    assert r.headers["referrer-policy"] == "same-origin"
    assert r.headers["cache-control"] == "no-store"
