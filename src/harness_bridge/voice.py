from harness_bridge.i18n import fragment
import json, re
from harness_bridge.media import Media
from harness_bridge.output import header, pages
from harness_bridge.store import uid

VOICES = ("aidar", "baya", "kseniya", "xenia", "eugene")
MODES = {"text": "Текст", "voice": "Голос", "both": "Текст и голос", "mirror": "Отражение"}


from harness_bridge.voice_install import synth as synth


def without_speech(text):
    return re.sub(r"<voice>.*?(?:</voice>|$)", "", text, flags=re.S).strip()


def spoken(text):
    text = re.sub(
        r"(?s)"
        + chr(96)
        + r"{3}.*?"
        + chr(96)
        + r"{3}|"
        + chr(96)
        + r"[^"
        + chr(96)
        + r"]*"
        + chr(96),
        "",
        text,
    )
    text = re.sub(r"https?://\S+", "", text)
    return " ".join(
        line.strip("# *->")
        for line in text.splitlines()
        if "|" not in line
        and len(line) < 1200
        and not re.search(r"(?i)^(ps |curl |git |python |error |traceback|[A-Z]:\\)", line)
    )[:2200]


def attachments_text(text):
    """Keep copyable results, without repeating prose merely containing inline markup."""
    items = []
    seen = set()
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        fence = re.match(r"^\s*(`{3,}|~{3,})", line)
        if fence:
            marker = fence[1]
            start = i
            i += 1
            while i < len(lines) and not re.fullmatch(
                re.escape(marker[0]) + "{%d,}" % len(marker), lines[i].strip()
            ):
                i += 1
            items.append("\n".join(lines[start : i + 1]))
        elif (
            "|" in line
            and i + 1 < len(lines)
            and "|" in lines[i + 1]
            and re.fullmatch(r"[ |:\t-]+", lines[i + 1])
            and "---" in lines[i + 1]
        ):
            start = i
            i += 2
            while i < len(lines) and "|" in lines[i]:
                i += 1
            items.append("\n".join(lines[start:i]))
            continue
        elif re.fullmatch(r"`[^`\n]+ [^`\n]+`", line.strip()):
            items.append(line.strip())
        else:
            for url in re.findall(r"https?://[^\s<>`\]]+", line):
                url = url.rstrip(".,;:!?")
                while url.endswith(")") and url.count(")") > url.count("("):
                    url = url[:-1]
                if url not in seen:
                    items.append(f"<{url}>")
                    seen.add(url)
        i += 1
    return "\n\n".join(items)


class Voice(Media):
    def mode(self, sid, body):
        s = self.s
        t = body.get("text", "").lower()
        mode = s.get("voice:" + sid) or s.get("voice", "both")
        if "только текст" in t:
            mode = "text"
        elif "голосом" in t or "озвучь" in t or "только голос" in t:
            mode = "voice"
        elif "текст и голос" in t:
            mode = "both"
        if mode == "mirror":
            mode = "voice" if any(f["kind"] == "voice" for f in body.get("files", [])) else "text"
        return mode

    def prepare(self, job):
        text, files = super().prepare(job)
        if text and job["id"] in self.live and self.live[job["id"]].session.get("speech"):
            text += "\nДля Telegram после полного ответа добавь отдельной строкой <voice>разговорный пересказ по-русски на 30–90 секунд без команд, логов и разметки</voice>. Не отправляй и не воспроизводи звук сам."
        return text, files

    def deliver(self, job, text, metrics, success):
        job = dict(job)
        rid = job.setdefault("rid", job["id"])
        job["series"] = uid()
        if rid != job["id"] and self.s.get("result:" + rid):
            return
        s = self.s
        sid = job["sid"]
        from harness_bridge.dialog_state import badge

        metrics = dict(metrics, badge=badge(s, sid, True))
        from harness_bridge.i18n import current

        metrics["lang"] = current(s)
        metrics.setdefault("model", self.session(sid)["model"])
        body = json.loads(job["body"])
        mode = self.mode(sid, body) if success else "text"
        script = re.search(r"<voice>(.*?)</voice>", text, re.S)
        text = without_speech(text)
        speech = spoken(script.group(1) if script else text)
        key = "result:" + rid
        s.put(key, True)
        if rid != job["id"]:
            s.put("parent:" + rid, job["id"])
            if not s.get("result:" + job["id"]):
                s.put("result:" + job["id"], True)
        if job.get("rich_format"):
            # One owner-requested post, without the regular session header or voice caption.
            route = self.result_route(job)
            route.update(page_index=0, total=1)
            s.send("sendMessage", route, rich_message={job["rich_format"]: text})
            return
        if job.get("compact") or job.get("snapshot"):
            mode = "text"
        if mode == "voice" and speech:
            self.send_voice(job, speech, metrics, text)
            extra = attachments_text(text)
            if extra:
                self.send_text(job, extra, metrics, False, artifact=True)
            return
        self.send_text(
            job,
            text,
            metrics,
            mode == "text" and bool(speech) and success,
            narration=speech if mode == "both" else None,
        )

    def result_route(self, job):
        job = dict(job)
        route = dict(
            sid=job["sid"],
            job=job["id"],
            result=True,
            owner=self.owner,
            rid=job.get("rid", job["id"]),
        )
        for key in (
            "series",
            "channel_epoch",
            "backfill",
            "compact",
            "initiative",
            "source_at",
            "snapshot",
        ):
            if key in job:
                route[key] = job[key]
        return route

    def send_text(self, job, text, metrics, button, artifact=False, narration=None):
        job = dict(job)
        ses = self.session(job["sid"])
        prefix = header(ses, metrics)
        if job.get("compact"):
            prefix += "\nИсточник не определён"
        parts = pages(
            text, prefix, voice=bool(narration), compact=job.get("compact") or job.get("snapshot")
        )
        for i, part in enumerate(parts):
            route = self.result_route(job)
            if artifact:
                route["artifact"] = True
            body = dict(
                text=part,
                parse_mode="HTML",
                reply_parameters=dict(message_id=job["mid"], allow_sending_without_reply=True),
            )
            route.update(page_index=i, total=len(parts))
            if job.get("compact") and i == len(parts) - 1:
                from harness_bridge.channels import choice_markup

                body["reply_markup"] = choice_markup(self.s, self.owner, job["sid"], route)

            if not i and not job.get("compact") and not job.get("snapshot"):
                from harness_bridge.artifacts import attach

                attach(self, route, body, ses, text)
            if not i and narration:
                body.update(
                    _speech=narration,
                    _speaker=self.s.get(
                        "speaker:" + job["h"], "aidar" if job["h"] == "codex" else "baya"
                    ),
                    _fallback=True,
                )
                body["caption"] = body.pop("text")
                route["combined"] = True
                self.s.send("sendVoice", route, **body)
            else:
                self.s.send("sendMessage", route, **body)

    def send_voice(self, job, speech, metrics, fallback):
        sid = job["sid"]
        route = self.result_route(job)
        from harness_bridge.artifacts import attach

        attachments = {}
        attach(self, route, attachments, self.session(sid), fallback)
        speaker = self.s.get("speaker:" + job["h"], "aidar" if job["h"] == "codex" else "baya")
        self.s.send(
            "sendVoice",
            route,
            _speech=speech,
            _speaker=speaker,
            _fallback=True,
            _text=fallback,
            _metrics=metrics,
            **attachments,
            caption=header(self.session(sid), metrics),
            parse_mode="HTML",
            reply_parameters=dict(message_id=job["mid"], allow_sending_without_reply=True),
        )

    def missed_results(self):
        return self.s.sql(
            """select o.id,o.method,j.id as job,s.title,o.route,o.state from outbox o
            left join jobs j on j.id=json_extract(o.route,'$.job') and j.sid=json_extract(o.route,'$.sid')
            join sessions s on s.sid=json_extract(o.route,'$.sid')
            where o.state in ('unknown','failed') and o.method in ('sendMessage','sendVoice','sendDocument')
            and json_extract(o.route,'$.owner')=? and json_extract(o.route,'$.result')=1
            and (o.method='sendDocument' or json_extract(o.route,'$.cover') is not null or exists (select 1 from kv where k='result:'||j.id))
            order by o.id desc limit 10""",
            self.owner,
        )

    def delivery_alerts(self):
        for item in list(self.missed_results()):
            i = item["id"]
            from harness_bridge.catalog import visible, safe

            sid = json.loads(item["route"])["sid"]
            if not visible(self.s, sid, self.session(sid)["path"]):
                continue
            if self.s.get("alert:" + str(i)) or not json.loads(item["route"]).get("series"):
                continue
            label = "Доставка не подтверждена" if item["state"] == "unknown" else "Ошибка отправки"
            self.say(
                fragment(self.s, "📨 Требуется решение\n")
                + label
                + " · "
                + safe(item["title"])
                + fragment(self.s, "\nПовтор может создать копию."),
                [("Повторить", "repeat_result", i), ("Уже получил", "received", i)],
                route=dict(owner=self.owner, alert=i, ui="delivery:" + str(i)),
                ttl=86400,
            )
            self.s.put("alert:" + str(i), True)

    def repeat_result(self, ident, received=False):
        item = next((x for x in self.missed_results() if x["id"] == ident), None)
        if not item:
            return self.say("Эта выдача уже обработана. Проверь /status.")
        route = json.loads(item["route"])
        s = self.s
        series = route.get("series")
        from harness_bridge.channels import valid

        from harness_bridge.catalog import visible

        if not visible(s, route["sid"], self.session(route["sid"])["path"]):
            return self.say("Диалог недоступен.")
        if not received and not valid(s, route, self.owner):
            return self.say("Канал изменился. Повтор недоступен.")
        if received:
            s.sql("update outbox set state='acknowledged' where id=?", ident)
            from harness_bridge.dialog_state import delivered

            delivered(s, route)
            if series:
                s.sql(
                    "update outbox set state='ready' where state='held' and json_extract(route,'$.series')=?",
                    series,
                )
        elif item["method"] == "sendVoice" and not route.get("combined"):
            job = self.job(item["job"])
            payload = json.loads(s.one("select body from outbox where id=?", ident)[0])
            text, metrics = payload["_text"], payload["_metrics"]
            s.sql(
                "update outbox set state='cancelled' where id=? or (state='held' and json_extract(route,'$.series')=?)",
                ident,
                series,
            )
            retry = dict(job, rid=route.get("rid", job["id"]), series=uid())
            for key in ("channel_epoch", "backfill", "compact", "initiative"):
                if key in route:
                    retry[key] = route[key]
            self.send_text(retry, text, metrics, False)
        else:
            s.sql("update outbox set state='ready' where id=?", ident)
        s.put("alert:" + str(ident), None)
        from harness_bridge.cards import close

        close(s, "delivery:" + str(ident))
        if self.edit:
            self.toast = "Принято"
            self.edit = None

    def more(self, op, *a):
        if op in ("repeat_result", "received"):
            return self.repeat_result(a[0], op == "received")
        if op == "speakers":
            return self.say(
                fragment(self.s, "Диктор · ") + a[0],
                [(v, "voice", "speaker:" + a[0], v) for v in VOICES] + [("Закрыть", "close")],
                menu=True,
            )
        if op == "voice":
            key, value = a
            self.s.put(key, value)
            return self.finish_menu("Настройки голоса сохранены")
        return super().more(op, *a)

    def command(self, cmd, rest, mid):
        if cmd != "/voice":
            return super().command(cmd, rest, mid)
        s = self.s
        sid = s.get("selected:" + rest)
        key = "voice:" + sid if sid else "voice"
        modes = [(v, "voice", key, k) for k, v in MODES.items()]
        buttons = [modes[:2], modes[2:]]
        if sid:
            buttons += [
                ("Вернуть общую", "voice", key, None),
                (
                    "Вернуть в прогулку" if s.get("except:" + sid) else "Исключить из прогулки",
                    "voice",
                    "except:" + sid,
                    not s.get("except:" + sid),
                ),
            ]
        if rest in ("codex", "opencode"):
            buttons.append(("Диктор", "speakers", rest))
        else:
            buttons.append(
                [("Голос Codex", "speakers", "codex"), ("Голос OpenCode", "speakers", "opencode")]
            )
        buttons += (
            [("Завершить прогулку", "voice", "walk", 0)]
            if s.get("walk", 0) > s.now()
            else [("Прогулка · час", "voice", "walk", s.now() + 3600)]
        )
        self.say(
            (self.session(sid)["title"] if sid else "Все")
            + " · "
            + MODES[s.get(key) or s.get("voice", "both")]
            + fragment(self.s, "\n/voice codex или /voice opencode для текущей сессии"),
            buttons + [("Закрыть", "close")],
            mid,
        )
