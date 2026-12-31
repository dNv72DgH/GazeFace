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
"""The languages beyond English and Japanese, one module each."""


def table(code: str) -> dict:
    """The strings of one language. Only the one in use is loaded; the
    imports are spelled out so that the packaged build contains them."""
    if code == "zh_cn":
        from src.languages.zh_cn import T
    elif code == "zh_tw":
        from src.languages.zh_tw import T
    elif code == "ko":
        from src.languages.ko import T
    elif code == "es":
        from src.languages.es import T
    elif code == "pt_br":
        from src.languages.pt_br import T
    elif code == "fr":
        from src.languages.fr import T
    elif code == "de":
        from src.languages.de import T
    elif code == "ru":
        from src.languages.ru import T
    else:
        T = {}
    return T
