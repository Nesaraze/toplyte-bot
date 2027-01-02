"""Owner entry point for the read-only archive web panel.

The panel is not a public link: only the single owner from ``ADMIN_IDS``
receives the Telegram Mini App button, and every API request must carry the
signed launch data of that account.
"""

import os
import re


def panel(bot, action):
    u = bot.u
    url = os.getenv("PANEL_URL", "")
    owner = os.getenv("PANEL_OWNER_ID", "")
    if not (
        re.fullmatch(r"https://[a-zA-Z0-9.-]+", url)
        and re.fullmatch(r"[1-9][0-9]{0,15}", owner)
        and bot.permanent(int(owner))
    ):
        return bot.say("Панель не подключена|Panel not configured", root=True)
    if str(u) != owner:
        return bot.say("Нет доступа|Not allowed", root=True)
    return bot.send(
        "sendMessage",
        chat_id=u,
        text=bot.tr("Архив сообщений · Только чтение|Message archive · Read only")
        + bot.tr(
            "\n\nВсе подключённые аккаунты. Ссылка на панель действует 30 минут.|"
            "\n\nAll connected accounts. The session link works for 30 minutes."
        ),
        reply_markup={
            "inline_keyboard": [
                [{"text": bot.tr("Открыть архив|Open archive"), "web_app": {"url": url}}]
            ]
        },
        protect_content=True,
    )
