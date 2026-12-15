"""Telegram-only cleanup of owner-confirmed, archived exchanges."""

from harness_bridge.i18n import fragment

from harness_bridge.store import uid
import json

PERMISSIONS = {
    "permission",
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
    "item/permissions/requestApproval",
}


def retire_card(s, owner, q):
    """Only acknowledged bot messages bound to this exact closed request."""
    for row in list(
        s.sql(
            """select r.mid from routes r join questions q on q.id=r.question
        and q.sid=r.sid and q.job=r.job where q.id=? and q.state='closed'
        and r.note is null and not exists(select 1 from notes where id=r.mid)
        and not exists(select 1 from outbox where method='deleteMessage'
        and state in ('ready','sending','sent','unknown') and json_extract(body,'$.message_id')=r.mid)""",
            q,
        )
    ):
        s.send("deleteMessage", dict(owner=owner), message_id=row["mid"])


def close_permissions(s, owner, job, ids=None):
    if s.get("owner", owner) != owner:
        return
    for row in list(
        s.sql(
            """select id,body from questions where job=?
                           and state in ('waiting','expired','answered')""",
            job,
        )
    ):
        req = json.loads(row["body"])[0]
        if req["method"] not in PERMISSIONS or (ids is not None and req["id"] not in ids):
            continue
        q = row["id"]
        s.sql("update questions set state='closed' where id=?", q)
        s.sql(
            """update outbox set state='cancelled' where state='ready' and method='sendMessage'
              and json_extract(route,'$.question')=? and json_extract(route,'$.job')=?""",
            q,
            job,
        )
        retire_card(s, owner, q)


def old_candidates(s, sid, owner):
    """Never infer IDs from gaps, content, missing sessions or failed network calls."""
    if s.get("owner") != owner or s.one(
        """select 1 from jobs where sid=? and state in
        ('running','stopping','queued','ready','preparing','replacement','unknown','steering','external')""",
        sid,
    ):
        return []
    return sorted(set(candidates(s, sid, owner, 0)))


def closed_cards(s, sid, owner):
    ids = set()
    for r in s.sql(
        """select r.mid,q.body from routes r
          join questions q on q.id=r.question and q.job=r.job and q.sid=r.sid
          join jobs j on j.id=r.job and j.sid=r.sid
          where r.sid=? and j.state in ('stopped','done','failed')
          and q.state in ('closed','expired','confirmed') and r.note is null
          and not exists(select 1 from notes where id=r.mid)
          and exists(select 1 from inbox where state='done'
               and json_extract(body,'$.message.message_id')=j.mid
               and json_extract(body,'$.message.chat.type')='private'
               and json_extract(body,'$.message.chat.id')=?
               and json_extract(body,'$.message.from.id')=?)
          and not exists(select 1 from outbox where method='deleteMessage'
               and state in ('ready','sending','sent','unknown') and json_extract(body,'$.message_id')=r.mid)
          """,
        sid,
        owner,
        owner,
    ):
        if json.loads(r["body"])[0]["method"] in PERMISSIONS:
            ids.add(r["mid"])
    return sorted(ids)


def past(app, op, h, page=0, sid=None, snapshot=None):
    s = app.s
    from harness_bridge.catalog import visible, safe

    selected = s.get("selected:" + h)
    if op == "past_list":
        keys = []
        for row in s.sql(
            """select s.sid,s.title,max(j.at) stamp from sessions s join jobs j on s.sid=j.sid
                    where s.h=? group by s.sid order by stamp desc""",
            h,
        ):
            key = row["sid"]
            if (
                key == selected
                or not visible(s, "", app.session(key)["path"])
                or s.get("private:" + key)
            ):
                continue
            ids = old_candidates(s, key, app.owner)
            if ids:
                keys.append(
                    (
                        f"{safe(row['title'])} · {key[-5:]} · {len(ids)}{fragment(app.s, ' сообщ.')}",
                        "past_preview",
                        h,
                        page,
                        key,
                    )
                )
        hint = ""
        last = s.get("past_cleanup:" + h)
        if last and last["owner"] == app.owner:
            row = s.one(
                """select count(*),sum(state='sent') from outbox
                   where method='deleteMessage' and json_extract(route,'$.batch')=?""",
                last["batch"],
            )
            hint = f"{fragment(app.s, 'Последняя очистка · Telegram подтвердил ')}{row[1] or 0}{fragment(app.s, ' из ')}{row[0]}"
        return app.page(
            fragment(app.s, "Прошлые сессии · ") + h,
            keys,
            page,
            "past_list",
            [h, page],
            1,
            None,
            hint=hint,
        )
    ses = app.session(sid)
    if (
        not ses
        or ses["h"] != h
        or selected == sid
        or s.get("private:" + sid)
        or not visible(s, "", ses["path"])
    ):
        return app.say("Выбор изменился. Открой /clear заново.", menu=True)
    ids = old_candidates(s, sid, app.owner)
    back = [("Назад", "past_list", h, page)]
    if not ids or (op == "past_confirm" and ids != snapshot):
        return app.say("Список изменился. Проверь заново.", back, menu=True)
    if op == "past_preview":
        return app.say(
            f"{h} · {ses['title']} · {sid[-5:]}{fragment(app.s, '\nУдалить из Telegram ')}{len(ids)}{fragment(app.s, ' сообщений? Включены запросы, ответы и закрытые карточки доступа. Локальная история и заметки останутся.')}",
            [("Удалить", "past_confirm", h, page, sid, ids), *back, ("Отмена", "close")],
            menu=True,
            ttl=180,
        )
    if op == "past_confirm":
        enqueue(s, sid, app.owner, ids)
        s.put("past_cleanup:" + h, dict(owner=app.owner, batch=s.get("cleanup_batch:" + sid)))
        return app.say(
            f"{fragment(app.s, 'В очереди на удаление · ')}{len(ids)}{fragment(app.s, '. Выбранный диалог сохранён.')}",
            [("К списку", "past_list", h, page), ("Закрыть", "close")],
            menu=True,
        )


def linked_inputs(s, sid, inputs, parents):
    """Fold accepted steering and stalled Reply chains into their original turn."""
    roots = {}
    linked = {}
    failed = {
        r[0]
        for r in s.sql(
            """select json_extract(metrics,'$.job') from events
        where sid=? and kind='end' and json_extract(metrics,'$.status') not in ('completed','succeeded')""",
            sid,
        )
    }
    stopped = {
        r[0]
        for r in s.sql("""select json_extract(body,'$.message_id') from outbox
        where method='setMessageReaction' and json_extract(body,'$.reaction[0].emoji')='🤯'""")
    }
    for row in s.sql(
        """select id,mid,state,turn from jobs where sid=? and mid is not null
        and not exists(select 1 from notes where notes.id=jobs.mid) order by rowid""",
        sid,
    ):
        mid = row["mid"]
        if mid not in inputs:
            continue
        if row["state"] in ("done", "interrupted", "stopped", "failed"):
            roots[mid] = row["id"]
            continue
        if row["state"] == "steered":
            root = row["turn"]
        elif row["state"] in ("held", "cancelled") and mid in stopped:
            root = roots.get(parents.get(mid))
            if root not in failed:
                continue
        else:
            continue
        roots[mid] = root
        linked.setdefault(root, []).append(mid)
    return linked


def exchanges(s, sid, owner):
    """Newest first. Never infer message IDs from a range or from quoted text."""
    rows = s.sql(
        """select j.id,j.mid,j.at from jobs j
           join kv k on k.k='result:'||j.id
           where j.sid=? and j.state in ('done','interrupted','stopped','failed') and j.mid is not null
           and not exists(select 1 from notes n where n.id=j.mid)
           order by j.rowid desc""",
        sid,
    )
    removed = {
        x[0]
        for x in s.sql(
            """select json_extract(body,'$.message_id') from outbox
           where method='deleteMessage' and state in ('ready','sending','sent','unknown')"""
        )
    }
    inputs = {}
    parents = {}
    albums = {}
    for msg in s.sql(
        """select json_extract(body,'$.message.message_id') mid,
                  json_extract(body,'$.message.reply_to_message.message_id') parent,
                  json_extract(body,'$.message.media_group_id') album,state
           from inbox where state in ('done','album')
           and json_extract(body,'$.message.from.id')=?
           and json_extract(body,'$.message.chat.id')=?
           and json_extract(body,'$.message.chat.type')='private'""",
        owner,
        owner,
    ):
        if msg["state"] == "done":
            inputs[msg["mid"]] = msg["album"]
            parents[msg["mid"]] = msg["parent"]
        elif msg["album"]:
            albums.setdefault(msg["album"], []).append(msg["mid"])
    linked = linked_inputs(s, sid, inputs, parents)
    pending = {
        x[0]
        for x in s.sql(
            """select json_extract(route,'$.job') from outbox
           where state in ('ready','sending','unknown') and method in ('sendMessage','sendVoice')
           and json_extract(route,'$.question') is null
           and json_extract(route,'$.sid')=?""",
            sid,
        )
    }
    groups = []
    for job in rows:
        if job["mid"] not in inputs or job["id"] in pending:
            continue
        parts = [
            x[0]
            for x in s.sql(
                """select mid from routes where job=? and sid=?
               and note is null and question is null""",
                job["id"],
                sid,
            )
        ]
        if not parts:
            continue
        for mid in [*linked.get(job["id"], []), job["mid"]]:
            parts.extend(albums.get(inputs[mid], []))
            parts.append(mid)
        remaining = [mid for mid in parts if mid not in removed]
        if remaining:
            groups.append((max(parts), remaining))
    if owner == s.get("owner"):
        batches = {}
        for (mid,) in s.sql(
            """select r.mid from routes r join kv k on k.k='cover:'||r.mid
            where r.sid=? and json_extract(k.v,'$')=? and r.note is null and r.question is null
            and not exists(select 1 from notes where id=r.mid)""",
            sid,
            sid,
        ):
            if mid not in removed:
                batches.setdefault(s.get("cover_batch:" + str(mid), mid), []).append(mid)
        for batch, ids in batches.items():
            if not s.one(
                """select 1 from outbox where json_extract(route,'$.series')=? and state in ('ready','held','unknown','sending')""",
                batch,
            ):
                groups.append((max(ids), ids))
    for _, group in sorted(groups, reverse=True):
        yield group


def candidates(s, sid, owner, keep):
    ids = [mid for i, group in enumerate(exchanges(s, sid, owner)) if i >= keep for mid in group]
    if not keep and s.get("owner") == owner:
        ids.extend(closed_cards(s, sid, owner))
    return ids


def enqueue(s, sid, owner, ids, automatic=False):
    if not ids:
        return
    batch = uid()
    s.put("cleanup_batch:" + sid, batch)
    for mid in ids:
        s.send(
            "deleteMessage",
            {"owner": owner, "batch": batch, "sid": sid, "automatic": automatic, "retire": True},
            message_id=mid,
        )


def close_ids(s, sid, owner):
    """Only confirmed routes and owner inputs for this session. Keep unresolved jobs."""
    if not sid or not owner or owner != s.get("owner"):
        return []
    ids = set()
    questions = set()
    for r in s.sql(
        """select r.mid,r.question from routes r
        left join jobs j on j.id=r.job and j.sid=r.sid
        left join questions q on q.id=r.question and q.job=r.job and q.sid=r.sid
        where r.sid=? and r.note is null and (
          (r.job is null and r.question is null and exists
           (select 1 from kv where k in ('cover:'||r.mid,'document:'||r.mid) and json_extract(v,'$')=r.sid))
          or (j.state in ('done','stopped','failed','cancelled')
              and (r.question is null or q.state in ('closed','expired','confirmed','answered')))
        )""",
        sid,
    ):
        ids.add(r["mid"])
        if r["question"]:
            questions.add(r["mid"])
    parents = ids.copy()
    inputs = {
        r[0]
        for r in s.sql(
            """select mid from jobs where sid=? and mid is not null
           and state in ('done','stopped','failed','cancelled','steered')""",
            sid,
        )
    }
    albums = {}
    accepted = set()
    for r in s.sql(
        """select state,json_extract(body,'$.message.message_id') mid,
           json_extract(body,'$.message.reply_to_message.message_id') parent,
           json_extract(body,'$.message.media_group_id') album,
           json_extract(body,'$.message.text') text,
           json_extract(body,'$.message.external_reply') external
           from inbox where state in ('done','album')
           and json_extract(body,'$.message.from.id')=?
           and json_extract(body,'$.message.chat.id')=?
           and json_extract(body,'$.message.chat.type')='private'""",
        owner,
        owner,
    ):
        mid, album = r["mid"], r["album"]
        if r["state"] == "album" and album:
            albums.setdefault(album, []).append(mid)
        elif mid in inputs:
            ids.add(mid)
            if album:
                accepted.add(album)
        elif r["parent"] in parents and not r["external"]:
            text = (r["text"] or "").strip()
            # Commands rejected before dispatch and direct answers have no jobs.
            cmd = (
                text.split(maxsplit=1)[0]
                .lower()
                .removesuffix(("@" + s.get("bot_username", "").lower()))
                if text
                else ""
            )
            linked = (r["parent"] in questions and not text.startswith("/")) or (
                cmd in ("/goal", "/review", "/compact", "/plan", "/fork")
                or text in ("/chats", "/more", "/actions", "/settings")
            )
            if linked and not s.one("select 1 from jobs where mid=?", mid):
                ids.add(mid)
    for album in accepted:
        ids.update(albums.get(album, []))
    ids.difference_update(r[0] for r in s.sql("select id from notes"))
    ids.difference_update(
        r[0]
        for r in s.sql(
            """select json_extract(body,'$.message_id') from outbox
           where method='deleteMessage' and state in ('ready','sending','sent','unknown')"""
        )
    )
    return sorted(ids)


def clear_closed(s, sid, owner):
    if owner != s.get("owner") or not s.get("ended:" + sid):
        return
    # A receipt can arrive after close, even after the session is reconnected.
    s.put("closed_outbox:" + sid, s.one("select coalesce(max(id),0) from outbox")[0])
    enqueue(s, sid, owner, close_ids(s, sid, owner))


def apply_auto(s, sid):
    owner = s.get("auto_clean:" + sid)
    if owner is None:
        owner = s.get("global_clean")
    if owner and owner == s.get("owner"):
        enqueue(s, sid, owner, candidates(s, sid, owner, 2), True)
    else:
        s.sql(
            """update outbox set state='cancelled' where state='ready' and method='deleteMessage'
        and json_extract(route,'$.automatic')=1 and json_extract(route,'$.sid')=?""",
            sid,
        )


def after_delivery(s, route):
    apply_auto(s, route["sid"])


def menu(app, op, sid, mode=None, snapshot=None):
    s = app.s
    ses = app.session(sid)
    if not ses or s.get("selected:" + ses["h"]) != sid:
        return app.say("Выбор сессии изменился. Открой /clear заново.", menu=True)
    name = f"{ses['h']} · {ses['title']}"
    setting = "auto_clean:" + sid
    if op == "clean_off":
        s.put(setting, None)
        s.sql(
            """update outbox set state='cancelled' where state='ready' and method='deleteMessage'
                 and json_extract(route,'$.automatic')=1 and json_extract(route,'$.sid')=?""",
            sid,
        )
        return app.finish_menu("Автоочистка выключена")
    if op in ("cleanup", "clean_off"):
        auto = s.get(setting) == app.owner
        text = name + fragment(
            app.s,
            "\nТолько в Telegram. Один обмен — твой запрос и все части ответа, включая голос.",
        )
        text += fragment(app.s, "\nАвтоочистка ") + fragment(s, "включена" if auto else "выключена")
        batch = s.get("cleanup_batch:" + sid)
        if batch:
            result = s.one(
                """select count(*),sum(state='sent') from outbox
                           where json_extract(route,'$.batch')=?""",
                batch,
            )
            text += f"{fragment(app.s, '\nПоследняя очистка · Telegram подтвердил ')}{result[1] or 0}{fragment(app.s, ' из ')}{result[0]}"
        keys = [
            ("Оставить два последних", "clean_preview", sid, "two"),
            ("Удалить все завершённые", "clean_preview", sid, "all"),
            ("Выключить автоочистку", "clean_off", sid)
            if auto
            else ("Авто · оставлять 2 обмена", "clean_preview", sid, "auto"),
            ("Закрыть", "close"),
        ]
        return app.say(text, keys, menu=True)
    if mode not in ("all", "two", "auto"):
        return app.say("Неизвестный режим.", menu=True)
    ids = candidates(s, sid, app.owner, 0 if mode == "all" else 2)
    if op == "clean_preview":
        text = (
            name
            + f"{fragment(app.s, '\nК удалению сейчас · ')}{len(ids)}{fragment(app.s, ' сообщений. Включены твои запросы и связанные ответы.')}"
        )
        if mode == "auto":
            text += "\nЗатем после каждого ответа будут оставаться два последних обмена."
        text += "\nАрхив на ПК и заметки останутся. Telegram может отказать для старых сообщений."
        keys = [("Назад", "cleanup", sid)]
        if ids or mode == "auto":
            label = (
                "Включить и удалить"
                if mode == "auto" and ids
                else "Включить"
                if mode == "auto"
                else "Удалить"
            )
            keys.insert(0, (label, "clean_confirm", sid, mode, ids))
        return app.say(text, keys, menu=True, ttl=180)
    if snapshot != ids:
        return app.say(
            "История изменилась. Проверь количество заново.",
            [("К очистке", "cleanup", sid)],
            menu=True,
        )
    if mode == "auto":
        s.put(setting, app.owner)
    enqueue(s, sid, app.owner, ids)
    text = "Автоочистка включена. " if mode == "auto" else ""
    return app.say(
        text
        + f"{fragment(app.s, 'В очереди на удаление · ')}{len(ids)}{fragment(app.s, '. Результат в /clear.')}",
        menu=True,
    )
