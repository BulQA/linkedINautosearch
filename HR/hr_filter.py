"""
Определяет, является ли контакт HR-специалистом с грузинской фамилией.

Чистая логика без браузера и БД — легко тестируется.

Правила фамилии:
- "сильные" окончания (-dze, -shvili, ძე, შვილი …) достаточны сами по себе;
- "слабые" окончания (-ia, -ua, -ani …) встречаются и у не-грузин (Maria, Mariani),
  поэтому принимаются только вместе с указанием на Грузию в локации/заголовке;
- окончания на грузинском алфавите всегда считаются сильными: сам алфавит —
  достаточный признак.
"""

import json
import os
import re
from dataclasses import dataclass

from HR.outreach_models import Contact

KEYWORDS_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "hr_keywords.json"
)

# Всё после запятой/скобки/дефиса с пробелами — титулы и должность, не фамилия.
NAME_TAIL_SEPARATORS = re.compile(r"[,(|]| - | – | — ")
LETTERS_ONLY = re.compile(r"[^\W\d_]+")


@dataclass(frozen=True)
class FilterConfig:
    strong_suffixes: tuple
    weak_suffixes: tuple
    location_hints: tuple
    hr_title_pattern: re.Pattern


def _flatten(groups: dict) -> tuple:
    return tuple(sorted({word.lower() for words in groups.values() for word in words}))


def _compile_prefix_pattern(keywords) -> re.Pattern:
    # Левая граница слова: "hr" найдётся в "HR Manager", но не в "three".
    alternatives = (r"(?<!\w)" + re.escape(word) for word in keywords)
    return re.compile("|".join(alternatives), re.IGNORECASE)


def load_filter_config(path: str = KEYWORDS_FILE) -> FilterConfig:
    with open(path, "r", encoding="utf-8") as file:
        raw = json.load(file)

    suffixes = raw["surname_suffixes"]

    return FilterConfig(
        strong_suffixes=_flatten(suffixes["strong"]),
        weak_suffixes=_flatten(suffixes["weak"]),
        location_hints=tuple(h.lower() for h in raw["georgia_location_hints"]),
        hr_title_pattern=_compile_prefix_pattern(_flatten(raw["hr_title_keywords"])),
    )


def extract_surname_parts(full_name: str) -> list:
    """'Nino Beridze-Kapanadze, MBA' -> ['beridze', 'kapanadze']."""
    visible_name = NAME_TAIL_SEPARATORS.split(full_name)[0]
    tokens = visible_name.split()

    if len(tokens) < 2:
        return []

    return LETTERS_ONLY.findall(tokens[-1].lower())


def _ends_with_any(word: str, suffixes: tuple) -> bool:
    # len(word) > len(suffix): само окончание — не фамилия.
    return any(word.endswith(s) and len(word) > len(s) for s in suffixes)


class HrContactFilter:
    def __init__(self, config: FilterConfig):
        self._config = config

    def is_target(self, contact: Contact) -> bool:
        return self.has_georgian_surname(contact) and self.has_hr_title(contact.headline)

    def has_georgian_surname(self, contact: Contact) -> bool:
        parts = extract_surname_parts(contact.full_name)

        if any(_ends_with_any(part, self._config.strong_suffixes) for part in parts):
            return True

        has_weak_suffix = any(
            _ends_with_any(part, self._config.weak_suffixes) for part in parts
        )
        return has_weak_suffix and self._mentions_georgia(contact)

    def has_hr_title(self, headline: str) -> bool:
        return bool(self._config.hr_title_pattern.search(headline or ""))

    def _mentions_georgia(self, contact: Contact) -> bool:
        context = f"{contact.location} {contact.headline}".lower()
        return any(hint in context for hint in self._config.location_hints)
