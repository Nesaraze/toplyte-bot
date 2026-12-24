"""Read-only view of the external archive. No access to rclone or its credentials."""

import json
import subprocess
from datetime import datetime
from pathlib import Path

from core import LOCAL

STATUS = Path("/var/lib/spy-drive-status/verified.json")


def installed():
    # Created by the installer; never infer this mode just from the rclone binary.
    try:
        return STATUS.parent.is_dir()
    except OSError:
        return False


def snapshot():
    try:
        with STATUS.open("rb") as stream:
            raw = stream.read(1025)
        if len(raw) > 1024:
            return None
        data = json.loads(raw)
        keys = ("at", "prepare", "metadata", "sync", "verify", "publish", "total")
        if not isinstance(data, dict) or data["slot"] not in ("A", "B"):
            return None
        if any(type(data[k]) is not int or not 0 <= data[k] < 2**40 for k in keys):
            return None
        if not 0 < data["at"] < 253402290000:
            return None
        return data
    except (ValueError, KeyError, TypeError, OSError, RecursionError):
        return None


def archive_fresh(now):
    data = snapshot()
    return data is not None and 0 <= now - data["at"] <= 1800


def service_state():
    try:
        result = subprocess.run(
            [
                "/usr/bin/systemctl",
                "show",
                "spy-archive-drive.service",
                "-p",
                "ActiveState",
                "-p",
                "Result",
            ],
            capture_output=True,
            text=True,
            timeout=1,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    props = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if props.get("ActiveState") in ("activating", "active"):
        return "running"
    if props.get("ActiveState") == "failed" or props.get("Result") not in (None, "success"):
        return "failed"
    return "idle" if props.get("ActiveState") == "inactive" else "unknown"


def report(tr, now, minute=""):
    title = "Google Drive · rclone"
    state = tr(
        {
            "running": "Выполняется архивация|Backup in progress",
            "failed": "⚠️ Ошибка последнего запуска|⚠️ Last run failed",
            "idle": "Сейчас не выполняется|Idle",
            "unknown": "Состояние службы недоступно|Service state unavailable",
        }[service_state()]
    )
    hourly = (STATUS.parent / "hourly").is_file()
    lines = [title]
    if minute:
        lines.extend(
            [
                minute,
                "",
                tr("Полная копия · раз в час|Full backup · hourly")
                if hourly
                else tr("Полная копия · прежний график|Full backup · previous schedule"),
            ]
        )
    lines.append(state)
    data = snapshot()
    if data is None:
        return "\n".join(
            lines + [tr("Ожидаем подтверждение архива|Waiting for a verified snapshot")]
        )
    stamp = datetime.fromtimestamp(data["at"], LOCAL)
    if hourly and now - data["at"] > 90 * 60:
        lines.append(tr("⚠️ Нет полной копии более 90 минут|⚠️ No full snapshot for over 90 minutes"))
    elif not hourly and now - data["at"] > 30 * 60:
        lines.append(tr("⚠️ Нет подтверждения более 30 минут|⚠️ No confirmation for over 30 minutes"))
    lines.extend(
        [
            tr("Последняя проверенная копия|Last verified snapshot") + f" · {data['slot']}",
            f"{stamp:%Y-%m-%d %H:%M:%S %Z}",
            tr("Общее время|Total time") + f" · {data['total'] // 60}:{data['total'] % 60:02d}",
            "",
        ]
    )
    for key, label in [
        ("prepare", "Подготовка|Preparation"),
        ("metadata", "Папка и маркер|Folder and marker"),
        ("sync", "Синхронизация|Sync"),
        ("verify", "Проверка|Verification"),
        ("publish", "Публикация|Publication"),
    ]:
        lines.append(f"{tr(label)} · {data[key]} " + tr("с|s"))
    return "\n".join(lines)
