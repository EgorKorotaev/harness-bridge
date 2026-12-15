import json
import secrets
import sqlite3
import time
from harness_bridge.system_paths import lock_instance, private_directory
from harness_bridge.clients import DATA


def singleton(folder=DATA):
    private_directory(folder)
    file = (folder / "running.lock").open("a+b")
    try:
        lock_instance(file)
    except OSError:
        file.close()
        raise SystemExit(2)
    return file


def uid():
    return secrets.token_hex(10)


def compact_update(update):
    data = json.loads(json.dumps(update))
    callback = data.get("callback_query")
    msg = (callback or data).get("message", {})
    if callback:
        for key in ("text", "caption", "reply_markup", "entities", "caption_entities"):
            msg.pop(key, None)
    msg.pop("quote", None)
    if "reply_to_message" in msg:
        msg["reply_to_message"] = {
            k: v
            for k, v in msg["reply_to_message"].items()
            if k
            in ("message_id", "from", "chat", "forward_origin", "is_automatic_forward", "via_bot")
        }
    return data


def inbox_metadata(raw):
    """Keep provenance for Reply and cleanup, including only a known command name."""
    data = json.loads(raw)
    m = data.get("message", {})
    info = {k: m[k] for k in ("message_id", "date", "media_group_id") if k in m}
    for who in ("from", "chat"):
        info[who] = {k: v for k, v in m.get(who, {}).items() if k in ("id", "type", "is_bot")}
    if "reply_to_message" in m:
        info["reply_to_message"] = {"message_id": m["reply_to_message"].get("message_id")}
    if m.get("external_reply"):
        info["external_reply"] = True
    text = m.get("text", "").strip()
    if text.startswith("/"):
        cmd = text.split(maxsplit=1)[0].split("@")[0].lower()
        info["text"] = (
            cmd
            if cmd in ("/goal", "/review", "/compact", "/plan", "/fork")
            or text in ("/chats", "/more", "/actions", "/settings")
            else "/"
        )
    return json.dumps({"update_id": data.get("update_id"), "message": info})


class WriteBusy(sqlite3.OperationalError):
    """The write lock was unavailable before the transaction body ran."""


class Store:
    def __init__(self, folder=DATA, clock=time.time):
        private_directory(folder)
        self.folder = folder
        self.now = clock
        self.db = sqlite3.connect(folder / "bridge.sqlite", isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.create_function("bridge_metadata", 1, inbox_metadata)
        if self.one("pragma user_version")[0] > 1:
            raise RuntimeError("New schema")
        self.db.executescript("""
        pragma journal_mode=WAL;
        pragma synchronous=FULL;
        pragma secure_delete=ON;
        begin immediate;
        create table if not exists kv(k primary key,v);
        create table if not exists inbox(id integer primary key, at, body, state);
        create table if not exists routes(mid primary key,sid,job,question,note);
        create table if not exists buttons(id primary key,owner,expires,groupid,action,mid);
        create table if not exists sessions(sid primary key,h,path,model,title,last,preview,mode,until);
        create table if not exists jobs(id primary key,at,mid,sid,h,state,body,turn,updated,stage);
        create unique index if not exists active on jobs(sid) where state in ('running','stopping');
        create table if not exists outbox(id integer primary key,at,state,method,body,route);
        create index if not exists outbox_ready on outbox(method,id) where state='ready';
        create index if not exists outbox_pending on outbox(method,at) where state in ('ready','sending');
        create table if not exists events(id primary key,at,source,sid,kind,metrics);
        create index if not exists delivery_series on outbox(json_extract(route,'$.series'),id)
            where state in ('unknown','failed','sending','ready');
        create index if not exists timeline on events(at);
        create table if not exists notes(id integer primary key,at,body,state);
        create table if not exists changes(note,at,sid,state,source);
        create table if not exists bindings(h,remote,sid unique,primary key(h,remote));
        create table if not exists questions(id primary key,job,sid,body,state);
        create table if not exists workers(id primary key,process,session,prepared);
        create table if not exists mailbox(seq integer primary key autoincrement,worker,kind,body,at);
        create index if not exists mail_by_worker on mailbox(worker,kind);
        create table if not exists transfers(job primary key,worker,status,receipt);
        create trigger if not exists discard_payload after update of state on outbox
          when new.state in ('sent','cancelled','acknowledged')
          and new.method in ('sendMessage','editMessageText','sendVoice','sendDocument')
          begin update outbox set body='{}' where id=new.id; end;
        create trigger if not exists discard_inbox after update of state on inbox
          when new.state in ('done','ignored','album') begin
          update inbox set body=bridge_metadata(body) where id=new.id; end;
        create trigger if not exists discard_job after update of state on jobs
          when new.state in ('done','cancelled','stopped','failed','steered') and json_valid(new.body)
          begin update jobs set body=json_remove(body,'$.text','$.files','$.native.arg') where id=new.id; end;
        pragma user_version=1;
        commit;
        """)

    def sql(self, stmt, *args):
        return self.db.execute(stmt, args)

    def one(self, stmt, *args):
        return self.sql(stmt, *args).fetchone()

    def get(self, k, default=None):
        row = self.one("select v from kv where k=?", k)
        return json.loads(row[0]) if row else default

    def put(self, k, v):
        self.sql("insert or replace into kv values(?,?)", k, json.dumps(v))

    def event(self, kind, sid=None, source="telegram", key=None, at=None, **metrics):
        self.sql(
            "insert or ignore into events values(?,?,?,?,?,?)",
            key or uid(),
            at or self.now(),
            source,
            sid,
            kind,
            json.dumps(metrics),
        )

    def loop_error(self, exc):
        try:
            self.event("loop_error", source="bridge", error=type(exc).__name__)
        except sqlite3.OperationalError:
            # Do not let a locked event log stop the receiver's recovery loop.
            pass

    def atomic(self, fn, *args):
        try:
            self.sql("begin immediate")
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise WriteBusy("begin immediate") from exc
            raise
        try:
            result = fn(*args)
            self.sql("commit")
        except BaseException:
            self.sql("rollback")
            raise
        if fn == self.receipt and args[0]["method"] in (
            "sendMessage",
            "sendVoice",
            "editMessageText",
            "sendDocument",
        ):
            self.checkpoint()
        return result

    def checkpoint(self):
        # WAL pages can contain old payloads after a successful transaction.
        if self.db.in_transaction:
            return
        try:
            self.sql("pragma busy_timeout=10")
            return not self.one("pragma wal_checkpoint(truncate)")[0]
        except sqlite3.OperationalError:
            return False
        finally:
            self.sql("pragma busy_timeout=10000")

    def prepare_handoff(self, helper):
        # No saved grants. Only unchanged session rows can survive the handoff.
        self.put(
            "handoff",
            dict(
                helper=helper,
                at=self.now(),
                owner=self.get("owner"),
                grants=[
                    list(row)
                    for row in self.sql(
                        "select sid,h,path,mode,until from sessions where mode in ('full','auto')"
                    )
                ],
            ),
        )

    def recover(self, owner=None, soft_restart=False):
        import psutil

        token = self.get("handoff")
        self.put("handoff", None)
        clean = bool(
            owner
            and owner == self.get("owner")
            and not self.get("pause")
            and not self.get("control")
            and not self.one("select 1 from jobs where state in ('running','stopping')")
        )
        update = False
        if (
            clean
            and token
            and not self.get("runtime")
            and token["owner"] == owner
            and 0 <= self.now() - token["at"] < 60
        ):
            try:
                pid, born = token["helper"]
                update = psutil.Process(pid).create_time() == born
            except psutil.Error:
                pass
        self.sql("""update jobs set state='stopped',stage='остановлено' where h='opencode'
                  and state='done' and exists (select 1 from events e where e.sid=jobs.sid
                  and e.kind='end' and json_extract(e.metrics,'$.job')=jobs.id
                  and json_extract(e.metrics,'$.status')='interrupted')""")
        # Older adapters marked lost observation as an interruption.
        self.sql("""update jobs set state='unknown',stage='требуется сверка' where h='opencode'
                  and state in ('running','stopping','interrupted') and turn like 'msg_%'""")
        self.sql("""update jobs set state='failed',stage='до отправки' where h='opencode'
                  and state='interrupted' and turn is null and stage='error'""")
        interrupted = self.one(
            "select 1 from jobs where state in ('running','stopping','ready','preparing','replacement','steering')"
        )
        self.sql("update jobs set state='interrupted' where state in ('running','stopping')")
        self.sql("""update jobs set state='unknown' where state='interrupted' and h='codex'
          and coalesce(stage,'')!='recover_output'
          and exists(select 1 from kv where k='submission:'||jobs.id)""")
        self.sql(
            "update jobs set state='held' where state in ('ready','preparing','replacement') or (state='queued' and not exists(select 1 from kv where k='paused_queue:'||jobs.sid and v='true'))"
        )
        self.sql("update jobs set state='interrupted' where state in ('steering','external')")
        if self.now() - self.get("last_poll", self.now()) >= self.get("offline", 1800):
            self.put("cutoff", self.now())
        if interrupted:
            self.put("ask_review", True)
        self.put("prompted", False)
        self.sql("""update outbox set state='cancelled' where state in ('sending','ready','unknown')
                 and method in ('answerCallbackQuery','sendChatAction','setMessageReaction')""")
        # A targeted unpin can safely be retried after a crash. Never replay a message send.
        self.sql("""update outbox set state='ready' where state='sending'
                  and method='unpinChatMessage' and json_extract(route,'$.request_unpin') is not null""")
        self.sql("update outbox set state='unknown' where state='sending'")
        self.sql("""update outbox set state='held' where state='ready' and json_extract(route,'$.series') in
            (select json_extract(route,'$.series') from outbox where state in ('unknown','failed'))""")
        self.sql("update questions set state='expired' where state='waiting'")
        kept = 0
        for row in list(self.sql("select sid,h,path,mode,until from sessions where mode!='base'")):
            valid = row["until"] == 0 or row["until"] > self.now()
            if clean and valid and (soft_restart or (update and list(row) in token["grants"])):
                kept += 1
            else:
                self.sql("update sessions set mode='base',until=0 where sid=?", row["sid"])
        # Keep the draft and a harmless return path, never an old confirmation.
        for button in list(
            self.sql(
                """select id,action from buttons where json_extract(action,'$[0]') in ('property','sheet','draft_restore')"""
            )
        ):
            target = json.loads(button["action"])[1]
            if target in ("codex", "opencode") and self.get("draft:" + target):
                self.sql(
                    "update buttons set action=?,expires=? where id=?",
                    json.dumps(["draft_restore", target]),
                    self.now() + 86400,
                    button["id"],
                )
        self.expire_controls()
        self.put("next", None)
        from harness_bridge import request_pins

        request_pins.recover(self)
        self.event("restart", source="bridge", kept=kept)

    def expire_controls(self):
        self.put("model_picker", None)
        self.sql(
            """delete from buttons where expires<=?
            or coalesce(json_extract(action,'$[0]'),'') not in ('choice','draft_restore','download','install_release')""",
            self.now(),
        )

    def accept(self, owner, updates, initial=False):
        for u in updates:
            i = u["update_id"]
            self.put("offset", i + 1)
            cb = u.get("callback_query")
            msg = (cb or u).get("message", {})
            if (
                msg.get("chat", {}).get("type") != "private"
                or msg["chat"].get("id") != owner
                or (cb or msg).get("from", {}).get("id") != owner
            ):
                continue
            if not cb and (msg.get("pinned_message") or {}).get("message_id"):
                from harness_bridge import request_pins

                request_pins.manual(self, owner, msg["pinned_message"]["message_id"])
                continue
            from harness_bridge.i18n import observe

            observe(self, (cb or msg)["from"])
            self.sql(
                "insert or ignore into inbox values(?,?,?,?)",
                i,
                self.now(),
                json.dumps(compact_update(u)),
                "historical" if initial else "new",
            )

    def send(self, method, route=None, **body):
        if getattr(self, "silent", False):
            return None
        if method in ("sendVoice", "sendMessage", "sendDocument") and route:
            if route.get("backfill"):
                body["disable_notification"] = True
            if (body.get("reply_parameters") or {}).get("message_id", 1) is None:
                body.pop("reply_parameters", None)
        # Side outputs belong to the turn that emitted them, even if delivery is delayed.
        if (
            method in ("sendMessage", "sendVoice", "sendDocument")
            and route
            and route.get("sid")
            and not any(
                route.get(k)
                for k in ("job", "question", "note", "initiative", "group", "page", "cover")
            )
            and route.get("owner", self.get("owner")) == self.get("owner")
        ):
            active = self.one(
                "select id,mid from jobs where sid=? and state='running'", route["sid"]
            )
            reply = body.get("reply_parameters", {}).get("message_id")
            if active and active["mid"] and reply in (None, active["mid"]):
                route = dict(route, job=active["id"])
        return self.sql(
            "insert into outbox values(null,?,'ready',?,?,?)",
            self.now(),
            method,
            json.dumps(body),
            json.dumps(route),
        ).lastrowid

    def claim(self, callbacks=None):
        # Idle polling must not compete with incoming taps or receipt writes.
        if callbacks is not None and not self.one(
            "select 1 from outbox where state='ready' and (method='answerCallbackQuery')=? limit 1",
            callbacks,
        ):
            return None
        return self.one(
            """update outbox set state='sending' where id=(
          select o.id from outbox o where o.state='ready'
          and (json_extract(o.route,'$.series') is null or not exists(
             select 1 from outbox prev where prev.id<o.id
             and prev.state in ('unknown','failed','sending','ready')
             and json_extract(prev.route,'$.series')=json_extract(o.route,'$.series')))
          and
          (? is null or (method='answerCallbackQuery')=?) order by coalesce(json_extract(o.route,'$.source_at'),o.at),o.id limit 1) returning *""",
            callbacks,
            callbacks,
        )

    def retire_card(self, owner, mid):
        key = f"cards:{owner}"
        cards = self.get(key, [])
        if mid not in cards:
            return False
        self.put(key, [x for x in cards if x != mid])
        self.sql("delete from buttons where mid=?", mid)
        self.send("deleteMessage", {"owner": owner}, message_id=mid)
        return True

    def next_message(self, owner):
        self.put(f"page:{owner}", uid())
        for mid in self.get(f"cards:{owner}", []):
            self.retire_card(owner, mid)

    def receipt(self, row, result):
        route = json.loads(row["route"])
        if route and route.get("pin"):
            from harness_bridge import goal_cards

            goal_cards.receipt(self, row["method"], route, result)
        if row["method"] == "deleteMessage" and result is True:
            self.sql("delete from buttons where mid=?", json.loads(row["body"])["message_id"])
        if (
            route
            and isinstance(result, dict)
            and row["method"] not in ("deleteMessage", "editMessageReplyMarkup")
        ):
            mid = result["message_id"]
            if route.get("release"):
                offer = self.get("release_offer") or {}
                if offer.get("token") == route["release"]:
                    self.put("release_offer", dict(offer, mid=mid))
            if route.get("preview") or row["method"] == "editMessageText":
                self.put("preview:" + str(mid), route.get("sid") if route.get("preview") else None)
            if route.get("cover"):
                self.put("cover:" + str(mid), route["sid"])
                self.put("cover_batch:" + str(mid), route["cover"])
            if row["method"] == "sendDocument" and route.get("sid") and route.get("result"):
                self.put("document:" + str(mid), route["sid"])
            if (
                route.get("input_model")
                or route.get("edit_job")
                or "search_input" in route
                or route.get("folder")
            ):
                self.put(
                    "ui_input:" + str(mid),
                    dict(
                        model=route.get("input_model"),
                        job=route.get("edit_job"),
                        search=route.get("search_input"),
                        folder=route.get("folder"),
                        expires=self.now() + 900,
                    ),
                )
            elif row["method"] == "editMessageText":
                self.put("ui_input:" + str(mid), None)
            if route.get("rid") and route.get("result"):
                self.put("result_ref:" + str(mid), route["rid"])
            self.sql(
                "insert or replace into routes values(?,?,?,?,?)",
                mid,
                *(route.get(k) for k in ("sid", "job", "question", "note")),
            )
            if route.get("question") and route.get("owner") and row["method"] == "sendMessage":
                from harness_bridge.cleanup import retire_card

                retire_card(self, route["owner"], route["question"])
            if route.get("group"):
                self.sql("update buttons set mid=? where groupid=?", mid, route["group"])
            if route.get("ui"):
                from harness_bridge.cards import receipt

                receipt(self, route, mid)
            if route.get("choice"):
                from harness_bridge.channels import choice_receipt

                choice_receipt(self, route, mid, row["id"])
            if "page" in route and row["method"] in ("sendMessage", "editMessageText"):
                owner = route["owner"]
                if row["method"] == "sendMessage" and route.get("command_mid"):
                    self.send("deleteMessage", {"owner": owner}, message_id=route["command_mid"])
                key = f"cards:{owner}"
                cards = self.get(key, [])
                if mid not in cards:
                    self.put(key, cards + [mid])
                # A second owner message can arrive before Telegram returns the first ID.
                if route["page"] != self.get(f"page:{owner}"):
                    self.retire_card(owner, mid)
        self.sql("update outbox set state='sent' where id=?", row["id"])
        if (
            route
            and route.get("sid")
            and isinstance(result, dict)
            and row["method"] in ("sendMessage", "sendVoice", "sendDocument")
            and row["id"] <= self.get("closed_outbox:" + route["sid"], 0)
        ):
            from harness_bridge.cleanup import close_ids, enqueue

            sid = route["sid"]
            owner = route.get("owner", self.get("owner"))
            if mid in close_ids(self, sid, owner):
                enqueue(self, sid, owner, [mid])
        if route and route.get("series"):
            self.sql(
                """update outbox set state='ready' where state='held' and json_extract(route,'$.series')=?""",
                route["series"],
            )
        if (
            route
            and route.get("job")
            and route.get("sid")
            and not route.get("question")
            and row["method"] in ("sendMessage", "sendVoice")
        ):
            from harness_bridge.cleanup import after_delivery

            from harness_bridge.dialog_state import delivered

            delivered(self, route)
            after_delivery(self, route)
