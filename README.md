# Cluster — vLLM の「複製＋ロードバランサー」構成

同じモデルを載せた vLLM サーバーを複数台並べ、ロードバランサーで振り分けて使うための一式。Google Colab で量子化と2台構成を試し、NVIDIA GB10（DGX Spark など）2台へ移して、VS Code の Claude Code から使うところまでを扱う。

```
Claude Code（VS Code）/ chat_ui
        │
        ▼
ロードバランサー（cluster_lb）── 負荷に応じた振り分け・会話ごとのセッション固定・フェイルオーバー
        │
   ┌────┴────┐
   ▼         ▼
 vLLM       vLLM      ← 同じモデルを丸ごと載せた複製（モデルの分割はしない）
```

## 中身

| フォルダ | 内容 |
|---|---|
| [`colab/`](colab/) | Colab のノートブック。llm-compressor でモデルを量子化（W4A16 など）し、vLLM で公開する。ngrok か Tailscale で外からつなぐ |
| [`chat_ui/`](chat_ui/) | 動作確認用のブラウザのチャット画面。開発機で動かす中継サーバーが、キーをブラウザに渡さずに vLLM へ送る |
| [`cluster_lb/`](cluster_lb/) | ロードバランサー。vLLM の指標（`/metrics`）を見て空いているノードへ送り、同じ会話は同じノードへ送ってプレフィックスキャッシュを効かせる。OpenAI 互換API と Anthropic Messages API（Claude Code）の両方を通す |
| [`docs/gb10/`](docs/gb10/) | GB10 2台での構築手順書と設定一式（Docker Compose・nginx・keepalived による自動切り替え・受け入れ試験のツール） |
| [`shared/`](shared/) | 上のツールが共通で使う小さな部品 |

どれも Python 3.10 以上の標準ライブラリだけで動く（追加のパッケージは要らない）。

## はじめに読むもの

- Colab で試す: [`colab/quantize_and_serve_vllm.ipynb`](colab/quantize_and_serve_vllm.ipynb) → [`chat_ui/README.md`](chat_ui/README.md) → [`cluster_lb/README.md`](cluster_lb/README.md)
- GB10 2台で本番の構成を作る: [`docs/gb10/README.md`](docs/gb10/README.md)

## テスト

```bash
python -m unittest discover -s cluster_lb/tests
python -m unittest discover -s chat_ui/tests
node --test chat_ui/tests/app.test.js
```

## 注意

- キーは各フォルダの `.env`（`.env.example` をコピーして作る）に書く。`.env` はリポジトリに入れない
- Claude Code を Claude 以外のモデル（この構成の vLLM）で使うことは、Anthropic のサポート外である。詳しくは [`docs/gb10/README.md`](docs/gb10/README.md) の「制約と今後の課題」
- GB10 の実機での動作は未検証（手元の Docker で、偽の vLLM を相手に確かめた範囲は、手順書の付録Aにまとめてある）

## ライセンス

[MIT License](LICENSE)。Copyright (c) 2026 Hide369
