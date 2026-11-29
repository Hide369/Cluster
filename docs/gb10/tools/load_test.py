"""ロードバランサー（cluster_lb）に、Claude Code と同じ形のリクエストを同時に送って、振り分けを確かめる。

既定では Claude Code と同じ Anthropic Messages API（/v1/messages、逐次応答）で送り、Claude Code と同じ
x-claude-code-session-id ヘッダーで会話を表す。各応答のヘッダー（X-Vllm-Node・X-Vllm-Route）を集計し、
どのノードが何件答えたかを表示する。応答が最後（message_stop）まで届かなかったものは失敗に数える。
標準ライブラリだけで動く。

例（共有のLB。HTTPS）:
    python docs/gb10/tools/load_test.py --url https://192.168.1.11:8443/chat --model gpt-oss-120b --requests 20 --concurrency 8
    python docs/gb10/tools/load_test.py ... --sessions 4             # 会話4つ分のIDで送る（セッション固定の確認）
    python docs/gb10/tools/load_test.py ... --tools --requests 8     # ツール呼び出し（tool_use）が返るかの確認
    python docs/gb10/tools/load_test.py ... --api chat               # OpenAI互換（/v1/chat/completions）で送る

キーは環境変数 ANTHROPIC_AUTH_TOKEN（Claude Code と同じ）か LB_API_KEY から読む（--key でも渡せるが、コマンドの履歴に残る）。
HTTPS の証明書は、環境変数 NODE_EXTRA_CA_CERTS（Claude Code と同じ）か --ca-file の認証局で確かめる。
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import ssl
import sys
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

PROMPT = "日本の四季について、それぞれ2文で説明してください。"
TOOL_PROMPT = "東京の今日の天気を調べてください。必ず get_weather ツールを使うこと。"
# Claude Code のツール定義と同じ形（Anthropic Messages API の tools）
WEATHER_TOOL = {
    "name": "get_weather",
    "description": "指定した都市の今日の天気を返す",
    "input_schema": {
        "type": "object",
        "properties": {"city": {"type": "string", "description": "都市名"}},
        "required": ["city"],
    },
}
# Claude Code が送るのと同じ版。vLLM は値を見ないが、ゲートウェイを通るときの形をそろえる
ANTHROPIC_VERSION = "2023-06-01"


def build_request(args: argparse.Namespace, session_id: str | None) -> tuple[str, dict, dict]:
    """送るパス・ヘッダー・本文を作る。"""
    headers = {"Authorization": f"Bearer {args.key}", "Content-Type": "application/json"}
    system = "あなたは簡潔に答えるアシスタントです。" + "。" * args.system_chars
    prompt = TOOL_PROMPT if args.tools else PROMPT
    if args.api == "messages":
        headers["anthropic-version"] = ANTHROPIC_VERSION
        if session_id:
            headers["x-claude-code-session-id"] = session_id
        body = {
            "model": args.model,
            "max_tokens": args.max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
            "stream": True,
        }
        if args.tools:
            body["tools"] = [WEATHER_TOOL]
        return "/v1/messages?beta=true", headers, body

    if session_id:
        headers["X-Session-Id"] = session_id
    body = {
        "model": args.model,
        "max_tokens": args.max_tokens,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        "stream": True,
    }
    if args.tools:
        body["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": WEATHER_TOOL["name"],
                    "description": WEATHER_TOOL["description"],
                    "parameters": WEATHER_TOOL["input_schema"],
                },
            }
        ]
    return "/v1/chat/completions", headers, body


def inspect_stream(api: str, data: bytes) -> tuple[bool, bool, str | None]:
    """逐次応答の本文から、最後まで届いたか・ツール呼び出しがあったか・エラーの内容を読み取る。"""
    text = data.decode("utf-8", errors="replace")
    error = None
    for line in text.splitlines():
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        try:
            event = json.loads(line[len("data: "):])
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("error"):
            detail = event["error"]
            error = detail.get("message", str(detail)) if isinstance(detail, dict) else str(detail)
    if api == "messages":
        complete = "event: message_stop" in text
        tool_called = '"type": "tool_use"' in text or '"type":"tool_use"' in text
    else:
        complete = "data: [DONE]" in text
        tool_called = '"tool_calls"' in text
    return complete, tool_called, error


def send_one(args: argparse.Namespace, session_id: str | None) -> dict:
    parts = urlsplit(args.url)
    path, headers, body = build_request(args, session_id)
    started = time.perf_counter()
    if parts.scheme == "https":
        connection = http.client.HTTPSConnection(parts.hostname, parts.port, timeout=600, context=args.ssl_context)
    else:
        connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=600)
    result = {"status": "error", "node": "-", "route": "-", "complete": False, "tool_called": False}
    try:
        connection.request("POST", parts.path.rstrip("/") + path, json.dumps(body), headers)
        response = connection.getresponse()
        data = response.read()  # ストリームを最後まで読む（生成が終わるまでノードを使わせる）
        result.update(
            status=response.status,
            node=response.getheader("X-Vllm-Node", "?"),
            route=response.getheader("X-Vllm-Route", "?"),
        )
        if response.status == 200:
            result["complete"], result["tool_called"], stream_error = inspect_stream(args.api, data)
            if stream_error:
                result["error"] = stream_error
        else:
            result["error"] = data[:300].decode("utf-8", errors="replace")
    except (OSError, http.client.HTTPException) as error:
        result["error"] = f"{type(error).__name__}: {error}"
    finally:
        connection.close()
    result["seconds"] = time.perf_counter() - started
    return result


def is_failure(result: dict) -> bool:
    return result["status"] != 200 or not result["complete"] or "error" in result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="cluster_lb の振り分けを、Claude Code と同じ形のリクエストで確かめる")
    parser.add_argument(
        "--url",
        default=os.environ.get("ANTHROPIC_BASE_URL", "http://127.0.0.1:8100/chat"),
        help="LBのURL（既定: 環境変数 ANTHROPIC_BASE_URL。無ければ http://127.0.0.1:8100/chat）",
    )
    parser.add_argument(
        "--key",
        default=os.environ.get("ANTHROPIC_AUTH_TOKEN") or os.environ.get("LB_API_KEY"),
        help="LBのキー（既定: 環境変数 ANTHROPIC_AUTH_TOKEN か LB_API_KEY）",
    )
    parser.add_argument(
        "--ca-file",
        default=os.environ.get("NODE_EXTRA_CA_CERTS"),
        help="HTTPS の証明書を確かめる認証局の証明書（既定: 環境変数 NODE_EXTRA_CA_CERTS。無ければOSの既定）",
    )
    parser.add_argument("--model", required=True, help="モデル名（ノードの CHAT_SERVED_NAME）")
    parser.add_argument(
        "--api", choices=("messages", "chat"), default="messages",
        help="messages: Anthropic Messages API（Claude Code と同じ。既定）/ chat: OpenAI互換",
    )
    parser.add_argument("--requests", type=int, default=20, help="送る件数（既定: 20）")
    parser.add_argument("--concurrency", type=int, default=8, help="同時に送る数（既定: 8）")
    parser.add_argument("--max-tokens", type=int, default=256, help="1件あたりの最大トークン数（既定: 256）")
    parser.add_argument(
        "--sessions", type=int, default=0, help="会話IDの数。0なら付けない（least_busy の確認）。1以上ならその数のIDを順に使う"
    )
    parser.add_argument("--tools", action="store_true", help="ツールを1つ渡し、ツール呼び出しが返るかを数える")
    parser.add_argument(
        "--system-chars", type=int, default=0,
        help="システムプロンプトに足す文字数。Claude Code の長い共通部分を真似て、プレフィックスキャッシュの効きを見る",
    )
    args = parser.parse_args(argv)
    if not args.key:
        parser.error("キーがありません。環境変数 ANTHROPIC_AUTH_TOKEN（Claude Code と同じキー）を設定するか、--key で渡してください")
    try:
        args.ssl_context = ssl.create_default_context(cafile=args.ca_file)
    except (OSError, ssl.SSLError) as error:
        parser.error(f"--ca-file を読めません（{args.ca_file}）: {error}")
    if args.requests < 1 or args.concurrency < 1:
        parser.error("--requests と --concurrency は1以上にしてください")
    if args.sessions < 0 or args.system_chars < 0:
        parser.error("--sessions と --system-chars は0以上にしてください")

    session_ids = [str(uuid.uuid4()) for _ in range(args.sessions)]
    lock = threading.Lock()
    done = 0

    def task(index: int) -> dict:
        nonlocal done
        session = session_ids[index % len(session_ids)] if session_ids else None
        result = send_one(args, session)
        result["session"] = session
        with lock:
            done += 1
            mark = "" if not is_failure(result) else "  ← 失敗"
            tool = "  tool_use" if result["tool_called"] else ""
            print(f"[{done}/{args.requests}] {result['status']} {result['node']} ({result['route']}) "
                  f"{result['seconds']:.1f}秒{tool}{mark}")
        return result

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        results = list(pool.map(task, range(args.requests)))
    elapsed = time.perf_counter() - started

    print(f"\n合計 {elapsed:.1f}秒（{args.requests}件、同時 {args.concurrency}、API: {args.api}）")
    print("ノード別の件数:", dict(Counter(r["node"] for r in results)))
    print("送り先を決めた理由:", dict(Counter(r["route"] for r in results)))
    if session_ids:
        for session in session_ids:
            nodes = Counter(r["node"] for r in results if r["session"] == session)
            print(f"  会話 {session[:8]}: {dict(nodes)}")
    if args.tools:
        by_node = Counter(r["node"] for r in results if r["tool_called"])
        print(f"ツール呼び出しが返った件数: {sum(by_node.values())}/{args.requests}（ノード別: {dict(by_node)}）")
    failures = [r for r in results if is_failure(r)]
    for failure in failures[:5]:
        print("失敗:", {k: v for k, v in failure.items() if k != "session"})
    if failures:
        print(f"失敗 {len(failures)} 件")
        return 1
    if args.tools and not all(r["tool_called"] for r in results):
        print("ツール呼び出しが返らない応答があります（CHAT_EXTRA_ARGS の --tool-call-parser を確かめる）")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
