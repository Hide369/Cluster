"""開発機で動かすツール（chat_ui・cluster_lb）が共通で使う、HTTPリクエスト本文の扱い。"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler

_CHUNK_BYTES = 64 * 1024


def discard_request_body(handler: BaseHTTPRequestHandler, max_bytes: int) -> None:
    """読まずに断るリクエストの本文を読み捨て、応答のあとで接続を閉じさせる。

    未読のデータを残したまま接続を閉じると（特にWindowsで）接続がリセット（RST）され、
    断りの応答（403・415・413 など）が相手に届かない。極端に大きい本文は読まずに閉じる。
    """
    handler.close_connection = True
    try:
        length = int(handler.headers.get("Content-Length", "0"))
    except ValueError:
        return
    remaining = length if 0 < length <= max_bytes else 0
    while remaining > 0:
        chunk = handler.rfile.read(min(remaining, _CHUNK_BYTES))
        if not chunk:
            break
        remaining -= len(chunk)
