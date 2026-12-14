"""Run with the installed Agent Voice interpreter and its own dependencies."""

import json
import sys
import io
import soundfile as sf
from agent_voice import telegram
from agent_voice.client import utterance


def local(route, body):
    assert route == "/api/synthesize"
    from agent_voice.tts_web import SynthesisRequest, synthesize

    return synthesize(SynthesisRequest(**body))


def check():
    from agent_voice import __version__
    from agent_voice.server import PORT
    from agent_voice.tts_web import _configured_model_path
    import httpx

    if __version__.split(".")[:2] != ["0", "2"]:
        raise RuntimeError("Incompatible Agent Voice installation")
    try:
        with httpx.Client(timeout=3, trust_env=False) as http:
            response = http.get(f"http://127.0.0.1:{PORT}/health")
    except httpx.ConnectError:
        if not _configured_model_path().is_file():
            raise RuntimeError("Missing Voice model")
        return True
    response.raise_for_status()
    health = response.json()
    if (
        health.get("service") != "agent-voice"
        or health.get("synthesis_protocol") != 1
        or health.get("status") != "ready"
    ):
        raise RuntimeError("Incompatible local Voice service")
    return False


direct = check()
if "--check" in sys.argv:
    print("agent-voice 1")
    raise SystemExit()
data = json.load(sys.stdin)
if direct:
    telegram.request_voice = local
blob = telegram.encode_note(utterance(data["text"], data["speaker"]))
with sf.SoundFile(io.BytesIO(blob)) as sound:
    assert sound.subtype == "OPUS" and sound.frames > 0 and sound.samplerate == 48000
with open(data["path"], "xb") as f:
    f.write(blob)
