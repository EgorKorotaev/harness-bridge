from harness_bridge.clients import Offline, RetryAfter, NotSent, network_error
from harness_bridge.media import outgoing
from harness_bridge.voice import synth
from harness_bridge.store import uid, Store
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


def transmit(s, bot, row):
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
    if method != "answerCallbackQuery":
        body["chat_id"] = bot.owner
    if method == "sendDocument":
        path = outgoing(body.pop("_path"), Path(body.pop("_base")))
        import hashlib

        digest = body.pop("_digest", None)
        if route.get("initiative") and not visible(s, route["sid"], str(path.parent)):
            raise ValueError("private")
        payload = path.read_bytes()
        if digest and digest != hashlib.sha256(payload).hexdigest():
            raise ValueError("file changed")
        return upload(bot, method, body, path, payload)
    if method == "sendVoice":
        path = s.folder / (uid() + ".ogg")
        before = time.monotonic()
        try:
            synth(body.pop("_speech"), body.pop("_speaker"), path)
            s.event("voice", route["sid"], seconds=round(time.monotonic() - before, 2))
            body.pop("_fallback")
            body.pop("_text", None)
            body.pop("_metrics", None)
        except Exception:
            s.event("voice_failed", route["sid"])
            raise ValueError("synthesis") from None
        try:
            if not valid(s, route, bot.owner):
                raise StaleRoute()
            return upload(bot, method, body, path)
        finally:
            path.unlink(missing_ok=True)
    return bot.call(method, **body)


def drain(s, bot, callbacks=None):
    if s.get("retry", 0) > s.now():
        return False
    if s.get("delivery_offline") and not callbacks:
        s.atomic(reconnect, s)
    row = s.claim(callbacks)
    if not row:
        return False
    transient = row["method"] in ("sendChatAction", "setMessageReaction", "answerCallbackQuery")
    if transient and s.now() - row["at"] > 8:
        s.sql("update outbox set state='cancelled' where id=?", row["id"])
        return True
    try:
        result = transmit(s, bot, row)
    except StaleRoute:
        s.sql("update outbox set state='cancelled' where id=?", row["id"])
        return True
    except NotSent:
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
    except RetryAfter as e:
        s.put("retry", s.now() + int(e.args[0]))
        s.sql(
            "update outbox set state=? where id=?", "cancelled" if transient else "ready", row["id"]
        )
        return False
    except Exception as e:
        body = json.loads(row["body"])
        route = json.loads(row["route"]) or {}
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
            reason=str(e)[:90] if isinstance(e, Offline) else None,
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
    if s.get("connect_delay", 1) > 1:
        s.put("connect_delay", 1)
    s.atomic(s.receipt, row, result)
    return True


def reconnect(s):
    # A Telegram outage is different from a gap in history. Do not retry unknown sends.
    s.sql("""update outbox set body=json_set(body,'$.disable_notification',json('true'))
        where state in ('ready','held') and method in ('sendMessage','sendVoice','sendDocument')
        and json_extract(route,'$.question') is null and json_extract(route,'$.result')=1""")
    s.put("delivery_offline", False)


class Transport:
    def __init__(self, app, bot):
        self.app = app
        app.bot = self.bot = bot
        self.stop = threading.Event()
        self.connected = False

    def send_loop(self, callbacks=False):
        s = Store(self.app.s.folder)
        try:
            while not self.stop.is_set():
                if not self.connected or s.get("pause") or not drain(s, self.bot, callbacks):
                    self.stop.wait(0.1 if callbacks else 0.3)
        finally:
            s.db.close()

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

    def start(self):
        self.threads = [
            threading.Thread(target=fn, daemon=True) for fn in (self.poll, self.send_loop)
        ]
        # A long voice upload must not block button acknowledgements.
        self.threads.append(threading.Thread(target=self.send_loop, args=(True,), daemon=True))
        for t in self.threads:
            t.start()
