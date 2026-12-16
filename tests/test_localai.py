"""The local drop-down picker, against a stand-in for Ollama."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from jobpipe import localai
from jobpipe.applicant import Applicant


@pytest.fixture
def ollama():
    """Answers with whatever `replies` holds next, and keeps what it was sent."""
    seen, replies = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            body = json.dumps({"message": {"content": replies.pop(0)}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", seen, replies
    server.shutdown()


def test_picks_only_an_offered_option(ollama):
    url, seen, replies = ollama
    picker = localai.from_settings("qwen2.5:7b", url)
    replies += ['{"option": "gut (b1/b2)"}', '{"option": "Fluent"}', '{"option": ""}']
    options = ["Muttersprache", "Gut (B1/B2)", "Grundkenntnisse"]
    assert picker.pick("Deutschkenntnisse", options, "German B1") == "Gut (B1/B2)"
    assert picker.pick("Deutschkenntnisse", options, "German B1") is None  # made up
    assert picker.pick("Deutschkenntnisse", options, "German B1") is None  # doesn't know
    sent = seen[0]
    assert sent["model"] == "qwen2.5:7b" and sent["format"] == "json"
    assert "Gut (B1/B2)" in sent["messages"][1]["content"]


def test_nonsense_and_no_server_are_errors(ollama):
    url, _, replies = ollama
    replies.append("not json")
    with pytest.raises(localai.LocalAIError):
        localai.from_settings("m", url).pick("Q", ["A"], "")
    with pytest.raises(localai.LocalAIError):
        localai.from_settings("m", "http://127.0.0.1:9").pick("Q", ["A"], "")


def test_off_without_a_model_and_refuses_odd_addresses():
    assert localai.from_settings("", "") is None
    assert localai.from_settings("m", "").url == localai.DEFAULT_URL
    with pytest.raises(localai.LocalAIError):
        localai.from_settings("m", "file:///etc/passwd")


def test_profile_leaves_out_self_identification():
    me = Applicant(fields={"first_name": "Ada", "gender": "f", "password": "x"},
                   answers={"Notice period": "Two weeks"})
    text = localai.profile_text(me, "MSc Automotive Software")
    assert "Ada" in text and "Two weeks" in text and "MSc" in text
    assert "gender" not in text and "password" not in text
