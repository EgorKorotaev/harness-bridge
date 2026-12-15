"""A detached adapter owns the client pipes until its turn and accepted queue finish.

Only the receiver opens the bot credential. SQLite is the local mailbox between
the receiver and a worker. Removing an event and applying its effects are atomic.
"""

import json
from pathlib import Path
import queue
import sys
import threading

from harness_bridge.adapters import Turn
from harness_bridge.background import alive, identity, spawn
from harness_bridge.store import Store


def enqueue(s, worker, kind, body):
    s.sql(
        "insert into mailbox(worker,kind,body,at) values(?,?,?,?)",
        worker,
        kind,
        json.dumps(body),
        s.now(),
    )


class Commands:
    def __init__(self, s, worker):
        self.s = s
        self.worker = worker

    def put(self, value):
        enqueue(self.s, self.worker, "command", value)


def prepare(app, t, job, reconnect):
    """Run downloads in the receiver. Pass neither secrets nor prompts in argv."""
    s = Store(app.s.folder)
    try:
        text, files = ("", []) if reconnect else app.prepare(job)
        if not s.one("select 1 from jobs where id=? and state='running'", t.id):
            app.events.put((t.id, "end", {"status": "interrupted"}))
            return
        s.sql(
            "insert into workers values(?,null,?,?)",
            t.id,
            json.dumps(t.session),
            json.dumps([text, [str(p) for p in files]]),
        )
        proc = spawn("harness_bridge.worker", t.id, folder=s.folder)
        threading.Thread(target=proc.wait, daemon=True).start()
    except Exception as exc:
        s.sql("delete from workers where id=? and process is null", t.id)
        app.events.put((t.id, "error", {"reason": type(exc).__name__}))
    finally:
        s.db.close()


def launch(app, t, job, reconnect):
    t.commands = Commands(app.s, t.id)
    t.worker = t.id
    thread = threading.Thread(target=prepare, args=(app, t, dict(job), reconnect), daemon=True)
    t.preparing = thread
    thread.start()


def attach(app, worker, job, session):
    t = Turn(session, app.events)
    t.id = job["id"]
    t.sid = job["sid"]
    t.worker = worker
    t.commands = Commands(app.s, worker)
    t.stopped = job["state"] == "stopping"
    app.live[t.id] = t
    return t


def application_event(app, row):
    s = app.s
    worker = row["worker"]
    j, kind, data = json.loads(row["body"])
    job = app.job(j)
    offline = row["at"] < s.get("resume_since", 0) or bool(s.get("explicit_exit"))
    if kind == "next":
        if job and job["state"] == "accepted":
            s.sql("update jobs set state='running',turn=? where id=?", data["turn"], j)
            attach(app, worker, job, dict(app.session(job["sid"])))
            app.event(j, "started", data)
    elif kind == "finished":
        s.sql(
            """update jobs set state='queued' where state='transferring' and id in
                 (select job from transfers where worker=? and status='pending')""",
            worker,
        )
        s.sql("delete from transfers where worker=? and status='pending'", worker)
        s.sql("delete from workers where id=?", worker)
        s.sql("delete from mailbox where worker=? and kind='command'", worker)
        s.sql(
            """update jobs set state='unknown' where state='accepted' and
                 id in (select job from transfers where worker=?)""",
            worker,
        )
    elif job and job["state"] in ("running", "stopping"):
        if offline and kind == "session_reply":
            from harness_bridge.channels import result_id

            rid = result_id(job["h"], job["sid"], data["mid"])
            s.event("offline_result", job["sid"], key="published:" + rid, job=j)
        elif offline and kind in ("end", "error"):
            from harness_bridge import request_pins

            request_pins.retire(s, j)
            app.live.pop(j, None)
            status = data.get("status", "unknown")
            state = (
                "unknown"
                if kind == "error"
                else "done"
                if status in ("completed", "succeeded")
                else "stopped"
                if status == "interrupted"
                else "failed"
            )
            s.sql("update jobs set state=?,stage=?,body='{}' where id=?", state, status, j)
            s.sql(
                "update questions set state='expired' where job=? and state in ('waiting','parked')",
                j,
            )
            s.event("end", job["sid"], job=j, status=status, turn=job["turn"])
        elif not offline or kind in (
            "bound",
            "reserve",
            "started",
            "attempt",
            "closed",
            "goal_status",
            "ask",
        ):
            if kind == "bound" and j in app.live:
                app.live[j].sid = data["sid"]
                app.live[j].session["model"] = data["model"]
            if offline and kind == "ask":
                # Keep the outstanding question reachable on demand.
                from harness_bridge.store import uid

                s.sql(
                    "insert into questions values(?,?,?,?,'parked')",
                    uid(),
                    j,
                    job["sid"],
                    json.dumps([data["request"], {}]),
                )
            else:
                app.event(j, kind, data)
    s.sql("delete from mailbox where seq=?", row["seq"])


def drain(app):
    s = app.s
    for row in list(s.sql("select * from mailbox where kind='event' order by seq limit 256")):
        s.atomic(application_event, app, row)


def resume(app):
    s = app.s
    s.put("resume_since", s.now())
    s.put("explicit_exit", None)
    # Preserve active jobs across recovery. Other crash recovery rules still apply.
    for row in list(s.sql("select * from workers")):
        worker = row["id"]
        active = s.one(
            """select * from jobs where (id=? or id in
                 (select job from transfers where worker=?)) and state in ('running','stopping')""",
            worker,
            worker,
        )
        if active and (
            alive(json.loads(row["process"] or "null"))
            or s.one("select 1 from mailbox where worker=? and kind='event'", worker)
        ):
            attach(app, worker, active, json.loads(row["session"]))
            s.sql("update jobs set state='resuming' where id=?", active["id"])
            s.sql(
                "update questions set state='parked' where job=? and state='waiting'", active["id"]
            )
    s.sql("""update questions set state='expired' where state='parked' and job not in
             (select id from jobs where state='resuming')""")
    s.sql("""update outbox set state='cancelled' where state in ('ready','held','unknown') and
             json_extract(route,'$.question') in (select id from questions where state='parked')""")
    s.recover(app.owner)
    for t in app.live.values():
        s.sql("update jobs set state=? where id=?", "stopping" if t.stopped else "running", t.id)


def run(s, worker):
    row = s.one("select * from workers where id=? and process is null", worker)
    if not row:
        return
    if not s.sql(
        "update workers set process=?,prepared=null where id=? and process is null",
        json.dumps(identity()),
        worker,
    ).rowcount:
        return
    text, files = json.loads(row["prepared"])
    events = queue.Queue()
    t = Turn(json.loads(row["session"]), events)
    t.durable = True
    t.id = worker
    thread = threading.Thread(target=t.run, args=(text, [Path(p) for p in files]))
    thread.start()
    while thread.is_alive() or not events.empty():
        for msg in list(
            s.sql("select * from mailbox where worker=? and kind='command' order by seq", worker)
        ):
            op, arg = json.loads(msg["body"])
            s.sql("delete from mailbox where seq=?", msg["seq"])
            if op == "extend":
                t.session["until"] = arg
            elif op == "transfer":
                from harness_bridge.handoff import submit

                submit(s, t, arg)
            else:
                if op == "stop":
                    t.stopped = True
                t.commands.put((op, arg))
        try:
            j, kind, body = events.get(timeout=0.07)
        except queue.Empty:
            continue
        saved = body.pop("saved", None)
        if s.get("explicit_exit"):
            if kind in ("end", "session_reply", "progress"):
                body.pop("text", None)
        enqueue(s, worker, "event", [j, kind, body])
        if saved:
            saved.set()
    enqueue(s, worker, "event", [worker, "finished", {}])


if __name__ == "__main__":
    db = Store()
    try:
        run(db, sys.argv[1])
    finally:
        db.db.close()
