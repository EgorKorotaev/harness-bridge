import queue
import time
import threading
from collections import deque
from harness_bridge.handoff import advance
from pathlib import Path
from harness_bridge.system_paths import codex_available as available
from harness_bridge import native_actions as native
from harness_bridge.clients import Codex as Codex, oc, Offline
from harness_bridge.catalog import project, model_ref, describe
from harness_bridge.store import uid
from harness_bridge.oc_history import History, pending


class Turn:
    def __init__(self, session, events):
        self.session = dict(session)
        self.sid = session["sid"]
        self.is_draft = self.session.get("is_draft", self.sid.startswith("new-"))
        self.events = events
        self.commands = queue.Queue()
        self.id = uid()
        self.turn = None
        self.started = time.monotonic()
        self.metrics = {}
        self.stopped = False
        self.transfer_lock = threading.Lock()
        self.followups = deque()
        self.finished = False

    def emit(self, kind, **data):
        self.events.put((self.id, kind, data))

    def run(self, text, files=()):
        try:
            project(self.session["path"])
            from harness_bridge import drivers

            adapter = drivers.get(self.session["h"])
            self.sid = self.session.get("remote_id", self.sid)
            if files and "files" not in adapter.capabilities:
                raise Offline("Клиент не поддерживает вложения.")
            result = adapter.run(self, text, files)
            if result is None:
                return
            self.metrics["duration"] = round(time.monotonic() - self.started, 2)
            self.emit("end", **result, metrics=self.metrics)
        except Exception as e:
            if getattr(self, "observing", False) and "window" not in self.metrics:
                self.sample_window("session/" + self.sid + "/")
            reason = str(e) if isinstance(e, Offline) else type(e).__name__
            self.emit(
                "error",
                reason=reason,
                uncertain=bool(self.turn and self.session["h"] == "opencode"),
                codex_turn=self.turn if self.session["h"] == "codex" else None,
            )

    def inputs(self, text, files):
        media = []
        for p in files:
            if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
                media.append(dict(type="localImage", path=str(p)))
            if p.suffix.lower() in (".ogg", ".opus", ".mp3", ".wav", ".m4a"):
                media.append(dict(type="localAudio", path=str(p)))
        return [dict(type="text", text=text)] + media

    def codex(self, c, text, files):
        session = self.session
        mode = session["mode"]
        name, _, effort = session["model"].partition(" · ")
        opt = dict(
            cwd=session["path"],
            sandbox="workspace-write",
            approvalsReviewer="user",
            approvalPolicy="on-request",
        )
        if session.get("goal") and (session.get("action") or {}).get("arg") not in (
            "pause",
            "clear",
        ):
            if mode != "base":
                opt["approvalPolicy"] = "never"
            if mode == "full":
                opt["sandbox"] = "danger-full-access"
            if effort:
                opt["config"] = {"model_reasoning_effort": effort}
        if name != "—":
            opt["model"] = name
        if self.is_draft:
            r = c.call("thread/start", **opt)
        else:
            t = c.call("thread/read", threadId=self.sid, includeTurns=False)["thread"]
            if (
                t["id"] != self.sid
                or project(t["cwd"]) != Path(session["path"])
                or not available(t)
            ):
                raise Offline(
                    "Codex занят или недоступен. Закрой локальную ветку. Доступен просмотр."
                )
            action = session.get("action") or {}
            if action.get("name") == "fork":
                self.guard()
                return native.codex_fork(self, c, action, opt)
            r = c.call("thread/resume", threadId=self.sid, **opt)
            if r["thread"]["id"] != self.sid:
                raise Offline("ID")
        if project(r["thread"].get("cwd") or r.get("cwd", "")) != Path(session["path"]):
            raise Offline("Codex вернул другую папку.")
        self.sid = r["thread"]["id"]
        actual = r["model"] + " · " + (effort or r.get("reasoningEffort") or "—")
        self.emit("bound", sid=self.sid, model=actual, rights=r["sandbox"]["type"])
        if r["sandbox"]["type"] != (
            "dangerFullAccess" if opt["sandbox"] == "danger-full-access" else "workspaceWrite"
        ):
            raise Offline("Профиль прав не совпал")
        self.guard()
        overrides = {}
        if mode != "base":
            overrides["approvalPolicy"] = "never"
        if mode == "full":
            overrides["sandboxPolicy"] = dict(type="dangerFullAccess")
        parts = self.inputs(text, files)
        if len(parts) > 1:
            allowed = next(
                (
                    x["inputModalities"]
                    for x in c.call("model/list")["data"]
                    if x["id"] == r["model"]
                ),
                [],
            )
            if any(x["type"] == "localAudio" for x in parts) and "audio" not in allowed:
                parts = [x for x in parts if x["type"] != "localAudio"]
                if not text.strip():
                    raise Offline(
                        "Аудио сохранено. Выбранная модель не принимает аудио. Добавь подпись."
                    )
                parts[0]["text"] += " Аудио не передано. Используй подпись."
            if any(x["type"] == "localImage" for x in parts) and "image" not in allowed:
                raise Offline("Модель не принимает изображение.")
        action = session.get("action") or {}
        name = action.get("name")
        arg = action.get("arg")
        if name == "goal" and arg in ("pause", "clear"):
            native.goal_change(c, self.sid, arg)
            self.report_goal(c)
            return dict(status="completed", text="Codex · /goal " + arg)
        goal = session.get("goal", False)
        if goal and arg != "resume":
            previous = c.call("thread/goal/get", threadId=self.sid).get("goal")
            if previous and previous.get("status") != "complete":
                raise Offline(
                    "В этом диалоге уже есть цель. Продолжи её или выбери новый диалог Codex."
                )
        if getattr(self, "durable", False):
            import threading

            saved = threading.Event()
            if not goal and name not in ("review", "compact"):
                overrides["clientUserMessageId"] = "msg_" + uid()
            self.emit("attempt", goal=goal, saved=saved, key=overrides.get("clientUserMessageId"))
            if not saved.wait(15):
                raise Offline("Не удалось сохранить попытку запуска")
            self.guard()
        if name == "review":
            result = c.call(
                "review/start",
                threadId=self.sid,
                delivery="inline",
                target=dict(type="uncommittedChanges"),
            )
            if result["reviewThreadId"] != self.sid:
                raise Offline("Изменилась ветка review.")
            self.turn = result["turn"]["id"]
        elif name == "compact":
            c.call("thread/compact/start", threadId=self.sid)
            waiting = time.monotonic()
        elif goal and arg == "resume":
            native.goal_change(c, self.sid, arg)
            waiting = time.monotonic()
        elif goal:
            c.call(
                "thread/goal/set",
                threadId=self.sid,
                objective=text,
                origin="user",
                status="active",
            )
            waiting = time.monotonic()
        else:
            if session.get("collaboration"):
                overrides["collaborationMode"] = dict(
                    mode=session["collaboration"],
                    settings=dict(
                        model=r["model"],
                        reasoning_effort=effort or None,
                        developer_instructions=None,
                    ),
                )
            r = c.call(
                "turn/start",
                threadId=self.sid,
                input=parts,
                effort=effort or None,
                **overrides,
            )
            self.turn = r["turn"]["id"]
        final = []
        ready = False
        while True:
            self.expire()
            while (ready or goal) and not self.commands.empty():
                op, arg = self.commands.get()
                if op == "goal_control":
                    try:
                        native.goal_change(c, self.sid, arg)
                        self.report_goal(c)
                        self.emit("goal_control", message="Codex · /goal " + arg)
                        if not self.turn:
                            return dict(status="completed", text="Цель обновлена.")
                    except Exception:
                        self.emit("goal_control", message="Изменение цели не подтверждено.")
                    continue
                if op == "stop":
                    if not self.turn:
                        native.goal_change(c, self.sid, "pause")
                        return dict(status="interrupted", text="")
                    try:
                        c.call("turn/interrupt", threadId=self.sid, turnId=self.turn)
                    except Offline:
                        turns = c.call("thread/read", threadId=self.sid, includeTurns=True)[
                            "thread"
                        ]["turns"]
                        if (
                            turns
                            and turns[-1]["id"] == self.turn
                            and turns[-1]["status"] == "interrupted"
                        ):
                            return dict(status="interrupted", text="")
                        raise
                if op == "steer":
                    c.call(
                        "turn/steer",
                        threadId=self.sid,
                        expectedTurnId=self.turn,
                        input=self.inputs(arg, []),
                    )
                    self.emit("steered")
                if op == "answer":
                    c.send(arg)
                if op == "approve" and not self.stopped:
                    q, mid, reply = arg
                    c.send(reply)
                    self.emit("approval_sent", q=q, mid=mid)
            try:
                e = c.events.get(timeout=0.25)
            except queue.Empty:
                if (
                    (goal or name == "compact")
                    and not self.turn
                    and time.monotonic() - waiting > 30
                ):
                    raise Offline("Codex не подтвердил запуск. Проверь статус на ПК.")
                continue
            if e is None:
                raise Offline("Codex отключён")
            p = e.get("params", {})
            m = e["method"]
            if p.get("threadId", self.sid) != self.sid:
                continue
            if m == "turn/started" and not self.turn:
                self.turn = p["turn"]["id"]
            if m == "serverRequest/resolved":
                self.emit("closed", ids=[p["requestId"]])
                continue
            if m == "turn/started" and p["turn"]["id"] == self.turn:
                ready = True
                self.emit("started", turn=self.turn)
                if goal:
                    self.report_goal(c)
            if p.get("turnId", self.turn) != self.turn:
                continue
            if "id" in e:
                if m in (
                    "item/tool/requestUserInput",
                    "item/commandExecution/requestApproval",
                    "item/fileChange/requestApproval",
                    "item/permissions/requestApproval",
                ):
                    self.emit("ask", request=e)
                else:
                    c.send(
                        dict(
                            id=e["id"],
                            error=dict(code=-32601, message="Unsupported request"),
                        )
                    )
                continue
            if p.get("threadId", self.sid) != self.sid or p.get("turnId", self.turn) != self.turn:
                continue
            if m == "thread/tokenUsage/updated":
                self.metrics["usage"] = p["tokenUsage"]
            if m == "account/rateLimits/updated":
                self.metrics["limits"] = p["rateLimits"]
            if m == "item/agentMessage/delta":
                self.metrics.setdefault("ttft", round(time.monotonic() - self.started, 2))
                self.pulse("ответ")
            if m == "item/started":
                item = p["item"]["type"]
                self.emit("activity", stage=item)
            if m == "item/completed":
                item = p["item"]
                if item["type"] == "agentMessage":
                    if item.get("questions"):
                        questions = [
                            dict(
                                id=str(n),
                                question=x["title"],
                                options=[dict(label=v) for v in x.get("options") or []],
                            )
                            for n, x in enumerate(item["questions"])
                        ]
                        self.emit(
                            "ask",
                            request=dict(
                                id=item["id"],
                                method="async/requestUserInput",
                                params=dict(questions=questions),
                            ),
                        )
                    elif item.get("phase") == "commentary":
                        self.emit("progress", text=item["text"])
                    else:
                        final.append((item["id"], item["text"]))
                elif item["type"] in ("plan", "exitedReviewMode"):
                    answer = item.get("review") or item.get("text")
                    if answer and not any(answer == other for _, other in final):
                        final.append((item["id"], answer))
                elif item["type"] in (
                    "commandExecution",
                    "mcpToolCall",
                    "fileChange",
                    "contextCompaction",
                ):
                    self.emit("tool", name=item["type"], failed=item.get("status") == "failed")
            if m == "turn/completed" and p["turn"]["id"] == self.turn:
                if "limits" not in self.metrics:
                    try:
                        self.metrics["limits"] = c.call("account/rateLimits/read")["rateLimits"]
                    except Exception:
                        pass
                status = p["turn"]["status"]
                if name == "compact" and status == "completed" and not final:
                    return dict(status=status, text="Codex · /compact завершён.")
                if status == "completed" and getattr(self, "durable", False):
                    for ident, answer in final:
                        if answer.strip():
                            self.emit(
                                "session_reply",
                                mid=self.turn + ":" + ident,
                                text=answer,
                                metrics=dict(self.metrics),
                            )
                if goal and status == "completed":
                    saved_goal = c.call("thread/goal/get", threadId=self.sid).get("goal")
                    self.emit(
                        "goal_status",
                        goal=saved_goal,
                        active=bool(saved_goal and saved_goal["status"] == "active"),
                    )
                    if saved_goal and saved_goal["status"] == "active":
                        self.turn = None
                        waiting = time.monotonic()
                        ready = False
                        final = []
                        continue
                result = dict(status=status, text="\n\n".join(answer for _, answer in final))
                if advance(self, result):
                    ready = False
                    final = []
                    waiting = time.monotonic()
                    continue
                return result

    def report_goal(self, c):
        try:
            goal = c.call("thread/goal/get", threadId=self.sid).get("goal")
        except Exception:
            return
        self.emit("goal_status", goal=goal, active=bool(goal and goal["status"] == "active"))

    def pulse(self, stage):
        if time.monotonic() - getattr(self, "last", 0) > 2:
            self.last = time.monotonic()
            self.emit("activity", stage=stage)

    def guard(self):
        if (
            self.session["until"]
            and self.session["until"] <= time.time()
            or not self.commands.empty()
        ):
            raise Offline("Отменено до старта")

    def expire(self):
        if self.session["until"] and time.time() >= self.session["until"] and not self.stopped:
            self.stopped = True
            self.commands.put(("stop", None))

    def opencode(self, text, files):
        s = self.session
        if s.get("action"):
            return native.opencode_action(self, s["action"])
        model = model_ref(s["model"])
        delivery = "queue"
        self.guard()
        if self.is_draft:
            self.guard()
            r = oc(
                "session",
                dict(
                    model=model,
                    location=dict(directory=s["path"]),
                    permissions=[dict(action="*", resource="*", effect="ask")],
                ),
            )["data"]
            self.sid = r["id"]
        else:
            r = oc("session/" + self.sid)["data"]
            if self.sid != r["id"] or project(r["location"]["directory"]) != Path(s["path"]):
                raise Offline("ID")
            path = "session/" + self.sid + "/"
            remote = s.get("remote")
            active = self.sid in oc("session/active")["data"]
            if active:
                users = oc(path + "message", type="user", limit=1, order="desc")["data"]
                marker = users[0]["id"] if users else None
                if not remote or not marker or remote[1] != marker:
                    self.emit("remote_busy", marker=marker)
                    return
                if remote[0] == "interrupt":
                    self.guard()
                    oc(path + "interrupt", method="POST")
                    for _ in range(50):
                        if self.sid not in oc("session/active")["data"]:
                            break
                        time.sleep(0.2)
                    last = oc(path + "message", limit=1, order="desc")["data"]
                    if not last or last[0].get("outcome") != "interrupted":
                        raise Offline("OpenCode не подтвердил остановку.")
                elif remote[0] == "steer":
                    delivery = "steer"
                else:
                    raise Offline("OpenCode занят.")
            elif remote:
                self.emit("remote_busy", marker=None)
                return
            if delivery != "steer":
                self.guard()
            if delivery != "steer" and r.get("model") != model:
                oc("session/" + self.sid + "/model", dict(model=model))
                r = oc("session/" + self.sid)["data"]
        if self.sid != r["id"] or project(r["location"]["directory"]) != Path(s["path"]):
            raise Offline("OpenCode вернул другую сессию или папку.")
        path = "session/" + self.sid + "/"
        self.emit(
            "bound",
            sid=self.sid,
            model=describe("opencode", r)[3],
            rights="OpenCode · правила сессии",
        )
        self.guard()
        key = "msg_" + uid()
        self.reserve(key)
        self.guard()
        self.turn = key
        receipt = oc(
            path + "prompt",
            dict(
                text=text,
                delivery=delivery,
                id=key,
                files=[dict(uri=p.as_uri()) for p in files],
            ),
        )
        if receipt["data"]["id"] != key:
            raise Offline("Ответ OpenCode содержит другой ID")
        self.emit("started", turn=self.turn)
        return self.observe()

    def reserve(self, key, steer=False):
        if getattr(self, "durable", False):
            from threading import Event

            saved = Event()
            self.emit("reserve", key=key, steer=steer, saved=saved)
            if not saved.wait(15):
                raise Offline("Не удалось сохранить ID перед отправкой")

    def verify_session(self):
        r = oc("session/" + self.sid)["data"]
        if r["id"] != self.sid or project(r["location"]["directory"]) != Path(self.session["path"]):
            raise Offline("Изменился проект или ID сессии")

    def sample_window(self, path):
        try:
            window = oc("experimental/" + path + "context/usage")["data"]["window"]
            snapshot = {
                k: window[k]
                for k in ("measured", "limit", "compactionTrigger")
                if type(window.get(k)) is int
            }
            if "limit" in snapshot and "measured" in snapshot:
                snapshot["at"] = time.time()
                self.metrics["window"] = snapshot
                self.emit("window", window=snapshot)
        except Exception:
            return

    def observe(self):
        self.verify_session()
        path = "session/" + self.sid + "/"
        history = History(self.turn, self.session.get("steers", ()))
        self.found_finished = bool(self.session.get("reconnect"))
        shown = {}
        missing_since = None
        failures = 0
        sample_at = 0
        warned = False
        while True:
            self.expire()
            try:
                state = oc("session/active")["data"].get(self.sid)
                history.poll(oc, path, self)
                self.observing = True
                if history.outcome:
                    self.sample_window(path)
                    return history.result()
                if not state:
                    if missing_since is None:
                        missing_since = time.monotonic()
                    if time.monotonic() - missing_since > 10:
                        raise Offline("Нет подтверждения результата")
                    time.sleep(0.5)
                    continue
                missing_since = None
                self.found_finished = False
                requests = pending(oc, path, history)
                if requests or not self.commands.empty():
                    self.verify_session()
                    history.poll(oc, path, self)
                    if history.outcome:
                        return history.result()
                failures = 0
            except (Offline, TimeoutError):
                failures += 1
                if failures >= 3:
                    raise
                time.sleep(0.6)
                continue
            if not self.stopped and self.commands.empty():
                if time.monotonic() >= sample_at and not (requests.keys() - shown.keys()):
                    self.sample_window(path)
                    sample_at = time.monotonic() + 30
                if not requests and history.repeat.reason and not warned:
                    self.emit("repeat", reason=history.repeat.reason)
                    warned = True
            closed = [key for key, req in shown.items() if requests.get(key) != req]
            if closed:
                self.emit("closed", ids=[key[1] for key in closed])
                for key in closed:
                    del shown[key]
            for key, req in requests.items():
                if key not in shown and not self.stopped:
                    self.emit("ask", request=req)
                    shown[key] = req
            while not self.commands.empty():
                op, arg = self.commands.get()
                if op == "stop":
                    history.poll(oc, path, self)
                    if not history.outcome:
                        oc(path + "interrupt", method="POST")
                    break
                if self.stopped:
                    continue
                if op == "steer":
                    key = "msg_" + uid()
                    self.reserve(key, True)
                    if self.stopped:
                        continue
                    history.poll(oc, path, self)
                    if history.outcome:
                        return history.result()
                    history.steers.add(key)
                    if (
                        oc(path + "prompt", dict(text=arg, delivery="steer", id=key))["data"]["id"]
                        != key
                    ):
                        raise Offline("Не удалось подтвердить уточнение")
                    self.emit("steered")
                elif op in ("answer", "approve"):
                    reply = arg[2] if op == "approve" else arg
                    kind, rid, payload = reply
                    original = requests.pop((kind, rid), None)
                    if (kind, rid) in closed:
                        raise Offline("Изменился ожидающий запрос")
                    history.poll(oc, path, self)
                    if history.outcome:
                        return history.result()
                    current = oc(path + kind)["data"]
                    if not original or original["params"] not in current:
                        self.emit("stale", rid=rid)
                        continue
                    oc(path + kind + "/" + rid + "/reply", payload)
                    if op == "approve":
                        self.emit("approval_sent", q=arg[0], mid=arg[1])
            self.pulse("жду ответа" if requests else state["type"])
            time.sleep(0.6)
