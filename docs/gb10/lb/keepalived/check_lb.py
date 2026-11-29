#!/usr/bin/env python3
"""keepalived が数秒ごとに実行する、このGB10のロードバランサーの死活確認。

終了コード 0 なら「仮想IPを持ってよい」、それ以外なら「持たせない（もう1台へ移す）」。
確かめること:
  1. lb-front（nginx）と cluster-lb が応答する（lb-front の :8444 → cluster-lb の /lb/status）
  2. cluster-lb から見て、応答できるノード（vLLM）が1台以上ある

2 を見る理由: このGB10のLANや Docker が壊れて、どのノードにも届かなくなった場合に、
もう1台のLBへ仮想IPを譲るため。両方のLBから見てノードが全滅なら、どちらも仮想IPを持たない
（Claude Code には接続エラーとして見える。ノードが戻れば数秒で仮想IPも戻る）。

標準ライブラリだけで動く。使い方: check_lb.py [ポート]（既定: 8444）
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

DEFAULT_PORT = 8444
TIMEOUT_SECONDS = 3


def main(argv: list[str]) -> int:
    port = int(argv[1]) if len(argv) > 1 else DEFAULT_PORT
    url = f"http://127.0.0.1:{port}/lb/status"
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT_SECONDS) as response:
            status = json.load(response)
    except (OSError, ValueError) as error:
        # urllib.error.URLError・HTTPError・時間切れ・JSONでない応答
        print(f"ロードバランサーが応答しません（{url}）: {error}", file=sys.stderr)
        return 1
    healthy = [node.get("name") for node in status.get("nodes", []) if node.get("healthy")]
    if not healthy:
        print("ロードバランサーから見て、応答できるノードがありません", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
