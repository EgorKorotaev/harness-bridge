from harness_bridge.clients import Offline, RetryAfter, NotSent, network_error
from harness_bridge.media import outgoing
from harness_bridge.voice import synth
from harness_bridge.store import uid, Store
from harness_bridge.senders import Sender, Workers
import sqlite3
from pathlib import Path
import json, time, threading
from urllib.request import urlopen, Request
from urllib.error import HTTPError


def upload(bot, method, data, path, payload=None):
    boundary = uid()
    form = bytearray()
    for k, v in data.items():
        value = v if isinstance(v, str) else json.dumps(v)
        form.extend(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{value}\r\n'.encode()
        )
    field, mime = (
        ("voice", "audio/ogg")
        if method == "sendVoice"
        else ("document", "application/octet-stream")
    )
    form.extend(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{path.name}"'
            f"\r\nContent-Type: {mime}\r\n\r\n"
        ).encode()
    )
    form.extend(path.read_bytes() if payload is None else payload)
    form.extend(f"\r\n--{boundary}--\r\n".encode())
    try:
        req = Request(
            "https://api.telegram.org/bot" + bot.key + "/" + method,
            form,
            {"Content-Type": "multipart/form-data; boundary=" + boundary},
        )
        with urlopen(req, timeout=90) as res:
            return json.load(res)["result"]
    except HTTPError as e:
        if e.code == 429:
            try:
                delay = int(json.load(e)["parameters"]["retry_after"])
            except (ValueError, TypeError, KeyError):
                delay = 10
            raise RetryAfter(delay) from None
        raise Offline(method + " HTTP " + str(e.code)) from None
    except Exception as e:
        raise network_error(e, method) from None


class StaleRoute(Exception):
    pass


def validate(s, bot, row):
    method = row["method"]
    body = json.loads(row["body"])
    route = json.loads(row["route"]) or {}
    from harness_bridge.channels import valid

    from harness_bridge import goal_cards, request_pins

    if (
        not valid(s, route, bot.owner)
        or not goal_cards.valid(s, route)
        or not request_pins.valid(s, row, route, body)
    ):
        raise StaleRoute()
    if route.get("owner", bot.owner) != bot.owner:
        raise ValueError("owner changed")
    if route.get("question"):
        if not s.one(
            "select 1 from questions where id=? and job=? and sid=? and state='waiting'",
            route["question"],
            route.get("job"),
            route.get("sid"),
        ):
            raise StaleRoute()
    if route.get("initiative"):
        from harness_bridge.catalog import visible

        sid = route["sid"]
        session = s.one("select path from sessions where sid=?", sid)
        if not session or not visible(s, sid, session["path"]):
            raise ValueError("private")
    return method, body, route


def transmit(s, bot, row):
    try:
        method, body, route = validate(s, bot, row)
    except sqlite3.Error as exc:
        # This is the last check before preparing the network request.
        raise NotSent("database") from exc
    from harness_bridge.channels import valid

    if method != "answerCallbackQuery":
        body["chat_id"] = bot.owner
    if method == "sendDocument":
        from harness_bridge.catalog import visible

        path = outgoing(body.pop("_path"), Path(body.pop("_base")))
        import hashlib

        digest = body.pop("_digest", None)
        try:
            if route.get("initiative") and not visible(s, route["sid"], str(path.parent)):
                raise ValueError("private")
        except sqlite3.Error as exc:
            raise NotSent("database") from exc
        payload = path.read_bytes()
        if digest and digest != hashlib.sha256(payload).hexdigest():
            raise ValueError("file changed")
        return upload(bot, method, body, path, payload)
    if method == "sendVoice":
        path = s.folder / (uid() + ".ogg")
        before = time.monotonic()
        try:
            try:
                try:
                    synth(body.pop("_speech"), body.pop("_speaker"), path)
                except Exception:
                    s.event("voice_failed", route["sid"])
                    raise ValueError("synthesis") from None
                s.event("voice", route["sid"], seconds=round(time.monotonic() - before, 2))
                body.pop("_fallback")
                body.pop("_text", None)
                body.pop("_metrics", None)
                if not valid(s, route, bot.owner):
                    raise StaleRoute()
            except sqlite3.Error as exc:
                raise NotSent("database") from exc
            return upload(bot, method, body, path)
        finally:
            path.unlink(missing_ok=True)
    # Keep ordinary result routing, receipts and retention rules in the outbox.
    if method == "sendMessage" and "rich_message" in body:
        return bot.call("sendRichMessage", **body)
    return bot.call(method, **body)


TRANSIENT = ("sendChatAction", "setMessageReaction", "answerCallbackQuery")


def drain(s, bot, callbacks=None, lane=None):
    if lane is None:
        lane = Sender(callbacks)
    if lane.pending is None:
        if s.get("retry", 0) > s.now():
            return False
        if s.get("delivery_offline") and not callbacks:
            s.atomic(reconnect, s)
        row = s.claim(callbacks)
        if not row:
            return False
        # If this thread exits during I/O, its replacement cannot safely resend.
        lane.pending = (row, None, Offline("missing receipt"))
        try:
            if row["method"] in TRANSIENT and s.now() - row["at"] > 8:
                raise StaleRoute()
            result = transmit(s, bot, row)
        except Exception as exc:
            lane.pending = (row, None, exc.with_traceback(None))
        else:
            lane.pending = (row, result, None)

    row, result, error = lane.pending
    if not s.one("select 1 from outbox where id=? and state='sending'", row["id"]):
        lane.pending = None
        return True
    try:
        if error is None:
            if row["method"] in ("sendMessage", "sendVoice", "sendDocument", "editMessageText"):
                mid = result.get("message_id") if isinstance(result, dict) else None
                if type(mid) is not int:
                    raise ValueError("missing message ID")
            s.atomic(s.receipt, row, result)
            outcome = True
        else:
            outcome = s.atomic(record_error, s, bot, row, error)
    except Exception as exc:
        # Keep this exact receipt across storage failures, without a second API call.
        # SQL errors such as malformed JSON are deterministic for the same row.
        if isinstance(exc, sqlite3.OperationalError) and getattr(
            exc, "sqlite_errorcode", None
        ) != sqlite3.SQLITE_ERROR:
            raise
        # A malformed response must not block other jobs or trigger a blind resend.
        s.atomic(quarantine, s, row, type(exc).__name__)
        outcome = True
    lane.pending = None
    if error is None and s.get("connect_delay", 1) > 1:
        s.put("connect_delay", 1)
    return outcome


def quarantine(s, row, error):
    state = "cancelled" if row["method"] in TRANSIENT else "unknown"
    s.sql("update outbox set state=? where id=? and state='sending'", state, row["id"])
    s.sql(
        """update outbox set state='held' where id>? and state='ready'
           and json_extract(route,'$.series')=(
               select json_extract(route,'$.series') from outbox where id=? and json_valid(route))""",
        row["id"], row["id"],
    )
    s.event("receipt_error", source="bridge", method=row["method"], error=error)


def record_error(s, bot, row, e):
    transient = row["method"] in TRANSIENT
    if isinstance(e, StaleRoute):
        s.sql("update outbox set state='cancelled' where id=?", row["id"])
        return True
    if isinstance(e, NotSent):
        if transient:
            s.sql("update outbox set state='cancelled' where id=?", row["id"])
            return True
        s.put("delivery_offline", True)
        delay = min(30, 2 * s.get("connect_delay", 0.5))
        s.put("connect_delay", delay)
        s.put("retry", s.now() + delay)
        s.sql(
            """update outbox set state='ready',body=json_set(body,'$.disable_notification',json('true'))
                  where id=? and method in ('sendMessage','sendVoice','sendDocument') and json_extract(route,'$.question') is null""",
            row["id"],
        )
        s.sql("update outbox set state='ready' where id=?", row["id"])
        return False
    if isinstance(e, RetryAfter):
        s.put("retry", s.now() + int(e.args[0]))
        s.sql(
            "update outbox set state=? where id=?", "cancelled" if transient else "ready", row["id"]
        )
        return False
    body = json.loads(row["body"])
    route = json.loads(row["route"]) or {}
    if (row["method"] == "sendMessage" and "rich_message" in body
            and isinstance(e, Offline) and str(e) == "sendRichMessage HTTP 400"):
        # A confirmed rejection is safe to replace. An ambiguous timeout never is.
        from harness_bridge.rich_text import readable
        from harness_bridge.output import pages
        s.sql("update outbox set state='cancelled' where id=?", row["id"])
        if row["id"] <= s.get("closed_outbox:" + route["sid"], 0):
            return True
        article = body["rich_message"]
        parts = pages(readable(article), "", literal="html" in article)
        for i, part in enumerate(parts):
            page = dict(route, page_index=i, total=len(parts))
            s.send("sendMessage", page, text=part, parse_mode="HTML", disable_notification=True)
        s.event("rich_fallback", route["sid"], pages=len(parts))
        return True
    if route.get("pin") or route.get("retiring_pin"):
        s.put("pin_error:" + route["sid"], row["method"])
        if row["method"] == "pinChatMessage":
            key = "goal_pin:" + route["sid"]
            state = s.get(key)
            if state and state["token"] == route["pin"]:
                s.put(key, dict(state, retry_at=s.now() + 300))
    s.sql(
        "update outbox set state=? where id=?",
        "cancelled"
        if transient
        else "failed"
        if isinstance(e, ValueError)
        or row["method"] == "deleteMessage"
        or (isinstance(e, Offline) and "HTTP 400" in str(e))
        else "unknown",
        row["id"],
    )
    if (
        row["method"] in ("sendMessage", "sendVoice", "sendDocument")
        and route.get("result")
        and not isinstance(e, ValueError)
    ):
        s.put("delivery_offline", True)
    if route.get("retire") and route.get("tries", 0) < 2 and not ("HTTP 400" in str(e)):
        route["tries"] = route.get("tries", 0) + 1
        s.sql(
            "update outbox set state='ready',route=? where id=?", json.dumps(route), row["id"]
        )
    if route.get("series"):
        s.sql(
            "update outbox set state='held' where id>? and state='ready' and json_extract(route,'$.series')=?",
            row["id"],
            route["series"],
        )
    s.event(
        "delivery_error",
        route.get("sid"),
        method=row["method"],
        error=type(e).__name__,
        reason="network" if isinstance(e, Offline) else None,
    )
    if route.get("question") and row["method"] == "sendMessage":
        s.put("undelivered:" + route["question"], row["id"])
    if row["method"] == "sendVoice" and body.get("_fallback") and isinstance(e, ValueError):
        from harness_bridge.voice import Voice

        s.sql(
            """update outbox set state='cancelled' where state='ready'
              and json_extract(route,'$.job')=? and json_extract(route,'$.artifact')=1""",
            route["job"],
        )
        v = Voice(s, bot.owner)
        job = v.job(route["job"])
        rid = route.get("rid", job["id"])
        if route.get("combined"):
            clean = {k: v for k, v in body.items() if not k.startswith("_")}
            clean["text"] = clean.pop("caption")
            route.pop("combined", None)
            s.sql(
                "update outbox set method='sendMessage',state='ready',body=?,route=? where id=?",
                json.dumps(clean),
                json.dumps(route),
                row["id"],
            )
            return True
        text, metrics = body["_text"], body["_metrics"]
        s.sql(
            "update outbox set state='cancelled' where id=? or (state='held' and json_extract(route,'$.series')=?)",
            row["id"],
            route.get("series"),
        )
        job = dict(job, rid=rid, series=uid())
        for key in ("channel_epoch", "backfill", "compact", "initiative"):
            if key in route:
                job[key] = route[key]
        v.send_text(job, text, metrics, False)
    return True


def reconnect(s):
    # A Telegram outage is different from a gap in history. Do not retry unknown sends.
    s.sql("""update outbox set body=json_set(body,'$.disable_notification',json('true'))
        where state in ('ready','held') and method in ('sendMessage','sendVoice','sendDocument')
        and json_extract(route,'$.question') is null and json_extract(route,'$.result')=1""")
    s.put("delivery_offline", False)


class Transport(Workers):
    def __init__(self, app, bot):
        super().__init__()
        self.app = app
        app.bot = self.bot = bot
        self.stop = threading.Event()
        self.connected = False

    def send_loop(self, callbacks=False):
        self.senders[int(callbacks)].run(self, Store, drain)

    def poll(self):
        s = Store(self.app.s.folder)
        app = type(self.app)(s, self.bot.owner)
        verified = False
        try:
            while not self.stop.is_set():
                try:
                    if not verified:
                        me = self.bot.verify()
                        if s.get("bot_id") and me["id"] != s.get("bot_id"):
                            self.fault = "different_bot"
                            self.stop.set()
                            return
                        if self.bot.call("getWebhookInfo")["url"]:
                            raise Offline("webhook")
                        verified = True
                    updates = self.bot.call(
                        "getUpdates",
                        offset=s.get("offset", 0),
                        timeout=3,
                        allowed_updates=["message", "callback_query"],
                    )
                    if self.stop.is_set():
                        return
                    if not self.connected:
                        s.atomic(reconnect, s)
                    s.atomic(app.receive, updates)
                    self.connected = True
                except Exception as e:
                    if isinstance(e, Offline) and str(e).endswith(
                        ("HTTP 409", "HTTP 401", "webhook")
                    ):
                        self.fault = "poller" if str(e).endswith("409") else "check_bot"
                        self.stop.set()
                        return
                    if self.connected:
                        s.event("disconnect", source="bridge", error=type(e).__name__)
                    self.connected = False
                    verified = False
                    self.stop.wait(5)
        finally:
            s.db.close()
