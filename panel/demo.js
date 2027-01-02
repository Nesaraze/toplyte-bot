const names = [
  "Анна Смирнова @anna_smirnova",
  "Михаил Волков @mvolkov",
  "София Орлова @sofi_orl",
  "Алексей Ким @alexkim",
  "Мария Новикова @novikova",
  "Илья Козлов @ilia",
  "Елена Петрова @elena",
  "Никита Иванов @nik_iv",
  "Даниил Власов @dan",
  "Вера Васильева @vera",
  "Матвей Фомин @matvey",
  "Ольга Зайцева @olga",
];
const replies = [
  "",
  "Хорошо, до завтра!",
  "Голосовое сообщение",
  "Отправил всё на почту",
  "Фото",
  "Давай в пятницу в 18:00",
  "Спасибо за помощь 🙌",
  "Я уже в пути",
  "Как там наш проект?",
  "Забрала билеты",
  "Увидимся!",
  "До связи",
];
const accounts = ["@alex_morozov", "@maria_nvk", "@daniil_v"].map(
  (name, i) => ({ name, u: i + 1, pic: [7, 4, 8][i] }),
);
const now = new Date(Date.now() + 10800000),
  base =
    Date.UTC(
      now.getUTCFullYear(),
      now.getUTCMonth(),
      now.getUTCDate(),
      11,
      32,
    ) / 1000;
function historyFor(u, p) {
  let end = base - (p - 1) * 1340 - (u - 1) * 1200;
  const list =
    u === 1 && p === 1
      ? [
          ["Поедем в горы в июне?", 0, "edit"],
          ["В июле тоже можно", 0, "del"],
          ...[14, 13, 12, 11, 10].map((pic, i) => ["", i % 2, "photo", pic]),
          ["Привет! Как поездка? 😊", 1],
          ["Привет! Тут невероятно красиво 😍", 0],
          ["Посмотри, какой вид с берега!", 0, "photo", 9],
          ["Вау! Как на открытке 🏔️", 1],
          ["", 0, "voice"],
          ["А где это вы сейчас?", 1],
          ["На озере Брайес, в Италии 🇮🇹", 0],
        ]
      : [
          ["Привет! Как дела?", 1],
          ["Привет! Всё отлично, а у тебя?", 0],
          ["Всё хорошо! Есть планы на выходные?", 1],
          ["Можем прогуляться у озера", 0],
          ["Давай, буду рад!", 1],
          [
            p === 3 || p === 5 ? "" : replies[p - 1] || "До завтра!",
            0,
            p === 3 ? "voice" : p === 5 ? "photo" : "",
            10,
          ],
        ];
  return list
    .map(([text, out, type, pic], i) => ({
      id: i + 1,
      text,
      out: !!out,
      t: end - (list.length - 1 - i) * 60 - (i < list.length - 7 ? 86400 : 0),
      edited: type === "edit",
      deleted: type === "del",
      kind: ["photo", "voice"].includes(type) ? type : "",
      src:
        type === "photo"
          ? `/demo/${pic}.webp`
          : type === "voice"
            ? "/demo/lake.wav"
            : "",
    }))
    .reverse();
}
export function demo({ op, u, p, before }) {
  if (op === "directory") {
    const t = Math.floor(Date.now() / 1000);
    return [
      "@alex_morozov",
      "@maria_nvk",
      "@daniil_v",
      "@anna_smirnova",
      "@ilya_kozlov",
      "@sofi_orl",
      "@mvolkov",
      "@elena_pet",
      "@alexkim",
      "@vera_vs",
      "@matvey_f",
      "@olga_z",
    ].map((name, i) => ({
      name,
      u: 804231657 + i * 62513791,
      pic: [7, 4, 8, 0, 5, 2, 1, 6, 3][i],
      joined: t - [84, 26, 47, 92, 34, 56, 33, 67, 80, 18, 10, 5][i] * 86400,
      latest:
        i === 11
          ? null
          : t -
            [
              60, 340, 680, 1920, 3780, 5050, 13000, 43000, 89000, 160000,
              310000,
            ][i],
      chats: [12, 9, 6, 12, 4, 8, 12, 3, 9, 2, 1, 0][i],
      sent: [38, 21, 14, 25, 9, 8, 4, 0, 0, 0, 0, 0][i],
      connected: ![4, 7, 10].includes(i),
      access:
        i === 11
          ? "empty"
          : [4, 7, 10].includes(i)
            ? "offline"
            : [2, 5, 8, 9].includes(i)
              ? "locked"
              : "open",
    }));
  }
  if (u >= 804231657) u = 1 + (((u - 804231657) / 62513791) % 3);
  if (op === "drive") {
    const items = historyFor(u, p).slice(1);
    return { items, more: false, at: items[0].t, version: "demo" };
  }
  if (op === "accounts")
    return accounts.map((a) => {
      const list = demo({ op: "chats", u: a.u });
      return {
        ...a,
        chats: list.length,
        messages: list.reduce((n, c) => n + c.n, 0),
      };
    });
  if (op === "chats")
    return names
      .map((name, i) => {
        const a = historyFor(u, i + 1);
        return { p: i + 1, name, pic: i < 9 ? i : null, n: a.length, ...a[0] };
      })
      .slice((u - 1) * 3);
  return {
    items: historyFor(u, p).filter((m) => !before || m.id < before),
    more: false,
  };
}
