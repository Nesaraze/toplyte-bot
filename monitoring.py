"""Owner diagnostics. No network or privileged commands in bot threads."""

import json
import re
import shutil
from datetime import datetime

import drive_delta
import drive_status
from core import LOCAL, now

STATES = {
    "current": "актуально|current",
    "updated": "установлено|updated",
    "blocked": "версия заблокирована|release blocked",
    "dirty": "локальные изменения или не main|local changes or not main",
    "manual": "нужна ручная установка|manual install required",
    "waiting": "ожидание успешного CI|waiting for successful CI",
    "unhealthy": "нет отклика бота|bot unhealthy",
    "rollback": "выполнен откат|rolled back",
    "rollback_failed": "ошибка отката|rollback failed",
    "error": "ошибка проверки|check failed",
    "stale": "проверка просрочена|check overdue",
    "unknown": "нет данных|unknown",
}


def installed():
    return (drive_delta.ROOT / "ops.enabled").is_file()


def overdue(d, seconds):
    if d.get("attempt"):
        return now() - d["attempt"] > seconds
    try:
        return now() - (drive_delta.ROOT / "ops.enabled").stat().st_mtime > seconds
    except OSError:
        return False


def read(name):
    try:
        with (drive_delta.ROOT / (name + ".json")).open("rb") as f:
            data = json.loads(f.read(2048))
        if isinstance(data, dict):
            result = {}
            for k, v in data.items():
                if (
                    k in ("at", "attempt", "checked", "count", "size", "free", "total")
                    and type(v) is int
                    and 0 <= v < 2**64
                ):
                    result[k] = v
                elif k == "recent" and isinstance(v, list):
                    result[k] = [
                        pair
                        for pair in v[:6]
                        if isinstance(pair, list)
                        and len(pair) == 2
                        and all(type(n) is int and 0 <= n < 2**64 for n in pair)
                    ]
                elif k in ("error", "ok") and type(v) is bool:
                    result[k] = v
                elif (
                    k == "state"
                    and isinstance(v, str)
                    and (
                        v in STATES
                        or (
                            name in ("snapshot", "integrity")
                            and v in ("running", "busy", "ok", "failed")
                        )
                    )
                ):
                    result[k] = v
                elif (
                    k == "reason" and isinstance(v, str) and re.fullmatch("[a-zA-Z0-9_-]{1,48}", v)
                ):
                    result[k] = v
                elif k == "rev" and isinstance(v, str) and re.fullmatch("[a-f0-9]{8}", v):
                    result[k] = v
            return result
    except (ValueError, OSError, RecursionError):
        pass
    return {}


def stamp(t):
    return (
        datetime.fromtimestamp(t, LOCAL).strftime("%d.%m %H:%M %Z")
        if type(t) is int and 0 < t < 253402290000
        else "—"
    )


def size_label(n):
    if n is None:
        return "—"
    if n < 1024:
        return f"{n} B"
    if n < 2**20:
        return f"{n / 1024:.1f} KiB"
    if n >= 2**30:
        return f"{n / 2**30:.2f} GiB"
    return f"{n / 2**20:.1f} MiB"


def inventory(tr):
    d = read("inventory")
    if not d:
        return tr("ZIP · нет инвентаризации|ZIP · no inventory")
    lines = []
    if d.get("error") or not 0 <= now() - d.get("at", 0) <= 1800:
        lines.append(tr("⚠️ Проверка Drive неактуальна|⚠️ Drive audit overdue or failed"))
        if d.get("reason"):
            lines.append(
                tr(
                    {
                        "probe_not_prepared": "Нет пробного ZIP|Probe not prepared",
                        "changes_missing_probe_pending": "Нет Changes · ожидается загрузка пробы|Changes missing · probe pending",
                        "changes_missing_after_upload": "Не найдена Changes после загрузки|Changes not found after upload",
                        "no_receipt": "Нет подтверждения ZIP|No ZIP receipt",
                        "zip_hash_mismatch": "Не совпадает SHA-256|SHA-256 mismatch",
                        "zip_not_unique_or_missing": "ZIP не найден или дублируется|Missing or duplicate ZIP",
                    }.get(d["reason"], d["reason"])
                )
            )
    if "count" in d:
        lines.append(f"ZIP · {d['count']} · {size_label(d.get('size'))} · {stamp(d.get('at'))}")
        if d.get("checked"):
            lines.append(tr("SHA-256 ✓ · пакет от |SHA-256 ✓ · batch from ") + stamp(d["checked"]))
        lines.append(
            tr("Свободно на Drive · |Drive free · ")
            + (f"{d['free'] / 2**30:.2f} GiB" if "free" in d else "—")
        )
    return "\n".join(lines)


def release():
    d = read("release")
    state = d.get("state", "unknown")
    if d.get("error"):
        state = "error"
    if installed() and overdue(d, 2700):
        state = "stale"
    return d, state if state in STATES else "unknown"


def dashboard(bot, detailed=False):
    tr = bot.tr
    disk = shutil.disk_usage("/")
    d, state = release()
    update = tr("Обновления|Updates") + " · " + tr(STATES[state]) + " " + d.get("rev", "")
    if not detailed:
        summary = tr("Диск|Disk") + f" · {disk.used * 100 // disk.total}%"
        if drive_delta.enabled():
            count = bot.val("select count(*) from drive_delta")
            summary += tr(f"   ·   Очередь ZIP: {count}|   ·   ZIP queue: {count}")
            if (drive_delta.ROOT / "minute.error").exists():
                summary += " ⚠️"
        return summary + "\n" + update
    lines = [
        tr("Диск сервера|Server disk")
        + f" · {disk.used * 100 // disk.total}% · {disk.free / 2**30:.1f} GiB "
        + tr("свободно|free")
    ]
    if drive_delta.enabled():
        snap = drive_status.snapshot() or {}
        receipt = drive_delta.receipt()
        stale = not 0 <= now() - snap.get("at", 0) <= 5400
        lines.append(
            ("⚠️ " if stale else "")
            + tr("Полная копия|Full snapshot")
            + f" · {snap.get('slot', '—')} · {stamp(snap.get('at'))}"
        )
        count = bot.val("select count(*) from drive_delta")
        check = " ✓" if receipt.get("verified") is True else ""
        lines.append(
            f"ZIP{check} · {stamp(receipt.get('at'))} · " + tr("очередь |pending ") + str(count)
        )
        if (drive_delta.ROOT / "minute.error").exists():
            lines.append(tr("⚠️ Ошибка передачи ZIP|⚠️ ZIP transfer failed"))
        lines.append(inventory(tr))
    lines.append(update)
    if d.get("error") and d.get("reason"):
        lines.append(d["reason"])
    lines.append(tr("Проверка|Check") + " · " + stamp(d.get("attempt")))
    rec = read("recovery")
    if rec:
        lines.append(
            tr("Перезапуск|Restart")
            + " · "
            + stamp(rec.get("at"))
            + (" ✓" if rec.get("ok") else " ⚠️")
        )
    return "\n".join(lines)


def notify(bot):
    def capacity(key, label, free, total):
        used = 100 - free * 100 / total if total else 0
        level = next((n for n in (95, 90, 80) if used >= n), 0)
        if level or free < 2**30:
            bot.alert(
                f"capacity_{key}_{level}",
                f"⚠️ {label}: свободно {free / 2**30:.2f} ГиБ.|⚠️ {key}: {free / 2**30:.2f} GiB free.",
            )

    disk = shutil.disk_usage("/")
    capacity("server", "Сервер", disk.free, disk.total)
    if bot.val("select 1 from jobs where due<%s limit 1", now() - 300):
        bot.alert("stalled_jobs", "Доставка задержана более 5 мин.|Delivery delayed over 5 min.")
    if not installed():
        return
    d, state = release()
    if state == "updated":
        rev = d.get("rev", "—")
        bot.alert(
            "release_updated",
            f"✅ Версия {rev} запущена и проверена.|✅ Release {rev} started and verified.",
        )
    if state not in ("current", "updated", "waiting", "unknown"):
        ru, en = STATES[state].split("|")
        bot.alert("release_" + state, f"Обновления: {ru}.|Updates: {en}.")
    rec = read("recovery")
    if now() - rec.get("at", 0) < 900:
        bot.alert(
            "ops_restart",
            "Сработал автоперезапуск. Проверьте «Система».|Recovery triggered. Check System.",
        )
    if not drive_delta.enabled():
        return
    daily = read("daily")
    if daily.get("error") and 0 <= now() - daily.get("attempt", 0) < 3600:
        bot.alert("daily_failed", "Ошибка суточного архива: /gdrive|Daily archive failed: /gdrive")
    inv = read("inventory")
    if inv.get("error") or overdue(inv, 1800):
        bot.alert("inventory", "Проверьте аудит ZIP: /gdrive|Check ZIP audit: /gdrive")
    if "free" in inv:
        capacity("Drive", "Drive", inv["free"], inv.get("total"))
    if inv.get("count", 0) >= 10000:
        bot.alert(
            "zip_count",
            "На Диске ≥10 000 ZIP. Проверьте /gdrive|Drive has ≥10,000 ZIPs. Check /gdrive",
        )
    snap = drive_status.snapshot() or {}
    if now() - snap.get("at", 0) > 5400:
        bot.alert("full_stale", "Нет свежей полной копии: /gdrive|Full snapshot overdue: /gdrive")
    try:
        delayed = now() - drive_delta.PENDING.stat().st_mtime > 300
    except OSError:
        delayed = False
    if (
        delayed
        or (drive_delta.ROOT / "minute.error").exists()
        or bot.val(
            "select 1 from drive_delta d join events e on e.id=d.event where e.received<%s limit 1",
            now() - 300,
        )
        or not bot.val("select 1 from health where k='delta' and t>%s", now() - 300)
    ):
        bot.alert(
            "delta_stalled",
            "Ошибка или задержка минутной архивации: /gdrive|Minute backup error or delay: /gdrive",
        )


def drive_page(bot, action):
    tr = bot.tr
    t = now()
    inv = read("inventory")
    hourly = (drive_delta.ROOT / "hourly").is_file()
    if action == "diagnostics":
        return drive_status.report(tr, t, drive_delta.summary(bot) + "\n" + inventory(tr))
    if action == "settings":
        return (
            tr("⚙️ Настройки · UTC+3|⚙️ Settings · UTC+3")
            + "\n\n"
            + tr(
                "Изменения · каждую минуту при наличии данных|Changes · every minute when data is available"
            )
            + "\n"
            + (
                tr("Полная копия · в начале часа|Full backup · top of the hour")
                if hourly
                else tr("Полная копия · прежний график|Full backup · previous schedule")
            )
            + "\n"
            + tr("Сверка Drive|Drive audit")
            + " · "
            + (tr("каждые 10 мин|every 10 min") if "recent" in inv else "—")
            + "\n\n"
            + tr(
                "Расписание меняется на сервере. «Обновить» перечитывает статус без запуска копирования.|Schedule is managed on the server. Refresh reads status without starting a backup."
            )
        )
    if action == "archives":
        lines = [
            tr("📦 Архивы · создание ZIP · UTC+3|📦 Archives · ZIP creation · UTC+3"),
            tr("Сверка|Audit") + " · " + stamp(inv.get("at")),
        ]
        if inv.get("error") or not 0 <= t - inv.get("at", 0) <= 1800:
            lines.append(tr("⚠️ Нет свежей сверки|⚠️ No fresh audit"))
        for created, size in inv.get("recent", []):
            lines.append(drive_delta.clock(created) + " · " + size_label(size))
        if not inv.get("recent"):
            lines.append(tr("Список пока недоступен|List not available yet"))
        return "\n".join(lines)
    if action == "stats":
        return (
            tr("📊 Статистика · UTC+3|📊 Statistics · UTC+3")
            + "\n\n"
            + drive_delta.queue_status(bot)[0]
            + "\n\n"
            + inventory(tr)
            + "\n\n"
            + tr(
                "Сегодня — подтверждённые ZIP с изменениями с начала учёта. Список на Диске включает пробы.|Today counts confirmed change ZIPs since tracking began. Drive totals include probes."
            )
        )
    queue, warning = drive_delta.queue_status(bot)
    snap = drive_status.snapshot()
    state = drive_status.service_state()
    stale = not snap or not 0 <= t - snap["at"] <= (5400 if hourly else 1800)
    audit = inv.get("error") or not 0 <= t - inv.get("at", 0) <= 1800
    warning = warning or stale or audit or state in ("failed", "unknown")
    title = tr("☁️ Google Диск|☁️ Google Drive") + " · UTC+3"
    lines = [
        title,
        tr("🟠 Проверьте статус|🟠 Check status") if warning else tr("🟢 Работает|🟢 Operational"),
        "",
        queue,
        "",
        tr("Полная копия · раз в час|Full backup · hourly")
        if hourly
        else tr("Полная копия|Full backup"),
    ]
    if snap:
        minutes, seconds = divmod(snap["total"], 60)
        lines.append(
            ("⚠️ " if stale else "✓ ")
            + drive_delta.clock(snap["at"])
            + f" · ⏱ {minutes}:{seconds:02d}"
        )
    else:
        lines.append(tr("Нет подтверждения|Not verified yet"))
    if state != "idle":
        lines.append(
            tr(
                {
                    "running": "Идёт копирование|Backup in progress",
                    "unknown": "Служба недоступна|Service state unavailable",
                    "failed": "⚠️ Ошибка запуска|⚠️ Last run failed",
                }[state]
            )
        )
    if hourly:
        left = 3600 - t % 3600
        lines.append(
            tr("По плану|Scheduled")
            + " · "
            + datetime.fromtimestamp(t + left, LOCAL).strftime("%H:%M")
            + tr(f" · через {(left + 59) // 60} мин| · in {(left + 59) // 60} min")
        )
    lines.append("")
    lines.append(
        tr("Свободно|Free") + " · " + (f"{inv['free'] / 2**30:.2f} GiB" if "free" in inv else "—")
    )
    lines.append(
        ("⚠️ " if audit else "")
        + tr("Сверка Drive|Drive audit")
        + " · "
        + drive_delta.clock(inv.get("at"))
    )
    return "\n".join(lines)
