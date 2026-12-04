"""Clients in any language.

The studio's own texts (letters, the order page) are written by hand in Russian, English and Chinese. A client who
writes in another language gets them translated from English by the fast model, and the translation is kept in
app_settings, so each text is paid for once per language. The agents themselves already write in the client's
language (Ctx.client_language).

The language of an order comes from its own text (detect), with the page the form was on as the fallback.
Translation needs the LLM, which only the worker has; a process without it (the Vercel API) leaves the client's
text to the worker (Orchestrator.notify_client queues it).
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any

log = logging.getLogger("tpf.i18n")

CORE = ("ru", "en", "zh")              # written by hand; everything else is translated from English
CODE_RE = re.compile(r"^[a-z]{2,3}$")
_PLACEHOLDER = re.compile(r"\{[a-z_]*\}")

NAMES = {
    "ru": "Russian", "en": "English", "zh": "Simplified Chinese", "nl": "Dutch", "de": "German", "fr": "French",
    "es": "Spanish", "it": "Italian", "pt": "Portuguese", "pl": "Polish", "uk": "Ukrainian", "be": "Belarusian",
    "cs": "Czech", "sk": "Slovak", "sl": "Slovenian", "hr": "Croatian", "sr": "Serbian", "bg": "Bulgarian",
    "ro": "Romanian", "hu": "Hungarian", "el": "Greek", "tr": "Turkish", "ar": "Arabic", "he": "Hebrew",
    "fa": "Persian", "hi": "Hindi", "bn": "Bengali", "ur": "Urdu", "ja": "Japanese", "ko": "Korean",
    "vi": "Vietnamese", "th": "Thai", "id": "Indonesian", "ms": "Malay", "tl": "Filipino", "sv": "Swedish",
    "no": "Norwegian", "da": "Danish", "fi": "Finnish", "et": "Estonian", "lv": "Latvian", "lt": "Lithuanian",
    "ka": "Georgian", "hy": "Armenian", "az": "Azerbaijani", "kk": "Kazakh", "uz": "Uzbek", "sw": "Swahili",
    "af": "Afrikaans", "ca": "Catalan", "sq": "Albanian", "mk": "Macedonian",
}


def normalize(code: str | None) -> str:
    """'de-AT', 'DE', 'zh-cn' -> 'de', 'zh'; anything unusable -> ''."""
    head = str(code or "").strip().lower().replace("_", "-").split("-")[0]
    return head if CODE_RE.match(head) else ""


def name(code: str) -> str:
    """How an agent prompt names the client's language."""
    return NAMES.get(code) or f"the language with ISO 639 code '{code}'"


def detect(text: str, hint: str = "en") -> str:
    """The language the client wrote in; the page's language when the text is too short or the guess is weak."""
    hint = normalize(hint) or "en"
    sample = re.sub(r"https?://\S+|\S+@\S+", " ", text or "").strip()
    if len(sample) < 20:
        return hint
    try:  # an optional dependency: without it the page decides, as it always did
        from langdetect import DetectorFactory, detect_langs
        DetectorFactory.seed = 0
        guesses = detect_langs(sample)
    except Exception:  # noqa: BLE001 — not installed, or no features in the text
        return hint
    best = guesses[0] if guesses else None
    if best is None or best.prob < 0.85:
        return hint
    code = normalize(best.lang)
    return code or hint


def cache_key(lang: str, texts: dict[str, str]) -> str:
    body = json.dumps(texts, ensure_ascii=False, sort_keys=True)
    return f"i18n:{lang}:{hashlib.sha256(body.encode()).hexdigest()[:32]}"


async def cached(pool: Any, lang: str, texts: dict[str, str]) -> dict[str, str] | None:
    raw = await pool.fetchval("SELECT value FROM app_settings WHERE key = $1", cache_key(lang, texts))
    if not raw:
        return None
    try:
        out = json.loads(raw)
    except ValueError:
        return None
    return out if isinstance(out, dict) else None


def _checked(source: dict[str, str], got: Any) -> dict[str, str]:
    """Keep a translated string only if it is a non-empty string with the same {placeholders} as the source."""
    out: dict[str, str] = {}
    for k, v in source.items():
        t = got.get(k) if isinstance(got, dict) else None
        ok = isinstance(t, str) and t.strip() and sorted(_PLACEHOLDER.findall(t)) == sorted(_PLACEHOLDER.findall(v))
        out[k] = t if ok else v
    return out


SYSTEM = (
    "You translate the customer-facing texts of TPF Technology, a software studio, into {language}. "
    "Translate every value of the JSON object; keep every key. Keep placeholders in curly braces such as {{id}} "
    "exactly as they are, and keep URLs, e-mail addresses, numbers, amounts, currency codes, product and brand names "
    "unchanged. A value already written in {language} stays as it is. Use a polite, plain business tone and the "
    "natural word order of {language}; do not add or drop information."
)


class Translator:
    """Translates the studio's English texts for one order's client and keeps the result."""

    def __init__(self, pool: Any, llm: Any) -> None:
        self.pool, self.llm = pool, llm

    async def translate(self, order_id: int, lang: str, texts: dict[str, str], max_tokens: int = 8000) -> dict[str, str]:
        lang = normalize(lang)
        if not lang or lang in CORE or not texts:
            return dict(texts)
        hit = await cached(self.pool, lang, texts)
        if hit is not None:
            return _checked(texts, hit)
        schema = {"type": "object", "properties": {k: {"type": "string"} for k in texts}, "required": list(texts)}
        try:
            got = await self.llm.structured(
                order_id=order_id, agent="translator", model_class="fast", system=SYSTEM.format(language=name(lang)),
                prompt=json.dumps(texts, ensure_ascii=False), schema=schema, max_tokens=max_tokens)
        except Exception:  # noqa: BLE001 — an untranslated letter is better than none
            log.exception("order %s: translation into %s failed; sending the English text", order_id, lang)
            return dict(texts)
        out = _checked(texts, got)
        await self.pool.execute(
            "INSERT INTO app_settings (key, value) VALUES ($1, $2) ON CONFLICT (key) DO UPDATE SET value = $2, updated_at = now()",
            cache_key(lang, texts), json.dumps(out, ensure_ascii=False))
        return out
