# cluster_lb — ColabのvLLMノード（複数台）のロードバランサー

Colabで立てた複数のvLLMノード（`colab/quantize_and_serve_vllm.ipynb` を `EXPOSE_VIA = "tailscale"` で実行したもの）の前段に置き、リクエストを振り分ける。開発機で動かす。Python 3.10以上の標準ライブラリだけで動く。

```
chat_ui / RAGアプリ → cluster_lb（127.0.0.1:8100）─┬→ colab-node-1: 認証プロキシ → vLLM
                                                  └→ colab-node-2: 認証プロキシ → vLLM
                       （開発機とColabは Tailscale の私設ネットワークでつながる）
```

## できること

| 機能 | 内容 |
|---|---|
| 負荷に応じた振り分け | `least_busy`（既定）: 各ノードのvLLMが `/metrics` で報告する「実行中・待ち」の件数と、このLBが送って処理中の件数から、いちばん空いているノードへ送る。KVキャッシュがほぼ満杯（既定90%以上）のノードは後回し。`round_robin`（順番に）も選べる |
| 上限付きのセッション固定 | `X-Session-Id` ヘッダー（無ければ Claude Code が付ける `x-claude-code-session-id`）が同じリクエストは同じノードへ送り、そのノードのプレフィックスキャッシュ（会話の前半の計算結果）を再利用させる。ただし固定先が、いちばん空いているノードより `LB_AFFINITY_SLACK`（既定2）件を超えて混んでいるか、KVキャッシュが満杯なら、空いているノードへ移す。空いたら固定先へ戻る |
| ヘルスチェック | 10秒ごとに各ノードの `/chat/v1/models` を確かめ、応答しないノードを外す。応答が戻れば自動で復帰させる |
| フェイルオーバー | 送り先に接続できない（5秒で打ち切る）か、ノードが 502/503/504 を返したら、応答を返し始める前に別のノードへ送り直す |
| 状態の確認 | ブラウザで http://127.0.0.1:8100/lb/status を開く（キーは表示しない） |

**Claude Code からも使える**: vLLM の Anthropic 互換API（`/v1/messages`）をそのまま通す。`ANTHROPIC_BASE_URL=http://127.0.0.1:8100/chat`、`ANTHROPIC_AUTH_TOKEN=<LB_API_KEY>` にする。GB10では、開発者全員で共有するLBを HTTPS でつなぐ（手順は `docs/gb10/README.md` の11章）。`anthropic-*` ヘッダーはそのままノードへ渡し、`/v1/messages` へのエラー（生成の途中で切れた場合も）は Anthropic の形で返す。

応答には、処理したノードの名前（`X-Vllm-Node`）と、そこへ送った理由（`X-Vllm-Route`）を付ける。chat_ui は、ノード名を応答ごとにモデル名の横へ表示し、混雑で移ったときは「（混雑のため別ノード）」と添える。

### 負荷の数え方

ノードの負荷 ＝ 「vLLMが報告する 実行中＋待ち」と「このLBが送って処理中の件数」の **大きいほう**。

- vLLMの指標は3秒ごと（`LB_METRICS_INTERVAL_SECONDS`）にしか更新されない。その間にこのLBが送った分はLBの即時の件数で数えるので、指標の更新を待つ間に1台へ集中して送ることはない
- LBを通らないリクエスト（Colabのノートブックから直接送ったものなど）の負荷は、vLLMの指標で反映される
- 指標が取れない・古い（間隔の3倍より前）ときは、LBの件数だけで判断する。指標が取れないことだけでは、ノードを振り分け先から外さない（外すかはヘルスチェックが決める）

### `X-Vllm-Route` の値（`/lb/status` の `routes` にも件数が出る）

| 値 | 意味 |
|---|---|
| `affinity` | セッション固定どおりに送った |
| `spilled` | 固定先が混んでいた（またはKVキャッシュが満杯だった）ので、空いているノードへ移した。移った先には会話の前半のキャッシュが無いので、初トークンが遅くなることがある |
| `least_busy` / `round_robin` | セッションIDが無く、振り分け方どおりに送った |
| `fallback` | 生きているノードが無く、外したノードを試した |

## 準備（初回だけ）

1. **Tailscale**: アカウントを作り、開発機（Windows）に Tailscale を入れてログインする
2. 管理画面の Settings → Keys で、**Reusable** と **Ephemeral** を付けた認証キーを作る
3. Colabのシークレットに次を登録する
   - `TAILSCALE_AUTHKEY`: 2の認証キー
   - `PROXY_API_KEY`: 全ノード共通のAPIキー（適当な長い文字列。下の `LB_NODE_API_KEY` と同じ値にする）
4. `cluster_lb/.env.example` を `cluster_lb/.env` にコピーし、`LB_API_KEY` と `LB_NODE_API_KEY` を書く

## 使い方

1. Colabでノードを立てる（`colab/quantize_and_serve_vllm.ipynb` の「2台構成（クラスタ）で使う」を参照）。各ノードのセル13が表示する `VLLM_NODE_..._URL=...` の行を、`cluster_lb/.env` に書く
2. LBを起動する。起動時に、各ノードに届くかを表示する

   ```powershell
   python cluster_lb\lb.py
   ```

3. chat_ui（やRAGアプリ）の `.env` を、LBに向ける

   ```
   VLLM_CHAT_URL=http://127.0.0.1:8100/chat
   VLLM_API_KEY=<LB_API_KEY と同じ値>
   VLLM_CHAT_MODEL=qwen3-14b-w4a16
   ```

ノードのURLはTailscaleの名前なので、Colabを起動し直しても変わらない（`PROXY_API_KEY` をシークレットにしていれば、キーも変わらない）。そのため `.env` は書き換えずに済む。

## 確かめてみること

| 試すこと | 見るところ |
|---|---|
| 振り分け | chat_ui で会話を消しながら何度か送ると、応答の見出しのノード名が変わる。`/lb/status` の `requests_total` が両方で増える |
| セッション固定 | 同じ会話を続けると、ずっと同じノードが答える。`/lb/status` の `prefix_cache_hit_rate`（プレフィックスキャッシュの再利用率）が上がる |
| 混雑時の移動 | 片方のノードへ、Colabのノートブックから長い生成をいくつか直接送って混ませる。その間に chat_ui で会話を続けると、見出しに「（混雑のため別ノード）」と出て、もう片方が答える。`/lb/status` の `load` と `metrics` で混み具合が見える |
| フェイルオーバー | 片方のColabで新しいセルを作り、`stop_stale_processes(f"{VLLM_VENV}/bin/vllm serve"); stop_stale_processes("VLLM::")` を実行してvLLMを止める（ランタイムを切断してもよい）。送り続けても、もう片方が答える。`/lb/status` でそのノードが `healthy: false` になり、LBのターミナルに「外しました」と出る |
| 復帰 | 止めたノードのセル7を実行し直すと、10秒ほどで「復帰しました」と出て、振り分けに戻る |

## うまくいかないとき

| 症状 | 原因と対処 |
|---|---|
| 起動時に「応答なし（時間切れ）」 | 開発機の Tailscale がログインしていない、またはColab側の参加に失敗している。Colabのセル11の出力と、Tailscale管理画面の Machines にノードがあるかを確認する |
| 起動時に「HTTP 401（APIキーが…一致しない）」 | `LB_NODE_API_KEY` がColabのシークレット `PROXY_API_KEY` と違う |
| 起動時に「指標なし（…LB_METRICS_PATH…）」や「指標なし（HTTP 404）」 | `LB_METRICS_PATH` が vLLM の `/metrics` を指していない。Colabの認証プロキシ経由なら `/chat/metrics`、vLLMへ直接なら `/metrics`。指標が無くても、LBの件数だけで振り分けは動く |
| ノード名が `colab-node-1-1` のようにずれた | 前回のノードが管理画面に残っている。Machines で古いノードを削除し、Colabのセル11を実行し直す。または `.env` のURLをずれた名前に合わせる |
| 届くかを単独で確かめたい | 開発機の PowerShell で `curl.exe -s -o NUL -w "%{http_code}`n" http://colab-node-1.xxxx.ts.net:8000/chat/v1/models`。401 なら届いている（キー無しなので401が正しい） |

## 共有のLBとして使う（GB10）

ここまでの使い方は、開発機1台で動かし、その開発機からだけ使う形である。GB10の構成（`docs/gb10/README.md`）では、片方のGB10がLBを兼任し、開発者全員が使う。そのために次の機能がある。

| 機能 | 内容 |
|---|---|
| 開発者ごとのキー | `.env`（環境変数）に `LB_CLIENT_<名前>_API_KEY=<キー>` を1人1行書く。キーごとに名前が付き、ログと `/lb/status` の `clients` に、誰のリクエストが何件かが出る。`LB_API_KEY`（全員共通）と併用もできる。同じキーを2人に割り当てるとエラーにする |
| 待ち受けるアドレス | `--host 0.0.0.0` で、コンテナの外から届くようにする。既定は `127.0.0.1` |
| 前段の nginx の Host | `--allowed-host cluster-lb:8100` で、前段の nginx（HTTPS・接続元の制限）が付ける Host を受け付ける。既定では `127.0.0.1`・`localhost` 以外の Host は断る（DNSリバインディング対策） |

`--host 0.0.0.0` にするときは、LBのポートを直接公開しないこと。HTTPS と接続元の制限を前段の nginx に任せる前提である（`docs/gb10/lb/compose.yaml` がその形）。

## テスト

```powershell
python -m unittest discover -s cluster_lb/tests
```

偽のノードを2台立てて確かめる。確かめる内容は次のとおり。
- 負荷（vLLMの指標）に応じた振り分けと、上限付きのセッション固定
- フェイルオーバーとヘルスチェック
- ストリームを溜めずに流すこと
- Claude Code（Anthropic Messages API）向けのヘッダーとエラーの形
- 開発者ごとのキー
- 不正なリクエストを断ること

## 制約

- このLB自体は1台で動く。冗長にするには、2台で動かして前段で切り替える（GB10では2台のLBを keepalived の仮想IPで切り替える。`docs/gb10/README.md` の10章）
- 生成の途中でノードが落ちた場合は、送り直さない（返し始めた応答は取り消せないため）。画面にはエラーとして表示される
