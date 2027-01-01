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
