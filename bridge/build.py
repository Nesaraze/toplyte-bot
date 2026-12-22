def bundle(root):
    # health.py is already the read-only probe: it never installs, repairs or
    # restores another service (see bridge/install.py). Ship it verbatim so the
    # release cannot drift from the audited source.
    return (root / "health.py").read_bytes()
