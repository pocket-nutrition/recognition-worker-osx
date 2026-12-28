"""The end-to-end script itself, against an in-memory vault and recognition server: what matters is that it
goes red when an outcome is wrong and that its throwaway account never survives a run."""

import base64
import json
import os
import signal

import httpx
import pytest
from nacl.public import PublicKey, SealedBox

from scripts import demo_e2e

CAPTURES = ["photo-red", "photo-green", "photo-white", "photo-black", "audio-1s", "audio-5s", "audio-15s"]


class FakeServers:
    """Answers like the vault and the recognition server with its stub worker."""

    def __init__(self) -> None:
        self.accounts: set[str] = set()
        self.records: list[dict] = []
        self.captures: list[str] = []
        self.deleted_tickets: list[str] = []
        self.inbox_key = b""
        self.on_capture = lambda name: None  # hook: raise, or return a response to send instead
        self.register_status = 201
        self.delete_statuses: list[int] = []  # answers to give before the real deletion
        self.stuck: set[str] = set()
        self.wrong_text: set[str] = set()
        self.wrong_quantity: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        route = (request.method, request.url.path)
        if route == ("POST", "/v1/accounts"):
            if self.register_status != 201:
                return httpx.Response(self.register_status, json={"error": "rate_limited"})
            body = json.loads(request.content)
            self.accounts.add(body["username"])
            self.inbox_key = base64.b64decode(json.loads(body["keyring"])["inbox_public_key"])
            return httpx.Response(201, json={"account_id": "a1", "api_key": "secret-api-key"})
        if route == ("DELETE", "/v1/account"):
            if self.delete_statuses:
                return httpx.Response(self.delete_statuses.pop(0))
            self.accounts.clear()
            return httpx.Response(204)
        if route == ("POST", "/v1/drops"):
            return httpx.Response(201, json={"token": json.loads(request.content)["record_id"]})
        if route == ("GET", "/v1/sync"):
            return httpx.Response(200, json={"records": self.records})
        if route == ("POST", "/captures"):
            return self._capture(request)
        if request.url.path.startswith("/captures/"):
            name = request.url.path.removeprefix("/captures/")
            if request.method == "DELETE":
                self.deleted_tickets.append(name)
                return httpx.Response(204)
            return httpx.Response(200, json=self._next_state(name, request.url.params["known_status"]))
        raise AssertionError(f"unexpected call {route}")

    def _capture(self, request: httpx.Request) -> httpx.Response:
        name = next(n for n in CAPTURES if f"<{n}>".encode() in request.content)
        self.captures.append(name)
        if (answer := self.on_capture(name)) is not None:
            return answer
        record_id = request.content.split(b'name="vault_record_id"\r\n\r\n')[1].split(b"\r\n")[0].decode()
        if name not in self.stuck:
            sealed = SealedBox(PublicKey(self.inbox_key)).encrypt(json.dumps(self._payload(name)).encode())
            self.records.append({"id": record_id, "key_id": "inbox", "ciphertext": base64.b64encode(sealed).decode()})
        return httpx.Response(202, json={"id": name, "secret": "s", "status": "queued"})

    def _next_state(self, name: str, known: str) -> dict:
        if name in self.stuck:
            return {"id": name, "status": "queued"}
        stages = ["queued", *demo_e2e.stages_of(name)]
        # A clip that is refused stops after its first stage.
        want = demo_e2e.expected(name)
        if want["status"] == "failed":
            stages = ["queued", "transcribing"]
        stages.append(want["status"])
        return {"id": name, "status": stages[stages.index(known) + 1], "error": want.get("error")}

    def _payload(self, name: str) -> dict:
        want = demo_e2e.expected(name)
        if want["status"] == "failed":
            return {"status": "failed", "error": want["error"]}
        items = [
            {"raw_text": text, "quantity": quantity, "unit": unit, "candidates": [{"ingredient_id": "x"}]}
            for text, quantity, unit in want["items"]
        ]
        if name in self.wrong_quantity:
            items[0]["quantity"] += 1
        text = "something else" if name in self.wrong_text else want["text"]
        return {"status": "done", "result": {"transcript": text, "items": items}}


@pytest.fixture
def servers(monkeypatch) -> FakeServers:
    media = {name: ("meal", f"<{name}>".encode(), "image/jpeg") for name in CAPTURES}
    monkeypatch.setattr(demo_e2e, "make_media", lambda tmp: media)
    monkeypatch.setattr(demo_e2e, "DELETE_RETRY_DELAYS_S", (0, 0))
    monkeypatch.setattr(demo_e2e, "RESULT_BUDGET_S", 0.05)
    return FakeServers()


def run(servers: FakeServers) -> int:
    with httpx.Client(transport=httpx.MockTransport(servers)) as http:
        return demo_e2e.run(http)


def test_every_expected_outcome_is_green_and_the_account_is_deleted(servers, capsys):
    assert run(servers) == 0
    assert servers.captures == CAPTURES
    assert servers.accounts == set()
    assert "secret-api-key" not in capsys.readouterr().out


@pytest.mark.parametrize("wrong", ["wrong_text", "wrong_quantity"])
def test_a_wrong_outcome_is_red_and_the_account_is_still_deleted(servers, capsys, wrong):
    setattr(servers, wrong, {"photo-green"})
    assert run(servers) == 1
    assert servers.captures == CAPTURES
    assert servers.accounts == set()
    assert "BAD photo-green" in capsys.readouterr().out


@pytest.mark.parametrize("fault", [httpx.Response(503), httpx.ConnectError("down")])
def test_a_capture_that_cannot_be_sent_is_red_and_the_others_still_run(servers, fault):
    def on_capture(name):
        if name != "photo-red":
            return None
        if isinstance(fault, Exception):
            raise fault
        return fault

    servers.on_capture = on_capture
    assert run(servers) == 1
    assert servers.captures == CAPTURES
    assert servers.accounts == set()


def test_a_ticket_nobody_answers_is_red_and_taken_off_the_queue(servers):
    servers.stuck = {"audio-5s"}
    assert run(servers) == 1
    assert servers.deleted_tickets == ["audio-5s"]
    assert servers.accounts == set()


def test_a_cancelled_run_still_deletes_the_account(servers, monkeypatch):
    http = httpx.Client(transport=httpx.MockTransport(servers))
    monkeypatch.setattr(demo_e2e.httpx, "Client", lambda **_: http)
    servers.on_capture = lambda name: os.kill(os.getpid(), signal.SIGTERM)
    previous = signal.getsignal(signal.SIGTERM)
    try:
        with pytest.raises(SystemExit):
            demo_e2e.main()
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert servers.captures == ["photo-red"]
    assert servers.accounts == set()


def test_a_deletion_that_fails_once_is_tried_again(servers):
    servers.delete_statuses = [503]
    assert run(servers) == 0
    assert servers.accounts == set()


def test_an_account_that_cannot_be_deleted_is_red_and_named(servers, capsys):
    servers.delete_statuses = [503, 503, 503]
    assert run(servers) == 1
    (username,) = servers.accounts
    assert f"BAD account {username}" in capsys.readouterr().out


def test_the_vaults_daily_account_limit_is_red_and_explained(servers, capsys):
    servers.register_status = 429
    assert run(servers) == 1
    assert servers.captures == []
    assert "daily limit" in capsys.readouterr().out
