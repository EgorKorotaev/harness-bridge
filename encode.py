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


data = json.load(sys.stdin)
if data["local"]:
    telegram.request_voice = local
blob = telegram.encode_note(utterance(data["text"], data["speaker"]))
with sf.SoundFile(io.BytesIO(blob)) as sound:
    assert sound.subtype == "OPUS" and sound.frames > 0 and sound.samplerate == 48000
with open(data["path"], "xb") as f:
    f.write(blob)
