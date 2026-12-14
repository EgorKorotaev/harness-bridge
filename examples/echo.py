"""Text-only adapter example. Register explicitly in a development copy."""

from drivers import Adapter
from clients import Offline
from store import uid


class Echo(Adapter):
    id, title = "echo", "Echo"

    def installed(self):
        return "built-in example"

    def models(self):
        return [("echo", [])]

    def run(self, turn, text, files):
        turn.guard()
        if turn.session["mode"] != "base" or turn.session.get("action"):
            raise Offline("Echo supports basic text only")
        if turn.sid.startswith("new-"):
            turn.sid = "echo_" + uid()
        elif not turn.sid.startswith("echo_"):
            raise Offline("Unknown Echo session")
        turn.emit("bound", sid=turn.sid, model="echo", rights="base")
        turn.turn = uid()
        turn.emit("started", turn=turn.turn)
        return dict(
            status="completed", text="Echo · " + text.split("\nДля выдачи подготовленных файлов")[0]
        )
