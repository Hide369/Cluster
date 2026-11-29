# chat_ui — ColabのvLLMとチャットする確認用の画面

Colabで立てたvLLM（`colab/quantize_and_serve_vllm.ipynb` または `colab/run_vllm_server.ipynb`）に、開発機のブラウザからチャットして動作を確かめるための画面。

- 応答を逐次表示し、思考（reasoning）と回答（content）を分けて見せる
- 初トークンまでの時間・生成速度（トークン/秒）を応答ごとに表示する
- 途中で停止できる（Colab側の生成も打ち切られる）
- モデル・システムプロンプト・temperature・max_tokens・思考のオン/オフ（Qwen3）を切り替えられる

Python 3.10以上の標準ライブラリだけで動く。追加のインストールは要らない。

## 構成

```
ブラウザ ──> 中継サーバー（server.py, 127.0.0.1:8765）──> ngrok ──> Colabの認証プロキシ ──> vLLM
```

ブラウザから直接ngrokを呼ばずに、開発機の中継サーバーを挟んでいる。理由は2つある。

- Colab側のプロキシはCORSに対応していないため、ブラウザからの `Authorization` 付きリクエストは拒否される
- APIキーをブラウザ（JSやlocalStorage）に置かずに済む。キーは中継サーバーのプロセスだけが持つ

中継サーバーはAPIキーを付けて転送するので、他人に使われないよう次の制限をかけている。

- 127.0.0.1 にだけバインドする（同じLANの他のPCからは届かない）
- `Host` ヘッダーを検証する（DNSリバインディング対策）
- POST は `Content-Type: application/json` かつ同一オリジンだけを受け付ける（他のWebサイトからの送信を防ぐ）
- 中継するのは `/v1/models` と `/v1/chat/completions` だけ

## 使い方

1. Colabでノートブックを最後まで実行し、表示された `VLLM_*` の値を控える
2. `.env.example` を `.env` にコピーし、控えた値を書く

   ```powershell
   Copy-Item chat_ui\.env.example chat_ui\.env
   notepad chat_ui\.env
   ```

3. 中継サーバーを起動する。ブラウザで画面が開く（開かなければ http://127.0.0.1:8765/ を開く）

   ```powershell
   python chat_ui\server.py
   ```

   止めるときは Ctrl+C。オプション: `--env <パス>`（RAGアプリの `.env` をそのまま使うなど）、`--port <番号>`、`--no-browser`。
   同じ名前の環境変数があれば `.env` より優先する。

Colabを起動し直すと、ngrokのURLとAPIキーが変わる。`.env` を書き換えて、中継サーバーを起動し直すこと。

### 2台構成（ロードバランサー経由）で使う

`cluster_lb/` のロードバランサーに向けると、複数のColabノードへ振り分けられる（設定は `cluster_lb/README.md`）。

```
VLLM_CHAT_URL=http://127.0.0.1:8100/chat
VLLM_API_KEY=<cluster_lb/.env の LB_API_KEY と同じ値>
```

画面は会話ごとにセッションID（`X-Session-Id`）を送るので、同じ会話の続きは同じノードが答える（「会話を消す」で新しいIDになる）。応答の見出しには、答えたノードの名前がモデル名の横に出る。

## うまくいかないとき

| 画面の表示 | 原因と対処 |
|---|---|
| APIキーが一致しません | `.env` の `VLLM_API_KEY` が古い。Colabに表示された最新の値にする |
| 接続先が見つかりません | ngrokのURLが変わった、または `VLLM_CHAT_URL` が `.../chat` で終わっていない |
| Colab側に接続できません | Colabのランタイムが止まっている（切断された）か、URLの打ち間違い |
| 中継サーバー（server.py）に接続できません | ターミナルの中継サーバーが止まっている。起動し直す |
| 回答が空です | 思考だけで max_tokens を使い切った。「生成の設定」で max_tokens を増やす |

## テスト

```powershell
python -m unittest discover -s chat_ui/tests   # 中継サーバー（偽のColab側を立てて通しで確かめる）
node --test chat_ui/tests/app.test.js          # 画面のJSのうち、SSEの解釈などの純粋な処理
```
