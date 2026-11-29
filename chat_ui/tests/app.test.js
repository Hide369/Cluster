// 画面のJS（static/app.js）のうち、画面に依存しない処理のテスト。
// 実行: node --test chat_ui/tests/app.test.js
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");

const { createSseParser, readChunk, buildChatRequest, formatMetrics, describeNode } = require(
  path.join(__dirname, "..", "static", "app.js"),
);

test("SSE: チャンクの境目で行が切れても1件ずつ取り出す", () => {
  const received = [];
  const parser = createSseParser((data) => received.push(data));
  parser.push('data: {"a":');
  parser.push('1}\n\ndata: {"b":2}\r\n');
  parser.push("\ndata: [DONE]\n\n");
  parser.end();
  assert.deepEqual(received, [{ a: 1 }, { b: 2 }]);
});

test("SSE: 改行で終わらない最後の行は end で処理する", () => {
  const received = [];
  const parser = createSseParser((data) => received.push(data));
  parser.push('data: {"last":true}');
  parser.end();
  assert.deepEqual(received, [{ last: true }]);
});

test("SSE: data: 以外の行（コメントやイベント名）は無視する", () => {
  const received = [];
  const parser = createSseParser((data) => received.push(data));
  parser.push(': keep-alive\nevent: message\ndata: {"x":1}\n');
  assert.deepEqual(received, [{ x: 1 }]);
});

test("SSE: 壊れたJSONは例外にする（握りつぶさない）", () => {
  const parser = createSseParser(() => {});
  assert.throws(() => parser.push("data: {broken\n"), SyntaxError);
});

test("chunk: 思考と回答を取り出す（reasoning / reasoning_content の両方）", () => {
  assert.equal(readChunk({ choices: [{ delta: { reasoning: "r" } }] }).reasoning, "r");
  assert.equal(readChunk({ choices: [{ delta: { reasoning_content: "rc" } }] }).reasoning, "rc");
  const part = readChunk({ choices: [{ delta: { content: "c" }, finish_reason: "length" }] });
  assert.equal(part.content, "c");
  assert.equal(part.finishReason, "length");
});

test("chunk: 使用量だけのチャンク（choices が空）を扱う", () => {
  const part = readChunk({ choices: [], usage: { completion_tokens: 7 } });
  assert.equal(part.usage.completion_tokens, 7);
  assert.equal(part.content, "");
});

test("chunk: エラーの2つの形を取り出す", () => {
  assert.equal(readChunk({ error: { message: "切れた" } }).error, "切れた");
  assert.equal(readChunk({ object: "error", message: "vllm" }).error, "vllm");
});

const baseRequest = {
  model: "m",
  systemPrompt: "",
  history: [{ role: "user", content: "hi" }],
  temperature: NaN,
  maxTokens: 2048,
  thinking: true,
};

test("request: 既定では思考の指定も temperature も送らない", () => {
  assert.deepEqual(buildChatRequest(baseRequest), {
    model: "m",
    messages: [{ role: "user", content: "hi" }],
    max_tokens: 2048,
  });
});

test("request: システムプロンプト・temperature・思考オフを反映する", () => {
  const body = buildChatRequest({ ...baseRequest, systemPrompt: "  簡潔に ", temperature: 0, thinking: false });
  assert.deepEqual(body.messages[0], { role: "system", content: "簡潔に" });
  assert.equal(body.temperature, 0);
  assert.deepEqual(body.chat_template_kwargs, { enable_thinking: false });
});

test("request: max_tokens が不正なら送らない（サーバーの既定に任せる）", () => {
  assert.equal("max_tokens" in buildChatRequest({ ...baseRequest, maxTokens: 0 }), false);
  assert.equal("max_tokens" in buildChatRequest({ ...baseRequest, maxTokens: NaN }), false);
});

test("metrics: 初トークンを除いた生成速度を出す", () => {
  const text = formatMetrics({ firstTokenMs: 500, totalMs: 2500, completionTokens: 100 });
  assert.equal(text, "初トークン 0.50秒 ・ 合計 2.50秒 ・ 100トークン ・ 50.0 トークン/秒");
});

test("node: 混雑で別ノードへ移ったときだけ添える", () => {
  assert.equal(describeNode("m", "colab-node-1", "affinity"), "m ・ colab-node-1");
  assert.equal(describeNode("m", "colab-node-2", "spilled"), "m ・ colab-node-2（混雑のため別ノード）");
  assert.equal(describeNode("m", "colab-node-1", null), "m ・ colab-node-1");
});

test("metrics: トークン数が無ければ時間だけを出す", () => {
  assert.equal(formatMetrics({ firstTokenMs: null, totalMs: 1000, completionTokens: null }), "合計 1.00秒");
});
