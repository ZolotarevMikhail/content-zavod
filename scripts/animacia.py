#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Этап 2.5 «Контент-завода»: картинка к посту (одна на публикацию).

Генерирует одну нейрокартинку через ProxyAPI (модель Seedream 4.5,
платный ключ PROXYAPI_KEY из .env, ~1,4 ₽ за картинку) и кладёт её
в drafts/kartinka.jpg. Прежний GIF из кадров Pollinations отменён
(решение Михаила 24.11.2026: GIF в соцсетях не подгружается).

Промпт задан в СЮЖЕТ ниже: одна строка-сюжет на тему поста,
по-английски (редактор черновика переписывает её под пост).

Правила промпта:
- герой GEROY и стиль STIL повторяются слово в слово — так нейросеть
  держит героя и палитру одинаковыми от поста к посту;
- текст в кадре не просить — у нейросетей он выходит с ошибками;
- запреты не писать («no text» уже есть в STIL и работают).

Запуск:  python3 scripts/animacia.py
"""

import base64
import json
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import publish  # noqa: E402  (единый читатель .env проекта)

ROOT = Path(__file__).resolve().parent.parent
OUT_FILE = ROOT / "drafts" / "kartinka.jpg"

PROXYAPI_URL = "https://api.proxyapi.ru/v1/images/generations"
MODEL = "bytedance-seed/seedream-4.5"
SIZE = "2048x2048"  # явно: без size модель принимает минимум 3686400 px

# Описание героя и стиль — слово в слово в каждом промпте.
GEROY = ("a small glossy black robot with a rounded head and two round "
         "glowing yellow eyes")
STIL = ("flat 3D render illustration, dark charcoal background, warm "
        "amber accent light, soft shadows, no text, no letters, "
        "clean surfaces, unmarked")

# Сюжет картинки: ОДНА строка на тему поста. Переписывается под каждый
# пост (это делает редактор черновика, шаг 6 в авто-черновик.py).
СЮЖЕТ = ("slipping a glowing forged case file onto an empty judge bench "
         "next to brass scales of justice, one page dissolving into "
         "scattered glitch pixels, tense courtroom mood")


def load_key() -> str:
    """Ключ ProxyAPI: единый читатель .env проекта (publish.load_env) —
    без собственной копии разбора."""
    key = publish.load_env().get("PROXYAPI_KEY", "")
    if not key:
        print("! Нет PROXYAPI_KEY в .env — ключ нужен для генерации")
    return key


def generate(prompt: str, key: str) -> bytes | None:
    """Запрос к ProxyAPI. До 3 попыток с паузой; байты картинки или None.

    Ответ приходит в data[0].b64_json (base64) — декодируем здесь."""
    body = json.dumps({
        "model": MODEL, "prompt": prompt, "size": SIZE,
    }).encode("utf-8")
    try:  # сертификаты для urllib (у Питона с python.org их нет из коробки)
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        ctx = None
    for attempt in (1, 2, 3):
        req = urllib.request.Request(
            PROXYAPI_URL, data=body,
            headers={"Authorization": f"Bearer {key}",
                     "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=300, context=ctx) as resp:
                answer = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            print(f"  ! HTTP {exc.code}: {detail} (попытка {attempt}/3)")
        except Exception as e:
            print(f"  ! сеть: {e} (попытка {attempt}/3)")
        else:
            b64 = answer.get("data", [{}])[0].get("b64_json", "")
            if b64:
                return base64.b64decode(b64)
            print(f"  ! в ответе нет b64_json (попытка {attempt}/3)")
        time.sleep(8)
    return None


def сохранить(data: bytes, path: Path) -> bool:
    """Проверить формат и гарантировать JPEG по пути kartinka.jpg.

    Seedream обычно отдаёт JPEG, но может и PNG — тогда конвертируем
    Pillow'ем, чтобы имя файла downstream (bot.py, publish.py) не
    зависело от каприза генератора."""
    if data[:2] == b"\xff\xd8":
        path.write_bytes(data)
        return True
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        import io

        from PIL import Image  # Pillow уже в проекте

        Image.open(io.BytesIO(data)).convert("RGB").save(
            path, "JPEG", quality=90)
        return True
    return False


def main() -> int:
    key = load_key()
    if not key:
        return 1

    prompt = f"{GEROY}, {СЮЖЕТ}, {STIL}"
    print(f"Картинка: запрос к {MODEL}, размер {SIZE}…")
    data = generate(prompt, key)
    if data is None:
        print("Картинка НЕ собралась за 3 попытки.")
        return 1
    if not сохранить(data, OUT_FILE):
        # сохраняем ответ рядом для разбора
        OUT_FILE.with_suffix(".txt").write_bytes(data[:2000])
        print(f"! Пришёл не JPEG и не PNG — ответ в {OUT_FILE.stem}.txt")
        return 1
    size_kb = OUT_FILE.stat().st_size // 1024
    print(f"Картинка: {OUT_FILE.name}, {size_kb} КБ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
