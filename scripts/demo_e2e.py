"""End-to-end check of the demo recognition path (website#224), against a real vault and recognition server.

It does what the apps do: mint a drop token in the vault, upload a capture with the four vault fields,
follow the ticket, then find the sealed record in the vault and open it with the inbox key. Expected
outcomes come from the stub's own config (stub/cases.yaml), so nothing is duplicated here.

Uses throwaway vault accounts only (never a real user's), kept in a local state file (chmod 600):

    python -m scripts.demo_e2e register STATE      # two throwaway accounts: "demo" and "control"
    # put the demo one on the list:  pocket-nutrition-infra/recognition-demo.sh add <printed username>
    python -m scripts.demo_e2e run STATE           # 4 photos + 3 clips on demo, 1 photo on control
    python -m scripts.demo_e2e delete STATE        # erase both accounts and everything stored for them

Needs ffmpeg (to make the JPEGs and m4a clips) and network access to both servers.
"""

import argparse
import base64
import json
import os
import secrets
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
CONTROL_WAIT_S = 20


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def register(http: httpx.Client) -> dict:
    inbox = PrivateKey.generate()
    username = f"e2e-demo-{secrets.token_hex(4)}"
    auth_hash = _b64(secrets.token_bytes(32))
    keyring = json.dumps({"v": 1, "inbox_public_key": _b64(bytes(inbox.public_key)), "note": "website#224 e2e"})
    body = {
        "username": username,
        "kdf": {**KDF, "salt": _b64(secrets.token_bytes(16))},
        "auth_hash": auth_hash,
        "keyring": keyring,
        "device_label": "website#224 e2e",
    }
    resp = http.post(f"{VAULT}/v1/accounts", json=body)
    resp.raise_for_status()
    session = resp.json()
    return {
        "username": username,
        "account_id": session["account_id"],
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


def submit(http: httpx.Client, account: dict, upload: tuple[str, bytes, str]) -> tuple[str, dict]:
    record_id = str(uuid.uuid4())
    drop = http.post(
        f"{VAULT}/v1/drops",
        headers={"Authorization": f"Bearer {account['api_key']}"},
        json={"record_id": record_id, "type": "capture", "key_id": "inbox", "ttl_s": 3600, "max_writes": 2},
    )
    drop.raise_for_status()
    inbox_public = _b64(bytes(PrivateKey(base64.b64decode(account["inbox_secret"])).public_key))
    form = {
        "vault_url": VAULT,
        "vault_token": drop.json()["token"],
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
    return {"status": "done", "text": case.text, "queries": [i.query for i in case.items]}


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
    if len(result["items"]) != len(want["queries"]):
        problems.append(f"{len(result['items'])} items, expected {len(want['queries'])}")
    if any(not item["candidates"] for item in result["items"]):
        problems.append("an item has no search candidates")
    stages = ["extracting"] if name.startswith("photo-") else ["transcribing", "extracting"]
    if [s for s in seen if s in ("transcribing", "extracting")] != stages:
        problems.append(f"progress {seen}")
    return problems


def run(http: httpx.Client, state: dict) -> int:
    demo, control = state["demo"], state["control"]
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        media = make_media(Path(tmp))
        for name, upload in media.items():
            started = time.time()
            record_id, ticket = submit(http, demo, upload)
            final, seen = follow(http, ticket, budget_s=120)
            payload = open_drop(http, demo, record_id)
            problems = check(name, final, seen, payload)
            failures += bool(problems)
            items = [
                (i["raw_text"], i["quantity"], i["unit"], i["candidates"][0]["ingredient_id"])
                for i in ((payload or {}).get("result") or {}).get("items", [])
            ]
            print(f"{'OK ' if not problems else 'BAD'} {name:12} {' -> '.join(seen):40} {time.time() - started:5.1f}s "
                  f"{(payload or {}).get('error') or items} {'; '.join(problems)}")

        # The control account is not on the demo list: the stub must never take its capture. It stays queued
        # for the real worker, or that worker (the owner's Mac, if it is up) answers it with its own models.
        record_id, ticket = submit(http, control, media["photo-red"])
        time.sleep(CONTROL_WAIT_S)
        headers = {"Authorization": f"Bearer {ticket['secret']}"}
        status = http.get(f"{RECOGNITION}/captures/{ticket['id']}", headers=headers).json()["status"]
        http.delete(f"{RECOGNITION}/captures/{ticket['id']}", headers=headers).raise_for_status()
        payload = open_drop(http, control, record_id)
        answered = ((payload or {}).get("result") or {}).get("transcript")
        by_stub = answered == expected("photo-red").get("text")
        failures += by_stub
        who = "the stub!" if by_stub else ("the real worker" if payload else "nobody yet")
        print(f"{'BAD' if by_stub else 'OK '} control      status after {CONTROL_WAIT_S}s: {status}, answered by {who} "
              f"(ticket deleted)")
    return failures


def delete(http: httpx.Client, state: dict) -> None:
    for role in ("demo", "control"):
        account = state[role]
        resp = http.request(
            "DELETE", f"{VAULT}/v1/account",
            headers={"Authorization": f"Bearer {account['api_key']}"}, json={"auth_hash": account["auth_hash"]},
        )
        print(f"{role} {account['username']}: {resp.status_code}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["register", "run", "delete"])
    parser.add_argument("state", type=Path, help="local JSON file holding the throwaway accounts (chmod 600)")
    args = parser.parse_args()
    with httpx.Client(timeout=30, follow_redirects=False) as http:
        if args.action == "register":
            if args.state.exists():
                print(f"{args.state} exists: delete the accounts in it first", file=sys.stderr)
                return 1
            state = {"demo": register(http), "control": register(http)}
            args.state.touch(mode=0o600)
            args.state.write_text(json.dumps(state))
            print(f"demo account: {state['demo']['username']} (add it to the demo list)")
            print(f"control account: {state['control']['username']} (leave it off)")
            return 0
        state = json.loads(args.state.read_text())
        if args.action == "run":
            return 1 if run(http, state) else 0
        delete(http, state)
        args.state.unlink()
        return 0


if __name__ == "__main__":
    sys.exit(main())
