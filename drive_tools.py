"""Owner-only views. No network or privileged commands in Telegram handlers."""

import json

import drive_delta
import monitoring
from core import D, day_start, now


def history():
    try:
        with (drive_delta.ROOT / "drive-history.json").open("rb") as f:
            data = json.loads(f.read(8192))
        samples = {}
        for t, size, free, total in data["samples"][-31:]:
            if type(t) is int and 0 < t <= now() and type(size) is int and size >= 0:
                valid = (
                    all(type(v) is int and 0 <= v < 2**64 for v in (free, total)) and free <= total
                )
                samples[day_start(t)] = (t, size, free if valid else None, total if valid else None)
        full = [
            (t, slot, duration)
            for t, slot, duration in data["snapshots"][-30:]
            if type(t) is int
            and 0 < t <= now()
            and slot in ("A", "B")
            and type(duration) is int
            and 0 <= duration < D
        ]
        audits = [
            (t, ok, checked)
            for t, ok, checked in data.get("audits", [])[-5:]
            if type(t) is int and type(ok) is bool
        ]
        return samples, full, audits
    except (KeyError, ValueError, TypeError, OSError, RecursionError):
        return {}, [], []


def chart(tr, samples, days):
    start = day_start(now()) - (days - 1) * D
    rows = [samples.get(start + i * D) for i in range(days)]
    used = any(row and row[2] is not None for row in rows)
    points = [
        None if not row else (row[3] - row[2] if row[2] is not None else None) if used else row[1]
        for row in rows
    ]
    values = [v for v in points if v is not None]
    title = tr("Занято на Диске|Drive used") if used else tr("Объём ZIP|ZIP storage")
    if not values:
        return title + " · —"
    low, high = min(values), max(values)
    graph = "".join(
        "·" if v is None else "▁▂▃▄▅▆▇█"[(v - low) * 7 // max(1, high - low)] for v in points
    )
    return (
        f"{title} · {days} "
        + tr("дн.|days")
        + "\n"
        + graph
        + "\n"
        + monitoring.size_label(values[0])
        + " → "
        + monitoring.size_label(values[-1])
    )


def forecast(tr, samples):
    points = sorted(
        row for row in samples.values() if row[2] is not None and now() - row[0] <= 30 * D
    )
    if (
        len(points) < 3
        or points[-1][0] - points[0][0] < D
        or now() - points[-1][0] > 1800
        or len({row[3] for row in points}) != 1
    ):
        return tr("Нужны свежие данные за ≥ 3 дня|Need current data for ≥ 3 days")
    growth = points[0][2] - points[-1][2]
    if growth <= 0:
        return tr("Расход места не растёт|No net growth")
    days = points[-1][2] * (points[-1][0] - points[0][0]) // (growth * D)
    return (
        tr(f"Осталось ≈ {days} дн.|≈ {days} days remaining")
        if days
        else tr("Менее суток|Less than one day")
    )


def analytics(bot):
    tr = bot.tr
    samples, _, _ = history()
    lines = [tr("📈 Хранилище · UTC+3|📈 Storage · UTC+3"), ""]
    for days in (7, 30):
        lines.extend([chart(tr, samples, days), ""])
    lines.extend(
        [
            tr("· нет замера · шкала мин–макс|· missing · scale min–max"),
            tr("Прогноз по общей квоте|Account quota forecast"),
            forecast(tr, samples),
            "",
            tr("Период · сообщения / файлы / ZIP|Period · messages / files / ZIPs"),
        ]
    )
    since = bot.val("select t from health where k='delta_tracking'")
    for days, label in [(1, "Сегодня|Today"), (7, "7 дней|7 days"), (30, "30 дней|30 days")]:
        start = day_start(now()) - (days - 1) * D
        r = bot.one(
            "select count(*) n, sum(messages) m, sum(files) f from drive_batches where confirmed between %s and %s",
            start,
            now(),
        )
        values = f"{r['m'] or 0} / {r['f'] or 0} / {r['n']}" if since or r["n"] else "—"
        lines.append(tr(label) + " · " + values)
    lines.extend(
        [
            "",
            tr("Подтверждённые пакеты с |Confirmed batches since ") + monitoring.stamp(since),
            tr("Сообщение считается один раз в каждом ZIP.|Messages counted once per ZIP."),
        ]
    )
    return "\n".join(lines)


def request(kind, tr):
    if kind not in ("snapshot", "integrity") or not all(
        (drive_delta.ROOT / name).is_file() for name in ("hourly", "drive-tools.enabled")
    ):
        return tr("Установите помощник Drive|Install Drive tools")
    for job in ("snapshot", "integrity"):
        status = monitoring.read(job)
        if status.get("state") == "running" and now() - status.get("attempt", 0) < 5400:
            return tr("Дождитесь завершения текущей задачи|Wait for the active task")
    wait = monitoring.read(kind).get("attempt", 0) + (1800 if kind == "snapshot" else 300) - now()
    if wait > 0:
        return tr(f"Повтор через {(wait + 59) // 60} мин|Retry in {(wait + 59) // 60} min")
    try:
        with (drive_delta.SPOOL / ("request-" + kind)).open("xb"):
            pass
    except FileExistsError:
        return tr("Запрос уже в очереди|Already queued")
    except OSError:
        return tr("Очередь недоступна|Queue unavailable")
    return tr("Запрос принят. Обновите статус через минуту.|Queued. Refresh in a minute.")


def log(tr):
    _, snapshots, audits = history()
    lines = [tr("🕘 История · UTC+3|🕘 History · UTC+3")]
    states = {
        "ok": "✓",
        "busy": "уже выполнялась|already running",
        "running": "в работе|running",
        "failed": "⚠️ ошибка|⚠️ failed",
    }
    for kind, label in [
        ("snapshot", "Ручная копия|Manual backup"),
        ("integrity", "Проверка|Integrity"),
    ]:
        d = monitoring.read(kind)
        status = tr(states.get(d.get("state"), "—"))
        t = d.get("at", d.get("attempt"))
        if (drive_delta.SPOOL / ("request-" + kind)).exists():
            t = None
            status = tr("в очереди|queued")
        lines.append(tr(label) + " · " + status + " · " + drive_delta.clock(t))
        if kind == "integrity" and d.get("checked"):
            lines.append("SHA-256 ✓ · ZIP " + drive_delta.clock(d["checked"]))
    lines.extend(["", tr("Суточный архив · 03:30|Daily archive · 03:30")])
    d = monitoring.read("daily")
    if d.get("error"):
        lines.append(tr("⚠️ Ошибка сборки|⚠️ Packaging failed") + " · " + d.get("reason", "—"))
    elif d.get("at"):
        lines.append(
            drive_delta.clock(d["at"])
            + " · "
            + (
                f"✓ {d['count']} ZIP · " + monitoring.size_label(d.get("size"))
                if d.get("count")
                else tr("Нет ZIP|No ZIPs")
            )
        )
    else:
        lines.append("—")
    lines.extend(["", tr("Проверенные полные копии|Verified full backups")])
    for t, slot, duration in reversed(snapshots[-10:]):
        lines.append(f"✓ {slot} · {drive_delta.clock(t)} · {duration // 60}:{duration % 60:02d}")
    if not snapshots:
        lines.append("—")
    if audits:
        lines.extend(["", tr("Сверка Drive · результат|Drive audit · result")])
        for t, ok, checked in reversed(audits):
            result = (
                "✓ ZIP " + drive_delta.clock(checked)[6:]
                if ok and checked
                else tr("⚠️ ошибка|⚠️ failed")
            )
            lines.append(drive_delta.clock(t) + " · " + result)
    lines.extend(
        [
            "",
            tr(
                "Проверка: LATEST и последний подтверждённый ZIP, не вся история.|Check covers LATEST and the last confirmed ZIP, not all history."
            ),
        ]
    )
    return "\n".join(lines)


def panel(bot, action):
    tr = bot.tr
    notice = ""
    if action in ("snapshot", "integrity"):
        notice = request(action, tr) + "\n\n"
        action = "history"
    pages = {
        "stats": "📊 Статистика|📊 Statistics",
        "archives": "📦 Архивы|📦 Archives",
        "diagnostics": "🔍 Диагностика|🔍 Diagnostics",
        "settings": "⚙️ Настройки|⚙️ Settings",
    }
    parent = {"analytics": "stats", "history": "archives", "confirm": "history"}
    buttons = []
    if action == "confirm":
        text = tr(
            "Создать полную копию сейчас?\n\nЗапустится обычная ротация A/B. Повтор — через 30 минут.|Create full backup now?\n\nThis rotates A/B slots normally. Retry after 30 minutes."
        )
        buttons = [("✅ Создать|✅ Create", ["gdrive", "snapshot"])]
    elif action == "analytics":
        text = analytics(bot)
    elif action == "history":
        text = notice + log(tr)
        buttons = [
            ("📦 Создать копию сейчас|📦 Back up now", ["gdrive", "confirm"]),
            ("🔍 Проверить целостность|🔍 Check integrity", ["gdrive", "integrity"]),
        ]
    else:
        text = monitoring.drive_page(bot, action)
        if action == "stats":
            buttons = [
                ("📈 7 / 30 дней и прогноз|📈 7 / 30 days & forecast", ["gdrive", "analytics"])
            ]
        elif action == "archives":
            buttons = [("🕘 История и управление|🕘 History & controls", ["gdrive", "history"])]
        elif action not in pages:
            action = None
            buttons = [(label, ["gdrive", key]) for key, label in pages.items()]
    grid = [2, 2] if not action else [1] * len(buttons)
    if action != "confirm":
        buttons.append(("🔄 Обновить|🔄 Refresh", ["gdrive", action] if action else ["gdrive"]))
    back = ["gdrive", parent[action]] if action in parent else ["gdrive"] if action else ["admin"]
    buttons.append(("‹ Назад|‹ Back", back))
    return bot.say(text, buttons, grid=grid + [2], root=True, heading=True)
