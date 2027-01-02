from pathlib import Path

import pytest

from deploy import install_panel as ip

HOST = "archive.example.org"


def test_owner_id():
    assert ip.owner_id('BOT_TOKEN=hidden\nADMIN_IDS="123"\n', None) == "123"
    assert ip.owner_id("ADMIN_IDS='42, 123'", "42") == "42"
    for ids, uid in [
        ("123,42", None),
        ("123", "42"),
        ("$(pwd)", None),
        ("", None),
        ("3\nADMIN_IDS=5", None),
    ]:
        with pytest.raises(ValueError):
            ip.owner_id("ADMIN_IDS=" + ids, uid)


def test_check_dns():
    ip.validate_domain(HOST, {"1"}, {"1", "2"})
    for name in ("example.org", "archive.example.org;", "bad name.example.org", "../x.example.org"):
        with pytest.raises(ValueError):
            ip.validate_domain(name, {"1"}, {"1"})
    for addresses in (set(), {"2"}, {"1", "2"}):
        with pytest.raises(ValueError):
            ip.validate_domain(HOST, addresses, {"1"})


def test_site():
    http = ip.site(HOST, False)
    https = ip.site(HOST, True)
    assert "return 404" in http and "proxy_pass" not in http
    for text in (http, https):
        assert f"server_name {HOST};" in text and "acme-challenge" in text
        assert "default_server" not in text
    assert "proxy_pass http://127.0.0.1:8765;" in https
    assert (
        "proxy_cache off" in https and "return 301 https://archive.example.org$request_uri" in https
    )
    assert "client_max_body_size 16k" in https


def test_unit_runs_gunicorn_with_panel_env():
    unit = (Path(ip.__file__).parent / "toplyte-panel.service").read_text()
    assert "EnvironmentFile=/etc/toplyte-spy/bot.env" in unit
    assert "EnvironmentFile=/etc/toplyte-spy/panel.env" in unit
    assert "panel_server:application" in unit
    assert "--bind 127.0.0.1:8765" in unit
    assert "User=toplytespy" in unit


@pytest.fixture
def host(tmp_path, monkeypatch):
    for key in ("SITE", "ENV", "SETTINGS", "DROP", "HOOK", "UNITS", "WEB", "LIVE"):
        monkeypatch.setattr(ip, key, tmp_path / key)
    monkeypatch.setattr(ip, "REPO", Path(ip.__file__).resolve().parents[1])
    monkeypatch.setattr(ip.os, "geteuid", lambda: 0)
    monkeypatch.setattr(ip, "trusted", Path.read_text)
    monkeypatch.setattr(
        ip.socket, "getaddrinfo", lambda *_: [(None, None, None, None, ("192.0.2.1", 80))]
    )
    ip.ENV.write_text("ADMIN_IDS=42\nBOT_TOKEN=secret")
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        if args[0] == "ip":
            return '[{"addr_info":[{"local":"192.0.2.1"}]}]'
        if args == ("nginx", "-T"):
            return "include /etc/nginx/sites-enabled/*;\n" + (
                ip.SITE.read_text() if ip.SITE.exists() else ""
            )
        if args[0] == "curl":
            if "acme-challenge" in args[-1]:
                return "toplyte"
            if "/api" in args[-1]:
                return "403"
            return (ip.REPO / "panel/index.html").read_text()
        return ""

    monkeypatch.setattr(ip, "run", run)
    ip._base_run = run
    return calls


def test_install_retry_and_no_env_writes(host):
    for _ in range(2):
        ip.install(HOST, None)
        assert ip.ENV.read_text() == "ADMIN_IDS=42\nBOT_TOKEN=secret"
        assert ip.SITE.read_text() == ip.site(HOST, True)
        assert "PANEL_OWNER_ID=42" in ip.SETTINGS.read_text()
        assert ip.SETTINGS.stat().st_mode & 0o777 == 0o600
        assert "secret" not in str(host)
        assert ("systemctl", "restart", "nginx") not in host
        assert ("systemctl", "restart", ip.BOT) in host
        assert ("systemctl", "restart", ip.PANEL) in host
    ip.SITE.write_text("another site")
    with pytest.raises(ValueError):
        ip.install(HOST, None)
    assert ip.SITE.read_text() == "another site"


def test_probe_failure_keeps_https_site_rolled_back(host, monkeypatch):
    monkeypatch.setattr(ip, "curl", lambda h, p, path, *args: "toplyte" if p == 80 else "bad")
    with pytest.raises(ValueError, match="HTTPS"):
        ip.install(HOST, None)
    assert ip.SITE.read_text() == ip.site(HOST, False)
    assert not ip.DROP.exists()
    assert ("systemctl", "restart", ip.BOT) not in host


def test_install_rejects_foreign_subdomain_site(host, monkeypatch):
    other = "server {\n    listen 80;\n    server_name archive.example.org;\n}\n"
    monkeypatch.setattr(ip, "run", _nginx(ip._base_run, other))
    with pytest.raises(ValueError, match="Another Nginx site"):
        ip.install(HOST, None)


def test_install_reuses_certificate_from_removed_panel(host, monkeypatch, tmp_path):
    # remove_panel.sh deletes the Nginx site but leaves the certificate behind.
    live = tmp_path / "live" / HOST
    live.mkdir(parents=True)
    monkeypatch.setattr(ip, "LIVE", tmp_path / "live")
    ip.install(HOST, None)
    assert ("certbot", "certificates", "--cert-name", HOST) in host
    assert ip.SITE.read_text() == ip.site(HOST, True)


def test_install_refuses_unmanaged_certificate(host, monkeypatch, tmp_path):
    # Anything that is not a plain root-owned Certbot directory is refused.
    live = tmp_path / "live"
    live.mkdir()
    (live / HOST).write_text("not a directory")
    monkeypatch.setattr(ip, "LIVE", live)
    with pytest.raises(ValueError, match="unmanaged certificate"):
        ip.install(HOST, None)
    assert ("certbot", "certificates", "--cert-name", HOST) not in host


def test_install_rejects_busy_port(host, monkeypatch):
    base = ip._base_run

    def run(*args, **kwargs):
        if args[:3] == ("ss", "-H", "-ltn"):
            return "LISTEN 0 128 127.0.0.1:8765 0.0.0.0:*\n"
        return base(*args, **kwargs)

    monkeypatch.setattr(ip, "run", run)
    with pytest.raises(ValueError, match="8765"):
        ip.install(HOST, None)


def test_probe_rejects_public_api(monkeypatch):
    monkeypatch.setattr(
        ip, "curl", lambda *args: '<script type="module" src="/app.js"' if args[2] == "/" else "200"
    )
    with pytest.raises(ValueError, match="403"):
        ip.verify_web(HOST)


def _nginx(base, other):
    def run(*args, **kwargs):
        if args == ("nginx", "-T"):
            return "include /etc/nginx/sites-enabled/*;\n" + other
        return base(*args, **kwargs)

    return run
