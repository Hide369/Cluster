"""ColabのvLLM（認証プロキシ＋ngrok）と、開発機のブラウザからチャットするための中継サーバー。

ブラウザから直接ngrokを呼ばずに、このサーバーを挟む理由:
- Colab側のプロキシはCORSに対応していない。Authorization ヘッダー付きの fetch は
  プリフライト（OPTIONS）の段階でブラウザに拒否される
- APIキーをブラウザ（JSやlocalStorage）に置かずに済む。キーはこのプロセスだけが持つ

APIキーを自動で付けて中継するため、他のPCや他のWebサイトから使われないようにしている:
- 127.0.0.1 にだけバインドする
- Host ヘッダーを検証する（DNSリバインディング対策）
- POST は Content-Type: application/json と同一オリジンだけを受け付ける（CSRF対策）

標準ライブラリだけで動く（追加のインストールは要らない）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
import webbrowser
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

# `python chat_ui/server.py` で直接起動しても、リポジトリ直下の共通部品（shared/）を読めるようにする
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shared.envfile import parse_env_file  # noqa: E402
from shared.httpbody import discard_request_body  # noqa: E402

STATIC_DIR = Path(__file__).resolve().parent / "static"
# 配る静的ファイルを列挙しておく（パスを組み立てて開かないので、../ で他のファイルは読めない）
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
DEFAULT_PORT = 8765
DEFAULT_ENV_FILE = Path(__file__).resolve().parent / ".env"
# 会話の履歴を全部送るので大きめにする。それでも上限を設け、巨大なリクエストでメモリを使い切らない
MAX_BODY_BYTES = 2_000_000
# 上限を超えた本文も、ここまでは読み捨ててからエラーを返す（_send_error_json）
MAX_DISCARD_BYTES = 10 * MAX_BODY_BYTES
# 思考の長いモデルは最初のトークンまで時間がかかる。Colab側プロキシの読み取り上限（600秒）に合わせる
UPSTREAM_TIMEOUT_SECONDS = 600
# 上流のエラー本文は長いことがあるので、画面に出す分を切り詰める
MAX_ERROR_DETAIL_CHARS = 500
# X-Session-Id・X-Vllm-Node・X-Vllm-Route として中継してよい値の形（ヘッダーへの改行の混入を防ぐ。cluster_lb と同じ）
HEADER_TOKEN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


class ConfigError(Exception):
    """設定（.env や環境変数）が足りない、または誤っている。"""


class UpstreamError(Exception):
    """Colab側（ngrok・プロキシ・vLLM）への中継が失敗した。"""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class Settings:
    # 例: https://xxxx.ngrok-free.app/chat（/v1 は付けない。中継時にこちらで足す）
    chat_url: str
    api_key: str
    default_model: str | None


def load_settings(env_file: Path | None, environ: Mapping[str, str]) -> Settings:
    """.env を読み、同じ名前の環境変数があればそちらを優先する。"""
    values: dict[str, str] = {}
    if env_file is not None and env_file.is_file():
        values.update(parse_env_file(env_file.read_text(encoding="utf-8")))
    for key in ("VLLM_CHAT_URL", "VLLM_API_KEY", "VLLM_CHAT_MODEL"):
        if environ.get(key):
            values[key] = environ[key]

    where = f"{env_file} か環境変数" if env_file is not None else "環境変数"
    chat_url = values.get("VLLM_CHAT_URL", "").strip().rstrip("/")
    api_key = values.get("VLLM_API_KEY", "").strip()
    if not chat_url:
        raise ConfigError(
            f"VLLM_CHAT_URL がありません。{where}に、Colabのノートブックが最後に表示した VLLM_* の値を書いてください"
        )
    if not api_key:
        raise ConfigError(
            f"VLLM_API_KEY がありません。{where}に、Colabのノートブックが最後に表示した VLLM_* の値を書いてください"
        )
    if urlsplit(chat_url).scheme not in ("http", "https"):
        raise ConfigError(f"VLLM_CHAT_URL は http:// か https:// で始めてください（現在: {chat_url}）")
    if "//" in urlsplit(chat_url).path:
        # Colab側のプロキシはパスを完全一致で振り分けるため、//chat は unknown route（404）になる
        raise ConfigError(
            "VLLM_CHAT_URL のパスに // が含まれています。例: https://xxxx.ngrok-free.app/chat"
            f"（現在: {chat_url}）"
        )
    if chat_url.endswith("/v1"):
        raise ConfigError(
            "VLLM_CHAT_URL は /v1 で終わらせないでください（中継時に /v1/... を足すため）。"
            f"例: https://xxxx.ngrok-free.app/chat（現在: {chat_url}）"
        )
    default_model = values.get("VLLM_CHAT_MODEL", "").strip() or None
    return Settings(chat_url=chat_url, api_key=api_key, default_model=default_model)


def describe_upstream_status(status: int, detail: str) -> str:
    """上流のHTTPエラーを、何を直せばよいかが分かる文にする。"""
    hints = {
        401: "APIキーが一致しません。.env の VLLM_API_KEY を、Colabのセル13の最新の値にしてください",
        404: (
            "接続先が見つかりません。ColabのセルやngrokのURLが変わった（再起動した）か、"
            "VLLM_CHAT_URL が .../chat で終わっていない可能性があります"
        ),
        502: "Colab側のプロキシがvLLMに届きません。vLLMが落ちていないか、Colabのログを確認してください",
        504: "vLLMの応答が時間内に返りませんでした",
    }
    message = hints.get(status, f"Colab側がエラーを返しました（HTTP {status}）")
    detail = detail.strip()
    if detail:
        message += f"\n詳細: {detail[:MAX_ERROR_DETAIL_CHARS]}"
    return message


def open_upstream(
    settings: Settings,
    method: str,
    path: str,
    body: bytes | None = None,
    extra_headers: Mapping[str, str] | None = None,
):
    """Colab側（またはロードバランサー）へリクエストし、応答（ストリームのまま）を返す。失敗は UpstreamError にする。"""
    request = urllib.request.Request(
        settings.chat_url + path,
        data=body,
        method=method,
        headers={
            **(extra_headers or {}),
            "Authorization": f"Bearer {settings.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            # ngrok無料版がブラウザ向けに挟む警告ページを避ける（ブラウザ以外では出ないが念のため）
            "ngrok-skip-browser-warning": "1",
        },
    )
    try:
        return urllib.request.urlopen(request, timeout=UPSTREAM_TIMEOUT_SECONDS)
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        error.close()
        raise UpstreamError(error.code, describe_upstream_status(error.code, detail)) from error
    except TimeoutError as error:
        raise UpstreamError(
            HTTPStatus.GATEWAY_TIMEOUT, f"Colab側が{UPSTREAM_TIMEOUT_SECONDS}秒以内に応答しませんでした"
        ) from error
    except (urllib.error.URLError, OSError) as error:
        reason = getattr(error, "reason", error)
        raise UpstreamError(
            HTTPStatus.BAD_GATEWAY,
            f"Colab側に接続できません（{reason}）。VLLM_CHAT_URL とColabのランタイムが動いているかを確認してください",
        ) from error


class ChatRelayHandler(BaseHTTPRequestHandler):
    server: "ChatRelayServer"
    # POST の本文を読んだか（読まずに断るときは、_send_error_json が読み捨てる）
    _body_consumed = False

    # ---- 共通 ----
    def log_message(self, format: str, *args) -> None:  # noqa: A002 (親クラスの引数名に合わせる)
        # リクエスト本文やAPIキーは出さない。何が来たかだけを1行で出す
        sys.stderr.write(f"[chat_ui] {self.address_string()} {format % args}\n")

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status: int, message: str) -> None:
        if self.command == "POST" and not self._body_consumed:
            # 本文を読む前に断る場合も、読み捨ててから返す（でないと断りの応答が届かないことがある）
            discard_request_body(self, MAX_DISCARD_BYTES)
            self._body_consumed = True
        self._send_json(status, {"error": message})

    def _host_is_allowed(self) -> bool:
        return self.headers.get("Host", "") in self.server.allowed_hosts

    def _origin_is_allowed(self) -> bool:
        # ブラウザは別オリジンからのPOSTに Origin を付ける。付いていなければ（curl等）通す
        origin = self.headers.get("Origin")
        return origin is None or origin in self.server.allowed_origins

    # ---- GET ----
    def do_GET(self) -> None:  # noqa: N802 (http.server の命名規則)
        if not self._host_is_allowed():
            self._send_error_json(HTTPStatus.FORBIDDEN, "このサーバーは localhost からだけ使えます")
            return
        path = urlsplit(self.path).path
        if path in STATIC_FILES:
            self._send_static(*STATIC_FILES[path])
        elif path == "/api/config":
            settings = self.server.settings
            self._send_json(
                HTTPStatus.OK,
                {"default_model": settings.default_model, "chat_url": settings.chat_url},
            )
        elif path == "/api/models":
            self._relay_models()
        else:
            self._send_error_json(HTTPStatus.NOT_FOUND, "見つかりません")

    def _send_static(self, filename: str, content_type: str) -> None:
        body = (STATIC_DIR / filename).read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # 画面は自分のサーバーにしか通信しない。外部のスクリプト読み込みも禁じる
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _relay_models(self) -> None:
        try:
            with open_upstream(self.server.settings, "GET", "/v1/models") as upstream:
                payload = json.loads(upstream.read().decode("utf-8"))
        except UpstreamError as error:
            self._send_error_json(error.status, error.message)
            return
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send_error_json(
                HTTPStatus.BAD_GATEWAY,
                "Colab側の応答がJSONではありません。ngrokの警告ページやエラーページが返った可能性があります",
            )
            return
        self._send_json(HTTPStatus.OK, payload)

    # ---- POST ----
    def do_POST(self) -> None:  # noqa: N802
        self._body_consumed = False
        if not self._host_is_allowed() or not self._origin_is_allowed():
            self._send_error_json(HTTPStatus.FORBIDDEN, "このサーバーは localhost の画面からだけ使えます")
            return
        if urlsplit(self.path).path != "/api/chat":
            self._send_error_json(HTTPStatus.NOT_FOUND, "見つかりません")
            return
        # application/json 以外を拒むと、別サイトからのPOSTは必ずプリフライトになり、
        # このサーバーはOPTIONSに答えないので、ブラウザが送信を止める（CSRF対策）
        content_type = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if content_type != "application/json":
            self._send_error_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Content-Type は application/json にしてください")
            return

        # 画面が会話ごとに付けるID。ロードバランサー（cluster_lb）が、同じ会話を同じノードへ送るのに使う
        session_id = self.headers.get("X-Session-Id")
        if session_id is not None and not HEADER_TOKEN.match(session_id):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "X-Session-Id は英数字と ._- の128文字以内にしてください")
            return

        request_body = self._read_chat_request()
        if request_body is None:
            return
        self._relay_chat_stream(request_body, {"X-Session-Id": session_id} if session_id else {})

    def _read_chat_request(self) -> dict | None:
        """本文を読み、チャットのリクエストとして検証する。不正なら応答を返して None を返す。"""
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._send_error_json(HTTPStatus.LENGTH_REQUIRED, "Content-Length がありません")
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            # 本文は _send_error_json が読み捨てる
            self._send_error_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"リクエストが大きすぎます（上限 {MAX_BODY_BYTES} バイト）"
            )
            return None
        raw_body = self.rfile.read(length)
        self._body_consumed = True
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "本文がJSONではありません")
            return None
        if not isinstance(payload, dict):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "本文はJSONのオブジェクトにしてください")
            return None
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "messages（1件以上の配列）が要ります")
            return None
        if not isinstance(payload.get("model"), str) or not payload["model"]:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "model（モデル名）が要ります")
            return None
        # 画面は逐次表示が前提なので、常にストリームにし、最後に使用トークン数を受け取る
        payload["stream"] = True
        payload["stream_options"] = {"include_usage": True}
        return payload

    def _relay_chat_stream(self, payload: dict, extra_headers: Mapping[str, str]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            upstream = open_upstream(self.server.settings, "POST", "/v1/chat/completions", body, extra_headers)
        except UpstreamError as error:
            self._send_error_json(error.status, error.message)
            return

        with upstream:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            # ロードバランサー経由なら、処理したノードの名前と、そこへ送った理由を画面へ渡す。
            # 上流の値をそのままヘッダーに載せるので、改行などを含まない形だけを通す
            for header in ("X-Vllm-Node", "X-Vllm-Route"):
                value = upstream.headers.get(header, "")
                if HEADER_TOKEN.match(value):
                    self.send_header(header, value)
            # 長さが分からないので、送り終えたら接続を閉じて終わりを伝える
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                # SSEは行単位なので、1行届くたびに送ってすぐ表示させる
                for line in upstream:
                    self.wfile.write(line)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                # 画面で「停止」が押された。上流を閉じると、Colab側の生成も打ち切られる
                return
            except (TimeoutError, OSError) as error:
                # 生成の途中で上流が切れた。ヘッダーは送信済みなので、SSEのイベントとして伝える
                event = {"error": {"message": f"生成の途中でColab側との接続が切れました（{error}）"}}
                try:
                    self.wfile.write(f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except OSError:
                    pass


class ChatRelayServer(ThreadingHTTPServer):
    # 停止（Ctrl+C）時に、生成中のスレッドの終了を待たない
    daemon_threads = True
    # Windows の SO_REUSEADDR は、別のプロセスが使用中のポートにも重ねてバインドできてしまう
    # （どちらにリクエストが届くか分からず、横取りもできる）。Windowsでは使わず、使用中ならエラーにする
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, settings: Settings, host: str, port: int):
        super().__init__((host, port), ChatRelayHandler)
        self.settings = settings
        bound_port = self.server_address[1]  # port=0 のときは実際に割り当てられた番号
        self.allowed_hosts = {f"127.0.0.1:{bound_port}", f"localhost:{bound_port}"}
        self.allowed_origins = {f"http://{allowed}" for allowed in self.allowed_hosts}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ColabのvLLMとチャットする画面を、手元のブラウザに出す")
    parser.add_argument(
        "--env",
        type=Path,
        default=DEFAULT_ENV_FILE,
        help=f"VLLM_CHAT_URL などを書いた .env（既定: {DEFAULT_ENV_FILE}）",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"待ち受けるポート（既定: {DEFAULT_PORT}）")
    parser.add_argument("--no-browser", action="store_true", help="起動時にブラウザを開かない")
    args = parser.parse_args(argv)

    try:
        settings = load_settings(args.env, os.environ)
    except ConfigError as error:
        print(f"設定エラー: {error}", file=sys.stderr)
        return 2

    # 他のPCから使われないよう、127.0.0.1 にだけバインドする（APIキーを付けて中継するため）
    try:
        server = ChatRelayServer(settings, "127.0.0.1", args.port)
    except OSError as error:
        print(
            f"ポート {args.port} で待ち受けられません（{error}）。すでに chat_ui が動いていないか確認するか、"
            "--port で別の番号を指定してください",
            file=sys.stderr,
        )
        return 3
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"接続先: {settings.chat_url}")
    print(f"画面: {url}（止めるときは Ctrl+C）")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("停止しました")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
