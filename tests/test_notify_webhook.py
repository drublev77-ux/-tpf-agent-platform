"""The webhook notifier: the payload, and the X-Api-Key header the studio's n8n checks."""
import json

import httpx

import tpf.notifications as notifications
from tpf.config import Settings
from tpf.notifications import WebhookNotifier, make_notifier

ORDER = {"id": 7, "client_email": "anna@example.com", "channel": "web", "language": "ru"}


def _capture(monkeypatch) -> list[httpx.Request]:
    sent: list[httpx.Request] = []
    real = httpx.AsyncClient

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(notifications.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return sent


async def test_webhook_sends_the_key_as_x_api_key(monkeypatch):
    sent = _capture(monkeypatch)
    await WebhookNotifier("https://n8n.example.com/webhook/tpf-site-events", "secret-key").to_operator(ORDER, "Новый заказ")
    assert sent[0].headers["x-api-key"] == "secret-key"
    assert json.loads(sent[0].content) == {"audience": "operator", "order_id": 7, "email": "anna@example.com",
                                           "channel": "web", "language": "ru", "text": "Новый заказ"}


async def test_webhook_without_a_key_sends_no_header(monkeypatch):
    sent = _capture(monkeypatch)
    await WebhookNotifier("https://n8n.example.com/webhook/abc").to_client(ORDER, "Спасибо")
    assert "x-api-key" not in sent[0].headers


def test_settings_pass_the_key_to_the_notifier():
    s = Settings(notifier="webhook", notify_webhook_url="https://n8n.example.com/webhook/x",
                 notify_webhook_key="k1", email_provider="off")
    n = make_notifier(s)
    assert isinstance(n, WebhookNotifier) and n.key == "k1"


async def test_a_failing_webhook_copy_never_fails_the_letter():
    from tpf.notifications import ChainNotifier

    class Ok:
        def __init__(self): self.sent = []
        async def to_client(self, order, text): self.sent.append(text)
        async def to_operator(self, order, text): self.sent.append(text)

    class Down:
        async def to_client(self, order, text): raise RuntimeError("403")
        async def to_operator(self, order, text): raise RuntimeError("403")

    mail = Ok()
    await ChainNotifier(mail, Down()).to_client({"id": 1}, "hi")          # no exception: no resend
    assert mail.sent == ["hi"]
    import pytest
    with pytest.raises(RuntimeError):                                       # the letter itself failing still counts
        await ChainNotifier(Down(), Ok()).to_client({"id": 1}, "hi")
