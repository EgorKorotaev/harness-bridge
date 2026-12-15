"""Refresh session metadata only. A transcript requires an explicit read."""

from harness_bridge.catalog import discover, refresh_metadata
from harness_bridge.store import Store
from harness_bridge.drivers import ADAPTERS


def sync(s, h):
    count = 0
    for item in discover(h):
        if item[1] != h:
            continue
        if s.atomic(refresh_metadata, s, item):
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
