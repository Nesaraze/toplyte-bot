"""Install the read-only archive panel alongside existing Ubuntu Nginx sites.

Run from the repository root under root with ``python3 -I``:

    /usr/bin/python3 -I deploy/install_panel.py archive.example.org

The installer is repeatable: it checks DNS, port and site conflicts, installs
Gunicorn into the bot's virtual environment, obtains a certificate with the
HTTP-01 webroot, checks HTTPS locally and only then lets the bot know the URL.
Messages, timers and Drive backups are not touched.
"""

import argparse
import json
import os
import re
import socket
import stat
import subprocess
import tempfile
from os import getuid
from pathlib import Path

REPO = Path("/opt/toplyte-spy")
PYTHON = REPO / ".venv/bin/python"
ENV = Path("/etc/toplyte-spy/bot.env")
UNITS = Path("/etc/systemd/system")
BOT = "toplyte-spy.service"
PANEL = "toplyte-panel.service"
SITE = Path("/etc/nginx/sites-enabled/zz-toplyte-panel.conf")
WEB = Path("/var/www/toplyte-acme")
HOOK = Path("/etc/letsencrypt/renewal-hooks/deploy/toplyte-panel")
LIVE = Path("/etc/letsencrypt/live")
SETTINGS = ENV.with_name("panel.env")
DROP = UNITS / f"{BOT}.d/90-panel.conf"
DROP_DATA = f"[Service]\nEnvironmentFile=-{SETTINGS}\n"
GUNICORN = "gunicorn==27.0.1"
RELOAD = """#!/bin/sh
# Managed by Toplyte panel
[ "$RENEWED_LINEAGE" = /etc/letsencrypt/live/{host} ] || exit 0
/usr/sbin/nginx -t && /usr/bin/systemctl reload nginx
"""


def run(*cmd, timeout=45):
    return subprocess.check_output(cmd, text=True, timeout=timeout)


def stage(label):
    print(f"Panel: {label}", flush=True)


def trusted(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid or info.st_mode & 0o022:
        raise ValueError(f"Unsafe file: {path}")
    return path.read_text()


def check(path, *expected):
    if path.is_symlink() or (path.exists() and trusted(path) not in expected):
        raise ValueError(f"Existing configuration differs: {path}")


def put(path, text, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            out.write(text)
            out.flush()
            os.fchmod(out.fileno(), mode)
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def owner_id(env, requested):
    # Never source shell code or print bot.env, even on malformed input.
    ids = re.findall(r"^\s*ADMIN_IDS\s*=\s*['\"]?([0-9, \t]+)['\"]?[ \t]*$", env, re.M)
    if len(ids) != 1:
        raise ValueError("Check ADMIN_IDS in bot.env locally")
    owners = {v.strip() for v in ids[0].split(",")}
    if len(owners) == 1 and not requested:
        requested = next(iter(owners))
    if requested not in owners or not re.fullmatch("[1-9][0-9]{0,15}", requested):
        raise ValueError("Select a single ADMIN_IDS owner with --owner TELEGRAM_ID")
    return requested


def validate_domain(host, addresses, local):
    if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){2,}[a-z]{2,63}", host):
        raise ValueError("Expected a dedicated lowercase subdomain")
    if not addresses or not addresses.issubset(local):
        raise ValueError("DNS A/AAAA must point directly to this server (DNS only)")


def site(host, secure):
    http = f"""# Managed by Toplyte panel
server {{
    listen 80;
    listen [::]:80;
    server_name {host};
    location ^~ /.well-known/acme-challenge/ {{ root {WEB}; }}
    location / {{ {"return 301 https://" + host + "$request_uri;" if secure else "return 404;"} }}
}}
"""
    if not secure:
        return http
    return (
        http
        + f"""server {{
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name {host};
    ssl_certificate /etc/letsencrypt/live/{host}/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/{host}/privkey.pem;
    client_max_body_size 16k;
    access_log off;
    location / {{
        proxy_pass http://127.0.0.1:8765;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_cache off;
        proxy_buffering off;
        proxy_read_timeout 150s;
    }}
}}
"""
    )


def reload_nginx():
    run("nginx", "-t")
    run("systemctl", "reload", "nginx")


def activate(text, probe):
    old = trusted(SITE) if SITE.exists() else None
    try:
        put(SITE, text)
        reload_nginx()
        probe()
    except BaseException:
        if old is None:
            SITE.unlink(missing_ok=True)
        else:
            put(SITE, old)
        reload_nginx()
        raise


def curl(host, port, path="/", *args):
    scheme = "https" if port == 443 else "http"
    return run(
        "curl",
        "-q",
        "--noproxy",
        "*",
        "-sS",
        "--max-time",
        "8",
        "--retry",
        "4",
        "--retry-all-errors",
        "--retry-delay",
        "1",
        "--resolve",
        f"{host}:{port}:127.0.0.1",
        *args,
        f"{scheme}://{host}:{port}{path}",
        timeout=55,
    )


def verify_web(host):
    if '<script type="module" src="/app.js"' not in curl(host, 443, "/", "-f"):
        raise ValueError("Unexpected HTTPS response")
    code = curl(
        host,
        443,
        "/api",
        "-o",
        "/dev/null",
        "-w",
        "%{http_code}",
        "-H",
        f"Origin: https://{host}",
        "-H",
        "Content-Type: application/json",
        "--data",
        "{}",
    )
    if code != "403":
        raise ValueError("Unauthenticated API must return 403")


def install(host, requested):
    if os.geteuid() or Path(__file__).resolve() != REPO / "deploy/install_panel.py":
        raise ValueError("Run as root from /opt/toplyte-spy")
    os.environ["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"
    # Public ACME challenge directories must be traversable by www-data.
    # All private files are explicitly chmod'ed before publication.
    os.umask(0o022)
    stage("preflight")
    run("systemctl", "is-active", "--quiet", "nginx")
    run("systemctl", "is-active", "--quiet", BOT)
    run("certbot", "--version")
    run("curl", "--version")
    local = {
        addr["local"]
        for iface in json.loads(run("ip", "-j", "addr"))
        for addr in iface.get("addr_info", [])
        if "local" in addr
    }
    validate_domain(host, {r[4][0] for r in socket.getaddrinfo(host, None)}, local)
    owner = owner_id(trusted(ENV), requested)
    settings = f"PANEL_URL=https://{host}\nPANEL_OWNER_ID={owner}\n"
    unit = trusted(REPO / "deploy" / PANEL)
    check(UNITS / PANEL, unit)
    check(DROP, DROP_DATA)
    check(SETTINGS, settings)
    check(HOOK, RELOAD.format(host=host))
    http, https = site(host, False), site(host, True)
    check(SITE, http, https)
    config = run("nginx", "-T")
    if not SITE.parent.is_dir() or "/etc/nginx/sites-enabled/*" not in config:
        raise ValueError("Expected Ubuntu sites-enabled layout")
    other = config.replace(trusted(SITE), "") if SITE.exists() else config
    if re.search(
        r"\bserver_name\s+[^;]*?(?<![\w.-])" + re.escape(host) + r"(?=[;\s])", other, re.I
    ):
        raise ValueError("Another Nginx site already uses this subdomain")
    if not (UNITS / PANEL).exists():
        if run("ss", "-H", "-ltn", "sport = :8765").strip() or PANEL in run(
            "systemctl", "list-unit-files", "--no-legend", "--no-pager"
        ):
            raise ValueError("Port 8765 or panel service already in use")
    # A certificate left behind by a removed panel is reused: Certbot only
    # reissues it when it is close to expiry. Any other existing certificate
    # means an unrelated setup on this subdomain, so stop and ask a human.
    live = LIVE / host
    if not SITE.exists() and (live.exists() or live.is_symlink()):
        if live.is_symlink() or not live.is_dir() or live.stat().st_uid not in (0, getuid()):
            raise ValueError("Existing unmanaged certificate, check before installing")
        run("certbot", "certificates", "--cert-name", host)
    stage("Gunicorn")
    run(
        PYTHON,
        "-I",
        "-m",
        "pip",
        "--isolated",
        "install",
        "--only-binary=:all:",
        "--disable-pip-version-check",
        GUNICORN,
        timeout=180,
    )
    run(
        "runuser",
        "-u",
        "toplytespy",
        "--",
        REPO / ".venv/bin/gunicorn",
        "--check-config",
        "--chdir",
        REPO,
        "panel_server:application",
    )
    stage("HTTP challenge")
    directory = WEB / ".well-known/acme-challenge"
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory) as test:
        test.write(b"toplyte")
        test.flush()
        os.fchmod(test.fileno(), 0o644)

        def probe():
            if curl(host, 80, "/.well-known/acme-challenge/" + Path(test.name).name, "-f") != (
                "toplyte"
            ):
                raise ValueError("Nginx challenge route unavailable")

        if SITE.exists() and trusted(SITE) == https:
            probe()
        else:
            activate(http, probe)
    stage("TLS certificate")
    run(
        "certbot",
        "certonly",
        "--non-interactive",
        "--keep-until-expiring",
        "--webroot",
        "-w",
        WEB,
        "--cert-name",
        host,
        "-d",
        host,
        timeout=240,
    )
    put(HOOK, RELOAD.format(host=host), 0o755)
    run("systemctl", "enable", "--now", "certbot.timer")
    stage("panel service")
    put(SETTINGS, settings, 0o600)
    put(UNITS / PANEL, unit)
    run("systemctl", "daemon-reload")
    run("systemctl", "restart", PANEL)
    stage("HTTPS and access check")
    activate(https, lambda: verify_web(host))
    run("systemctl", "enable", PANEL)
    stage("bot restart")
    put(DROP, DROP_DATA)
    run("systemctl", "daemon-reload")
    run("systemctl", "restart", BOT, timeout=120)
    run("systemctl", "is-active", "--quiet", BOT)
    run("systemctl", "is-active", "--quiet", PANEL)
    stage("HTTPS OK, anonymous API denied; send /panel to the bot in Telegram")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Install the Toplyte read-only archive panel.")
    parser.add_argument("host", help="Dedicated lowercase subdomain pointing to this server")
    parser.add_argument("--owner", help="Telegram ID from ADMIN_IDS allowed to open the panel")
    args = parser.parse_args()
    try:
        install(args.host, args.owner)
    except subprocess.SubprocessError as e:
        raise SystemExit(f"Panel stopped: {e.cmd[0]} ({type(e).__name__})") from None
    except (ValueError, OSError) as e:
        raise SystemExit(f"Panel stopped: {e}") from None
