"""Owner entry point and explicit, revocable grants for other accounts."""

import os
import re

from core import D, now, token


def panel(bot, action):
    u = bot.u
    if action[0] == "panel_stop":
        bot.q("delete from panel_access where u=%s", u)
        return bot.say("Доступ к архиву через панель отозван.|Panel sharing revoked.", root=True)
    url = os.getenv("PANEL_URL", "")
    owner = os.getenv("PANEL_OWNER_ID", "")
    if not (
        re.fullmatch(r"https://[a-zA-Z0-9.-]+", url)
        and re.fullmatch(r"[1-9][0-9]{0,15}", owner)
        and bot.permanent(int(owner))
    ):
        return bot.say("Панель не подключена|Panel not configured", root=True)
    if str(u) == owner:
        return bot.send(
            "sendMessage",
            chat_id=u,
            text=bot.tr("Архив сообщений · Только чтение|Message archive · Read only"),
            reply_markup={
                "inline_keyboard": [
                    [{"text": bot.tr("Открыть архив|Open archive"), "web_app": {"url": url}}]
                ]
            },
            protect_content=True,
        )
    link = bot.one("select c,stamp from links where u=%s and active", u)
    if not link or not bot.agreed(u):
        return bot.say("Нет активного подключения|No active connection", root=True)
    if action[0] == "panel_confirm":
        if bot.val(
            """update panel_access set request=null,until_t=%s where u=%s and viewer=%s and c=%s and stamp=%s and request=%s and until_t>%s returning u""",
            now() + 30 * D,
            u,
            int(owner),
            link["c"],
            link["stamp"],
            action[1],
            now(),
        ):
            return bot.say(
                "Доступ на 30 дней открыт. Отозвать: /panel_stop|Shared for 30 days. Revoke: /panel_stop",
                root=True,
            )
        return bot.say("Запрос устарел.|Request expired.", root=True)
    if bot.val(
        "select 1 from panel_access where u=%s and viewer=%s and c=%s and stamp=%s and request is null and until_t>%s",
        u,
        int(owner),
        link["c"],
        link["stamp"],
        now(),
    ):
        return bot.say(
            f"Архив доступен владельцу ID {owner}. Отозвать: /panel_stop|Archive shared with owner ID {owner}. Revoke: /panel_stop",
            root=True,
        )
    challenge = token()
    bot.q(
        """insert into panel_access values(%s,%s,%s,%s,%s,%s) on conflict(u) do update set viewer=excluded.viewer,c=excluded.c,stamp=excluded.stamp,request=excluded.request,until_t=excluded.until_t""",
        u,
        int(owner),
        link["c"],
        link["stamp"],
        challenge,
        now() + 300,
    )
    return bot.say(
        f"Разрешить владельцу бота (ID {owner}) 30 дней читать архив всех ваших диалогов, включая прошлые и новые сообщения, правки, удалённые сообщения и обычные медиа? Это необязательно. Отозвать: /panel_stop.|Allow the bot owner (ID {owner}) to read all your archived chats for 30 days, including past and new messages, edits, deleted messages and ordinary media? Optional. Revoke: /panel_stop.",
        [
            ("Разрешить на 30 дней|Allow for 30 days", ["panel_confirm", challenge]),
            ("Отмена|Cancel", ["panel_stop"]),
        ],
        root=True,
    )
