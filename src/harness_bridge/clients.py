import json, os, queue, subprocess, threading
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from urllib.parse import urlencode

from harness_bridge.system_paths import DATA as DATA, HOME as HOME, HIDDEN, executable

ROOT = Path(__file__).resolve().parents[2]
OC = executable("opencode")


class Offline(Exception):
    pass


class NotSent(Offline):
    """Connection failed before sending a request."""


def network_error(exc, method):
    from urllib.error import URLError
    import socket

    reason = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(reason, (socket.gaierror, ConnectionRefusedError)) or getattr(
        reason, "winerror", None
    ) in (10051, 10065):
        return NotSent(method + " connect")
    return Offline(method + " network")


class RetryAfter(Offline):
    pass


class Bot:
    def __init__(self, token=None, owner=None):
        if not token:
            raise Offline("Telegram is not configured")
        self.key = token
        self.owner = owner

    def verify(self):
        me = self.call("getMe")
        if not me.get("is_bot") or not me.get("username"):
            raise Offline("Bot identity")
        return me

    def call(self, method, **params):
        try:
            request = Request(
                "https://api.telegram.org/bot" + self.key + "/" + method,
                json.dumps(params).encode(),
                {"Content-Type": "application/json"},
            )
            with urlopen(request, timeout=35) as res:
                return json.load(res)["result"]
        except HTTPError as e:
            if e.code == 429:
                try:
                    seconds = int(json.load(e)["parameters"]["retry_after"])
                except Exception:
                    seconds = 10
                raise RetryAfter(seconds) from None
            raise Offline(method + " HTTP " + str(e.code)) from None
        except Exception as e:
            raise network_error(e, method) from None


def oc_cli(operation, path):
    args = [OC, "api", operation, path]
    if server := os.environ.get("HARNESS_BRIDGE_OPENCODE_SERVER"):
        from urllib.parse import urlsplit

        url = urlsplit(server)
        if (
            url.hostname not in ("127.0.0.1", "::1", "localhost")
            or url.username
            or url.scheme not in ("http", "https")
            or url.path not in ("", "/")
            or url.query
            or url.fragment
        ):
            raise Offline("OpenCode server must be local")
        args += ["--server", server]
    return args


def oc(path, data=None, method=None, **query):
    if not OC:
        raise Offline("OpenCode unavailable")
    args = oc_cli(method or ("POST" if data is not None else "GET"), "/api/" + path)
    if data is not None:
        args += ["--data", json.dumps(data)]
    if query:
        args[3] += "?" + urlencode(query)
    p = subprocess.run(args, capture_output=True, creationflags=HIDDEN, timeout=30)
    if p.returncode:
        raise Offline("OpenCode " + path.split("/")[0])
    return json.loads(p.stdout or "null")


class Codex:
    def __init__(self):
        tool = executable("codex")
        if not tool:
            raise Offline("Codex unavailable")
        self.p = subprocess.Popen(
            [
                tool,
                "app-server",
                "--stdio",
                "--enable",
                "default_mode_request_user_input",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=HIDDEN,
        )
        self.seq = 0
        self.events = queue.Queue()
        self.pending = {}
        self.lock = threading.Lock()
        threading.Thread(target=self.listen, daemon=True).start()
        self.call(
            "initialize",
            clientInfo=dict(name="harness_bridge", title="Bridge", version="1"),
            capabilities=dict(experimentalApi=True),
        )
        self.send(dict(method="initialized"))

    def listen(self):
        try:
            for line in self.p.stdout:
                m = json.loads(line)
                if "method" in m:
                    self.events.put(m)
                elif q := self.pending.get(m["id"]):
                    q.put(m)
        finally:
            self.events.put(None)
            for q in list(self.pending.values()):
                q.put({})

    def send(self, m):
        with self.lock:
            self.p.stdin.write(json.dumps(m).encode() + b"\n")
            self.p.stdin.flush()

    def call(self, method, **params):
        with self.lock:
            self.seq += 1
            i = self.seq
            self.pending[i] = q = queue.Queue()
        try:
            self.send(dict(id=i, method=method, params=params))
            r = q.get(timeout=45)
            if "result" not in r:
                raise Offline(method + " " + str(r.get("error", {}).get("code")))
            return r["result"]
        finally:
            self.pending.pop(i, None)

    def close(self):
        self.p.stdin.close()
        try:
            self.p.wait(5)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait()
        self.p.stdout.close()
