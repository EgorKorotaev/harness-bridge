"""Transfer waiting inputs directly to the live client's queue before disconnect."""

import json
from pathlib import Path
import time

from harness_bridge.clients import oc, Offline
from harness_bridge.catalog import project, visible
from harness_bridge.store import uid
from harness_bridge.work_queue import waiting


def prepare_batch(app, t):
    s = app.s
    sid = t.sid
    if s.get("pause") or s.get("paused_queue:" + sid):
        return []
    ses = app.session(sid)
    if not ses or not visible(s, sid, ses["path"]):
        return []
    batch = []
    for row in waiting(s, sid):
        job = row["id"]
        body = json.loads(row["body"])
        if (
            row["turn"] == "local"
            or body.get("goal")
            or body.get("native")
            or ses["mode"] != t.session["mode"]
            or t.session.get("goal")
            or ses["model"] != t.session["model"]
            or t.stopped
        ):
            break
        try:
            text, files = app.prepare(row)
            batch.append([job, text, [str(p) for p in files]])
        except Exception as exc:
            s.event("handoff_file_failed", sid, job=job, error=type(exc).__name__)
            break
    return batch


def reserve(s, t, batch):
    for job, _, _ in batch:
        if not s.sql(
            "update jobs set state='transferring' where id=? and state='queued' and sid=?",
            job,
            t.sid,
        ).rowcount:
            raise RuntimeError("queue changed")
        s.sql("delete from transfers where job=? and status='held'", job)
        s.sql("insert into transfers values(?,?,'pending',null)", job, t.worker)
    t.commands.put(("transfer", batch))


def freeze(app):
    """Stop dispatch and transfer each session independently, including a racing completion."""
    s = app.s
    from harness_bridge.worker import drain

    s.put("explicit_exit", s.now())
    s.silent = True
    targets = {t.sid for t in app.live.values() if waiting(s, t.sid)}
    targets.update(row[0] for row in s.sql("select distinct sid from jobs where state='ready'"))
    deadline = time.monotonic() + 35
    try:
        while time.monotonic() < deadline:
            drain(app)
            pending = False
            for t in list(app.live.values()):
                if getattr(t, "preparing", None) and t.preparing.is_alive():
                    pending = True
                    continue
                if s.get("paused_queue:" + t.sid) or s.get("pause"):
                    continue
                if not waiting(s, t.sid) or not hasattr(t, "worker"):
                    continue
                if not app.job(t.id)["turn"]:
                    pending = True
                    continue
                if s.one(
                    "select 1 from transfers where worker=? and status in ('unknown','sending','pending')",
                    t.worker,
                ):
                    continue
                batch = prepare_batch(app, t)
                if batch:
                    s.atomic(reserve, s, t, batch)
                    pending = True
            for sid in targets:
                if app.active(sid) and app.active(sid)["state"] != "ready":
                    continue
                if s.get("pause") or s.get("paused_queue:" + sid):
                    continue
                if s.one(
                    "select 1 from jobs where sid=? and state in ('accepted','transferring','unknown')",
                    sid,
                ):
                    continue
                row = s.one(
                    """select * from jobs where sid=? and state in ('queued','ready')
                             order by rowid limit 1""",
                    sid,
                )
                if not row or row["turn"] == "local":
                    continue
                last = s.one(
                    """select state from jobs where sid=? and state not in ('queued','ready')
                                 order by rowid desc limit 1""",
                    sid,
                )
                if row["state"] == "queued" and (not last or last["state"] != "done"):
                    continue
                app.launch(row)
                pending = True
            if not pending and not s.one(
                "select 1 from transfers where status in ('pending','sending')"
            ):
                break
            time.sleep(0.06)
        drain(app)
        s.atomic(seal, s)
    finally:
        s.silent = False


def seal(s):
    # No worker may claim a pending item after this transaction.
    s.sql("update transfers set status='held' where status='pending'")
    s.sql("update transfers set status='unknown' where status='sending'")
    s.sql("""update jobs set state=coalesce((select status from transfers where job=jobs.id),'held')
             where state='transferring'""")
    s.sql("""update jobs set state='held' where state in ('queued','ready')
          and not exists(select 1 from kv where k='paused_queue:'||jobs.sid and v='true')""")
    s.put(
        "remaining",
        [
            list(r)
            for r in s.sql("""select h,sid,state,count(*) from jobs
          where state in ('running','stopping','accepted','held','unknown','queued')
          group by h,sid,state""")
        ],
    )


def submit(s, t, batch):
    """Client-side receipt per item. One lost acknowledgement fences that session."""
    with t.transfer_lock:
        for index, (job, text, files) in enumerate(batch):
            key = "msg_" + uid()
            if t.finished:
                return
            if t.stopped or not t.turn:
                break
            if t.session["until"] and t.session["until"] <= s.now():
                break
            if not s.sql(
                "update transfers set status='sending',receipt=? where job=? and status='pending'",
                key,
                job,
            ).rowcount:
                break
            s.put("submission:" + job, key)
            try:
                paths = [Path(p) for p in files]
                project(t.session["path"])
                if t.session["h"] == "codex":
                    accepted = t.client.call(
                        "thread/queue/add",
                        threadId=t.sid,
                        clientUserMessageId=key,
                        input=t.inputs(text, paths),
                    )["queuedSubmission"]
                    receipt = accepted["id"]
                elif t.session["h"] == "opencode":
                    t.verify_session()
                    answer = oc(
                        "session/" + t.sid + "/prompt",
                        dict(
                            id=key,
                            text=text,
                            delivery="queue",
                            files=[dict(uri=p.as_uri()) for p in paths],
                        ),
                    )
                    receipt = answer["data"]["id"]
                    if receipt != key:
                        raise Offline("ID")
                else:
                    raise Offline("Unsupported queue")
                if not receipt:
                    raise Offline("Missing receipt")
            except Exception:
                s.sql("update transfers set status='unknown' where job=?", job)
                s.sql("update jobs set state='unknown',turn=? where id=?", key, job)
                break

            def ack():
                s.sql("update transfers set status='accepted',receipt=? where job=?", receipt, job)
                s.sql("update jobs set state='accepted',turn=? where id=?", receipt, job)
                s.put("input:" + t.sid + ":" + receipt, job)

            s.atomic(ack)
            t.followups.append((job, receipt))
        for job, _, _ in batch:
            s.sql("update transfers set status='held' where job=? and status='pending'", job)


def advance(t, result):
    """Retain the original client and permissions across native submissions."""
    with t.transfer_lock:
        if not t.followups:
            t.finished = True
            return False
        t.emit("end", **result, metrics=t.metrics)
        t.id, receipt = t.followups.popleft()
        t.started = time.monotonic()
        t.metrics = {}
        t.turn = receipt if t.session["h"] == "opencode" else None
        t.emit("next", turn=receipt)
        return True
