"""Text-only adapter example. Register explicitly in a development copy."""

from harness_bridge.drivers import Adapter
from harness_bridge.clients import Offline
from harness_bridge.store import uid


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
        if turn.is_draft:
            turn.sid = "echo_" + uid()
        elif not turn.sid.startswith("echo_"):
            raise Offline("Unknown Echo session")
        turn.emit("bound", sid=turn.sid, model="echo", rights="base")
        turn.turn = uid()
        turn.emit("started", turn=turn.turn)
        return dict(
            status="completed", text="Echo · " + text.split("\nДля выдачи подготовленных файлов")[0]
        )
