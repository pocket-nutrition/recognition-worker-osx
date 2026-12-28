"""End-to-end check of the demo recognition path, against a real vault and recognition server.

It does what the apps do: mint a drop token in the vault, upload a capture with the four vault fields,
follow the ticket, then find the sealed record in the vault and open it with the inbox key. Expected
outcomes come from the stub's own config (stub/cases.yaml), so nothing is duplicated here.

    python -m scripts.demo_e2e      # 4 photos + 3 clips; exit code 0 only if every outcome is right

Each run registers one throwaway vault account (never a real user's) and always deletes it, whatever
happened in between. No secret and no setup: the server must send accounts it does not know to the stub
worker (RECOGNITION_DEFAULT_POOL=demo). A vault limits how many accounts one address can create per day
(3 by default), so more runs than that in 24 hours are refused at registration.

Needs ffmpeg (to make the JPEGs and m4a clips) and network access to both servers.
"""

import base64
import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import httpx
from nacl.public import PrivateKey, SealedBox

from worker.stub import bucket_for, load_config

VAULT = os.environ.get("E2E_VAULT_URL", "https://vault.pocketnutrition.org")
RECOGNITION = os.environ.get("E2E_RECOGNITION_URL", "https://recognition.pocketnutrition.org")
STUB_CONFIG = Path(__file__).resolve().parent.parent / "stub" / "cases.yaml"
# The vault's own KDF floor; the throwaway accounts never log in with a passphrase.
KDF = {"alg": "argon2id", "opslimit": 3, "memlimit": 64 * 1024 * 1024}
PHOTOS = {"red": "0xC82828", "green": "0x2E9A3C", "white": "0xF2F2F0", "black": "black"}
CLIPS_S = (1, 5, 15)
TERMINAL = {"done", "failed"}
# A result takes 5 to 10 s; the rest is room for other captures ahead in the queue.
RESULT_BUDGET_S = 90
DELETE_RETRY_DELAYS_S = (2, 10)


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def register(http: httpx.Client) -> dict:
    inbox = PrivateKey.generate()
    username = f"e2e-demo-{secrets.token_hex(4)}"
    auth_hash = _b64(secrets.token_bytes(32))
    keyring = json.dumps({"v": 1, "inbox_public_key": _b64(bytes(inbox.public_key)), "note": "demo e2e"})
    body = {
        "username": username,
        "kdf": {**KDF, "salt": _b64(secrets.token_bytes(16))},
        "auth_hash": auth_hash,
        "keyring": keyring,
        "device_label": "demo e2e",
    }
    resp = http.post(f"{VAULT}/v1/accounts", json=body)
    resp.raise_for_status()
    session = resp.json()
    return {
        "username": username,
        "api_key": session["api_key"],
        "auth_hash": auth_hash,
        "inbox_secret": _b64(bytes(inbox)),
    }


def make_media(tmp: Path) -> dict[str, tuple[str, bytes, str]]:
    media = {}
    for name, colour in PHOTOS.items():
        path = tmp / f"{name}.jpg"
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"color={colour}:s=1200x900",
             "-frames:v", "1", str(path)],
            check=True,
        )
        media[f"photo-{name}"] = ("meal.jpg", path.read_bytes(), "image/jpeg")
    for seconds in CLIPS_S:
        path = tmp / f"clip-{seconds}.m4a"
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
             "-ac", "1", "-ar", "16000", "-c:a", "aac", str(path)],
            check=True,
        )
        media[f"audio-{seconds}s"] = ("meal.m4a", path.read_bytes(), "audio/mp4")
    return media


def mint_drop(http: httpx.Client, account: dict) -> tuple[str, str]:
    """A fresh record id and a drop token for it, as the apps mint before a capture."""
    record_id = str(uuid.uuid4())
    drop = http.post(
        f"{VAULT}/v1/drops",
        headers={"Authorization": f"Bearer {account['api_key']}"},
        json={"record_id": record_id, "type": "capture", "key_id": "inbox", "ttl_s": 3600, "max_writes": 2},
    )
    drop.raise_for_status()
    return record_id, drop.json()["token"]


def submit(http: httpx.Client, account: dict, upload: tuple[str, bytes, str]) -> tuple[str, dict]:
    record_id, token = mint_drop(http, account)
    inbox_public = _b64(bytes(PrivateKey(base64.b64decode(account["inbox_secret"])).public_key))
    form = {
        "vault_url": VAULT,
        "vault_token": token,
        "vault_record_id": record_id,
        "inbox_public_key": inbox_public,
    }
    resp = http.post(f"{RECOGNITION}/captures", files={"audio": upload}, data=form)
    resp.raise_for_status()
    return record_id, resp.json()


def follow(http: httpx.Client, ticket: dict, budget_s: float) -> tuple[dict, list[str]]:
    headers = {"Authorization": f"Bearer {ticket['secret']}"}
    seen, state, deadline = [ticket["status"]], ticket, time.time() + budget_s
    while state["status"] not in TERMINAL and time.time() < deadline:
        resp = http.get(
            f"{RECOGNITION}/captures/{ticket['id']}",
            params={"wait": 20, "known_status": state["status"]},
            headers=headers,
            timeout=40,
        )
        resp.raise_for_status()
        state = resp.json()
        if state["status"] != seen[-1]:
            seen.append(state["status"])
    if state["status"] not in TERMINAL:  # do not leave it in the queue the app's users share
        http.delete(f"{RECOGNITION}/captures/{ticket['id']}", headers=headers)
    return state, seen


def open_drop(http: httpx.Client, account: dict, record_id: str) -> dict | None:
    resp = http.get(f"{VAULT}/v1/sync", params={"since": 0}, headers={"Authorization": f"Bearer {account['api_key']}"})
    resp.raise_for_status()
    for record in resp.json()["records"]:
        if record["id"] == record_id and record["key_id"] == "inbox":
            box = SealedBox(PrivateKey(base64.b64decode(account["inbox_secret"])))
            return json.loads(box.decrypt(base64.b64decode(record["ciphertext"])))
    return None


def expected(name: str) -> dict:
    config = load_config(str(STUB_CONFIG))
    if name.startswith("photo-"):
        colour = name.removeprefix("photo-")
        case = config.cases[next(c.case for c in config.photo.colours if c.name == colour)]
    else:
        case = config.cases[bucket_for(float(name.removeprefix("audio-").removesuffix("s")), config.audio.buckets).case]
    if case.error:
        return {"status": "failed", "error": case.error}
    return {"status": "done", "text": case.text, "items": [(i.raw_text, i.quantity, i.unit) for i in case.items]}


def stages_of(name: str) -> list[str]:
    return ["extracting"] if name.startswith("photo-") else ["transcribing", "extracting"]


def check(name: str, state: dict, seen: list[str], payload: dict | None) -> list[str]:
    want, problems = expected(name), []
    if state["status"] != want["status"]:
        problems.append(f"ticket {state['status']}, expected {want['status']}")
    if payload is None:
        problems.append("no sealed record in the vault")
        return problems
    if payload["status"] != want["status"]:
        problems.append(f"sealed status {payload['status']}")
    if want["status"] == "failed":
        if payload["error"] != want["error"] or state.get("error") != want["error"]:
            problems.append(f"error {payload['error']!r} / {state.get('error')!r}")
        return problems
    result = payload["result"]
    if result["transcript"] != want["text"]:
        problems.append(f"text {result['transcript']!r}")
    if [(i["raw_text"], i["quantity"], i["unit"]) for i in result["items"]] != want["items"]:
        problems.append(f"expected {want['items']}")
    if any(not item["candidates"] for item in result["items"]):
        problems.append("an item has no search candidates")
    if [s for s in seen if s in ("transcribing", "extracting")] != stages_of(name):
        problems.append(f"progress {seen}")
    return problems


def check_capture(http: httpx.Client, account: dict, name: str, upload: tuple[str, bytes, str]) -> bool:
    """Send one capture and print what came back. True when it is the configured outcome."""
    started = time.time()
    try:
        record_id, ticket = submit(http, account, upload)
        final, seen = follow(http, ticket, RESULT_BUDGET_S)
        payload = open_drop(http, account, record_id)
    except httpx.HTTPError as exc:
        print(f"BAD {name:12} {exc}")
        return False
    problems = check(name, final, seen, payload)
    items = [
        (i["raw_text"], i["quantity"], i["unit"], i["candidates"][0]["ingredient_id"] if i["candidates"] else None)
        for i in ((payload or {}).get("result") or {}).get("items", [])
    ]
    print(f"{'BAD' if problems else 'OK '} {name:12} {' -> '.join(seen):40} {time.time() - started:5.1f}s "
          f"{(payload or {}).get('error') or items} {'; '.join(problems)}")
    return not problems


def delete(http: httpx.Client, account: dict) -> bool:
    """Erase the account and everything stored for it, trying again if the vault does not answer."""
    outcome = ""
    for delay in (0, *DELETE_RETRY_DELAYS_S):
        time.sleep(delay)
        try:
            resp = http.request(
                "DELETE", f"{VAULT}/v1/account",
                headers={"Authorization": f"Bearer {account['api_key']}"}, json={"auth_hash": account["auth_hash"]},
            )
        except httpx.HTTPError as exc:
            outcome = str(exc)
            continue
        if resp.is_success:
            print(f"OK  account {account['username']} deleted")
            return True
        outcome = str(resp.status_code)
    print(f"BAD account {account['username']} is still in the vault, delete it by hand: {outcome}")
    return False


def run(http: httpx.Client) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        media = make_media(Path(tmp))
    try:
        account = register(http)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 429:
            print("BAD registration refused: this address reached the vault's daily limit of new accounts. "
                  "Nothing was checked; run again later.")
        else:
            print(f"BAD registration: {exc}")
        return 1
    except httpx.HTTPError as exc:
        print(f"BAD registration: {exc}")
        return 1
    print(f"account {account['username']} registered")
    passed = deleted = False
    try:
        passed = all([check_capture(http, account, name, upload) for name, upload in media.items()])
    finally:
        deleted = delete(http, account)
    return 0 if passed and deleted else 1


def main() -> int:
    # A cancelled CI job sends SIGTERM: leave through the `finally` that deletes the account.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    with httpx.Client(timeout=30, follow_redirects=False) as http:
        return run(http)


if __name__ == "__main__":
    sys.exit(main())
