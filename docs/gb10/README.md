# GB10 2台で「複製＋ロードバランサー」構成を作り、VS Code の Claude Code から使う手順書

GB10（NVIDIA Grace Blackwell GB10 を積んだ小型機。DGX Spark など）2台それぞれに、同じモデルを丸ごと載せる。ロードバランサー（`cluster_lb`）も**2台の両方で動かし**、開発者全員が **VS Code の Claude Code** から使う。開発PCがつなぐのは、keepalived が2台のどちらかに持たせる**仮想IP**である。仮想IPを持つGB10が止まると、数秒でもう1台が引き取る。Colabで検証した2台構成（`colab/quantize_and_serve_vllm.ipynb` ＋ `cluster_lb`）を、GB10へ移すための手順である。

- **得られるもの**
  - 同時に処理できる件数が約2倍になる（開発者が複数いても、互いの待ちが減る）
  - どちらのGB10が止まっても、数秒で使い続けられる（vLLM が止まれば cluster-lb が、ロードバランサーやGB10ごと止まれば keepalived が切り替える）
  - ノードのキーは開発PCに配らない。開発者ごとのキーで、誰のリクエストかが分かる
- **得られないもの**
  - 載せられるモデルの大きさは1台分（メモリ128GB）のまま
  - モデルを2台に分割する方式（テンソル並列・パイプライン並列）は採らない。GB10の2台構成では、まだ不安定な報告が多いため
  - 切り替えの瞬間に処理中だった応答は切れる（同じ指示をもう一度送れば続けられる）
- **Claude Code とのつなぎ方**
  - vLLM は Anthropic Messages API（`/v1/messages`）を備えている。Claude Code は `ANTHROPIC_BASE_URL` で宛先を変えられるので、宛先を仮想IPのロードバランサーにする
  - Anthropic は、Claude Code を Claude 以外のモデルで使う構成をサポートしていない。動作は自己責任で、Claude Code の更新で動かなくなることもある（[15章](#15-制約と今後の課題)）

> **検証状況**
> - 確かめたこと: この手順書の設定ファイル（`node/`・`lb/`）・`cluster_lb`・keepalived の設定・ツールを、手元のDockerで偽のvLLMを相手に動かした（[付録A](#付録a-検証状況)）
> - 確かめていないこと: GB10の実機、NGCのvLLMコンテナ、GB10上でのモデルの動作、実機のLANでの keepalived、本物の Claude Code との組み合わせ。各章の「確認」で確かめる

---

## 目次

1. [全体像](#1-全体像)
2. [用意するもの](#2-用意するもの)
3. [ネットワークの準備](#3-ネットワークの準備)
4. [各GB10の準備](#4-各gb10の準備)
5. [vLLM単体の動作確認](#5-vllm単体の動作確認)
6. [モデルを決めて置く](#6-モデルを決めて置く)
7. [ノードを立てる（2台とも）](#7-ノードを立てる2台とも)
8. [ノード単体の確認](#8-ノード単体の確認)
9. [ロードバランサーを立てる（2台とも）](#9-ロードバランサーを立てる2台とも)
10. [自動切り替え（keepalived）](#10-自動切り替えkeepalived)
11. [VS Code の Claude Code をつなぐ（各開発PC）](#11-vs-code-の-claude-code-をつなぐ各開発pc)
12. [受け入れ試験](#12-受け入れ試験)
13. [運用](#13-運用)
14. [トラブルシューティング](#14-トラブルシューティング)
15. [制約と今後の課題](#15-制約と今後の課題)

---

## 1. 全体像

```
 開発PC（Windows。何台でも）
 ┌────────────────────────────┐
 │ VS Code ＋ Claude Code      │  ANTHROPIC_BASE_URL=https://192.168.1.10:8443/chat（仮想IP）
 │ （開発者ごとのキー）        │  ANTHROPIC_AUTH_TOKEN=<自分のキー>
 └─────────────┬──────────────┘
               │ HTTPS → 仮想IP 192.168.1.10（keepalived が、どちらか1台に持たせる）
               ▼
 ┌───────────────────────────────┐  VRRP   ┌───────────────────────────────┐
 │ gb10-node-1（192.168.1.11）    │◄──────►│ gb10-node-2（192.168.1.12）    │
 │  keepalived（仮想IPを持つ側）  │ 生死の  │  keepalived（待機）            │
 │  lb-front → cluster-lb ──┐     │ 知らせ  │  lb-front → cluster-lb ──┐     │
 │      ┌───────────────────┤     │         │      ┌───────────────────┤     │
 │      ▼ :8001（内側）     │     │         │      ▼ :8001（内側）     │     │
 │  gateway → vllm-chat     └─────┼── LAN ─►│  gateway → vllm-chat     │     │
 │      ▲ :8000                   │  :8000  │      ▲ :8000             │     │
 │      └─────────────────────────┼◄────────┼──────────────────────────┘     │
 └───────────────────────────────┘         └───────────────────────────────┘
```

どちらのGB10の cluster-lb も、2台の vLLM の両方へ振り分ける。開発PCのリクエストを受けるのは、仮想IPを持っているGB10の cluster-lb だけである。

| 部品 | 置き場所 | 構成ファイル | 役割 |
|---|---|---|---|
| Claude Code（VS Code 拡張機能） | 各開発PC | — | Anthropic Messages API でリクエストを送る。会話ごとに `x-claude-code-session-id` ヘッダーを付ける |
| keepalived | 2台のGB10（ホストに入れる） | `lb/keepalived/` | 仮想IPを、ロードバランサーが動いているほうのGB10に持たせる。持っている側が止まると、もう1台が引き取る |
| lb-front（nginx） | 2台のGB10 | `lb/` | 開発PCからの入口（ポート8443、HTTPS）。接続元を開発PCのアドレスに限る |
| cluster-lb | 2台のGB10 | `lb/` | 開発者ごとのキーを確かめ、負荷（vLLMの指標）に応じて振り分ける。会話ごとのセッション固定（上限つき）、ヘルスチェック、フェイルオーバーも行う。ポートは公開しない |
| gateway（nginx） | 2台のGB10 | `node/` | ノードの入口。キーを確かめ、`/chat/...` を先頭を外して vllm-chat へ渡す。`:8000`（LAN）は2台のGB10からだけ受け付ける。`:8001` は同じGB10の cluster-lb 用で、ホストに公開しない |
| vllm-chat | 2台のGB10 | `node/` | NVIDIAのvLLMコンテナ。Anthropic Messages API とOpenAI互換APIに答える。ホストにはポートを公開しない |

### セッション固定が大事な理由

- Claude Code は、1回の指示の中で何度もリクエストを送る（ファイルを読む → 考える → 書く…）
- 毎回、それまでの会話の全体（システムプロンプト・ツール定義・読んだファイル。数万〜十数万トークン）を送り直す
- vLLM は、同じノードに同じ前半が届けば計算結果（プレフィックスキャッシュ）を使い回せる。だが別のノードに届くと、前半を最初から計算し直し、応答の始まりが大きく遅れる
- そのため cluster-lb は、Claude Code が付ける `x-claude-code-session-id` が同じリクエストを同じノードへ送る。どちらのGB10の cluster-lb でも、同じ会話は同じノードへ送る（会話IDとノード名だけで決まるため）。仮想IPが移っても、会話の担当ノードは変わらない
- ただし、そのノードが混みすぎたときは、空いているノードへ移す（[9章](#9-ロードバランサーを立てる2台とも)）

### この形にした理由

| 決めたこと | 理由 |
|---|---|
| ロードバランサーを2台とも動かし、仮想IPで1つに見せる | ロードバランサーを1台にすると、そのGB10が止まったときに全員が止まる。仮想IPなら、開発PCの設定を変えずに切り替わる |
| 仮想IPは取り返さない（nopreempt） | 元のGB10が直るたびに仮想IPを戻すと、そのたびに処理中の応答が切れる。2台のロードバランサーは同じ働きをするので、どちらが持っていてもよい |
| 開発PCとの間を HTTPS にする | キーと会話の中身（ソースコードを含む）がLANを流れるため |
| 開発者ごとにキーを分ける | ログと `/lb/status` で誰のリクエストかが分かり、1人分だけ止めることもできる |
| vLLM と cluster-lb のポートを公開しない | vLLMの `--api-key` が守るのは `/v1` などの配下だけで、`/invocations`（推論を実行できる）や `/metrics` は認証なしで開いたままになる（vLLM公式の注意書き）。外から届くのは lb-front と gateway だけにする |
| 同じGB10の中は `gateway:8001` でつなぐ | 同じGB10の中から公開ポート（`:8000`）へつなぐと、Docker のアドレス変換で接続元のアドレスが変わり、接続元による制限が当てにならない。内側だけのポートなら、届くのはそのGB10のコンテナだけになる |

---

## 2. 用意するもの

| もの | 内容 |
|---|---|
| GB10 2台 | DGX OS（Ubuntu系）が入った状態。Docker・Docker Compose v2・NVIDIA Container Toolkit が使えること（[4章](#4-各gb10の準備)で確かめる）。keepalived は10章で入れる |
| LAN | 2台のGB10と開発PCが同じネットワーク（同じセグメント）にある。仮想IPは、同じセグメントの中でしか移せない。GB10同士をつなぐ高速ポート（ConnectX-7）の直結は、この構成では**要らない** |
| 空いているIPアドレス1つ | 仮想IPに使う。DHCPで配られる範囲の外で、ほかの機器が使っていないもの |
| 開発PC | VS Code と Claude Code 拡張機能。Python 3.10以上（受け入れ試験の `load_test.py` だけで使う。追加のパッケージは要らない）。このリポジトリを置く |
| NGCの確認 | vLLMコンテナのタグを NGC カタログ（`nvcr.io/nvidia/vllm`）で確かめる。公開イメージなので、通常はログイン不要 |
| Hugging Face トークン | 制限付き（gated）モデルを使うときだけ |

---

## 3. ネットワークの準備

1. **IPアドレスを固定する**（DHCPの予約か、静的な設定）。この手順書では次の値を例に使う。実際の値に読み替えること

   | ホスト | 例 | 役割 |
   |---|---|---|
   | 仮想IP | `192.168.1.10` | 開発PCがつなぐ先。どちらかのGB10が持つ |
   | gb10-node-1 | `192.168.1.11` | ノード＋ロードバランサー |
   | gb10-node-2 | `192.168.1.12` | ノード＋ロードバランサー |
   | 開発PC | `192.168.1.16`〜`.31`（`192.168.1.16/28`） | Claude Code。まとまった範囲にしておくと、許可の設定が1行で済む |

2. **ファイアウォールについての注意**:
   - Docker が公開したポートには、`ufw` で設定した拒否ルールが効かない（Docker が iptables を直接書き換えるため）
   - この構成では、接続元の制限を nginx の `allow` で行う。`ufw` に頼らないこと
     - lb-front（:8443）: 開発PCの範囲だけ（`lb/.env` の `DEV_ALLOW_CIDR`）
     - gateway（:8000）: 2台のGB10だけ（`node/.env` の `LB_ALLOW_CIDR`・`LB_ALLOW_CIDR_2`）
   - keepalived 同士は、VRRP（IPプロトコル番号112）でやり取りする。ホストの `ufw` を有効にしている場合は、相手のGB10からの VRRP を許可する（`sudo ufw status` で有効かを確かめる）

3. **GB10同士の通信**: cluster-lb からもう1台の gateway への通信は、HTTPS ではなく平文の HTTP で流れる（中身はノードのキーと会話）。2台を同じスイッチにつなぎ、LANの他の機器を通らないようにする（[15章](#15-制約と今後の課題)）

---

## 4. 各GB10の準備

**2台とも**同じ作業をする。

1. OSを最新にする（DGX OS の手順に従う）
2. Docker とGPUが使えるかを確かめる

   ```bash
   docker --version
   docker compose version          # v2 であること
   groups | grep -q docker && echo "docker グループに入っている" || echo "sudo usermod -aG docker $USER のあと再ログイン"
   ```

3. vLLMコンテナのタグを決める
   - NGCカタログの `nvcr.io/nvidia/vllm` で最新のタグを確認し、**2台で同じタグ**を使う
   - NVIDIAのDGX Spark向け手順に出てくる `26.02-py3` は例であり、最新とは限らない
   - Claude Code は vLLM の Anthropic Messages API（`/v1/messages`）を使う。新しめのタグを選び、[5章](#5-vllm単体の動作確認)でこのAPIが動くことを確かめる

   ```bash
   export VLLM_IMAGE_TAG=<確認したタグ>
   docker pull nvcr.io/nvidia/vllm:${VLLM_IMAGE_TAG}
   docker run --rm --gpus all nvcr.io/nvidia/vllm:${VLLM_IMAGE_TAG} nvidia-smi
   ```

   **確認**: `nvidia-smi` に GB10 のGPUが表示される。

4. 置き場所を作る

   ```bash
   sudo mkdir -p /srv/vllm-node /srv/vllm-lb/app /srv/models /srv/hf-cache
   sudo chown -R "$USER": /srv/vllm-node /srv/vllm-lb /srv/models /srv/hf-cache
   ```

---

## 5. vLLM単体の動作確認

ノードの構成に入る前に、**1台で**、小さいモデルで確かめる。確かめるのは次の3つ: vLLM が動くか、Claude Code が使う Anthropic Messages API に答えるか、ツール呼び出しが返るか。

```bash
docker run --rm -it --gpus all --ipc=host -p 127.0.0.1:8001:8000 \
  -v /srv/hf-cache:/root/.cache/huggingface \
  nvcr.io/nvidia/vllm:${VLLM_IMAGE_TAG} \
  vllm serve openai/gpt-oss-20b --gpu-memory-utilization 0.5 \
    --enable-auto-tool-choice --tool-call-parser openai
```

別のターミナルで:

```bash
# 1. OpenAI互換API
curl -s http://127.0.0.1:8001/v1/chat/completions -H "Content-Type: application/json" \
  -d '{"model": "openai/gpt-oss-20b", "messages": [{"role": "user", "content": "日本の首都は？"}], "max_tokens": 256}'

# 2. Anthropic Messages API（Claude Code が使う）
curl -s http://127.0.0.1:8001/v1/messages -H "Content-Type: application/json" -H "anthropic-version: 2023-06-01" \
  -d '{"model": "openai/gpt-oss-20b", "max_tokens": 256, "messages": [{"role": "user", "content": "日本の首都は？"}]}'

# 3. ツール呼び出し（Claude Code はファイルの読み書きなどをすべてツールで行う）
curl -s http://127.0.0.1:8001/v1/messages -H "Content-Type: application/json" -H "anthropic-version: 2023-06-01" \
  -d '{"model": "openai/gpt-oss-20b", "max_tokens": 512,
       "tools": [{"name": "get_weather", "description": "都市の天気を返す",
                  "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}],
       "messages": [{"role": "user", "content": "東京の天気を get_weather で調べて"}]}'
```

**確認**:
- 1 と 2 で回答が返る
- 2 の応答は `"type": "message"` で始まる
- 3 の応答の `content` に `"type": "tool_use"` があり、`"stop_reason": "tool_use"` になっている

終わったら Ctrl+C で止める。

> ここで動かない場合は、ノードの構成に進まず、[14章](#14-トラブルシューティング)の「vLLMが起動しない」を見る。
> - 2 だけが `404` なら、そのタグの vLLM が Anthropic Messages API を備えていない。新しいタグを試す
> - NVIDIAのイメージで動かない報告もある。GB10向けにコミュニティが作ったイメージ（例: `ghcr.io/timothystewart6/vllm-gb10`、`eugr/spark-vllm-docker`）もあるが、公式ではない。使う場合は中身と更新状況を確かめてから、タグを固定して使う

---

## 6. モデルを決めて置く

### Claude Code に向くモデルの条件

| 条件 | 理由 |
|---|---|
| **ツール呼び出しに強い** | Claude Code はファイルを読む・書く・コマンドを実行する、をすべてツール呼び出しで行う。ツール呼び出しが崩れるモデルでは、何も作業できない |
| **長い文脈（128Kトークン程度）を扱える** | システムプロンプトとツール定義だけで数万トークンあり、そこに読んだファイルが積み上がる。また Claude Code の自動要約（compact）の窓は 100,000 トークン未満にできないので、`CHAT_MAX_MODEL_LEN` は 131072 以上にする |
| **1台（128GB）に収まる** | 複製構成なので、重みとKVキャッシュ（長い文脈の分）が1台に収まること。GB10はCPUとGPUがメモリを共有し、OSや他のプロセスもそこから使うので、実機で余裕を見ながら決める |
| **vLLMにツール呼び出しのパーサーがある** | `--tool-call-parser` で指定できるモデルであること |

### 候補

| 候補 | 大きさの目安 | `CHAT_EXTRA_ARGS` | 備考 |
|---|---|---|---|
| `openai/gpt-oss-120b` | 約63GB（MXFP4） | `--enable-auto-tool-choice --tool-call-parser openai` | vLLM公式の Claude Code 連携の手順で例に使われているモデル。文脈は最大131072トークン。**最初の候補** |
| `Qwen/Qwen3-Coder-30B-A3B-Instruct` | 約61GB（BF16） | `--enable-auto-tool-choice --tool-call-parser qwen3_coder` | コーディング向け。文脈は最大262144トークン。動きが軽い（有効なパラメーターが3B） |
| Colabで量子化した `Qwen3-14B-W4A16` | 約10GB | `--reasoning-parser qwen3 --enable-auto-tool-choice --tool-call-parser hermes` | 小さいので起動が速く、**つながるかの確認**に向く。ただし Claude Code の作業用には力不足。本来の文脈が32Kトークンで、`CHAT_MAX_MODEL_LEN` も 40960 以下にする必要があり、自動要約の条件を満たせない |

- 量子化の形式（NVFP4・FP8 など）を変えた版を使う場合は、GB10上のvLLMで動かない報告もある。**必ず1台で動作と精度を確かめてから**使う
- 置き方:
  - Hugging Face のモデルは、`CHAT_MODEL` にモデル名を書く。初回起動時に `HF_CACHE_DIR` へダウンロードされる
  - 自分で量子化したモデルは、`/srv/models/<フォルダ名>` に写し、`CHAT_MODEL=/models/<フォルダ名>` とする

### 両方のノードで、必ずそろえること

- モデル（同じ重み・同じ量子化）
- `CHAT_SERVED_NAME`（Claude Code が指定するモデル名）と `CHAT_MAX_MODEL_LEN`
- `CHAT_EXTRA_ARGS`（ツール呼び出しのパーサーなど）と vLLMコンテナのタグ

そろっていないと、どちらのノードに振り分けられたかで、答えやツール呼び出しの成否が変わる。

---

## 7. ノードを立てる（2台とも）

まず **gb10-node-1** で行う。

1. このリポジトリの `docs/gb10/node/` の中身を、GB10の `/srv/vllm-node/` に写す

   ```bash
   # 開発PCから（例）
   scp -r docs/gb10/node/. gb10-node-1:/srv/vllm-node/
   ```

2. `.env` を作る

   ```bash
   cd /srv/vllm-node
   cp .env.example .env
   chmod 600 .env
   python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # PROXY_API_KEY に使う（2台で同じ値）
   nano .env
   ```

   最低限書く値:

   | 変数 | 例 |
   |---|---|
   | `VLLM_IMAGE_TAG` | 4章で決めたタグ |
   | `CHAT_MODEL` | `openai/gpt-oss-120b` |
   | `CHAT_SERVED_NAME` | `gpt-oss-120b` |
   | `CHAT_MAX_MODEL_LEN` | `131072`（既定値。Claude Code の設定にも同じ値を書く） |
   | `CHAT_EXTRA_ARGS` | `--enable-auto-tool-choice --tool-call-parser openai`（6章の表を参照） |
   | `PROXY_API_KEY` | 上で作ったキー |
   | `LB_ALLOW_CIDR` | `192.168.1.11/32`（gb10-node-1。ロードバランサーを動かすGB10） |
   | `LB_ALLOW_CIDR_2` | `192.168.1.12/32`（gb10-node-2。同上） |

   メモリの設定（`CHAT_GPU_MEMORY_UTILIZATION`）について:
   - 既定は 0.70。GB10がメモリをOSと共有することを考えて、控えめにしてある
   - 長い文脈の会話を同時にいくつ扱えるかは、重みを除いた残り（KVキャッシュ）で決まる
   - 起動後に `free -h` で空きを見ながら調整する

3. 設定を確かめる（`.env` の書き漏れは、ここでエラーになる）

   ```bash
   docker compose config > /dev/null && echo "設定OK"
   ```

4. 起動する

   ```bash
   docker compose up -d
   docker compose logs -f vllm-chat      # 初回はモデルのダウンロードで時間がかかる。Ctrl+C でログの表示だけ止まる
   ```

   埋め込み用のvLLM（`--profile embed`）は、Claude Code では使わないので立てない。

5. 起動を待つ

   ```bash
   docker compose ps     # vllm-chat の STATUS が healthy になるまで待つ（最大30分を見込む）
   docker compose exec gateway nginx -t     # 入口の設定が正しいこと
   ```

**確認**: `vllm-chat` が `healthy`、`gateway` が `running`、`nginx -t` が `successful`。

続けて **gb10-node-2** で同じことをする。`.env` は gb10-node-1 と**同じ内容**にする（そのまま写してよい）。

---

## 8. ノード単体の確認

開発PCはノードの gateway に直接は届かない（届くのは2台のGB10だけ）。そのため、**各GB10の中から**、内側のポート（`:8001`）で確かめる。gateway のコンテナに入っている `wget` を使う。

```bash
cd /srv/vllm-node
KEY=$(grep '^PROXY_API_KEY=' .env | cut -d= -f2-)
MODEL=$(grep '^CHAT_SERVED_NAME=' .env | cut -d= -f2-)
GW="docker compose exec -T gateway wget -qO-"

# 1. キー無しは 401（「server returned error: HTTP/1.1 401 Unauthorized」と出る）
$GW http://127.0.0.1:8001/chat/v1/models
# 2. キーありでモデル一覧
$GW --header "Authorization: Bearer $KEY" http://127.0.0.1:8001/chat/v1/models
# 3. vLLMの指標（cluster-lb が振り分けに使う）
$GW --header "Authorization: Bearer $KEY" http://127.0.0.1:8001/chat/metrics | grep -E "^vllm:num_requests_(running|waiting)|^vllm:kv_cache_usage_perc"
# 4. Anthropic Messages API の逐次応答（Claude Code と同じ形）
$GW --header "Authorization: Bearer $KEY" --header "Content-Type: application/json" --header "anthropic-version: 2023-06-01" \
  --post-data "{\"model\": \"$MODEL\", \"max_tokens\": 256, \"stream\": true, \"messages\": [{\"role\": \"user\", \"content\": \"日本の四季を説明して\"}]}" \
  "http://127.0.0.1:8001/chat/v1/messages?beta=true"
```

**確認**:
- 1 が `401`
- 2 にモデル名が出る
- 3 に3つの指標が出る
- 4 が `event: message_start` から始まり、`event: message_stop` で終わる

続けて、**接続元の制限**を確かめる。

```bash
# gb10-node-1 から gb10-node-2 へ（LB_ALLOW_CIDR に入っているので届く）。200 と出る
curl -s -o /dev/null -w "%{http_code}\n" -H "Authorization: Bearer $KEY" http://192.168.1.12:8000/chat/v1/models
# gb10-node-2 から gb10-node-1 へも同じく 200
```

開発PCの PowerShell から同じことをすると、`403` になる（開発PCは `LB_ALLOW_CIDR` に入っていない）。

```powershell
curl.exe -s -o NUL -w "%{http_code}`n" http://192.168.1.12:8000/chat/v1/models
```

ツール呼び出しは、[11章](#11-vs-code-の-claude-code-をつなぐ各開発pc)のあとに `load_test.py --tools` で、2台まとめて確かめる。

---

## 9. ロードバランサーを立てる（2台とも）

**2台の両方で**、ノードと並べてロードバランサーを動かす。ノード（7章）が動いていることが前提（ロードバランサーは、ノードの Docker ネットワーク `vllm-node_default` に参加する）。

1. ファイルを写す。`docs/gb10/lb/` の中身と、このリポジトリの `cluster_lb/`・`shared/` を、2台の両方に写す

   ```bash
   # 開発PCから（例。gb10-node-2 にも同じことをする）
   scp -r docs/gb10/lb/. gb10-node-1:/srv/vllm-lb/
   scp -r cluster_lb shared gb10-node-1:/srv/vllm-lb/app/
   ```

2. HTTPS の証明書を作る（**gb10-node-1 で1回だけ**）。引数には、開発PCがつなぐときに使うアドレスと名前を**すべて**並べる。先頭は仮想IPにし、確認のために2台のアドレスも入れる

   ```bash
   cd /srv/vllm-lb
   bash tls/make-certs.sh 192.168.1.10 192.168.1.11 192.168.1.12 gb10-node-1 gb10-node-2
   # できた証明書と秘密鍵を gb10-node-2 にも写す（ca.key は写さない）
   scp tls/server.crt tls/server.key gb10-node-2:/srv/vllm-lb/tls/
   ```

   - `tls/ca.crt`（認証局の証明書）を、開発PCに配る（11章）。秘密ではない
   - `tls/ca.key`（認証局の秘密鍵）は、これがあれば偽の証明書を作れる。**作り終えたら安全な場所へ移す**（証明書を作り直すときだけ戻す）
   - 社内の認証局がある場合は、そちらで `server.crt`・`server.key` を発行して `tls/` に置いてもよい

3. `.env` を作る（gb10-node-1 で作り、gb10-node-2 には写してから2行だけ変える）

   ```bash
   cp .env.example .env
   chmod 600 .env
   python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # 開発者1人ごとに1回実行し、別々の値にする
   nano .env
   ```

   | 変数 | gb10-node-1 | gb10-node-2 |
   |---|---|---|
   | `LB_CLIENT_<名前>_API_KEY` | 開発者1人に1行。`LB_CLIENT_TARO_API_KEY=<作った値>`。`<名前>` は英大文字・数字・`_` | 同じ |
   | `LB_NODE_API_KEY` | ノードの `.env` の `PROXY_API_KEY` と同じ値 | 同じ |
   | `VLLM_NODE_GB10_NODE_1_URL` | `http://gateway:8001`（自分。Docker の内側のポート） | `http://192.168.1.11:8000`（もう1台。LAN） |
   | `VLLM_NODE_GB10_NODE_2_URL` | `http://192.168.1.12:8000`（もう1台。LAN） | `http://gateway:8001`（自分） |
   | `DEV_ALLOW_CIDR` | 開発PCの範囲。`192.168.1.16/28` | 同じ |

   ノード名（`GB10_NODE_1` など）は2台で同じにする。名前が同じなら、どちらのGB10の cluster-lb も、同じ会話を同じノードへ送る。

4. 設定を確かめて起動する（2台とも）

   ```bash
   docker compose config > /dev/null && echo "設定OK"
   docker compose up -d
   docker compose logs cluster-lb
   ```

**確認**（2台とも）:
- ログに `受け付けるキー: <開発者の名前の一覧>` と、2台とも `OK、指標: 実行中 0・待ち 0・KVキャッシュ …%` が出る
- `docker compose ps` で `cluster-lb` が `healthy`、`lb-front` が `running`
- keepalived が使う死活確認が通る。`python3 keepalived/check_lb.py && echo OK` で `OK` と出る
- 開発PCの PowerShell から、各GB10の状態が見える（`ca.crt` を開発PCに写してから）

  ```powershell
  curl.exe -s --ssl-no-revoke --cacert $env:USERPROFILE\.claude\gb10-ca.crt https://192.168.1.11:8443/lb/status
  curl.exe -s --ssl-no-revoke --cacert $env:USERPROFILE\.claude\gb10-ca.crt https://192.168.1.12:8443/lb/status
  ```

  どちらも、2台のノードが `"healthy": true` で、`metrics` に値が入っている。`--ssl-no-revoke` は Windows の curl.exe だけに要る（自作の認証局には失効確認の情報が無く、curl.exe が止まるため。Claude Code には関係ない）

### Claude Code のリクエストの振り分け方

| 場面 | 振り分け |
|---|---|
| 同じ会話（同じ `x-claude-code-session-id`）の続き | 前回と同じノード（`affinity`）。プレフィックスキャッシュが効き、応答が速く始まる |
| 新しい会話 | 会話IDから決まるノード。会話が増えると、2台にほぼ半分ずつ分かれる |
| 固定先が混んでいる（いちばん空いているノードより `LB_AFFINITY_SLACK`＝既定2件を超えて多い）か、KVキャッシュが満杯 | 空いているノードへ移す（`spilled`）。移った先にはキャッシュが無いので、その1回は応答の始まりが遅い。空けば固定先へ戻る |
| 固定先が止まっている | もう1台へ送る。会話は続けられる |

細かい仕組み（`LB_AFFINITY_SLACK` など）は `cluster_lb/README.md` を見る。

---

## 10. 自動切り替え（keepalived）

2台のGB10に keepalived を入れ、仮想IPを持ち合わせる。

### 仕組み

| 項目 | 内容 |
|---|---|
| 仮想IPを持つGB10 | 2台のうち1台だけ。開発PCのリクエストは、そのGB10の lb-front・cluster-lb が受ける |
| 死活確認 | 3秒ごとに `keepalived/check_lb.py` を実行する。lb-front → cluster-lb の `/lb/status` が返り、応答できるノードが1台以上あれば合格。2回続けて失敗すると、仮想IPを手放す |
| 切り替え | 仮想IPを持つGB10の死活確認が失敗するか、そのGB10ごと止まる（keepalived 同士の知らせが3秒ほど途絶える）と、もう1台が引き取る。手元の確認では1〜6秒（どちらも持たない状態から戻るときは8秒ほど） |
| 取り返さない | 元のGB10が直っても、仮想IPは今のGB10に残す（nopreempt）。最初にどちらが持つかは、起動の順番で決まる |
| やり取り | 2台の間だけで行う（ユニキャスト。相手のアドレス以外からの知らせは受け付けない） |

### 1. 設定を書く（gb10-node-1 で書き、gb10-node-2 に写す）

```bash
cd /srv/vllm-lb
cp keepalived/keepalived.env.example keepalived/keepalived.env
chmod 600 keepalived/keepalived.env
ip -br addr                                          # 192.168.1.11 が付いているインターフェースの名前を確かめる
python3 -c "import secrets; print(secrets.token_hex(4))"   # AUTH_PASS に使う
nano keepalived/keepalived.env
scp keepalived/keepalived.env gb10-node-2:/srv/vllm-lb/keepalived/
```

| 変数 | 例 |
|---|---|
| `VIP` | `192.168.1.10`（9章の証明書の先頭に入れたもの） |
| `INTERFACE` | `ip -br addr` で確かめた名前。2台で名前が違う場合は、gb10-node-2 の `keepalived.env` だけ書き換える |
| `NODE1_IP` / `NODE2_IP` | `192.168.1.11` / `192.168.1.12` |
| `VRID` | `51`（同じLANで ほかの keepalived と重ならない値） |
| `AUTH_PASS` | 上で作った8文字 |

### 2. 入れて有効にする（2台とも）

```bash
cd /srv/vllm-lb
bash keepalived/setup-keepalived.sh render node-1 ./keepalived-preview   # まず作られる設定を見る（任意）
sudo bash keepalived/setup-keepalived.sh install node-1                  # gb10-node-1 で
sudo bash keepalived/setup-keepalived.sh install node-2                  # gb10-node-2 で
```

`install` は次を行う。
- keepalived を入れる（`apt-get install keepalived`）
- 死活確認を動かす専用のユーザー（`keepalived_script`。root ではない）を作る
- `/etc/keepalived/keepalived.conf` と `check_lb.py` を置く（前の設定は `.bak.<日時>` に残す）
- 設定を確かめてから、keepalived を自動起動にして起動する

### 3. 確かめる

```bash
# 2台で実行し、仮想IPがちょうど1台にだけ付いていること
ip -br addr show dev <INTERFACE>          # 192.168.1.10/32 が付いているのが、今の持ち主
journalctl -u keepalived --since "10 min ago" | grep -E "Entering (MASTER|BACKUP|FAULT)"
```

**確認**:
- 仮想IPが付いているのは1台だけ（その1台のログが `Entering MASTER STATE`、もう1台は `Entering BACKUP STATE`）
- 開発PCの PowerShell から、仮想IPで状態が見える

  ```powershell
  curl.exe -s --ssl-no-revoke --cacert $env:USERPROFILE\.claude\gb10-ca.crt https://192.168.1.10:8443/lb/status
  ```

- 両方のGB10に仮想IPが付いている場合は、keepalived 同士のやり取りが届いていない（[14章](#14-トラブルシューティング)）

---

## 11. VS Code の Claude Code をつなぐ（各開発PC）

設定は4か所に分ける。キーを設定ファイルに書かず、VS Code の設定の同期でキーが外へ出ないようにするため。

| 置き場所 | 書くもの | 理由 |
|---|---|---|
| `%USERPROFILE%\.claude\gb10-ca.crt` | 9章で作った `ca.crt` | Claude Code に、lb-front の証明書を信頼させる |
| Windows のユーザー環境変数 | `ANTHROPIC_BASE_URL`・`ANTHROPIC_AUTH_TOKEN`・`NODE_EXTRA_CA_CERTS` | キーをファイルに書かずに済む。VS Code 拡張機能も CLI も、起動時のログイン確認の前に読む |
| `%USERPROFILE%\.claude\settings.json` の `env` | モデル名・文脈の長さなど（キー以外） | VS Code 拡張機能と CLI で共有される |
| VS Code のユーザー設定 | `claudeCode.disableLoginPrompt` | Anthropic へのログイン画面を出さない |

> **注意**: この設定をすると、その Windows ユーザーで使う **Claude Code がすべて GB10 のモデルを使う**ようになる。Anthropic の Claude に戻すときは、[13章](#claude-に戻す)の手順で設定を外す。

### 1. 認証局の証明書を置く

管理者から `ca.crt` を受け取り、`%USERPROFILE%\.claude\gb10-ca.crt` として置く（例: `scp gb10-node-1:/srv/vllm-lb/tls/ca.crt $env:USERPROFILE\.claude\gb10-ca.crt`）。

### 2. 接続先・キー・証明書（PowerShell）

```powershell
# キーは、管理者から受け取った自分のキー（lb/.env の LB_CLIENT_<自分の名前>_API_KEY の値）
[Environment]::SetEnvironmentVariable("ANTHROPIC_BASE_URL", "https://192.168.1.10:8443/chat", "User")
[Environment]::SetEnvironmentVariable("ANTHROPIC_AUTH_TOKEN", "<自分のキー>", "User")
[Environment]::SetEnvironmentVariable("NODE_EXTRA_CA_CERTS", "$env:USERPROFILE\.claude\gb10-ca.crt", "User")
```

- 接続先は**仮想IP**（`192.168.1.10`）にする。GB10のアドレス（`.11`・`.12`）にすると、そのGB10が止まったときに切り替わらない
- `ANTHROPIC_AUTH_TOKEN` は `Authorization: Bearer <値>` として送られ、cluster-lb が開発者ごとのキーと照らし合わせる
- `ANTHROPIC_API_KEY` のほうは使わない。こちらは `x-api-key` ヘッダーで送られるので、cluster-lb が受け付けない
- Claude Code は `ANTHROPIC_BASE_URL` の後ろに `/v1/messages` を付けて送る（`https://192.168.1.10:8443/chat/v1/messages`）
- `NODE_EXTRA_CA_CERTS` は、Claude Code を動かす Node.js が読む。この認証局が発行した証明書を信頼する
- 環境変数を変えたら、**VS Code をすべて閉じてから起動し直す**（開いている VS Code は、古い環境変数のまま）

### 3. モデルと文脈の長さ（`%USERPROFILE%\.claude\settings.json`）

ファイルがすでにあれば、`env` の中に足す（ほかの設定は消さない）。`gpt-oss-120b` と `131072` は、ノードの `.env` の `CHAT_SERVED_NAME` と `CHAT_MAX_MODEL_LEN` に合わせる。

```json
{
  "env": {
    "ANTHROPIC_MODEL": "gpt-oss-120b",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "gpt-oss-120b",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "gpt-oss-120b",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "gpt-oss-120b",
    "CLAUDE_CODE_SUBAGENT_MODEL": "gpt-oss-120b",
    "CLAUDE_CODE_MAX_CONTEXT_TOKENS": "131072",
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "16384",
    "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
    "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"
  }
}
```

| 変数 | 意味・この値にする理由 |
|---|---|
| `ANTHROPIC_MODEL` | 使うモデル。vLLM の `CHAT_SERVED_NAME` と同じ名前にする |
| `ANTHROPIC_DEFAULT_OPUS_MODEL` / `_SONNET_MODEL` / `_HAIKU_MODEL` | Claude Code が内部で使い分けるモデル（`/model` の opus・sonnet・haiku や、裏で動く軽い処理）。すべて同じモデルにする。書かないと Claude のモデル名で送られ、vLLM が `404`（モデルが無い）を返す |
| `CLAUDE_CODE_SUBAGENT_MODEL` | サブエージェントが使うモデル。上と同じ理由 |
| `CLAUDE_CODE_MAX_CONTEXT_TOKENS` | モデルの文脈の長さ。Claude Code は知らないモデル名を、とても長い文脈（100万トークン）と見なす。書かないと、自動要約（compact）が始まる前に vLLM の上限を超え、エラーになる |
| `CLAUDE_CODE_MAX_OUTPUT_TOKENS` | 1回の出力の上限。知らないモデルの既定は32000で、文脈の長さを圧迫する。足りなければ上げる |
| `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS` | 試験的な機能のヘッダーと項目を送らない。vLLM がそれを知らずに `400` を返すのを防ぐ |
| `CLAUDE_CODE_ATTRIBUTION_HEADER` | システムプロンプトの先頭に付く帰属情報のブロックを外す。プレフィックスキャッシュは前半が完全に同じときだけ効くので、前半を変えうるものは入れない（効き目は [12章](#12-受け入れ試験)の #3 で確かめる） |
| `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` | 利用状況の送信・エラー報告など、Anthropic への推論以外の通信を止める。社外へ通信させたくない場合に付ける（任意） |

### 4. ログイン画面を出さない（VS Code のユーザー設定）

コマンドパレット（Ctrl+Shift+P）→「Preferences: Open User Settings (JSON)」で、次を足す。

```json
"claudeCode.disableLoginPrompt": true
```

### 5. つながったかを確かめる

1. VS Code をすべて閉じてから起動し直す
2. Claude Code のパネルを開き、新しい会話で「このフォルダのファイル一覧を見て、何のプロジェクトか一言で教えて」と送る

**確認**:
- 回答が返る
- 途中でファイル一覧のツール（Bash・Glob など）が使われる。これはツール呼び出しが働いている証拠
- 仮想IPを持っているGB10の `docker compose logs cluster-lb`（`/srv/vllm-lb` で）に、`<自分の名前> "POST /chat/v1/messages?beta=true ..." 200` が出る
- `/model` を開くと、指定したモデル名が選ばれている

> Claude Code は起動時に `HEAD /api/hello` を送ることがある。cluster-lb は `501` を返すが、Claude Code は失敗しても続けるので問題ない。

---

## 12. 受け入れ試験

本番で使う前に、次をすべて確かめる。

`docs/gb10/tools/load_test.py` は、ロードバランサーへ同時にリクエストを送り、どのノードが何件答えたかを集計するツールである。
- 送るリクエストは、Claude Code と同じ形（Anthropic Messages API・逐次応答・`x-claude-code-session-id`）
- 応答が最後（`message_stop`）まで届かなかったものは、失敗に数える
- 接続先・キー・証明書は、11章で設定した環境変数（`ANTHROPIC_BASE_URL`・`ANTHROPIC_AUTH_TOKEN`・`NODE_EXTRA_CA_CERTS`）から読む。設定した開発PCなら、引数は `--model` だけでよい

表では `LT` を `python docs\gb10\tools\load_test.py --model <CHAT_SERVED_NAME>` の略として書く。「持ち主」は、その時点で仮想IPを持っているGB10のこと（10章の `ip -br addr` で分かる）。

| # | 試すこと | 手順 | 合格の基準 |
|---|---|---|---|
| 1 | 振り分け | `LT --requests 40 --concurrency 16` | 2台とも件数がある。失敗0件 |
| 2 | ツール呼び出し | `LT --tools --sessions 8 --requests 16` | 「ツール呼び出しが返った件数」が全件で、2台とも含まれる。返らない場合は `CHAT_EXTRA_ARGS` の `--tool-call-parser` を見直す |
| 3 | セッション固定とキャッシュ | `LT --sessions 4 --requests 40 --system-chars 20000` を2回続けて実行する | 各会話が1台にまとまる（ほとんどが `affinity`）。`/lb/status` の `prefix_cache_hit_rate` が2回目に上がり、2回目の合計時間が短い |
| 4 | Claude Code で実作業 | VS Code で試し用のフォルダを開き、「`hello.py` を作って、実行して結果を見せて」と頼む。続けて「テストも書いて」と頼む | ファイルの作成・コマンドの実行・結果の確認まで、ツールを使って進む。`/lb/status` で、その会話のリクエストが1台に集まり（`routes` の `affinity`）、`prefix_cache_hit_rate` が高い |
| 5 | 長い会話と自動要約 | 4の会話で、大きめのファイルをいくつも読ませ続ける（`/context` で使用量を見る） | 上限に近づくと自動要約（compact）が働き、vLLMの「maximum context length」エラーにならない |
| 6 | 複数の開発者 | 2台以上の開発PCで、同時に4のような作業をする | 全員が答えを受け取る。`/lb/status` の `clients` に全員の名前と件数が出る |
| 7 | 混雑時の移動 | 2つ目の開発PCで `LT --sessions 1 --requests 40 --concurrency 16 --max-tokens 2048` を流し続け、その間に1つ目の開発PCで Claude Code の会話を続ける | 持ち主の `docker compose logs cluster-lb` に「混雑のため … へ移しました」と出ることがあり、Claude Code は止まらずに答える |
| 8 | vLLM の停止 | Claude Code で会話中に、その会話の担当ノード（`/lb/status` で確かめる）の `/srv/vllm-node` で `docker compose stop vllm-chat`。会話を続ける | 次の指示から、もう1台が答える（その1回は応答の始まりが遅い）。`/lb/status` で止めたノードが `healthy: false` |
| 9 | vLLM の復帰 | 8で止めたノードで `docker compose start vllm-chat` | `healthy` になって10秒ほどで、cluster-lb のログに「復帰しました」と出て、振り分けに戻る |
| 10 | ロードバランサーの停止 | `LT --requests 400 --concurrency 4` を流しながら、持ち主の `/srv/vllm-lb` で `docker compose stop lb-front` | 数秒で仮想IPがもう1台へ移る（10章の確かめ方）。止めた瞬間に処理中だった数件だけが失敗し、その後は成功し続ける。終わったら `docker compose start lb-front`（仮想IPは戻らない） |
| 11 | GB10ごと停止 | 1を流しながら、持ち主の電源を切る（またはLANケーブルを抜く） | 数秒で仮想IPがもう1台へ移り、残った1台のノードだけで答え続ける。Claude Code も、次の指示から答える |
| 12 | 停止したGB10の復帰 | 11のGB10の電源を入れる | 何もしなくても、ノード・ロードバランサー・keepalived が立ち上がり、cluster-lb の振り分けに戻る。仮想IPは移らない（今の持ち主のまま） |
| 13 | 許可していない開発PC | `DEV_ALLOW_CIDR` の外のPCから `/lb/status` を開く | `403` |
| 14 | 長時間 | 1を数時間くり返す（例: `--requests 2000 --concurrency 8`） | 失敗0件。メモリ（GB10の `free -h`）が増え続けない |

**性能の見積り**:
- 1で表示される合計時間と件数から、1秒あたりの処理件数を記録しておく
- 11の状態（1台だけ）で同じ試験をして比べると、2台構成の効果が分かる
- Claude Code の体感は、4で「指示してから最初の文字が出るまで」の時間でも記録する

---

## 13. 運用

### 起動・停止

| 操作 | ノード（`/srv/vllm-node`） | ロードバランサー（`/srv/vllm-lb`） | keepalived |
|---|---|---|---|
| 起動 | `docker compose up -d` | `docker compose up -d`（ノードの後に） | `sudo systemctl start keepalived` |
| 状態 | `docker compose ps` | `docker compose ps` | `ip -br addr show dev <INTERFACE>`・`journalctl -u keepalived` |
| ログ | `docker compose logs -f vllm-chat` / `gateway` | `docker compose logs -f cluster-lb` / `lb-front` | `journalctl -u keepalived -f` |
| 停止 | `docker compose stop`（下の注意を参照） | `docker compose down` | `sudo systemctl stop keepalived`（仮想IPを持っていれば、もう1台へ移る） |

- 全体の状態は `https://192.168.1.10:8443/lb/status`（仮想IP）で見る。生死・負荷・KVキャッシュ・プレフィックスキャッシュの再利用率・振り分けの内訳・開発者ごとの件数が出る
- 各GB10の状態を個別に見るときは、`https://192.168.1.11:8443/lb/status`・`https://192.168.1.12:8443/lb/status`
- ノードを止めるときは、`down` より `docker compose stop` を使う。ロードバランサーが動いている間に `down` すると、コンテナは消えるが、ネットワークの削除だけ「has active endpoints」で失敗する（ロードバランサーが参加しているため）。害はなく、ノードを `up -d` で起動し直せば、cluster-lb は自動でつながり直す

### GB10を1台ずつ止める作業（OSの更新・再起動など）

1. そのGB10が仮想IPを持っていれば、先に手放させる。`sudo systemctl stop keepalived` で、数秒でもう1台へ移る（その瞬間に処理中だった応答は切れる。利用の少ない時間に行う）
2. 10章の確かめ方で、仮想IPがもう1台に移ったことを確かめる
3. 作業をする（ノードを止めると、もう1台のロードバランサーが自動で外す）
4. 終わったら `sudo systemctl start keepalived`。仮想IPは戻らない（戻さなくてよい）

### 開発者の追加・削除

1. **2台の両方の** `/srv/vllm-lb/.env` に `LB_CLIENT_<名前>_API_KEY=<新しいキー>` を足す（削除なら、その行を消す）
2. 2台とも `docker compose up -d` で反映する。仮想IPを**持っていない**ほうから先に行う
3. 追加した開発者には、キーと `ca.crt` を安全な方法で渡す（11章）

> `.env` を変えると、cluster-lb は作り直される。その瞬間に、そのGB10で処理中の応答は切れる（作り直しは数秒）。作り直しの間に keepalived の死活確認が2回続けて失敗すると、仮想IPがもう1台へ移ることもある。利用の少ない時間に行うか、事前に知らせる。

### 1台ずつの更新（モデル・イメージの入れ替え）

**1台ずつ**行い、もう1台で応答を続ける。gateway（nginx）は停止時に「新しい接続は断り、処理中の応答は最後まで返してから止まる」。これを使い、処理中の応答を切らずに外す。

1. 更新するノードの入口を止める
   - 新しいリクエストは、2台の cluster-lb がもう1台へ送る
   - 処理中の応答は、最大10分待つ

   ```bash
   cd /srv/vllm-node
   docker compose stop -t 600 gateway
   ```

2. `.env` の `VLLM_IMAGE_TAG` や `CHAT_MODEL` を変え、vLLMを作り直す

   ```bash
   docker compose pull
   docker compose up -d vllm-chat
   docker compose ps                      # healthy になるまで待つ
   ```

3. 入口を戻す

   ```bash
   docker compose up -d gateway
   ```

4. `/lb/status` でそのノードが `healthy: true` になったのを確かめてから、もう1台で同じことをする

この手順では、ノードの入口を止めても、同じGB10のロードバランサーは動き続ける（もう1台のノードへ送る）。そのため仮想IPは移らない。

**モデルを替える場合の注意**:
- 2台目の更新が終わるまでの間は、2台で別のモデルが答える
- 利用の少ない時間に行う
- `CHAT_SERVED_NAME` を変えたら、各開発PCの `settings.json` のモデル名も変える

### ロードバランサーの更新

`cluster_lb` を新しくするときは、**仮想IPを持っていない**GB10から、1台ずつ行う。

```bash
# 開発PCから（持っていないほうのGB10へ）
scp -r cluster_lb shared gb10-node-2:/srv/vllm-lb/app/
# そのGB10で
cd /srv/vllm-lb && docker compose restart cluster-lb
```

持っているほうは、先に `sudo systemctl stop keepalived` で仮想IPを移してから同じことをし、終わったら `sudo systemctl start keepalived`。

### Claude Code の更新

- この構成（Claude 以外のモデル）は Anthropic のサポート外なので、Claude Code の更新で動かなくなることがある
- VS Code の拡張機能の画面で、Claude Code の「自動更新」を切っておく
- 更新するときは、まず1台の開発PCで [12章](#12-受け入れ試験)の #2 と #4 を試してから広げる

### Claude に戻す

1. PowerShell で接続先・キー・証明書の設定を外す

   ```powershell
   foreach ($name in "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "NODE_EXTRA_CA_CERTS") {
     [Environment]::SetEnvironmentVariable($name, $null, "User")
   }
   ```

2. `settings.json` の `env` から11章の項目を消し、VS Code の `claudeCode.disableLoginPrompt` を消す
3. VS Code を起動し直し、Anthropic のアカウントでログインする

### キーと証明書の交換

| もの | 手順 |
|---|---|
| 開発者のキー | 漏れた・退職したなど。「開発者の追加・削除」と同じ手順で、その行を消すか値を変える |
| ノードのキー（`PROXY_API_KEY`） | ① 新しいキーを作る ② 両方のGB10で `/srv/vllm-node/.env` の `PROXY_API_KEY` を書き換え、`docker compose up -d gateway` ③ 両方のGB10で `/srv/vllm-lb/.env` の `LB_NODE_API_KEY` を同じ値にし、`docker compose up -d`。②から③の間はノードへのリクエストが401になる（短時間止まる。死活確認も失敗し、仮想IPがどちらにも無くなることがある）ので、利用の少ない時間に行う |
| lb-front の証明書 | 有効期間は825日。期限の前に、保管した `ca.key` を gb10-node-1 の `tls/` に戻して9章の2を実行し（`ca.crt` は変わらないので、開発PCへの配り直しは要らない）、2台とも `docker compose restart lb-front`。終わったら `ca.key` を戻す |
| keepalived の合言葉（`AUTH_PASS`） | 2台の `keepalived.env` を書き換え、2台とも `sudo bash keepalived/setup-keepalived.sh install node-1`（`node-2`）。1台目を変えてから2台目を変えるまでの間は、互いの知らせを受け付けず、両方が仮想IPを持つことがある。短時間で続けて行う |

### バックアップ

- `/srv/vllm-node/.env`（2台で同じ）・`/srv/vllm-lb/.env`（2台で2行だけ違う）・`keepalived.env`・`ca.key` を、安全な場所に保管する
- 自分で量子化したモデル（`/srv/models`）は、元の置き場所（ドライブなど）にも残しておく

---

## 14. トラブルシューティング

### ノード・ロードバランサー

| 症状 | 原因と対処 |
|---|---|
| `docker compose config` で「required variable ... is missing a value」 | `.env` にその変数が無いか空。`.env.example` を見て書く |
| ロードバランサーの起動で「network vllm-node_default declared as external, but could not be found」 | 同じGB10でノード（`/srv/vllm-node`）が起動していない。ノードを先に起動する |
| vLLMが起動しない（`docker compose logs vllm-chat` にエラー） | ①メモリ不足（`CUDA out of memory`・KVキャッシュ不足）: `CHAT_GPU_MEMORY_UTILIZATION` を調整する。131072 トークン分のKVキャッシュが取れないと起動しないので、取れなければ `CHAT_MAX_MODEL_LEN` を下げる（Claude Code 側の `CLAUDE_CODE_MAX_CONTEXT_TOKENS` も合わせる）。②モデルの形式に未対応: 5章の小さいモデルでは動くか確かめる。動くなら、モデル側（量子化の形式）を疑う。③イメージがGB10に未対応: NGCの別のタグを試す |
| `vllm-chat` がいつまでも `healthy` にならない | 初回はダウンロードに時間がかかる。`logs` が進んでいるか確かめる。30分を超えたら、`start_period` を延ばすか、先に `HF_CACHE_DIR` へダウンロードしておく |
| cluster-lb のログで、もう1台が「HTTP 403」 | もう1台の gateway が、このGB10からの接続を断っている。ノードの `.env` の `LB_ALLOW_CIDR`・`LB_ALLOW_CIDR_2` に2台のアドレスがあるか確かめる。断った側の `docker compose logs gateway` で、届いた接続元のアドレスが分かる |
| cluster-lb のログで「HTTP 401（…PROXY_API_KEY と一致しない）」 | `/srv/vllm-lb/.env` の `LB_NODE_API_KEY` が、ノードの `PROXY_API_KEY` と違う |
| cluster-lb のログで、もう1台が「応答なし（時間切れ）」 | もう1台のポート8000に届かない。IPアドレス・LAN・電源を確かめる |
| cluster-lb のログで「指標なし」 | `LB_METRICS_PATH` を変えていないか確かめる（この構成では既定の `/chat/metrics`）。指標が無くても振り分けは動く |
| 開発PCから `403` | 開発PCのアドレスが `DEV_ALLOW_CIDR` に入っていない。持ち主の `docker compose logs lb-front` で、届いた接続元のアドレスを確かめ、2台の `/srv/vllm-lb/.env` を直して `docker compose up -d` |
| curl.exe が証明書のエラー（`SEC_E_UNTRUSTED_ROOT` や失効確認の失敗） | `--cacert` に `gb10-ca.crt` を渡しているか、`--ssl-no-revoke` を付けているか確かめる |
| メモリが逼迫する（GB10全体が重い） | GB10はOSとGPUがメモリを共有する。`CHAT_GPU_MEMORY_UTILIZATION` を下げる |

### keepalived

| 症状 | 原因と対処 |
|---|---|
| 仮想IPが**両方**のGB10に付いている | keepalived 同士の知らせが届いていない。①ホストの `ufw` が VRRP（IPプロトコル112）を止めている。②`keepalived.env` の `NODE1_IP`・`NODE2_IP`・`VRID`・`AUTH_PASS` が2台で違う。③スイッチがIPプロトコル112を通さない。`sudo tcpdump -ni <INTERFACE> proto 112` で、相手からの知らせが届いているかを見る。直るまでは、片方の keepalived を止めておく（開発PCの接続が不安定になるため） |
| 仮想IPが**どちら**にも付いていない | 2台とも死活確認に失敗している。`python3 /srv/vllm-lb/keepalived/check_lb.py` を実行し、表示された理由を見る（ロードバランサーが止まっている・どのノードにも届かない、など）。`journalctl -u keepalived` に `FAULT` と出る |
| `install` で「インターフェース … がありません」「… が付いていません」 | `keepalived.env` の `INTERFACE` が違うか、`node-1` と `node-2` を取り違えている。`ip -br addr` で確かめる |
| 切り替わったのに、開発PCがつながらない（数十秒〜数分） | 開発PCやスイッチが、仮想IPの古い持ち主を覚えている。keepalived は切り替え時と60秒ごとに知らせ直すので、通常は数秒で直る。直らない場合は、開発PCで `arp -d 192.168.1.10`（管理者の PowerShell）を実行する |
| 仮想IPが頻繁に行き来する | 死活確認がときどき失敗している。`journalctl -u keepalived` で `VRRP_Script(chk_lb)` の失敗の時刻を見て、同じ時刻の `docker compose logs cluster-lb` を見る |

### Claude Code

| 症状 | 原因と対処 |
|---|---|
| Anthropic へのログイン画面が出る | ① 環境変数を設定したあと、VS Code を**すべて**閉じていない（古い環境変数のまま）。② `claudeCode.disableLoginPrompt` が無い。③ PowerShell で `[Environment]::GetEnvironmentVariable("ANTHROPIC_AUTH_TOKEN", "User")` を実行し、値が入っているか確かめる |
| 「unable to verify the first certificate」「self-signed certificate」など証明書のエラー | `NODE_EXTRA_CA_CERTS` が `gb10-ca.crt` を指しているか、ファイルがそこにあるか確かめる。`ANTHROPIC_BASE_URL` のアドレスが、証明書を作るときに並べたもの（仮想IP）か確かめる |
| 「API Error: 401」と `Authorization: Bearer <… LB_CLIENT_<名前>_API_KEY> が要ります` | `ANTHROPIC_AUTH_TOKEN` が、`/srv/vllm-lb/.env` の自分の行の値と違う（2台の `.env` で値が違う場合も、切り替えのあとだけ401になる）。または `ANTHROPIC_API_KEY` のほうに書いている |
| 「Connection error」・接続できない | 仮想IPがどちらにも付いていない（keepalived の表を見る）か、`ANTHROPIC_BASE_URL` が違う。`https://192.168.1.10:8443/chat` になっているか確かめる（末尾に `/v1` は付けない） |
| `404` で「The model ... does not exist」 | Claude Code が送ったモデル名が、vLLM の `CHAT_SERVED_NAME` と違う。`settings.json` の `ANTHROPIC_MODEL` と `ANTHROPIC_DEFAULT_*_MODEL`・`CLAUDE_CODE_SUBAGENT_MODEL` をすべて同じ名前にする |
| `400` で「maximum context length」・「longer than the maximum model length」 | 会話が vLLM の上限を超えた。`CLAUDE_CODE_MAX_CONTEXT_TOKENS` が `CHAT_MAX_MODEL_LEN` と同じか確かめる。`CLAUDE_CODE_MAX_OUTPUT_TOKENS` を下げる。その場は `/compact` で要約してから続ける |
| `400` で、知らない項目（`Extra inputs are not permitted` など）や `thinking`・`cache_control` を指摘される | `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1` が効いているか確かめる。それでも出る場合は、vLLM を新しいタグにする |
| ツールを使わずに文章だけ返す・ツールの呼び出しが文字のまま表示される | ツール呼び出しのパーサーが合っていない。`CHAT_EXTRA_ARGS` に `--enable-auto-tool-choice` と、モデルに合った `--tool-call-parser` があるか確かめる（[12章](#12-受け入れ試験)の #2 で確かめられる）。パーサーが合っていても崩れる場合は、モデルの力不足なので6章の別の候補を試す |
| 応答の始まりが毎回遅い | 会話がノード間を移っている（`/lb/status` の `routes` に `spilled` が多い）か、プレフィックスキャッシュが効いていない（`prefix_cache_hit_rate` が低い）。前者は `LB_AFFINITY_SLACK` を上げる。後者は `CLAUDE_CODE_ATTRIBUTION_HEADER=0` が効いているかを確かめる |
| 生成の途中で「生成の途中で … との接続が切れました」や、接続が切れる | 応答の途中でノードが止まったか、仮想IPが切り替わったか、ロードバランサーが作り直された（13章）。返し始めた応答は送り直せない。同じ指示をもう一度送る |
| 応答が途中で止まる（長い出力） | lb-front・gateway の `proxy_read_timeout`（600秒）や cluster-lb の読み取り上限（600秒）は、データが届かない時間の上限。長い文脈の最初の計算がそれを超える場合は、`CHAT_MAX_MODEL_LEN` を下げるか、会話を `/compact` で短くする |
| Web検索（WebSearch）が使えない | Anthropic のサーバー側で動く機能なので、この構成では使えない（[15章](#15-制約と今後の課題)） |

---

## 15. 制約と今後の課題

| 項目 | 内容 | 対策の案 |
|---|---|---|
| 切り替えの瞬間に応答が切れる | 仮想IPが移る瞬間に、元の持ち主で処理中だった応答は切れる（応答の途中は引き継げない） | Claude Code で同じ指示をもう一度送る。計画的な作業は、利用の少ない時間に keepalived を止めて移す（13章） |
| 仮想IPは同じセグメントの中だけ | 2台のGB10と開発PCが、同じネットワーク（同じセグメント）にある必要がある | 別のセグメントから使うなら、ルーターで仮想IPへの経路を用意するか、DNSでの切り替えなど別の方法にする |
| ロードバランサーの作り直しで応答が切れる | 開発者の追加や `cluster_lb` の更新で cluster-lb を作り直すと、そのGB10で処理中の応答が切れる | 仮想IPを持っていないほうから行う（13章） |
| GB10同士の通信は平文 | cluster-lb からもう1台の gateway へ、ノードのキーと会話の中身が暗号化されずに流れる | 2台を同じスイッチにつなぐ。信頼できないネットワークを通るなら、gateway を HTTPS にするか、VPN を挟む（`cluster_lb` は `https://` のノードURLに対応済み） |
| keepalived の合言葉は弱い | VRRP の合言葉（`auth_type PASS`）は平文で流れる | 相手のアドレス以外からの知らせを受け付けない設定（`check_unicast_src`）を主な守りにしている。2台の間を信頼できるネットワークにする |
| Anthropic のサポート外 | Claude Code を Claude 以外のモデルで使う構成は、Anthropic がサポートしていない。Claude Code の更新で動かなくなることがある | 拡張機能の自動更新を切り、更新は試してから広げる（13章） |
| 答えの質 | Claude Code は Claude 向けに作られている。ほかのモデルでは、ツールの使い方や長い作業の進め方が劣ることがある | 12章の #4 で、実際の作業で使えるかを見て、モデルを選び直す |
| 使えない機能 | Anthropic のサーバー側で動く機能（Web検索など）は使えない。画像の入力は、モデルが画像に対応していなければ使えない | 必要な機能は、MCPサーバーなどで代わりを用意する |
| 長い会話の最初の計算 | 会話が別のノードへ移ると（混雑・障害）、十数万トークンの計算をやり直すので、その1回は応答の始まりが遅い | `LB_AFFINITY_SLACK` で固定の強さを調整する |
| 載せられるモデルは1台分 | 128GBに収まらないモデルは使えない | モデル分割（テンソル並列・パイプライン並列）は、GB10の2台構成ではまだ不安定な報告が多い。必要になったら別に検証する |

---

## 付録A. 検証状況

手元（Windows＋Docker Desktop。Docker Engine 20.10・Compose v2.13）で、次を確かめた。

| 対象 | 確かめたこと | 結果 |
|---|---|---|
| `node/`・`lb/` の compose | `docker compose config` で、構文と `.env` の展開を確かめた。値が空のときは、エラーで止まる | OK |
| gateway（`node/nginx/`） | 本物の compose 定義の gateway と、偽のvLLMを起動して次を確かめた。<br>・`nginx -t` が通る<br>・キー無し・違うキーで401<br>・`/chat/v1/...` が `/v1/...` に変わる（クエリ文字列も残る）<br>・`/chat/metrics` が `/metrics` に変わる<br>・キーをvLLMへ渡さない<br>・`/invocations`・`/metrics` への直接アクセスは404<br>・逐次応答が溜まらずに届く<br>・`:8000` は `LB_ALLOW_CIDR` の外から403。`:8001` はホストに公開されない<br>・8章の `wget` による確認 | すべてOK（nginx 1.30.8） |
| 1台ずつの更新 | `docker compose stop gateway` の間、処理中の逐次応答は最後まで届き、新しい接続は断られる | OK |
| ロードバランサー（`lb/`）＋ノード2台 | 偽のvLLMのノード2つ（同じGB10の `gateway:8001` と、別のノードの `:8000`）に対して、本物の cluster-lb・lb-front を起動して次を確かめた。<br>・HTTPS（`make-certs.sh` の証明書）で `/v1/messages` の逐次応答が溜まらずに届く<br>・開発者ごとのキーを受け付け、違うキーは Anthropic の形の401<br>・ログと `/lb/status` に開発者の名前と件数が出て、キーは出ない<br>・セッション固定・振り分け・ツール呼び出しの集計（`load_test.py`）<br>・片方の gateway を止めると、もう片方だけで答える<br>・`DEV_ALLOW_CIDR` の外から403<br>・Node.js（Claude Code と同じ）が `NODE_EXTRA_CA_CERTS` の認証局で証明書を信頼し、無いと拒否する<br>・cluster-lb は root でなく、ファイルを書けない状態で動く<br>・死活確認用の `:8444` はホストの 127.0.0.1 にだけ公開され、`check_lb.py` が「LBが止まった」「どのノードにも届かない」を失敗として返す | すべてOK |
| keepalived（`lb/keepalived/`） | Linux のコンテナ2つ（keepalived 2.2.8）と開発PC役のコンテナ1つで、`setup-keepalived.sh render` の設定を `keepalived -t` で確かめ、実際に動かして次を確かめた。<br>・仮想IPは1台だけが持つ<br>・持ち主のLBを止めると、もう1台へ移る<br>・持ち主ごと止めると、もう1台へ移る<br>・持ち主から見てノードが全滅すると、もう1台へ移る<br>・元のGB10が直っても、仮想IPは戻らない（nopreempt）<br>・2台ともLBが止まると、どちらも持たない。片方が戻ると、そちらが持つ<br>・最後まで、仮想IPを2台が同時に持つことは無かった<br>切り替えにかかった時間: LBの停止 6秒、電源断 1秒、ノード全滅 6秒、どちらも持たない状態から戻る 8秒 | すべてOK |
| `cluster_lb`（自動テスト） | 振り分け・セッション固定（`x-claude-code-session-id` を含む）・フェイルオーバー・ヘルスチェック・Anthropic の形のエラー（生成の途中で切れた場合も）・開発者ごとのキー・前段の nginx が付ける Host の受け付け | OK（テスト71件） |

**未検証**:
- GB10の実機（Linux の Docker での接続元のアドレスの見え方を含む。8章の接続元の確認で確かめる）
- 実機のLANでの keepalived（スイッチがVRRPを通すか、`setup-keepalived.sh install` の apt・systemd の部分、開発PCが仮想IPの切り替えに追従する時間）。10章の3と12章の #10〜#12 で確かめる
- NGCのvLLMコンテナ（GPUの割り当て、`/health` の確認に使う `python3` の有無、Anthropic Messages API の有無を含む）
- GB10上でのモデルの動作とメモリの設定値
- **本物の Claude Code（VS Code 拡張機能）と vLLM の組み合わせ**（ツール呼び出し・自動要約・プレフィックスキャッシュの効き・`claudeCode.disableLoginPrompt`）。11章の5と12章で確かめる

## 付録B. ファイル一覧

| ファイル | 置く場所 | 内容 |
|---|---|---|
| `node/compose.yaml` | 2台の `/srv/vllm-node` | ノード1台分の構成（vllm-chat・gateway。埋め込み用の vllm-embed は Claude Code では使わない） |
| `node/.env.example` | 同上 | ノードの設定の雛形（2台で同じ値） |
| `node/nginx/vllm-gateway.conf.template` | 同上 | gateway の設定。`:8000`（LAN・接続元の制限あり）と `:8001`（Docker の内側） |
| `node/nginx/vllm-locations.inc` | 同上 | gateway の振り分け（キーの検査、`/chat`・`/embed`） |
| `lb/compose.yaml` | 2台の `/srv/vllm-lb` | ロードバランサー（cluster-lb・lb-front） |
| `lb/.env.example` | 同上 | 開発者ごとのキー・ノードのURL・開発PCの範囲の雛形（2台でノードのURLの2行だけ違う） |
| `lb/nginx/lb-front.conf.template` | 同上 | lb-front の設定（HTTPS・接続元の制限・死活確認用の `:8444`） |
| `lb/tls/make-certs.sh` | 同上（実行は gb10-node-1 だけ） | lb-front の証明書を作る（この構成専用の認証局） |
| `lb/keepalived/keepalived.env.example` | 同上 | keepalived の設定の雛形（仮想IP・インターフェース・2台のアドレス・合言葉） |
| `lb/keepalived/setup-keepalived.sh` | 同上 | keepalived を入れて設定する（`render` で設定を見るだけ、`install` で有効にする） |
| `lb/keepalived/check_lb.py` | 同上（`install` が `/etc/keepalived/` に置く） | keepalived が3秒ごとに実行する死活確認 |
| `tools/load_test.py` | 開発PC | 受け入れ試験用。Claude Code と同じ形のリクエストを同時に送り、ノード別に集計する |
| `../../cluster_lb/`・`../../shared/` | 2台の `/srv/vllm-lb/app/` | ロードバランサーの本体 |

## 付録C. 参考資料

- [Claude Code（vLLM の連携の手順）](https://docs.vllm.ai/en/latest/serving/integrations/claude_code.html)
- [LLM gateway（Claude Code）](https://code.claude.com/docs/en/llm-gateway)
  - [ゲートウェイの要件](https://code.claude.com/docs/en/llm-gateway-protocol)
  - [開発者側の設定](https://code.claude.com/docs/en/llm-gateway-connect)
- [Environment variables（Claude Code）](https://code.claude.com/docs/en/env-vars)
- [Use Claude Code in VS Code](https://code.claude.com/docs/en/vs-code)
- [Keepalived のドキュメント（keepalived.conf の書き方）](https://www.keepalived.org/manpage.html)
- [vLLM for Inference（NVIDIA DGX Spark）](https://build.nvidia.com/spark/vllm/instructions)
- [vLLM: API Key Authentication Limitations](https://docs.vllm.ai/en/latest/usage/security.html#api-key-authentication-limitations)
- [Set Up vLLM on Two DGX Sparks（NVIDIA。2台でのモデル分割。Experimental）](https://docs.nvidia.com/nemoclaw/user-guide/openclaw/inference/local-inference/set-up-vllm-on-two-dgx-sparks)
- [NCCL all-reduce deadlock on dual DGX Spark（フォーラム）](https://forums.developer.nvidia.com/t/nccl-all-reduce-deadlock-on-dual-dgx-spark-after-successful-channel-establishment-affects-both-vllm-and-trt-llm/366127)
- [vllm gb10 docker（コミュニティのGB10向けイメージ）](https://technotim.com/posts/vllm-gb10-docker/)
