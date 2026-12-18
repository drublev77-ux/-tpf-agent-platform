"""Orchestrator: the only code that changes an order's state.

Every transition runs in one transaction: lock the order, compute the transition with the pure
state machine, persist it, append an event, finish the task that caused it and queue the next one.
Notifications go out after commit.
"""
from __future__ import annotations

import json
import re
import logging
import secrets
from typing import Any

import asyncpg

from tpf import i18n
from tpf.config import Settings
from tpf.notifications import Notifier, chrome_for, render
from tpf.orchestrator import queue
from tpf.orchestrator.states import TASK_FOR_STATE, Ev, State, Transition, apply

log = logging.getLogger("tpf.orchestrator")


class Orchestrator:
    def __init__(self, pool: asyncpg.Pool, settings: Settings, notifier: Notifier) -> None:
        self.pool = pool
        self.settings = settings
        self.notifier = notifier
        # Set by the worker, which has the LLM: translates client texts for languages without hand-written ones.
        self.translator: i18n.Translator | None = None

    # --- orders -----------------------------------------------------------------------------

    async def create_order(
        self, *, client_name: str, client_email: str, request_text: str,
        channel: str = "site", language: str = "ru", video_upload: int | None = None,
        currency: str | None = None, attribution: dict[str, str] | None = None,
    ) -> tuple[dict[str, Any], str]:
        token = secrets.token_urlsafe(24)
        async with self.pool.acquire() as conn, conn.transaction():
            order_id = await conn.fetchval(
                "INSERT INTO orders (state, client_name, client_email, client_token, channel, language, "
                "request_text, token_budget, currency) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9) RETURNING id",
                State.NEW, client_name, client_email, token, channel, language, request_text,
                self.settings.order_token_budget, currency,
            )
            await conn.execute(
                "INSERT INTO messages (order_id, direction, text) VALUES ($1, 'in', $2)", order_id, request_text
            )
            data: dict[str, Any] = {"channel": channel, "video": bool(video_upload)}
            if attribution is not None:
                data["attribution"] = attribution
            await self._event(conn, order_id, "client", "order_created", "client", data)
            if video_upload is not None:
                # The order waits as new until a worker has watched the video; that task then starts the analyst.
                await conn.execute("UPDATE video_uploads SET order_id = $2 WHERE id = $1", video_upload, order_id)
                await queue.enqueue(conn, order_id, "understand_video", {"upload_id": video_upload})
        if video_upload is None:
            await self.fire(order_id, Ev.INTAKE_ACCEPTED, actor="intake")
        order = await self.get_order(order_id)
        await self._welcome(order)
        return order, token

    async def _welcome(self, order: dict[str, Any]) -> None:
        """Confirmation with the portal link; the operator hears about every new order."""
        try:
            text = render("received", order["language"], order["id"], "")
            if text:
                await self._to_client(order, text, store=False)
            await self.notifier.to_operator(
                order, f"Новый заказ #{order['id']} от {order['client_name']} <{order['client_email']}> "
                       f"({order['channel']}, {order['language']}):\n{order['request_text'][:1500]}")
        except Exception:
            log.exception("welcome notification failed for order %s", order["id"])

    async def get_order(self, order_id: int) -> dict[str, Any]:
        row = await self.pool.fetchrow("SELECT * FROM orders WHERE id = $1", order_id)
        if row is None:
            raise KeyError(order_id)
        return dict(row)

    # --- transitions ------------------------------------------------------------------------

    async def fire(
        self,
        order_id: int,
        event: Ev,
        *,
        actor: str,
        data: dict[str, Any] | None = None,
        details: str = "",
        complete_task: int | None = None,
        task_result: dict[str, Any] | None = None,
    ) -> Transition:
        """Apply `event` to the order. `complete_task` is the task whose result caused it."""
        data = data or {}
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow("SELECT * FROM orders WHERE id = $1 FOR UPDATE", order_id)
            if row is None:
                raise KeyError(order_id)
            state = State(row["state"])
            limit = self.settings.max_check_attempts
            if event is Ev.CHECKS_FAILED and await conn.fetchval(
                    "SELECT jsonb_array_length(content->'user_roles') > 0 FROM artifacts WHERE order_id = $1 AND kind = 'spec' "
                    "AND jsonb_typeof(content->'user_roles') = 'array' ORDER BY version DESC LIMIT 1", order_id):
                limit = max(limit, self.settings.max_check_attempts_accounts)
            tr = apply(
                state, event,
                check_attempts=row["check_attempts"],
                max_check_attempts=limit,
                payment_required=self.settings.payment_required,
                final_payment_required=self.settings.final_payment_required,
                paused_from=State(row["paused_from"]) if row["paused_from"] else None,
            )
            await conn.execute(
                "UPDATE orders SET state = $2, check_attempts = $3, paused_from = $4, updated_at = now() WHERE id = $1",
                order_id, tr.to_state, tr.check_attempts,
                tr.paused_from if tr.to_state is State.PAUSED else None,
            )
            await self._event(
                conn, order_id, "transition", event, actor,
                {**data, **({"reason": tr.reason} if tr.reason else {})},
                from_state=state, to_state=tr.to_state,
            )
            if complete_task is not None:
                await queue.mark_done(conn, complete_task, task_result)
            if tr.to_state in (State.PAUSED, State.CANCELLED):
                await queue.cancel_live(conn, order_id)
            kind = TASK_FOR_STATE.get(tr.to_state)
            if kind:
                await queue.enqueue(conn, order_id, kind)
            order = dict(row) | {"state": tr.to_state}

        await self._notify(order, tr, details or data.get("reason", "") or tr.reason or "")
        return tr

    async def escalate(self, order_id: int, reason: str, *, actor: str, failed_task: int | None = None) -> None:
        if failed_task is not None:
            async with self.pool.acquire() as conn:
                await queue.mark_failed(conn, failed_task, reason)
        await self.fire(order_id, Ev.ESCALATE, actor=actor, data={"reason": reason}, details=reason)

    # --- journal, artifacts, messages --------------------------------------------------------

    async def log(self, order_id: int, name: str, actor: str, data: dict[str, Any] | None = None, kind: str = "agent") -> None:
        async with self.pool.acquire() as conn:
            await self._event(conn, order_id, kind, name, actor, data or {})

    async def save_artifact(self, order_id: int, kind: str, content: dict[str, Any], author: str) -> int:
        async with self.pool.acquire() as conn, conn.transaction():
            version = await conn.fetchval(
                "SELECT coalesce(max(version), 0) + 1 FROM artifacts WHERE order_id = $1 AND kind = $2",
                order_id, kind,
            )
            await conn.execute(
                "INSERT INTO artifacts (order_id, kind, version, content, author) VALUES ($1,$2,$3,$4,$5)",
                order_id, kind, version, content, author,
            )
            await self._event(conn, order_id, "agent", "artifact_saved", author, {"artifact": kind, "version": version})
        return version

    async def latest_artifact(self, order_id: int, kind: str) -> dict[str, Any] | None:
        return await self.pool.fetchval(
            "SELECT content FROM artifacts WHERE order_id = $1 AND kind = $2 ORDER BY version DESC LIMIT 1",
            order_id, kind,
        )

    async def add_message(self, order_id: int, direction: str, text: str) -> None:
        await self.pool.execute(
            "INSERT INTO messages (order_id, direction, text) VALUES ($1, $2, $3)", order_id, direction, text
        )

    async def messages(self, order_id: int) -> list[dict[str, Any]]:
        rows = await self.pool.fetch(
            "SELECT direction, text, created_at FROM messages WHERE order_id = $1 ORDER BY id", order_id
        )
        return [dict(r) for r in rows]

    async def events(self, order_id: int, after_id: int = 0) -> list[dict[str, Any]]:
        rows = await self.pool.fetch(
            "SELECT id, kind, name, from_state, to_state, actor, data, created_at FROM events "
            "WHERE order_id = $1 AND id > $2 ORDER BY id",
            order_id, after_id,
        )
        return [dict(r) for r in rows]

    # --- internals --------------------------------------------------------------------------

    @staticmethod
    async def _event(
        conn: asyncpg.Connection, order_id: int, kind: str, name: str, actor: str, data: dict[str, Any],
        from_state: str | None = None, to_state: str | None = None,
    ) -> None:
        await conn.execute(
            "INSERT INTO events (order_id, kind, name, from_state, to_state, actor, data) VALUES ($1,$2,$3,$4,$5,$6,$7)",
            order_id, kind, str(name), from_state, to_state, actor, data,
        )

    # --- payments ---------------------------------------------------------------------------

    async def record_payment(
        self, *, stage: str, actor: str, session_id: str | None = None, order_id: int | None = None,
    ) -> bool:
        """Mark a payment paid (by Stripe session id, or the latest pending one of an order) and move
        the order on. Idempotent: a repeated webhook finds nothing pending and changes nothing."""
        async with self.pool.acquire() as conn, conn.transaction():
            if session_id:
                row = await conn.fetchrow(
                    "UPDATE payments SET status = 'paid', paid_at = now() "
                    "WHERE provider_session_id = $1 AND status IN ('pending', 'expired') RETURNING order_id, stage, amount, currency",
                    session_id)
            else:
                row = await conn.fetchrow(
                    "UPDATE payments SET status = 'paid', paid_at = now() WHERE id = ("
                    "  SELECT id FROM payments WHERE order_id = $1 AND stage = $2 AND status = 'pending' ORDER BY id DESC LIMIT 1"
                    ") RETURNING order_id, stage, amount, currency",
                    order_id, stage)
            if row is None:
                return False
            # Other open links for the same stage are now void.
            await conn.execute(
                "UPDATE payments SET status = 'cancelled' WHERE order_id = $1 AND stage = $2 AND status = 'pending'",
                row["order_id"], row["stage"])
        event = Ev.PAYMENT_RECEIVED if row["stage"] == "prepayment" else Ev.FINAL_PAYMENT_RECEIVED
        await self.fire(row["order_id"], event, actor=actor,
                        data={"stage": row["stage"], "amount": str(row["amount"]), "currency": row["currency"]})
        return True

    async def notify_client(self, order: dict[str, Any], text: str) -> None:
        try:
            await self._to_client(order, text, store=True)
        except Exception:
            log.exception("notification failed for order %s", order["id"])

    def needs_translation(self, order: dict[str, Any]) -> bool:
        return (order.get("language") or "en") not in i18n.CORE

    async def localize(self, order: dict[str, Any], text: str) -> tuple[str, dict[str, Any]]:
        """The client's text and the order as the notifier should see it (with the letter's subject, button
        and footer), in the client's language. Only for a language outside i18n.CORE, and only with a translator."""
        lang = order["language"]
        tr = self.translator
        chrome = await tr.translate(order["id"], lang, dict(chrome_for("en")))   # type: ignore[union-attr]
        # Line by line: an agent's question is often in the client's language already while the template
        # around it ("We need a few details for order #N:") is English; only the lines not in it are translated.
        lines = text.split("\n")
        todo = {f"l{i}": ln for i, ln in enumerate(lines) if re.search(r"[^\W\d_]", re.sub(r"https?://\S+", "", ln)) and i18n.detect(ln, hint="") != lang}
        if todo:
            out = await tr.translate(order["id"], lang, todo)   # type: ignore[union-attr]
            lines = [out.get(f"l{i}", ln) for i, ln in enumerate(lines)]
        await self.ensure_portal_texts(order)
        return "\n".join(lines), {**order, "_chrome": {k: chrome[k] for k in ("subject", "button", "footer")}}

    async def ensure_portal_texts(self, order: dict[str, Any]) -> None:
        """Translate the order page once per language, so the page (served without the LLM) finds it cached."""
        from tpf.api.portal import portal_texts_en   # the page's own strings; imported late (api imports us)
        await self.translator.translate(order["id"], order["language"], portal_texts_en(), max_tokens=16000)  # type: ignore[union-attr]

    async def flush_notices(self) -> int:
        """Send the client texts the API left for a translator (oldest first). Each is taken off the list before it
        is sent, so two workers never send one twice; one that fails goes back for the next round."""
        sent = 0
        while True:
            row = await self.pool.fetchrow(
                "DELETE FROM app_settings WHERE key = (SELECT key FROM app_settings WHERE key LIKE 'pending_notice:%' "
                "ORDER BY updated_at, key LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING key, value")
            if row is None:
                return sent
            notice = json.loads(row["value"])
            try:
                order = await self.get_order(int(row["key"].split(":")[1]))
                await self._to_client(order, notice["text"], store=bool(notice.get("store", True)))
                sent += 1
            except KeyError:
                continue                     # the order is gone
            except Exception:
                log.exception("client notice %s not sent; trying again later", row["key"])
                await self.pool.execute("INSERT INTO app_settings (key, value) VALUES ($1, $2) ON CONFLICT DO NOTHING",
                                        row["key"], row["value"])
                return sent

    async def _to_client(self, order: dict[str, Any], text: str, *, store: bool) -> None:
        """Store and send a text to the client in their language. A language without hand-written texts needs the
        translator; a process without it (the API) leaves the text to a worker, which sends it translated."""
        if self.needs_translation(order):
            if self.translator is None:   # kept for the worker, which sends it within a minute (flush_notices)
                await self.pool.execute(
                    "INSERT INTO app_settings (key, value) VALUES ($1, $2)",
                    f"pending_notice:{order['id']}:{secrets.token_hex(8)}", json.dumps({"text": text, "store": store}))
                return
            text, order = await self.localize(order, text)
        if store:
            await self.add_message(order["id"], "out", text)
        await self.notifier.to_client(order, text)

    async def notify_operator(self, order: dict[str, Any], text: str) -> None:
        try:
            await self.notifier.to_operator(order, text)
        except Exception:
            log.exception("operator notification failed for order %s", order["id"])

    async def _notify(self, order: dict[str, Any], tr: Transition, details: str) -> None:
        if tr.to_state in (State.AWAITING_PAYMENT, State.AWAITING_FINAL_PAYMENT):
            return  # the payment task sends its own message, with the checkout link
        try:
            if tr.to_state is State.PAUSED:
                await self.notifier.to_operator(order, f"Заказ #{order['id']} на паузе: {details or 'эскалация'}")
                return
            text = render(tr.to_state, order["language"], order["id"], details)
            if text:
                await self._to_client(order, text, store=True)
        except Exception:  # a failed notification must never roll back or block the order
            log.exception("notification failed for order %s", order["id"])
