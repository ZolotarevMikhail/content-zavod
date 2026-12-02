#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Разовый скрипт: одно статичное фото к посту 17.11.2026 (чемодан).

Тот же герой, стиль и seed, что в animacia.py — чтобы совпадало с кадрами.
Сеть та же: publish._get. Результат: drafts/foto-chemodan.png.

Запуск:  python3 scripts/foto_chemodan.py
"""

import sys
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))

from animacia import (GEROY, STIL, WIDTH, HEIGHT, SEED, load_key,  # noqa: E402
                      download)

ROOT = Path(__file__).resolve().parent.parent

# Мотив поста: запреты снаружи — надёжные копии с собой. Чемодан вместо
# рюкзака (кадр 4), чтобы Михаил мог поставить его на ВК одним фото.
PROMPT = (
    f"{GEROY}, sitting beside an open suitcase on the floor of a tidy "
    f"home room, carefully packing small glowing golden light cubes "
    f"into the suitcase, several cubes already inside, calm confident "
    f"mood, {STIL}"
)

OUT = ROOT / "drafts" / "foto-chemodan.png"


def main() -> int:
    key = load_key()
    if not key:
        return 1
    url = (f"https://gen.pollinations.ai/image/{quote(PROMPT)}"
           f"?model=flux&width={WIDTH}&height={HEIGHT}"
           f"&seed={SEED}&nologo=true&key={key}")
    ok = download(url, OUT)
    if ok:
        kb = OUT.stat().st_size // 1024
        print(f"Готово: {OUT} ({kb} КБ)")
        return 0
    print("Не удалось скачать фото — см. вывод выше.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
