"""Refresh session metadata only. A transcript requires an explicit read."""

from catalog import discover, register, visible
from store import Store
from drivers import ADAPTERS


def sync(s, h):
    count = 0
    for item in discover(h):
        sid, _, path, model, _, stamp = item
        if not visible(s, sid, path):
            continue

        def save():
            local = register(s, item)
            if not s.get("override:" + local) and not s.one(
                "select 1 from jobs where sid=? and state in ('running','stopping')", local
            ):
                s.sql(
                    "update sessions set last=?, model=? where sid=? and path=? and last<?",
                    stamp,
                    model,
                    local,
                    path,
                    stamp,
                )

        s.atomic(save)
        count += 1
    return count


def monitor(stop):
    import threading

    s = Store()
    running = {}
    try:
        while not stop.is_set():
            if not s.get("pause"):
                for h, adapter in ADAPTERS.items():
                    if (
                        adapter.installed()
                        and not stop.is_set()
                        and not (h in running and running[h].is_alive())
                    ):
                        running[h] = threading.Thread(target=probe, args=(h,), daemon=True)
                        running[h].start()
            stop.wait(180)
    finally:
        s.db.close()


def probe(h):
    s = Store()
    try:
        models = list(ADAPTERS[h].models())
        s.put(
            "client_status:" + h,
            dict(state="ready" if models else "no models", count=len(models), at=s.now()),
        )
        if models:
            s.put("default_model:" + h, models[0][0])
        sync(s, h)
    except Exception as exc:
        s.put("client_status:" + h, dict(state="unavailable", count=0, at=s.now()))
        s.event("metadata_unavailable", source=h, error=type(exc).__name__)
    finally:
        s.db.close()
