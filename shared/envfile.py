"""開発機で動かすツール（chat_ui・cluster_lb）が共通で使う、.env ファイルの読み込み。

外部ライブラリ（python-dotenv など）を入れずに済むよう、必要な書式だけを読む。
"""

from __future__ import annotations


def parse_env_file(text: str) -> dict[str, str]:
    """KEY=VALUE 形式の .env を読む。空行・# のコメント・先頭の export・値の引用符に対応する。"""
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, separator, value = line.partition("=")
        if not separator:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key.strip()] = value
    return values
