"""NightWatch-0.8B on your own computer (`nightwatch[:<model>]`): a local decider that sees the screen.

NightWatch-0.8B (huggingface.co/nullptr04/NightWatch-0.8B, Apache-2.0) is a 0.8B watcher fine-tuned
from Decision 3.0 for screens: dialogs, toasts, errors, loading, whether a target is still there. Its
package ships a System One server (`python d3_server.py --port 8000`, loopback by default) that takes the
same questions as Jev and Nemotron, plus the frames as base64 data URLs, and answers every question from
one encoding without generating text. Unlike `nemotron`, it reads the screenshots, so `step_done`, Live
mode's `check` and the safety gate's pixel-click check get a model that looks at the screen, with nothing
leaving the computer.

As with Nemotron: a reply that is not a complete, well-formed answer set raises MalformedDecision (the gate
asks); a server that cannot be reached is a failed decider like any other. No key is sent or read, and
errors never echo the reply body or the URL.
"""

from time import perf_counter

from ..providers._http import client
from .base import MalformedDecision
from .jev import systemone_answers, systemone_questions
from .structured import validate

MODEL = "NightWatch-0.8B"
DEFAULT_BASE_URL = "http://127.0.0.1:8000/v1"  # d3_server.py's default host and port
MAX_IMAGES = 4  # the model was trained on up to four screenshots and crops


class NightWatchDecider:
    def __init__(self, model=MODEL, *, base_url=DEFAULT_BASE_URL):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.name = f"nightwatch:{model}"

    async def decide(self, questions, *, text="", images=(), state=None):
        if not questions:
            return []
        validate(questions)
        start = perf_counter()
        body = {
            "model": self.model,
            "state": {"text": text, "context": state or {}},
            "questions": systemone_questions(questions),
            # the newest frames, oldest first, as the model saw them in training (image 1 before image 2)
            "images": [f"data:{f.mime};base64,{f.b64()}" for f in list(images)[-MAX_IMAGES:]],
        }
        response = await client(self.base_url).post(f"{self.base_url}/systemone", json=body, timeout=10)
        if response.status_code >= 400:
            raise MalformedDecision(f"NightWatch server answered HTTP {response.status_code}")
        try:
            return systemone_answers(questions, response.json(), self.name, start)
        except (ValueError, RecursionError):
            raise MalformedDecision("NightWatch server sent no usable answers") from None


def create(model, config):
    return NightWatchDecider(model or MODEL, base_url=config.base_url("nightwatch") or DEFAULT_BASE_URL)
