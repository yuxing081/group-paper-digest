"""Publish only the current public key. This command never sends emails."""
import os
from pathlib import Path

from github_digest import State
from subscription_crypto import private_key, public_record

if __name__ == "__main__":
    if os.environ.get("GITHUB_REF") != "refs/heads/main":
        raise SystemExit("The subscription key is only available on main.")
    secret = private_key()
    if os.environ.get("GITHUB_EVENT_NAME") in {"push", "schedule"}:
        state = State()
        path = "subscription-public-key.json"
        current, sha = state.get(path)
        public = public_record()
        if not sha:
            state.put(path, public)
        elif current != public:
            raise SystemExit("Subscription key changed; public key left untouched.")
    path = Path(os.environ["RUNNER_TEMP"]) / "digest-subscription-key"
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as output:
        output.write(secret.private_bytes_raw())
    with open(os.environ["GITHUB_ENV"], "a") as output:
        output.write(f"DIGEST_SEAL_KEY_FILE={path}\n")
