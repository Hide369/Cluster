"""開発機で動かす、ColabのvLLMノード（複数台）の前段に置くロードバランサー。

構成:
    chat_ui / RAGアプリ → このLB（127.0.0.1:8100）→ Tailscale → 各Colabノードの認証プロキシ → vLLM

できること:
- 負荷に応じた振り分け（least_busy・既定）: 各ノードのvLLMが /metrics で報告する
  「実行中・待ち」のリクエスト数と、このLBが送って処理中の数から、いちばん空いているノードへ送る。
  KVキャッシュがほぼ満杯のノードは後回しにする。round_robin（順番に）も選べる
- 上限付きのセッション固定: X-Session-Id ヘッダー（無ければ Claude Code が付ける x-claude-code-session-id）が
  同じリクエストは同じノードへ送り、そのノードの
  プレフィックスキャッシュ（会話の前半の計算結果）を再利用させる。ただし、そのノードがいちばん空いている
  ノードより LB_AFFINITY_SLACK 件を超えて混んでいるか、KVキャッシュが満杯なら、空いているノードへ移す
- ヘルスチェック: 一定間隔で各ノードを確かめ、応答しないノードを振り分け先から外す（戻れば復帰）
- フェイルオーバー: 送り先に接続できない、または 502/503/504 が返ったら、応答を返し始める前に
  別のノードへ送り直す
- 状態の確認: GET /lb/status（生死・負荷・vLLMの指標・振り分けの内訳）

パスは Colab の認証プロキシと同じ形（/chat/v1/...・/embed/v1/...）で受け、そのまま各ノードへ渡す。
そのため chat_ui や RAGアプリは、VLLM_CHAT_URL を http://127.0.0.1:8100/chat にするだけで使える。
Claude Code（vLLM の Anthropic 互換API /v1/messages を使う）は、ANTHROPIC_BASE_URL を同じURLにする。
/v1/messages へのエラーは Anthropic の形で返し、anthropic-* ヘッダーはそのままノードへ渡す。
応答には、処理したノードの名前（X-Vllm-Node）と、送り先を決めた理由（X-Vllm-Route）を付ける。

標準ライブラリだけで動く（追加のインストールは要らない）。
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import itertools
import json
import math
import os
import re
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Mapping
from urllib.parse import urlsplit

# `python cluster_lb/lb.py` で直接起動しても、リポジトリ直下の共通部品（shared/）を読めるようにする
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shared.envfile import parse_env_file  # noqa: E402
from shared.httpbody import discard_request_body  # noqa: E402

DEFAULT_PORT = 8100
DEFAULT_ENV_FILE = Path(__file__).resolve().parent / ".env"
STRATEGIES = ("least_busy", "round_robin")
DEFAULT_HEALTH_INTERVAL_SECONDS = 10.0
DEFAULT_HEALTH_PATH = "/chat/v1/models"
# Colabの認証プロキシは /chat/<残り> を vLLM の /<残り> へ渡すので、/chat/metrics が vLLM の /metrics になる。
# vLLMへ直接つなぐ構成（GB10など）では /metrics にする
DEFAULT_METRICS_PATH = "/chat/metrics"
DEFAULT_METRICS_INTERVAL_SECONDS = 3.0
# この回数分の間隔より古い指標は使わない（ノードとの通信が途絶えている）
METRICS_STALE_INTERVALS = 3
# セッション固定を続けてよい負荷の差（固定先が、いちばん空いているノードよりこれを超えて混んでいたら移す）
DEFAULT_AFFINITY_SLACK = 2
# KVキャッシュの使用率がこれ以上のノードは「満杯」とみなし、後回しにする（新しい会話を受けると追い出しが起きる）
DEFAULT_KV_CACHE_HIGH = 0.9
# 止まったノードへの接続は、Tailscale越しだと応答が無いまま待たされることがある。
# 接続だけは短く打ち切り、別のノードへ送り直す
CONNECT_TIMEOUT_SECONDS = 5.0
# 接続後は、思考の長いモデルの初トークンを待てるよう長くする（Colab側プロキシの読み取り上限に合わせる）
READ_TIMEOUT_SECONDS = 600.0
HEALTH_TIMEOUT_SECONDS = 5.0
# /metrics の本文の上限（ヒストグラムを含めても通常は数百KB）
MAX_METRICS_BYTES = 5_000_000
# 埋め込みの一括リクエストも通すため、chat_ui より大きめにする
MAX_BODY_BYTES = 8_000_000
MAX_DISCARD_BYTES = 4 * MAX_BODY_BYTES
# ノードの認証プロキシが「vLLMに届かない・時間切れ」を表す状態。別のノードなら応答できる見込みがある
FAILOVER_STATUSES = frozenset({502, 503, 504})
# 振り分けるパスの形（/chat/v1/... や /embed/v1/...）。それ以外はノードへ送らない
PROXIED_PATH = re.compile(r"^/[a-z][a-z0-9-]*/v1/[A-Za-z0-9/_.-]*$")
SESSION_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
# セッション固定に使うヘッダー（先にあるほうを優先）。X-Session-Id は chat_ui が会話ごとに付ける。
# x-claude-code-session-id は Claude Code が会話（セッション）ごとに付ける
SESSION_HEADERS = ("X-Session-Id", "X-Claude-Code-Session-Id")
# Anthropic Messages API（Claude Code が使う /v1/messages と /v1/messages/count_tokens）のパス。
# ここへのエラーは Anthropic の形（{"type": "error", "error": {...}}）で返し、Claude Code に読めるようにする
ANTHROPIC_PATH = re.compile(r"/v1/messages(/[A-Za-z0-9_.-]+)?$")
ANTHROPIC_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    411: "invalid_request_error",
    413: "request_too_large",
    415: "invalid_request_error",
}
NODE_URL_KEY = re.compile(r"^VLLM_NODE_([A-Z0-9_]+)_URL$")
# 開発者ごとのキー（共有のLBで使う）。LB_CLIENT_<名前>_API_KEY の <名前> がログと /lb/status に出る
CLIENT_KEY_KEY = re.compile(r"^LB_CLIENT_([A-Z0-9_]+)_API_KEY$")
# LB_API_KEY（全員共通のキー）で来たリクエストの名前
SHARED_CLIENT_NAME = "shared"
# --allowed-host の形（前段の nginx が付ける Host。例: cluster-lb:8100）
ALLOWED_HOST = re.compile(r"^[A-Za-z0-9.-]+:[0-9]{1,5}$")
MAX_ERROR_DETAIL_CHARS = 300

# 送り先を決めた理由（X-Vllm-Route ヘッダーと /lb/status の内訳に出す）
ROUTE_AFFINITY = "affinity"  # セッション固定どおり
ROUTE_SPILLED = "spilled"  # 固定先が混んでいたので、空いているノードへ移した
ROUTE_LEAST_BUSY = "least_busy"  # セッションIDが無く、いちばん空いているノードへ
ROUTE_ROUND_ROBIN = "round_robin"  # セッションIDが無く、順番に
ROUTE_FALLBACK = "fallback"  # 生きているノードが無いので、外したノードを試した


class ConfigError(Exception):
    """設定（.env や環境変数）が足りない、または誤っている。"""


class NodeUnavailable(Exception):
    """ノードが今は応答できない（接続できない・時間切れ・502/503/504）。別のノードへ送り直してよい。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class NodeConfig:
    name: str
    base_url: str  # 例: http://colab-node-1:8000（/chat などは付けない）
    api_key: str


@dataclass(frozen=True)
class ClientKey:
    """このLBを使う人（開発者）と、その人のキー。"""

    name: str
    key: str


@dataclass(frozen=True)
class LbSettings:
    # このLBが受け付けるキー（1つ以上）。開発者ごとに分ければ、ログで誰のリクエストか分かり、1人分だけ止められる
    api_keys: tuple[ClientKey, ...]
    nodes: tuple[NodeConfig, ...]
    strategy: str = "least_busy"
    health_interval_seconds: float = DEFAULT_HEALTH_INTERVAL_SECONDS
    health_path: str = DEFAULT_HEALTH_PATH
    # 空文字なら指標を取らない（このLBが送って処理中の数だけで判断する）
    metrics_path: str = DEFAULT_METRICS_PATH
    metrics_interval_seconds: float = DEFAULT_METRICS_INTERVAL_SECONDS
    affinity_slack: int = DEFAULT_AFFINITY_SLACK
    kv_cache_high: float = DEFAULT_KV_CACHE_HIGH


# ---- 設定 ----


def _node_name(env_part: str) -> str:
    """VLLM_NODE_COLAB_NODE_1_URL の COLAB_NODE_1 を、表示用の colab-node-1 にする（開発者の名前も同じ）。"""
    return env_part.lower().replace("_", "-")


def _client_keys(values: Mapping[str, str]) -> tuple[ClientKey, ...]:
    keys = []
    shared_key = values.get("LB_API_KEY", "").strip()
    if shared_key:
        keys.append(ClientKey(SHARED_CLIENT_NAME, shared_key))
    for env_key in sorted(values):
        match = CLIENT_KEY_KEY.match(env_key)
        if match and values[env_key].strip():
            keys.append(ClientKey(_node_name(match.group(1)), values[env_key].strip()))
    if not keys:
        raise ConfigError(
            "このLBに送るキーがありません。LB_API_KEY（全員共通）か、開発者ごとの LB_CLIENT_<名前>_API_KEY を"
            "書いてください（例: python -c \"import secrets; print(secrets.token_urlsafe(24))\" で作る）"
        )
    names = [client.name for client in keys]
    if len(set(names)) != len(names):
        raise ConfigError(f"LB_CLIENT_{SHARED_CLIENT_NAME.upper()}_API_KEY は LB_API_KEY と同じ名前になるので使えません")
    owners: dict[str, str] = {}
    for client in keys:
        if client.key in owners:
            raise ConfigError(
                f"{owners[client.key]} と {client.name} のキーが同じです。誰のリクエストか分かるよう、別の値にしてください"
            )
        owners[client.key] = client.name
    return tuple(keys)


def _validate_node_url(name: str, url: str) -> str:
    url = url.strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError(f"ノード {name} のURLは http://<ホスト名>:<ポート> の形にしてください（現在: {url}）")
    if parts.path not in ("", "/"):
        raise ConfigError(
            f"ノード {name} のURLは http://<ホスト名>:<ポート> までにしてください。"
            f"/chat や /v1 は付けません（LBが受けたパスをそのまま足すため。現在: {url}）"
        )
    return url


def _positive_float(values: Mapping[str, str], key: str, default: float) -> float:
    try:
        value = float(values.get(key, default))
    except ValueError as error:
        raise ConfigError(f"{key} は数値にしてください") from error
    if not math.isfinite(value) or value <= 0:
        raise ConfigError(f"{key} は0より大きくしてください")
    return value


def _path_setting(values: Mapping[str, str], key: str, default: str, allow_empty: bool = False) -> str:
    path = values.get(key, default).strip()
    if allow_empty and not path:
        return ""
    if not path.startswith("/"):
        raise ConfigError(f"{key} は / で始めてください（現在: {path}）")
    return path


def load_settings(env_file: Path | None, environ: Mapping[str, str]) -> LbSettings:
    """.env を読み、同じ名前の環境変数があればそちらを優先する。"""
    values: dict[str, str] = {}
    if env_file is not None and env_file.is_file():
        values.update(parse_env_file(env_file.read_text(encoding="utf-8")))
    for key, value in environ.items():
        # 空の環境変数は無視する（うっかり空にした変数で .env の値を消さない）
        if key.startswith(("LB_", "VLLM_NODE_")) and value:
            values[key] = value

    api_keys = _client_keys(values)

    default_node_key = values.get("LB_NODE_API_KEY", "").strip()
    nodes = []
    for key in sorted(values):
        match = NODE_URL_KEY.match(key)
        if not match:
            continue
        env_part = match.group(1)
        name = _node_name(env_part)
        node_key = values.get(f"VLLM_NODE_{env_part}_API_KEY", "").strip() or default_node_key
        if not node_key:
            raise ConfigError(
                f"ノード {name} のAPIキーがありません。LB_NODE_API_KEY（全ノード共通）か "
                f"VLLM_NODE_{env_part}_API_KEY を書いてください"
            )
        nodes.append(NodeConfig(name, _validate_node_url(name, values[key]), node_key))
    if not nodes:
        raise ConfigError(
            "ノードがありません。VLLM_NODE_<名前>_URL=http://<ホスト名>:8000 を1行以上書いてください"
            "（Colabのノートブックが最後に表示する値）"
        )

    strategy = values.get("LB_STRATEGY", "least_busy").strip()
    if strategy not in STRATEGIES:
        raise ConfigError(f"LB_STRATEGY は {', '.join(STRATEGIES)} のどれかにしてください（現在: {strategy}）")

    try:
        affinity_slack = int(values.get("LB_AFFINITY_SLACK", DEFAULT_AFFINITY_SLACK))
    except ValueError as error:
        raise ConfigError("LB_AFFINITY_SLACK は0以上の整数にしてください") from error
    if affinity_slack < 0:
        raise ConfigError("LB_AFFINITY_SLACK は0以上の整数にしてください")

    try:
        kv_cache_high = float(values.get("LB_KV_CACHE_HIGH", DEFAULT_KV_CACHE_HIGH))
    except ValueError as error:
        raise ConfigError("LB_KV_CACHE_HIGH は0より大きく1以下の数にしてください（例: 0.9）") from error
    if not 0 < kv_cache_high <= 1:
        raise ConfigError("LB_KV_CACHE_HIGH は0より大きく1以下の数にしてください（例: 0.9）")

    return LbSettings(
        api_keys=api_keys,
        nodes=tuple(nodes),
        strategy=strategy,
        health_interval_seconds=_positive_float(values, "LB_HEALTH_INTERVAL_SECONDS", DEFAULT_HEALTH_INTERVAL_SECONDS),
        health_path=_path_setting(values, "LB_HEALTH_PATH", DEFAULT_HEALTH_PATH),
        metrics_path=_path_setting(values, "LB_METRICS_PATH", DEFAULT_METRICS_PATH, allow_empty=True),
        metrics_interval_seconds=_positive_float(
            values, "LB_METRICS_INTERVAL_SECONDS", DEFAULT_METRICS_INTERVAL_SECONDS
        ),
        affinity_slack=affinity_slack,
        kv_cache_high=kv_cache_high,
    )


# ---- vLLMの指標 ----


@dataclass(frozen=True)
class NodeMetrics:
    running: float  # 実行中のリクエスト数
    waiting: float  # 待ち行列にあるリクエスト数
    kv_cache_usage: float  # KVキャッシュの使用率（0〜1）
    prefix_cache_hits: float | None = None  # 起動からの累計（トークン数）
    prefix_cache_queries: float | None = None

    @property
    def prefix_cache_hit_rate(self) -> float | None:
        if not self.prefix_cache_queries:
            return None
        return (self.prefix_cache_hits or 0.0) / self.prefix_cache_queries


# Prometheus のテキスト形式の1行: 名前{ラベル} 値 [時刻]
_METRIC_LINE = re.compile(r"^(?P<name>[A-Za-z_:][A-Za-z0-9_:]*)(?:\{.*\})?\s+(?P<value>\S+)")
# 名前は完全一致で見る（vllm:num_requests_waiting_by_reason のような前方一致の別の指標を拾わない）
_SUMMED_METRICS = {
    "vllm:num_requests_running": "running",
    "vllm:num_requests_waiting": "waiting",
    "vllm:prefix_cache_hits": "prefix_cache_hits",
    "vllm:prefix_cache_hits_total": "prefix_cache_hits",
    "vllm:prefix_cache_queries": "prefix_cache_queries",
    "vllm:prefix_cache_queries_total": "prefix_cache_queries",
}
# KVキャッシュの使用率。gpu_cache_usage_perc は古い版のvLLMの名前
_KV_CACHE_METRICS = frozenset({"vllm:kv_cache_usage_perc", "vllm:gpu_cache_usage_perc"})


def parse_vllm_metrics(text: str) -> NodeMetrics:
    """vLLMの /metrics（Prometheusのテキスト形式）から、振り分けに使う値を取り出す。

    データ並列などでエンジンが複数あると同じ指標がラベル違いで並ぶので、件数は合計し、
    KVキャッシュの使用率はいちばん高いものを使う。
    """
    sums: dict[str, float] = {}
    kv_cache_usage: float | None = None
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        match = _METRIC_LINE.match(line)
        if match is None:
            continue
        name = match["name"]
        if name not in _SUMMED_METRICS and name not in _KV_CACHE_METRICS:
            continue
        try:
            value = float(match["value"])
        except ValueError:
            continue
        if not math.isfinite(value):
            continue
        if name in _KV_CACHE_METRICS:
            kv_cache_usage = value if kv_cache_usage is None else max(kv_cache_usage, value)
        else:
            field = _SUMMED_METRICS[name]
            sums[field] = sums.get(field, 0.0) + value
    if "running" not in sums or "waiting" not in sums:
        raise ValueError(
            "vLLMの指標（vllm:num_requests_running / vllm:num_requests_waiting）が見つかりません。"
            "LB_METRICS_PATH が vLLM の /metrics を指しているか確認してください"
        )
    return NodeMetrics(
        running=sums["running"],
        waiting=sums["waiting"],
        kv_cache_usage=kv_cache_usage or 0.0,
        prefix_cache_hits=sums.get("prefix_cache_hits"),
        prefix_cache_queries=sums.get("prefix_cache_queries"),
    )


# ---- ノードの状態と振り分け ----


class NodeState:
    def __init__(self, config: NodeConfig):
        self.config = config
        # 起動直後は使える前提にする（起動時にすぐヘルスチェックを1回行う）
        self.healthy = True
        self.in_flight = 0  # このLBが送って、まだ応答を返し終えていない数（即時）
        self.requests_total = 0
        self.failures_total = 0
        self.last_error: str | None = None
        self.last_checked_at: float | None = None
        self.metrics: NodeMetrics | None = None
        self.metrics_at: float | None = None
        self.metrics_error: str | None = None


@dataclass(frozen=True)
class Route:
    nodes: list[NodeState]  # 送る順。先頭に送り、失敗したら次へ送り直す
    kind: str  # 送り先を決めた理由（ROUTE_*）


def _affinity_score(session_id: str, node_name: str) -> int:
    """セッションとノードの組ごとの点数。点数の高いノードへ送る（ランデブー・ハッシュ）。

    ノードが1台外れても、そのノードにいたセッションだけが次点のノードへ移り、
    他のセッションの送り先は変わらない（プレフィックスキャッシュが無駄にならない）。
    """
    digest = hashlib.sha256(f"{session_id}\0{node_name}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


def log(message: str) -> None:
    sys.stderr.write(f"[cluster_lb] {message}\n")


class Cluster:
    def __init__(self, settings: LbSettings, clock: Callable[[], float] = time.monotonic):
        self.settings = settings
        self.nodes = [NodeState(config) for config in settings.nodes]
        self._clock = clock
        self._lock = threading.Lock()
        self._round_robin = itertools.count()
        self._route_counts: Counter[str] = Counter()
        self._client_counts: Counter[str] = Counter()

    # -- 負荷 --

    def _fresh_metrics(self, node: NodeState, now: float) -> NodeMetrics | None:
        if node.metrics is None or node.metrics_at is None:
            return None
        if now - node.metrics_at > METRICS_STALE_INTERVALS * self.settings.metrics_interval_seconds:
            return None
        return node.metrics

    def _load(self, node: NodeState, now: float) -> float:
        """ノードが抱えているリクエスト数の見積り。

        vLLMの指標（実行中＋待ち）は数秒おきにしか更新されないので、その間にこのLBが送った分は
        このLBの即時の数（in_flight）で補う。大きいほうを採ると、指標の更新を待つ間に
        1台へ集中して送ってしまうのを防げ、LBを通らないリクエストの負荷も反映できる。
        """
        metrics = self._fresh_metrics(node, now)
        if metrics is None:
            return float(node.in_flight)
        return max(float(node.in_flight), metrics.running + metrics.waiting)

    def _kv_cache_full(self, node: NodeState, now: float) -> bool:
        metrics = self._fresh_metrics(node, now)
        return metrics is not None and metrics.kv_cache_usage >= self.settings.kv_cache_high

    def _pressure(self, node: NodeState, now: float) -> tuple[bool, float]:
        """空いている順に並べるための鍵。KVキャッシュが満杯でないこと、次に負荷の少なさ。"""
        return (self._kv_cache_full(node, now), self._load(node, now))

    def _should_spill(self, preferred: NodeState, least: NodeState, now: float) -> bool:
        """セッション固定先を外して、いちばん空いているノードへ移すべきか。"""
        if preferred is least:
            return False
        if self._kv_cache_full(preferred, now) and not self._kv_cache_full(least, now):
            return True
        return self._load(preferred, now) - self._load(least, now) > self.settings.affinity_slack

    # -- 振り分け --

    def route(self, session_id: str | None = None) -> Route:
        """送る順に並べたノードと、そう決めた理由。

        外れているノードも最後に並べる。生きているノードが全滅したときの最後の手段として試す
        （ヘルスチェックの間に復帰していることがあるため）。
        """
        with self._lock:
            now = self._clock()
            healthy = [node for node in self.nodes if node.healthy]
            unhealthy = [node for node in self.nodes if not node.healthy]
            if not healthy:
                route = Route(unhealthy, ROUTE_FALLBACK)
            else:
                start = next(self._round_robin) % len(healthy)
                rotated = healthy[start:] + healthy[:start]
                # 安定ソートなので、空き具合が同じノードの間では順番（round robin）が保たれる
                by_pressure = sorted(rotated, key=lambda node: self._pressure(node, now))
                if session_id:
                    by_affinity = sorted(
                        healthy, key=lambda node: _affinity_score(session_id, node.config.name), reverse=True
                    )
                    least = by_pressure[0]
                    if self._should_spill(by_affinity[0], least, now):
                        # 固定先は2番手に残す（空いているノードが失敗したら、そちらへ送り直す）
                        ordered = [least] + [node for node in by_affinity if node is not least]
                        route = Route(ordered + unhealthy, ROUTE_SPILLED)
                    else:
                        route = Route(by_affinity + unhealthy, ROUTE_AFFINITY)
                elif self.settings.strategy == "least_busy":
                    route = Route(by_pressure + unhealthy, ROUTE_LEAST_BUSY)
                else:
                    route = Route(rotated + unhealthy, ROUTE_ROUND_ROBIN)
            self._route_counts[route.kind] += 1
            return route

    # -- 状態の更新 --

    def count_client(self, name: str) -> None:
        with self._lock:
            self._client_counts[name] += 1

    def begin(self, node: NodeState) -> None:
        with self._lock:
            node.in_flight += 1
            node.requests_total += 1

    def end(self, node: NodeState) -> None:
        with self._lock:
            node.in_flight -= 1

    def mark_failure(self, node: NodeState, reason: str) -> None:
        """リクエストの失敗で、次のヘルスチェックを待たずに外す。"""
        with self._lock:
            node.failures_total += 1
            node.last_error = reason
            was_healthy, node.healthy = node.healthy, False
        if was_healthy:
            log(f"{node.config.name} を振り分け先から外しました（{reason}）")

    def mark_health(self, node: NodeState, error: str | None) -> None:
        with self._lock:
            node.last_checked_at = self._clock()
            was_healthy, node.healthy = node.healthy, error is None
            if error is not None:
                node.last_error = error
        if was_healthy and error is not None:
            log(f"{node.config.name} を振り分け先から外しました（ヘルスチェック: {error}）")
        elif not was_healthy and error is None:
            log(f"{node.config.name} が復帰しました")

    def update_metrics(self, node: NodeState, metrics: NodeMetrics | None, error: str | None = None) -> None:
        """指標を更新する。取れなかったときは前の値を残す（古くなれば _fresh_metrics が使わなくなる）。

        指標が取れないことだけでは、振り分け先から外さない（外すかはヘルスチェックが決める）。
        """
        with self._lock:
            if metrics is not None:
                node.metrics = metrics
                node.metrics_at = self._clock()
                node.metrics_error = None
            else:
                node.metrics_error = error

    def snapshot(self) -> dict:
        with self._lock:
            now = self._clock()
            nodes = []
            for node in self.nodes:
                metrics = self._fresh_metrics(node, now)
                hit_rate = None if metrics is None else metrics.prefix_cache_hit_rate
                nodes.append(
                    {
                        "name": node.config.name,
                        "url": node.config.base_url,
                        "healthy": node.healthy,
                        "load": self._load(node, now),
                        "kv_cache_full": self._kv_cache_full(node, now),
                        "in_flight": node.in_flight,
                        "requests_total": node.requests_total,
                        "failures_total": node.failures_total,
                        "last_error": node.last_error,
                        "last_checked_seconds_ago": (
                            None if node.last_checked_at is None else round(now - node.last_checked_at, 1)
                        ),
                        "metrics": None
                        if metrics is None
                        else {
                            "running": metrics.running,
                            "waiting": metrics.waiting,
                            "kv_cache_usage": round(metrics.kv_cache_usage, 3),
                            "prefix_cache_hit_rate": None if hit_rate is None else round(hit_rate, 3),
                            "age_seconds": round(now - node.metrics_at, 1),
                        },
                        "metrics_error": node.metrics_error,
                    }
                )
            return {
                "strategy": self.settings.strategy,
                "affinity_slack": self.settings.affinity_slack,
                "kv_cache_high": self.settings.kv_cache_high,
                "metrics_path": self.settings.metrics_path or None,
                "routes": dict(self._route_counts),
                # 開発者（キー）ごとのリクエスト数。キーそのものは出さない
                "clients": dict(self._client_counts),
                "nodes": nodes,
            }


# ---- ノードとの通信 ----


def _describe_os_error(error: BaseException) -> str:
    if isinstance(error, TimeoutError):
        return "時間切れ"
    return f"{type(error).__name__}: {error}"


def open_node(
    node: NodeConfig,
    method: str,
    path: str,
    body: bytes | None,
    headers: dict[str, str],
    connect_timeout: float = CONNECT_TIMEOUT_SECONDS,
    read_timeout: float = READ_TIMEOUT_SECONDS,
) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
    """ノードへ送り、応答のヘッダーまで受け取る。本文は呼び出し側がストリームで読む。

    接続できない・時間切れ・502/503/504 は NodeUnavailable にする（別のノードへ送り直してよい）。
    """
    parts = urlsplit(node.base_url)
    connection_class = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    connection = connection_class(parts.hostname, parts.port, timeout=connect_timeout)
    try:
        connection.connect()
        # 接続できたら、応答を待つ時間を長くする
        connection.sock.settimeout(read_timeout)
        connection.request(
            method, path, body=body, headers={**headers, "Authorization": f"Bearer {node.api_key}"}
        )
        response = connection.getresponse()
    except (OSError, http.client.HTTPException) as error:
        connection.close()
        raise NodeUnavailable(_describe_os_error(error)) from error
    if response.status in FAILOVER_STATUSES:
        detail = response.read(MAX_ERROR_DETAIL_CHARS).decode("utf-8", errors="replace").strip()
        connection.close()
        raise NodeUnavailable(f"HTTP {response.status}" + (f": {detail}" if detail else ""))
    return connection, response


def _status_problem(status: int) -> str | None:
    if status == 401:
        return "HTTP 401（APIキーがColab側の PROXY_API_KEY と一致しない）"
    if status != 200:
        return f"HTTP {status}"
    return None


def probe_node(node: NodeConfig, path: str, timeout: float = HEALTH_TIMEOUT_SECONDS) -> str | None:
    """ノードが応答できるかを確かめる。問題なければ None、あれば理由を返す。"""
    try:
        connection, response = open_node(node, "GET", path, None, {}, timeout, timeout)
    except NodeUnavailable as error:
        return error.reason
    try:
        response.read()
    except OSError as error:
        return _describe_os_error(error)
    finally:
        connection.close()
    return _status_problem(response.status)


def fetch_metrics(node: NodeConfig, path: str, timeout: float = HEALTH_TIMEOUT_SECONDS) -> NodeMetrics:
    """ノードのvLLMの指標を取る。取れなければ ValueError（理由つき）。"""
    try:
        connection, response = open_node(node, "GET", path, None, {"Accept": "text/plain"}, timeout, timeout)
    except NodeUnavailable as error:
        raise ValueError(error.reason) from error
    try:
        body = response.read(MAX_METRICS_BYTES + 1)
    except OSError as error:
        raise ValueError(_describe_os_error(error)) from error
    finally:
        connection.close()
    problem = _status_problem(response.status)
    if problem is not None:
        raise ValueError(problem)
    if len(body) > MAX_METRICS_BYTES:
        raise ValueError(f"/metrics の応答が大きすぎます（{MAX_METRICS_BYTES}バイト超）")
    return parse_vllm_metrics(body.decode("utf-8", errors="replace"))


class _PeriodicWorker:
    """一定間隔で run_once を呼ぶ裏方のスレッド。"""

    def __init__(self, interval_seconds: float, name: str):
        self._interval = interval_seconds
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def run_once(self) -> None:
        raise NotImplementedError

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self.run_once()
            except Exception as error:  # noqa: BLE001 (1回の失敗で監視そのものを止めない)
                log(f"{self._thread.name} で想定外のエラー: {type(error).__name__}: {error}")


class HealthChecker(_PeriodicWorker):
    def __init__(self, cluster: Cluster, settings: LbSettings):
        super().__init__(settings.health_interval_seconds, "health-checker")
        self._cluster = cluster
        self._settings = settings

    def run_once(self) -> None:
        for node in self._cluster.nodes:
            self._cluster.mark_health(node, probe_node(node.config, self._settings.health_path))

    # 起動時やテストから呼ぶ名前
    check_all = run_once


class MetricsCollector(_PeriodicWorker):
    def __init__(self, cluster: Cluster, settings: LbSettings):
        super().__init__(settings.metrics_interval_seconds, "metrics-collector")
        self._cluster = cluster
        self._settings = settings

    def run_once(self) -> None:
        for node in self._cluster.nodes:
            try:
                metrics = fetch_metrics(node.config, self._settings.metrics_path)
            except ValueError as error:
                self._cluster.update_metrics(node, None, str(error))
            else:
                self._cluster.update_metrics(node, metrics)

    collect_all = run_once


# ---- HTTPサーバー ----


class LbHandler(BaseHTTPRequestHandler):
    server: "LbServer"
    # POST の本文を読んだか（読まずに断るときは、_send_error_json が読み捨てる）
    _body_consumed = False
    # キーで分かった、リクエストの送り主（開発者の名前）。ログに出す
    _client_name = "-"

    def log_message(self, format: str, *args) -> None:  # noqa: A002 (親クラスの引数名に合わせる)
        # 本文やキーは出さない。何が来たかだけを1行で出す
        log(f"{self.address_string()} {self._client_name} {format % args}")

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
        if self._is_anthropic_request():
            error_type = ANTHROPIC_ERROR_TYPES.get(status, "api_error")
            self._send_json(status, {"type": "error", "error": {"type": error_type, "message": message}})
        else:
            self._send_json(status, {"error": message})

    def _is_anthropic_request(self) -> bool:
        return ANTHROPIC_PATH.search(urlsplit(self.path).path) is not None

    def _session_id(self) -> str | None:
        for name in SESSION_HEADERS:
            value = self.headers.get(name)
            if value is not None:
                return value
        return None

    def _forwarded_headers(self, body: bytes | None) -> dict[str, str]:
        headers = {"Accept": self.headers.get("Accept", "*/*")}
        if body is not None:
            headers["Content-Type"] = self.headers.get("Content-Type", "application/json")
        # anthropic-version・anthropic-beta などは、Claude Code のゲートウェイの要件どおりそのまま渡す
        # （vLLM は使わないものを無視する）。Authorization はノードのキーに差し替えるので渡さない
        for name in {key.lower() for key in self.headers.keys() if key.lower().startswith("anthropic-")}:
            headers[name] = ", ".join(self.headers.get_all(name))
        return headers

    def _host_is_allowed(self) -> bool:
        # 127.0.0.1 にだけバインドしているが、DNSリバインディング（別サイトの名前で127.0.0.1に
        # 届くリクエスト）を防ぐため Host も確かめる
        return self.headers.get("Host", "") in self.server.allowed_hosts

    def _authorized_client(self) -> str | None:
        """キーが合えば、その持ち主の名前を返す。"""
        supplied = self.headers.get("Authorization", "").encode()
        owner = None
        # どのキーと一致したか（何番目で一致したか）が応答時間に出ないよう、すべてと比べる
        for client in self.server.settings.api_keys:
            if hmac.compare_digest(supplied, f"Bearer {client.key}".encode()):
                owner = client.name
        return owner

    def do_GET(self) -> None:  # noqa: N802 (http.server の命名規則)
        if not self._host_is_allowed():
            self._send_error_json(HTTPStatus.FORBIDDEN, "この Host では使えません（localhost か、--allowed-host で指定した名前だけ）")
            return
        if urlsplit(self.path).path == "/lb/status":
            # キーは含まないので、ブラウザで開いて見られるよう認証なしで返す
            self._send_json(HTTPStatus.OK, self.server.cluster.snapshot())
            return
        self._proxy("GET", None)

    def do_POST(self) -> None:  # noqa: N802
        self._body_consumed = False
        if not self._host_is_allowed():
            self._send_error_json(HTTPStatus.FORBIDDEN, "この Host では使えません（localhost か、--allowed-host で指定した名前だけ）")
            return
        # application/json 以外を拒むと、別サイトからのPOSTは必ずプリフライトになり、
        # このLBはOPTIONSに答えないので、ブラウザが送信を止める（CSRF対策）
        content_type = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if content_type != "application/json":
            self._send_error_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Content-Type は application/json にしてください")
            return
        body = self._read_body()
        if body is not None:
            self._proxy("POST", body)

    def _read_body(self) -> bytes | None:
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
        body = self.rfile.read(length)
        self._body_consumed = True
        return body

    def _proxy(self, method: str, body: bytes | None) -> None:
        client_name = self._authorized_client()
        if client_name is None:
            self._send_error_json(
                HTTPStatus.UNAUTHORIZED, "Authorization: Bearer <LB_API_KEY または LB_CLIENT_<名前>_API_KEY> が要ります"
            )
            return
        self._client_name = client_name
        self.server.cluster.count_client(client_name)
        parts = urlsplit(self.path)
        if not PROXIED_PATH.match(parts.path):
            self._send_error_json(HTTPStatus.NOT_FOUND, "見つかりません（/chat/v1/... の形で送ってください）")
            return
        session_id = self._session_id()
        if session_id is not None and not SESSION_ID.match(session_id):
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                f"{' / '.join(SESSION_HEADERS)} は英数字と ._- の128文字以内にしてください",
            )
            return

        path = parts.path + (f"?{parts.query}" if parts.query else "")
        headers = self._forwarded_headers(body)

        cluster = self.server.cluster
        route = cluster.route(session_id)
        if route.kind == ROUTE_SPILLED:
            log(f"セッション {session_id} を、混雑のため {route.nodes[0].config.name} へ移しました")
        failures = []
        for node in route.nodes:
            cluster.begin(node)
            try:
                try:
                    connection, response = open_node(node.config, method, path, body, headers)
                except NodeUnavailable as error:
                    cluster.mark_failure(node, error.reason)
                    failures.append(f"{node.config.name}: {error.reason}")
                    continue
                if failures:
                    log(f"{node.config.name} へ送り直しました（{'; '.join(failures)}）")
                self._relay(node, route.kind, connection, response)
                return
            finally:
                cluster.end(node)
        self._send_error_json(
            HTTPStatus.BAD_GATEWAY,
            "応答できるノードがありません。Colabのランタイムが動いているか、/lb/status を確認してください。\n"
            + "\n".join(failures),
        )

    def _relay(
        self,
        node: NodeState,
        route_kind: str,
        connection: http.client.HTTPConnection,
        response: http.client.HTTPResponse,
    ) -> None:
        """ノードの応答を、届いた分ずつそのまま返す（SSEのストリームも溜めずに流す）。"""
        try:
            self.send_response(response.status)
            content_type = response.getheader("Content-Type")
            if content_type:
                self.send_header("Content-Type", content_type)
            self.send_header("X-Vllm-Node", node.config.name)
            self.send_header("X-Vllm-Route", route_kind)
            self.send_header("Cache-Control", "no-store")
            # 長さを転送しないので、送り終えたら接続を閉じて終わりを伝える
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            while True:
                try:
                    # read1 は届いている分だけを返す（read(n) だと n バイト溜まるまで待ち、逐次表示が止まる）
                    chunk = response.read1(64 * 1024)
                except (OSError, http.client.HTTPException) as error:
                    # 生成の途中でノードとの接続が切れた（チャンク形式の途中で切れると IncompleteRead になる）。
                    # ヘッダーは送信済みなので、SSEのイベントとして伝える
                    reason = _describe_os_error(error)
                    self.server.cluster.mark_failure(node, f"応答の途中で切断: {reason}")
                    self.wfile.write(self._stream_error_event(f"生成の途中で {node.config.name} との接続が切れました（{reason}）"))
                    self.wfile.flush()
                    return
                if not chunk:
                    return
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # 呼び出し側（chat_ui の停止ボタンなど）が切った。ノードとの接続を閉じれば、Colab側の生成も止まる
            return
        finally:
            connection.close()

    def _stream_error_event(self, message: str) -> bytes:
        if self._is_anthropic_request():
            # Anthropic の逐次応答のエラーの形（Claude Code はこれを読んでエラーとして扱う）
            event = {"type": "error", "error": {"type": "api_error", "message": message}}
            return f"event: error\ndata: {json.dumps(event, ensure_ascii=False)}\n\n".encode("utf-8")
        # OpenAI 互換（chat_ui）: chat_ui は data 行の error.message を表示する
        event = {"error": {"message": message}}
        return f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode("utf-8")


class LbServer(ThreadingHTTPServer):
    # 停止（Ctrl+C）時に、生成中のスレッドの終了を待たない
    daemon_threads = True
    # Windows の SO_REUSEADDR は、別のプロセスが使用中のポートにも重ねてバインドできてしまう
    # （どちらにリクエストが届くか分からず、横取りもできる）。Windowsでは使わず、使用中ならエラーにする
    allow_reuse_address = sys.platform != "win32"

    def __init__(
        self,
        settings: LbSettings,
        host: str,
        port: int,
        cluster: Cluster | None = None,
        extra_allowed_hosts: tuple[str, ...] = (),
    ):
        super().__init__((host, port), LbHandler)
        self.settings = settings
        self.cluster = cluster or Cluster(settings)
        bound_port = self.server_address[1]  # port=0 のときは実際に割り当てられた番号
        # 共有のLBでは、前段の nginx（lb-front）が付ける Host（例: cluster-lb:8100）も受け付ける
        self.allowed_hosts = {f"127.0.0.1:{bound_port}", f"localhost:{bound_port}", *extra_allowed_hosts}


def _describe_node(node: NodeState) -> str:
    state = "OK" if node.healthy else f"応答なし（{node.last_error}）"
    if node.metrics is not None:
        m = node.metrics
        state += f"、指標: 実行中 {m.running:g}・待ち {m.waiting:g}・KVキャッシュ {m.kv_cache_usage:.0%}"
    elif node.metrics_error:
        state += f"、指標なし（{node.metrics_error}）"
    return state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ColabのvLLMノードの前段に置くロードバランサー")
    parser.add_argument(
        "--env", type=Path, default=DEFAULT_ENV_FILE, help=f"ノードとキーを書いた .env（既定: {DEFAULT_ENV_FILE}）"
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"待ち受けるポート（既定: {DEFAULT_PORT}）")
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="待ち受けるアドレス（既定: 127.0.0.1）。共有のLBをコンテナで動かすときだけ 0.0.0.0 にし、"
        "ポートは公開せず、前段の nginx（HTTPS・接続元の制限）だけが届くようにする",
    )
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        metavar="名前:ポート",
        help="受け付ける Host ヘッダー（localhost 以外）。前段の nginx が付ける値（例: cluster-lb:8100）。何度でも指定できる",
    )
    args = parser.parse_args(argv)
    invalid_hosts = [value for value in args.allowed_host if not ALLOWED_HOST.match(value)]
    if invalid_hosts:
        print(f"設定エラー: --allowed-host は 名前:ポート の形にしてください（現在: {', '.join(invalid_hosts)}）", file=sys.stderr)
        return 2

    try:
        settings = load_settings(args.env, os.environ)
    except ConfigError as error:
        print(f"設定エラー: {error}", file=sys.stderr)
        return 2

    # 既定では、他のPCから使われないよう 127.0.0.1 にだけバインドする（ノードのキーを付けて転送するため）
    try:
        server = LbServer(settings, args.host, args.port, extra_allowed_hosts=tuple(args.allowed_host))
    except OSError as error:
        print(
            f"ポート {args.port} で待ち受けられません（{error}）。すでに cluster_lb が動いていないか確認するか、"
            "--port で別の番号を指定してください",
            file=sys.stderr,
        )
        return 3

    workers: list[_PeriodicWorker] = [HealthChecker(server.cluster, settings)]
    if settings.metrics_path:
        workers.append(MetricsCollector(server.cluster, settings))
    metrics_note = (
        f"vLLMの指標: {settings.metrics_interval_seconds:g}秒ごと（{settings.metrics_path}）"
        if settings.metrics_path
        else "vLLMの指標: 使わない（LBが送って処理中の数だけで判断）"
    )
    print(f"受け付けるキー: {', '.join(client.name for client in settings.api_keys)}")
    print(
        f"振り分け方: {settings.strategy}、セッション固定の許容差: {settings.affinity_slack}件、"
        f"ヘルスチェック: {settings.health_interval_seconds:g}秒ごと、{metrics_note}"
    )
    print("ノードを確かめています…")
    for worker in workers:
        worker.run_once()
    for node in server.cluster.nodes:
        print(f"  {node.config.name}: {node.config.base_url} … {_describe_node(node)}")
    for worker in workers:
        worker.start()

    base = f"http://127.0.0.1:{server.server_address[1]}"
    print(f"\n待ち受け: {args.host}:{server.server_address[1]}（止めるときは Ctrl+C）")
    if args.host == "127.0.0.1":
        print(f"状態: {base}/lb/status")
        print(f"chat_ui・RAGアプリの .env: VLLM_CHAT_URL={base}/chat と VLLM_API_KEY=<LB_API_KEY>")
        print(f"Claude Code: ANTHROPIC_BASE_URL={base}/chat と ANTHROPIC_AUTH_TOKEN=<LB_API_KEY>")
    else:
        print("共有のLBとして待ち受けています。クライアントは、前段の nginx（lb-front。HTTPS）のURLを使います")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("停止しました")
    finally:
        for worker in workers:
            worker.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
