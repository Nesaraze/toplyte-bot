import sys

if __name__ == "__main__":
    if sys.argv[1:2] == ["prime"]:
        if sys.argv[2:] not in ([], ["check"], ["autopay"]):
            raise SystemExit("External wallet: modification disabled")
        from core import wallet_status

        status = wallet_status()
        print("PRIME", status)
        raise SystemExit(int(status != "ok"))
    from core import db, now

    with db() as c:
        if (
            c.execute(
                "select count(*) n from health where k in ('poll','worker') and t>%s",
                (now() - 150,),
            ).fetchone()["n"]
            != 2
        ):
            raise SystemExit(1)
