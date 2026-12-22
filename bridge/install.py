"""Read-only PRIME check. Never install, repair or restore another service."""


def main(action):
    if action not in ("check", "autopay"):
        raise SystemExit("External wallet: modification disabled")
    from core import wallet_status

    status = wallet_status()
    print("PRIME", status)
    if status != "ok":
        raise SystemExit(1)
