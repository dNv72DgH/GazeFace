# Copyright 2023 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Lightweight runtime translation.

`t("English source text")` returns the localized string for the currently
selected language. The translation tables live in `src.i18n_strings`
(Japanese) and `src.languages` (all the others).
Language is chosen once at startup from the persisted config; changes in
the UI require an app restart (the Advanced page surfaces that).
"""

from src.i18n_strings import TRANSLATIONS

# Code (as saved in the settings) and the language's own name, in the order
# of the list on the Advanced page.
LANGUAGE_NAMES = {
    "en": "English",
    "ja": "日本語",
    "zh_cn": "简体中文",
    "zh_tw": "繁體中文",
    "ko": "한국어",
    "es": "Español",
    "pt_br": "Português (Brasil)",
    "fr": "Français",
    "de": "Deutsch",
    "ru": "Русский",
}
SUPPORTED_LANGUAGES = list(LANGUAGE_NAMES)
DEFAULT_LANGUAGE = "en"

# The app's own font (IBM Plex Sans JP) has no Korean, only part of the
# Chinese characters, and Russian letters as wide as Japanese ones. These
# come with every Windows 10 and 11.
_FONTS = {
    "zh_cn": ("Microsoft YaHei UI", "msyh.ttc"),
    "zh_tw": ("Microsoft JhengHei UI", "msjh.ttc"),
    "ko": ("Malgun Gothic", "malgun.ttf"),
    "ru": ("Segoe UI", "segoeui.ttf"),
}

_current_language = DEFAULT_LANGUAGE


def set_language(lang: str) -> None:
    global _current_language
    if lang not in SUPPORTED_LANGUAGES:
        lang = DEFAULT_LANGUAGE
    _current_language = lang
    if lang not in TRANSLATIONS:
        from src.languages import table
        TRANSLATIONS[lang] = table(lang)


def get_language() -> str:
    return _current_language


def ui_font(family: str) -> str:
    """The font family to use where `family` is wanted."""
    return _FONTS.get(_current_language, (family,))[0]


def font_file() -> str:
    """File name (in the Windows font folder) of the font the current
    language needs, "" where the app's own font will do."""
    return _FONTS.get(_current_language, ("", ""))[1]


def t(text: str) -> str:
    """Translate a source string. Falls back to the source on miss."""
    table = TRANSLATIONS.get(_current_language, {})
    return table.get(text, text)
