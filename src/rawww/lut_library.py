## Copyright (c) 2026 Игорь Заломский <igor@zalomskij.ru>
## SPDX-License-Identifier: GPL-3.0-or-later

"""Встроенная библиотека таблиц .cube для пакетной ретуши.

Файлы перенесены из Fotokor и лежат в ``assets/luts/<категория>/*.cube``;
категории и порядок те же, что в редакторе Fotokor. Пользователь по-прежнему
может выбрать и свой файл — он хранится в настройках отдельным путём.
"""

from __future__ import annotations

from pathlib import Path

from .runtime_paths import data_path

CATEGORY_ORDER: tuple[str, ...] = ("negative", "slide", "bw", "movie")

# Исходные строки нужны Babel для извлечения переводов: каждое слово — literal
# внутри _(), а не значение из словаря.
CATEGORY_NAMES: dict[str, str] = {
    "negative": "Негативы",
    "slide": "Слайды",
    "bw": "Ч/Б",
    "movie": "Киноплёнка",
}


def category_label(category: str) -> str:
    from .i18n import gettext as _

    if category == "negative":
        return _("Негативы")
    if category == "slide":
        return _("Слайды")
    if category == "bw":
        return _("Ч/Б")
    if category == "movie":
        return _("Киноплёнка")
    return category


def luts_root() -> Path:
    return data_path("assets") / "luts"


def builtin_luts() -> list[tuple[str, str, Path]]:
    """Встроенные таблицы: (категория, имя, путь), в порядке категорий."""
    root = luts_root()
    items: list[tuple[str, str, Path]] = []
    for category in CATEGORY_ORDER:
        folder = root / category
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.cube"), key=lambda item: item.name.casefold()):
            items.append((category, path.stem, path))
    return items


def builtin_choice(category: str, name: str) -> str:
    """Ключ выбора встроенной таблицы для QSettings."""
    return f"builtin:{category}/{name}.cube"


def resolve_builtin(choice: str) -> Path | None:
    """Возвращает путь к встроенной таблице по ключу ``builtin:<кат>/<файл>``."""
    if not choice.startswith("builtin:"):
        return None
    relative = choice[len("builtin:"):]
    parts = relative.split("/", 1)
    if len(parts) != 2 or parts[0] not in CATEGORY_ORDER:
        return None
    folder = luts_root() / parts[0]
    candidate = (folder / parts[1]).resolve()
    try:
        candidate.relative_to(folder.resolve())
    except ValueError:
        return None
    return candidate if candidate.is_file() else None


def custom_choice(path: str) -> str:
    return f"custom:{path}"


def resolve_choice(choice: str) -> str:
    """Путь к файлу таблицы для воркера; пустая строка — таблица отключена."""
    if not choice:
        return ""
    if choice.startswith("builtin:"):
        path = resolve_builtin(choice)
        return str(path) if path is not None else ""
    if choice.startswith("custom:"):
        path = choice[len("custom:"):]
        return path if path and Path(path).is_file() else path
    return ""
