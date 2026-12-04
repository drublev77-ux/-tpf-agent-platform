"""Clients in any language: the order's language comes from its text, and every text the client gets is in it."""
from __future__ import annotations

import json

from tpf import i18n
from tpf.api.portal import page_texts, portal_texts_en
from tpf.orchestrator.states import State

GERMAN = ("Guten Tag, wir sind eine kleine Bäckerei in Wien und brauchen eine Webseite mit Online-Bestellung "
          "für Torten. Können Sie uns ein Angebot machen?")


class Capture:
    """A notifier that keeps what the client would have received."""

    def __init__(self) -> None:
        self.client: list[tuple[dict, str]] = []
        self.operator: list[str] = []

    async def to_client(self, order, text):
        self.client.append((order, text))

    async def to_operator(self, order, text):
        self.operator.append(text)


def fake_translations(llm):
    """The fake model 'translates' by marking every value, so a test can see what went through it."""
    real = llm.structured

    async def structured(**kw):
        if kw["agent"] != "translator":
            return await real(**kw)
        await llm.budget.record(kw["order_id"], "translator", "fake-fast", 10, 10)
        llm.calls.append("translator")
        return {k: "[de] " + v for k, v in json.loads(kw["prompt"]).items()}
    llm.structured = structured


def test_the_text_decides_the_language_and_the_page_is_the_fallback():
    assert i18n.detect(GERMAN, hint="ru") == "de"
    assert i18n.detect("Нужен сайт для кафе с меню и бронированием столиков на вечер", hint="en") == "ru"
    assert i18n.detect("ok", hint="nl") == "nl"                     # too short to tell: the page decides
    assert i18n.normalize("de-AT") == "de" and i18n.normalize("zh-cn") == "zh" and i18n.normalize("../x") == ""
    assert i18n.name("de") == "German" and "xx" in i18n.name("xx")


def test_a_translation_that_breaks_a_placeholder_keeps_the_english_text():
    src = {"a": "Order #{id}", "b": "Hello"}
    out = i18n._checked(src, {"a": "Auftrag #", "b": "Hallo"})
    assert out == {"a": "Order #{id}", "b": "Hallo"}


async def test_the_api_leaves_a_german_letter_to_the_worker_which_sends_it_in_german(env):
    cap = Capture()
    env.orch.notifier = cap
    order, _ = await env.orch.create_order(client_name="Lena", client_email="lena@example.com",
                                           request_text=GERMAN, language="de")
    assert cap.client == []                                     # no translator in the API: nothing sent in English
    assert await env.pool.fetchval("SELECT count(*) FROM app_settings WHERE key LIKE 'pending_notice:%'") == 1

    fake_translations(env.llm)
    env.orch.translator = i18n.Translator(env.pool, env.llm)  # what the worker sets at start
    assert await env.orch.flush_notices() == 1                  # the worker's round
    assert await env.orch.flush_notices() == 0                  # and never twice
    welcome = [t for o, t in cap.client if t.startswith("[de] Thank you")]
    assert welcome, cap.client
    sent_order = next(o for o, t in cap.client if t == welcome[0])
    assert sent_order["_chrome"]["subject"].startswith("[de] ") and "{id}" in sent_order["_chrome"]["subject"]
    assert cap.operator and "Новый заказ" in cap.operator[0]   # the operator still reads Russian


async def test_the_order_page_speaks_german_once_translated(env):
    fake_translations(env.llm)
    env.orch.translator = i18n.Translator(env.pool, env.llm)
    env.orch.notifier = Capture()
    order, _ = await env.orch.create_order(client_name="Lena", client_email="lena@example.com",
                                           request_text=GERMAN, language="de")
    lang, tr, status, _, _ = await page_texts(env.pool, "de")
    assert lang == "de" and tr["send"].startswith("[de] ") and status["new"].startswith("[de] ")
    assert (await page_texts(env.pool, "fi"))[0] == "en"           # not translated yet: English, never broken


async def test_each_text_is_translated_once_per_language(env):
    fake_translations(env.llm)
    t = i18n.Translator(env.pool, env.llm)
    env.orch.notifier = Capture()
    order, _ = await env.orch.create_order(client_name="Lena", client_email="lena@example.com",
                                           request_text=GERMAN, language="de")
    before = env.llm.calls.count("translator")
    assert (await t.translate(order["id"], "de", portal_texts_en()))["t.send"].startswith("[de] ")
    assert (await t.translate(order["id"], "de", portal_texts_en()))["t.send"].startswith("[de] ")
    assert env.llm.calls.count("translator") == before + 1


async def test_russian_english_and_chinese_need_no_translation(env):
    cap = Capture()
    env.orch.notifier = cap
    await env.orch.create_order(client_name="Анна", client_email="anna@example.com",
                                request_text="Нужен сайт для кафе с меню и бронированием столиков", language="ru")
    assert cap.client and cap.client[0][1].startswith("Спасибо")
    assert "translator" not in env.llm.calls
    assert await env.pool.fetchval("SELECT count(*) FROM app_settings WHERE key LIKE 'pending_notice:%'") == 0


async def test_the_analyst_writes_to_a_german_client_and_the_letter_is_german(env):
    cap = Capture()
    env.orch.notifier = cap
    fake_translations(env.llm)
    env.orch.translator = i18n.Translator(env.pool, env.llm)
    order, _ = await env.orch.create_order(client_name="Lena", client_email="lena@example.com",
                                           request_text=GERMAN, language="de")
    await env.drain()
    assert any("German" in p for agent, p in env.llm.prompts if agent == "analyst")
    row = await env.pool.fetchrow("SELECT state FROM orders WHERE id = $1", order["id"])
    assert State(row["state"]) is State.AWAITING_ESTIMATE
    estimate_letters = [t for _, t in cap.client if "[de] " in t and "#" in t]
    assert estimate_letters
    stored = [m["text"] for m in await env.orch.messages(order["id"]) if m["direction"] == "out"]
    assert stored and all(t.startswith("[de] ") for t in stored)


async def test_only_the_english_lines_of_a_mixed_letter_are_translated_and_the_subject_stays_one(env):
    fake_translations(env.llm)
    env.orch.translator = i18n.Translator(env.pool, env.llm)
    env.orch.notifier = Capture()
    order, _ = await env.orch.create_order(client_name="Lena", client_email="lena@example.com",
                                           request_text=GERMAN, language="de")
    question = "- Wie heißt Ihre Bäckerei genau, so wie der Name auf der Webseite stehen soll?"
    text, o1 = await env.orch.localize(order, f"We need a few details for order #{order['id']}:\n{question}\nhttps://x.example/a")
    head, body, link = text.split("\n")
    assert head.startswith("[de] We need") and body == question and link == "https://x.example/a"
    _, o2 = await env.orch.localize(order, "Your estimate is ready.")
    assert o1["_chrome"] == o2["_chrome"]                        # one subject, button and footer per language
