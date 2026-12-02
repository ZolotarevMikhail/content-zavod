#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Этап 0 «Контент-завода»: поиск в интернете тем-кандидатов
по теме из config.json.

Что делает:
  1. Читает config.json (источники, ключевые слова).
  2. Забирает RSS-ленты и открытые страницы Telegram-каналов
     (t.me/s/...) — без ключей.
  3. Фильтрует по теме, убирает дубли.
  4. Сохраняет результат в candidates.json.
Дальше кандидатов суммирует и оценивает Claude по рубрике
(config/rubrica.md).

Запуск:  python3 scripts/sbor.py           (обычный, с охранником-недопуском)
         python3 scripts/sbor.py --сейчас  (принудительный, охранник обойдён)
"""

import contextlib
import fcntl
import html
import json
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path

import publish  # noqa: E402  (единая сеть: download через publish._get)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
CONFIG_FILE = ROOT / "config.json"
OUT_FILE = ROOT / "candidates.json"
ARCHIVE_FILE = ROOT / "архив-тем.json"
ARCHIVE_LOCK_FILE = ROOT / "архив-тем.lock"
STAMP_FILE = ROOT / "последний-сбор.txt"

# Расписание дёргает скрипт каждые 15 минут (чтобы поймать пробуждение Mac
# в любое время дня), а полноценный сбор нужен не чаще раза в сутки.
# Охранник: с последнего успешного сбора прошло меньше COOL_DOWN_HOURS — тихо
# выходим. 24 часа = гарантия «не чаще одного сбора в календарный день».
# Запуск вручную с флагом --сейчас охранник обходит.
COOL_DOWN_HOURS = 24

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"


def fetch(url: str) -> bytes | None:
    """Скачать страницу (2 попытки с паузой). При неудаче — None, не падаем.

    Сеть — единая точка проекта (publish._get); здесь только параметры
    источника и свой отчёт об ошибке."""
    data, err = publish._get(url, timeout=15, user_agent=UA, attempts=2,
                             pause=3)
    if data is None:
        print(f"  ! не удалось скачать {url}: {err or 'причина неизвестна'}")
    return data


def strip_html(text: str) -> str:
    """Теги убрать, HTML-сущности (&nbsp; и т.п.) расшифровать.

    Сначала теги, потом сущности: расшифровка до чистки могла бы
    превратить &lt;b&gt; в новый тег и испортить текст."""
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_rss(url: str) -> list[dict]:
    data = fetch(url)
    if not data:
        return []
    items = []
    try:
        root = ET.fromstring(data)
        for item in root.iter("item"):
            title = strip_html(item.findtext("title") or "")
            link = (item.findtext("link") or "").strip()
            desc = strip_html(item.findtext("description") or "")[:500]
            pub = (item.findtext("pubDate") or "").strip()
            # Habr отдаёт служебные заголовки
            # («Пост @автор — хаб — дата»), осмысленный текст —
            # в description: берём оттуда первую фразу
            if title.startswith("Пост @") and desc:
                first = re.split(
                    r"[.!?](?:\s|$)", desc, maxsplit=1)[0].strip()
                title = (first[:100] + "…") if len(first) > 100 \
                    else (first or title)
            if title and link:
                items.append({"title": title, "url": link,
                              "summary": desc, "source": url, "date": pub})
    except ET.ParseError as e:
        print(f"  ! RSS не разобрался ({url}): {e}")
    return items


def parse_tg_channel(name: str) -> list[dict]:
    data = fetch(f"https://t.me/s/{name}")
    if not data:
        return []
    html = data.decode("utf-8", errors="ignore")
    items = []
    # блок сообщения: текст поста + ссылка на конкретный пост
    for m in re.finditer(
        r'tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>.*?'
        r'href="https://t\.me/%s/(\d+)"' % re.escape(name),
        html, re.S,
    ):
        text = strip_html(m.group(1))
        if text:
            items.append({
                "title": text[:150],
                "url": f"https://t.me/{name}/{m.group(2)}",
                "summary": text[:500],
                "source": f"tg:{name}",
                "date": "",
            })
    return items


def язык_темы(item: dict) -> str:
    """Язык записи: «en», если доля кириллицы в тексте меньше 60%.

    Раньше английские темы отсеивались целиком (не_русский, 06.11.2026) —
    международные новости не попадали в выдачу вовсе (250+ английских
    записей в сборе 02.12 — и ноль в топе). Теперь запись остаётся
    с пометкой языка; перевод — на шаге Claude-отбора (этап 3 плана)."""
    text = item["title"] + " " + item.get("summary", "")[:300]
    буквы = [c for c in text.lower() if c.isalpha()]
    if not буквы:
        return "ru"
    кириллица = sum(1 for c in буквы if 0x400 <= ord(c) <= 0x4FF)
    return "en" if кириллица / len(буквы) < 0.6 else "ru"


# Ключевые слова-целиком: «ии» не должно ловить «России», «ai» — «said».
EXACT_WORDS = {
    "ии", "ai", "llm", "gpt", "chatgpt", "claude", "gemini", "deepfake",
    "artificial intelligence", "machine learning", "вайбкодинг",
}


def паттерн_ключа(keyword: str) -> str:
    """Regex ключевого слова с границей слова (этап 1 плана, 02.12.2026).

    Подстрочное сравнение («ии» in text) давало мусор в топе: ловило
    «России», «подразделения», МРОТ; «агент» ловило «агентство».
    Граница в начале — всегда; в конце — для слов-целиком; остальным
    (основам вроде «нейросет») разрешаем суффикс: «нейросети»."""
    начало = r"(?<![а-яёa-z0-9])" + re.escape(keyword)
    if keyword == "агент":
        return начало + r"(?!ств)\w*"
    if keyword in EXACT_WORDS:
        return начало + r"(?![а-яёa-z0-9])"
    return начало + r"\w*"


def on_topic(item: dict, patterns: list) -> bool:
    """True — запись по теме (ключевые слова с границей слова)."""
    text = (item["title"] + " " + item["summary"]).lower()
    return any(p.search(text) for p in patterns)


# Термины, понятные только специалистам: широкая аудитория такое пролистает.
JARGON = [
    "llm", "gpt-4", "gpt-5", "transformer", "бенчмарк", "benchmark",
    "open-source", "опенсорс", "инференс", "fine-tuning", "файнтюн",
    "датасет", "gpu", "видеокарт", "rlhf", "токен", "api", "agent sdk",
    "веса модели", "дистилл", "moе", "диффузи", "diffusion", "latency",
    "контекстное окно", "мультимодальн",
]
# Сигналы «живой» темы для не-специалиста: люди, деньги, последствия.
# Английские слова — для международных источников (добавлены 23.10.2026).
BROAD = [
    "человек", "люд", "врач", "юрист", "школ", "студент", "дет",
    "деньг", "млрд", "миллион", "работу", "зарплат", "запрет", "запрет",
    "штраф", "суд", "смерт", "мозг", "тело", "животн", "обман", "краж",
    "боятся", "страх", "впервые", "рекорд", "назвал", "показал",
    "people", "human", "doctor", "lawyer", "school",
    "student", "child", "kid", "money", "billion", "million", "job",
    "worker", "ban", "banned", "court", "sue", "lawsuit", "fine",
    "scientist", "study", "first", "record", "warn", "deat", "brain",
]


def score(item: dict) -> int:
    """Предварительная оценка: 1 — тема для широкой аудитории, 0 — узкая."""
    text = (item["title"] + " " + item["summary"]).lower()
    s = 0
    jargon = sum(1 for t in JARGON if t in text)
    s -= min(jargon, 3)
    s += min(sum(1 for t in BROAD if t in text), 2)
    n = len(item["title"])
    if 30 <= n <= 120:
        s += 1  # внятный заголовок — признак понятной темы
    elif n > 160:
        s -= 1
    return s


# Этап 3 переделки отбора (02.12.2026): эмбеддинг-отбор на локальной
# модели nomic-embed-text (Ollama на Mac).  Калибровка пробником:
# точные повторы ~1.0 (выбрасываем), серии похожих статей 0.79–0.85 —
# разные события (НЕ дубли), «один жанр» 0.65–0.75 (анти-повтор).
# Пороги живут в config.json → раздел «эмбеддинги».
DEFAULTS_ЭМБЕДДИНГИ = {
    "модель": "nomic-embed-text",
    "адрес": "http://127.0.0.1:11434/api/embed",
    "порог_дубля": 0.88,
    "порог_антиповтор": 0.68,
    "недель": 6,
}


def текст_темы(row: dict) -> str:
    """Текст темы для эмбеддинга: заголовок + начало описания."""
    return (row["title"] + " " + row.get("summary", "")[:300]).strip()


def косинус(a: list, b: list) -> float:
    """Косинусная близость (чистый Python, numpy в проект не ставим)."""
    числитель = sum(x * y for x, y in zip(a, b))
    длина_a = sum(x * x for x in a) ** 0.5
    длина_b = sum(x * x for x in b) ** 0.5
    if not длина_a or not длина_b:
        return 0.0
    return числитель / (длина_a * длина_b)


def эмбеддинги(texts: list[str], модель: str, адрес: str) -> list:
    """Координаты текстов через Ollama (локальный, без внешних запросов)."""
    req = urllib.request.Request(
        адрес,
        data=json.dumps({"model": модель, "input": texts}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.load(resp)
    векторы = data.get("embeddings")
    if not векторы or len(векторы) != len(texts):
        raise ValueError(f"Ollama вернул {len(векторы or [])} векторов "
                         f"на {len(texts)} текстов")
    return векторы


def отбор_эмбеддингами(candidates: list[dict], настрой: dict,
                       archive: list[dict]) -> list[dict]:
    """Эмбеддинг-этап: 1) уже виденные (≈1.0 к архиву) — вон;
    2) дубли одного события внутри кандидатов — склеить; затем вызывающий
    код обрежет до лимита и пометит повторы жанра.

    Кандидаты приходят уже отсортированными по score() — первым в кластере
    остаётся лучший."""
    модель = настрой.get("модель", DEFAULTS_ЭМБЕДДИНГИ["модель"])
    адрес = настрой.get("адрес", DEFAULTS_ЭМБЕДДИНГИ["адрес"])
    порог_дубля = float(настрой.get("порог_дубля",
                                    DEFAULTS_ЭМБЕДДИНГИ["порог_дубля"]))

    векторы = эмбеддинги([текст_темы(r) for r in candidates], модель, адрес)

    # 1) тема уже в архиве (точный повтор, другой URL) — выбрасываем
    свежие = [r for r in archive
              if r.get("дата_добавления", "0000-00-00")
              >= (datetime.now()
                  - timedelta(weeks=int(настрой.get("недель",
                              DEFAULTS_ЭМБЕДДИНГИ["недель"]))))
              .strftime("%Y-%m-%d")]
    выброшено = []
    if свежие:
        архив_векторы = эмбеддинги([текст_темы(r) for r in свежие],
                                   модель, адрес)
        остался = []
        for i, (row, vec) in enumerate(zip(candidates, векторы)):
            best = max(косинус(vec, a) for a in архив_векторы)
            if best >= порог_дубля:
                выброшено.append(row["title"][:70])
            else:
                остался.append((row, vec, i))
        candidates = [row for row, _, _ in остался]
        векторы = [vec for _, vec, _ in остался]

    # 2) склейка дублей одного события внутри кандидатов
    дублей = 0
    кластеры: list[dict] = []  # {vec, ссылки}
    for row, vec in zip(candidates, векторы):
        for кластер in кластеры:
            if косинус(vec, кластер["vec"]) >= порог_дубля:
                кластер["дублёры"].append(row["url"])
                дублей += 1
                break
        else:
            кластеры.append({"vec": vec, "row": row, "дублёры": []})
    if выброшено or дублей:
        print(f"Эмбеддинги: выброшено уже виденных {len(выброшено)}, "
              f"склеено дублей {дублей}")
        for заголовок in выброшено[:3]:
            print(f"  × в архиве: {заголовок}")
    # дублёры прикладываются к выжившему кандидату (для отслеживаемости)
    result = []
    for кластер in кластеры:
        row = кластер["row"]
        if кластер["дублёры"]:
            row["дублёры"] = кластер["дублёры"]
        result.append(row)
    return result


def пометки_антиповтора(candidates: list[dict], настрой: dict,
                        archive: list[dict]) -> None:
    """Пометить кандидатов, чей жанр уже был в публикациях/архиве:
    row['жанр_повтор'] = {похожесть, архивная_тема, дата}. Без удаления —
    пометку видят бот и Claude-отбор (этап 2 плана)."""
    модель = настрой.get("модель", DEFAULTS_ЭМБЕДДИНГИ["модель"])
    адрес = настрой.get("адрес", DEFAULTS_ЭМБЕДДИНГИ["адрес"])
    порог = float(настрой.get("порог_антиповтор",
                              DEFAULTS_ЭМБЕДДИНГИ["порог_антиповтор"]))
    недель = int(настрой.get("недель", DEFAULTS_ЭМБЕДДИНГИ["недель"]))
    свежие = [r for r in archive
              if r.get("дата_добавления", "0000-00-00")
              >= (datetime.now() - timedelta(weeks=недель))
              .strftime("%Y-%m-%d")]
    if not свежие or not candidates:
        return
    архив_векторы = эмбеддинги([текст_темы(r) for r in свежие], модель, адрес)
    векторы = эмбеддинги([текст_темы(r) for r in candidates], модель, адрес)
    помечено = 0
    for row, vec in zip(candidates, векторы):
        best, bj = 0.0, -1
        for j, a in enumerate(архив_векторы):
            s = косинус(vec, a)
            if s > best:
                best, bj = s, j
        if best >= порог:
            row["жанр_повтор"] = {
                "похожесть": round(best, 2),
                "архивная_тема": свежие[bj]["title"][:120],
                "дата_в_архиве": свежие[bj].get("дата_добавления", ""),
            }
            помечено += 1
    if помечено:
        print(f"Анти-повтор жанра: помечено {помечено} из {len(candidates)}")


def was_recent() -> bool:
    """True, если последняя удачная сборка была недавно."""
    if "--сейчас" in sys.argv:
        return False
    if not STAMP_FILE.exists():
        return False
    try:
        метка = STAMP_FILE.read_text(encoding="utf-8").strip()
        last = datetime.fromisoformat(метка)
        return datetime.now() - last < timedelta(hours=COOL_DOWN_HOURS)
    except ValueError:
        return False


def touch_stamp() -> None:
    """Запомнить время удачного сбора — метку читает охранник was_recent()."""
    STAMP_FILE.write_text(
        datetime.now().isoformat(timespec="seconds"), encoding="utf-8",
    )


def load_archive() -> list[dict]:
    """Темы архива. Битый файл сохраняется как «-битый» (не молчаливая
    обнуленная история). Правки файла — только под блокировка_архива()."""
    if ARCHIVE_FILE.exists():
        try:
            return json.loads(ARCHIVE_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            битый = ARCHIVE_FILE.with_name(ARCHIVE_FILE.name.replace(
                ".json", "-битый.json"))
            ARCHIVE_FILE.replace(битый)
            print(f"Архив тем был бит — сохранён как {битый.name}")
    return []


@contextlib.contextmanager
def блокировка_архива():
    """Единое место правки архив-тем.json: sbor перезаписывает файл
    целиком раз в 15 минут, бот в тот же момент правит статусы — без
    блокировки правки затирали друг друга (ревью 30.10.2026).
    fcntl.flock дружит и бот, и launchd-сбор — обе стороны Python."""
    ARCHIVE_LOCK_FILE.touch(exist_ok=True)
    with ARCHIVE_LOCK_FILE.open("r") as замок:
        fcntl.flock(замок, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(замок, fcntl.LOCK_UN)


def _записать_архив(archive: list[dict]) -> None:
    """Запись архива одним местом: временный файл + переименование."""
    tmp = ARCHIVE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(archive, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(ARCHIVE_FILE)


def add_to_archive(items: list[dict]) -> None:
    """Дополнить архив тем лучшими темами дня.

    Решение Михаила 06.10.2026: ежедневно в архив кладём до 3 тем,
    повторы по ссылке не нужны, темы старше 6 месяцев без выбора
    удаляются."""
    with блокировка_архива():
        archive = load_archive()
        known = {row["url"] for row in archive}
        added = []
        for it in items:
            if it["url"] in known:
                continue
            known.add(it["url"])
            added.append({
                "дата_добавления": datetime.now().strftime("%Y-%m-%d"),
                "статус": "в архиве",
                "title": it["title"],
                "url": it["url"],
                "summary": it["summary"],
                "source": it["source"],
                "дата_публикации": it["date"],
            })
        archive.extend(added)

        # чистка: невыбранные темы старше полугода — вон
        предел = (datetime.now() - timedelta(days=183)).strftime("%Y-%m-%d")
        до_чистки = len(archive)
        archive = [
            row for row in archive
            if row.get("статус") == "выбрано"
            or row.get("дата_добавления", "0000-00-00") >= предел
        ]

        _записать_архив(archive)
    print(f"Архив тем: добавлено {len(added)}, всего {len(archive)} "
          f"(удалено просроченных: {до_чистки - len(archive)})")


def main() -> int:
    if was_recent():
        return 0
    if not CONFIG_FILE.exists():
        print(f"Нет файла {CONFIG_FILE.name} — положи рядом с scripts/")
        return 1
    cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    keywords = cfg["ключевые_слова"]
    sources = cfg["источники"]

    print(f"Сбор тем: {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    print(f"Тема: {cfg['тема']}")
    all_items: list[dict] = []
    errors = 0

    for url in sources.get("rss", []):
        print(f"RSS: {url}")
        got = parse_rss(url)
        if not got:
            errors += 1
        all_items.extend(got)
        print(f"  +{len(got)} записей")

    for name in sources.get("tg_каналы", []):
        print(f"TG: t.me/s/{name}")
        got = parse_tg_channel(name)
        if not got:
            errors += 1
        all_items.extend(got)
        print(f"  +{len(got)} записей")

    # фильтр по теме и дедупликация по ссылке
    # паттерны с границей слова собираются один раз (этап 1, 02.12.2026)
    patterns = [re.compile(паттерн_ключа(k), re.IGNORECASE) for k in keywords]
    seen, filtered, англ = set(), [], 0
    for it in all_items:
        if not on_topic(it, patterns):
            continue
        it["язык"] = язык_темы(it)
        if it["язык"] == "en":
            англ += 1
        if it["url"] in seen:
            continue
        seen.add(it["url"])
        filtered.append(it)

    # отбираем топ: дубли и повторы жанра — по эмбеддингам (этап 3),
    # недоступный Ollama — мягкий откат на старый отсекатель
    limit = int(cfg.get("правила", {}).get("лимит_тем", 10))
    filtered.sort(key=score, reverse=True)
    по_теме = len(filtered)
    настрой = {**DEFAULTS_ЭМБЕДДИНГИ, **cfg.get("эмбеддинги", {})}
    # эмбеддингам даём не все 1000+ тем, а первые по score 60 штук
    # (лимит Ollama на размер запроса; Claude-отбор смотрит тоже ≤60)
    выборка = int(cfg.get("эмбеддинги", {}).get(
        "выборка_до_эмбеддингов", 60))
    try:
        filtered = отбор_эмбеддингами(filtered[:выборка], настрой,
                                      load_archive())
    except Exception as exc:  # сеть/модель отстутствуют — работаем по-старому
        print(f"! эмбеддинги не работают ({exc.__class__.__name__}: {exc}) "
              f"— дубли отсекаются по URL, как раньше")
    filtered = filtered[:limit]
    try:
        пометки_антиповтора(filtered, настрой, load_archive())
    except Exception as exc:
        print(f"! анти-повтор не сработал ({exc.__class__.__name__}: {exc}) "
              f"— кандидаты без пометок, не критично")
    англ_в_топе = sum(1 for it in filtered if it["язык"] == "en")
    print(f"\nИтого собрано: {len(all_items)}, по теме: {по_теме} "
          f"(английских: {англ})")
    print(f"Оставлено лучших: {len(filtered)} (лимит {limit}, "
          f"английских в топе: {англ_в_топе}) — отбор по понятности")
    print("Топ-5 заголовков:")
    for it in filtered[:5]:
        print(f"  • {it['title'][:90]}")

    OUT_FILE.write_text(
        json.dumps(filtered, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"Сохранено: {OUT_FILE.name}")

    # первые 3 лучшие темы дня — в архив тем (для выбора 2 раза в неделю)
    add_to_archive(filtered[:3])

    if errors:
        print(f"Внимание: {errors} источник(ов) не ответили — не критично, "
              f"остальные собраны")
    if not all_items and errors:
        # все источники молчат (антибот, сеть) — это НЕ удачный сбор:
        # метку не ставим, следующий прогон попробует снова,
        # иначе сутки не будет ни одной темы
        print("Сбор не удался: ни один источник не дал записей — "
              "метку не ставлю, попытаются заново по расписанию")
        return 3
    touch_stamp()
    return 0


if __name__ == "__main__":
    sys.exit(main())
