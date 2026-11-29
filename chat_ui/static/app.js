"use strict";

// ---- 画面に依存しない処理（node のテストからも読み込む） ----

const STREAM_DONE = "[DONE]";

/**
 * SSE（Server-Sent Events）の受信テキストを行に組み立て、data: の中身（JSON）を1件ずつ onData に渡す。
 * ネットワークのチャンクの境目で行が途中で切れても扱えるよう、未完の行は次の push まで持ち越す。
 */
function createSseParser(onData) {
  let buffer = "";

  function handleLine(line) {
    if (!line.startsWith("data:")) return;
    const data = line.slice("data:".length).trim();
    if (!data || data === STREAM_DONE) return;
    onData(JSON.parse(data));
  }

  return {
    push(text) {
      buffer += text;
      const lines = buffer.split("\n");
      buffer = lines.pop();
      for (const line of lines) handleLine(line);
    },
    end() {
      if (buffer) handleLine(buffer);
      buffer = "";
    },
  };
}

/** OpenAI互換のストリームの1件から、思考・回答・使用量・終了理由・エラーを取り出す。 */
function readChunk(chunk) {
  // 中継サーバーは {"error": {"message": ...}}、vLLMは版により {"object": "error", "message": ...} を送る
  if (chunk.error) {
    return { error: chunk.error.message || JSON.stringify(chunk.error) };
  }
  if (chunk.object === "error") {
    return { error: chunk.message || JSON.stringify(chunk) };
  }
  const choice = (chunk.choices && chunk.choices[0]) || {};
  const delta = choice.delta || {};
  return {
    // vLLMの版によって、思考のフィールド名が reasoning と reasoning_content で異なる
    reasoning: delta.reasoning || delta.reasoning_content || "",
    content: delta.content || "",
    usage: chunk.usage || null,
    finishReason: choice.finish_reason || null,
  };
}

/** 画面の設定と会話の履歴から、/api/chat に送る本文を作る。 */
function buildChatRequest({ model, systemPrompt, history, temperature, maxTokens, thinking }) {
  const messages = [];
  if (systemPrompt.trim()) messages.push({ role: "system", content: systemPrompt.trim() });
  messages.push(...history);

  const body = { model, messages };
  if (Number.isFinite(maxTokens) && maxTokens > 0) body.max_tokens = maxTokens;
  if (Number.isFinite(temperature)) body.temperature = temperature;
  // 思考を切るときだけ送る（送らなければチャットテンプレートの既定のまま。gpt-oss等には関係しない）
  if (!thinking) body.chat_template_kwargs = { enable_thinking: false };
  return body;
}

/** 初トークンまでの時間・全体の時間・生成速度を表示用の文にする。 */
function formatMetrics({ firstTokenMs, totalMs, completionTokens }) {
  const parts = [];
  if (firstTokenMs != null) parts.push(`初トークン ${(firstTokenMs / 1000).toFixed(2)}秒`);
  parts.push(`合計 ${(totalMs / 1000).toFixed(2)}秒`);
  if (completionTokens != null) {
    parts.push(`${completionTokens}トークン`);
    const decodeMs = firstTokenMs == null ? null : totalMs - firstTokenMs;
    // 初トークンまでの待ち（プロンプト処理）を除いた生成速度
    if (decodeMs != null && decodeMs > 0) {
      parts.push(`${(completionTokens / (decodeMs / 1000)).toFixed(1)} トークン/秒`);
    }
  }
  return parts.join(" ・ ");
}

/**
 * 応答の見出し。ロードバランサー（cluster_lb）が会話の固定先ではなく空いているノードへ移したとき
 * （X-Vllm-Route: spilled）はそれを添える。移った先には会話の前半のキャッシュが無いので、
 * 初トークンが遅くなることがある。その理由が画面で分かるようにする。
 */
function describeNode(modelName, nodeName, route) {
  const label = `${modelName} ・ ${nodeName}`;
  return route === "spilled" ? `${label}（混雑のため別ノード）` : label;
}

if (typeof module !== "undefined") {
  module.exports = { createSseParser, readChunk, buildChatRequest, formatMetrics, describeNode };
}

// ---- 画面 ----

if (typeof document !== "undefined") {
  const elements = {
    status: document.getElementById("status"),
    model: document.getElementById("model"),
    refresh: document.getElementById("refresh"),
    systemPrompt: document.getElementById("system-prompt"),
    temperature: document.getElementById("temperature"),
    maxTokens: document.getElementById("max-tokens"),
    thinking: document.getElementById("thinking"),
    log: document.getElementById("log"),
    composer: document.getElementById("composer"),
    input: document.getElementById("input"),
    send: document.getElementById("send"),
    stop: document.getElementById("stop"),
    clear: document.getElementById("clear"),
  };

  // モデルへ送る会話の履歴。思考（reasoning）は入れず、回答だけを残す（Qwen3の推奨）
  let history = [];
  // 会話ごとのID。ロードバランサー（cluster_lb）が同じ会話を同じノードへ送り、
  // そのノードに残っている会話の前半の計算結果（プレフィックスキャッシュ）を再利用させる
  let sessionId = crypto.randomUUID();
  let abortController = null;
  let defaultModel = null;

  function setStatus(kind, text, detail) {
    elements.status.className = `status status-${kind}`;
    elements.status.textContent = text;
    elements.status.title = detail || "";
  }

  function isNearBottom() {
    const log = elements.log;
    return log.scrollHeight - log.scrollTop - log.clientHeight < 80;
  }

  function scrollToBottomIf(wasNearBottom) {
    if (wasNearBottom) elements.log.scrollTop = elements.log.scrollHeight;
  }

  function removeEmptyNote() {
    const empty = elements.log.querySelector(".empty");
    if (empty) empty.remove();
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    // モデルの出力はHTMLとして解釈させない（textContent で入れる）
    if (text != null) node.textContent = text;
    return node;
  }

  function appendUserMessage(text) {
    removeEmptyNote();
    const box = el("section", "message user");
    box.append(el("div", "role", "あなた"), el("div", "content", text));
    elements.log.append(box);
    elements.log.scrollTop = elements.log.scrollHeight;
  }

  function appendErrorMessage(text) {
    removeEmptyNote();
    const box = el("section", "message error");
    box.setAttribute("role", "alert");
    box.append(el("div", "content", text));
    elements.log.append(box);
    elements.log.scrollTop = elements.log.scrollHeight;
  }

  /** 応答の枠を作り、逐次書き足すための関数を返す。思考の欄は、思考が届いたときだけ出す。 */
  function appendAssistantMessage(modelName) {
    removeEmptyNote();
    const box = el("section", "message assistant");
    const reasoningBox = el("details", "reasoning");
    reasoningBox.open = true;
    reasoningBox.hidden = true;
    const reasoningSummary = el("summary", null, "思考");
    const reasoningText = el("div", "content");
    reasoningBox.append(reasoningSummary, reasoningText);
    const contentText = el("div", "content cursor");
    const metrics = el("div", "metrics");
    const role = el("div", "role", modelName);
    box.append(role, reasoningBox, contentText, metrics);
    elements.log.append(box);
    elements.log.scrollTop = elements.log.scrollHeight;

    return {
      /** ロードバランサー経由のとき、応答したノードの名前（と、混雑で移ったこと）を見出しに添える */
      setNode(nodeName, route) {
        role.textContent = describeNode(modelName, nodeName, route);
      },
      addReasoning(text) {
        const near = isNearBottom();
        reasoningBox.hidden = false;
        reasoningText.textContent += text;
        scrollToBottomIf(near);
      },
      addContent(text) {
        const near = isNearBottom();
        // 回答が始まったら思考は畳む（読みたければ開ける）
        if (reasoningBox.open && !reasoningBox.hidden && !contentText.textContent) reasoningBox.open = false;
        contentText.textContent += text;
        scrollToBottomIf(near);
      },
      finish(metricsText, notes) {
        const near = isNearBottom();
        contentText.classList.remove("cursor");
        const chars = reasoningText.textContent.length;
        if (chars) reasoningSummary.textContent = `思考（${chars}文字）`;
        metrics.textContent = metricsText;
        for (const note of notes) box.append(el("div", "note", note));
        scrollToBottomIf(near);
      },
    };
  }

  function setBusy(busy) {
    elements.send.disabled = busy;
    elements.stop.hidden = !busy;
    elements.clear.disabled = busy;
    elements.model.disabled = busy || elements.model.options.length === 0;
    elements.refresh.disabled = busy;
  }

  /** fetch 自体の失敗（中継サーバーが止まっている）を、何を確かめればよいかが分かる文にする。 */
  async function fetchRelay(url, options) {
    try {
      return await fetch(url, options);
    } catch (error) {
      if (error.name === "AbortError") throw error;
      throw new Error(
        "中継サーバー（server.py）に接続できません。ターミナルで動いているか確認し、止まっていれば起動し直してください。",
      );
    }
  }

  async function fetchJson(url) {
    const response = await fetchRelay(url, { cache: "no-store" });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.error || `HTTP ${response.status}`);
    return payload;
  }

  function fillModelOptions(modelIds) {
    const previous = elements.model.value;
    elements.model.replaceChildren(...modelIds.map((id) => el("option", null, id)));
    const preferred = [previous, defaultModel].find((id) => id && modelIds.includes(id));
    if (preferred) elements.model.value = preferred;
    elements.model.disabled = modelIds.length === 0;
  }

  async function checkConnection({ reportInLog }) {
    setStatus("pending", "接続を確認中…");
    try {
      const config = await fetchJson("/api/config");
      defaultModel = config.default_model;
      const models = await fetchJson("/api/models");
      const ids = (models.data || []).map((m) => m.id);
      if (ids.length === 0) throw new Error("Colab側のvLLMにモデルがありません");
      fillModelOptions(ids);
      setStatus("ok", "接続OK", config.chat_url);
    } catch (error) {
      // 一覧が取れなくても、.env のモデル名で送信だけは試せるようにする
      if (defaultModel && elements.model.options.length === 0) fillModelOptions([defaultModel]);
      setStatus("error", "接続できません", error.message);
      if (reportInLog) appendErrorMessage(`接続の確認に失敗しました。\n${error.message}`);
    }
  }

  async function readErrorResponse(response) {
    const payload = await response.json().catch(() => null);
    return (payload && payload.error) || `HTTP ${response.status}`;
  }

  async function sendMessage(text) {
    const model = elements.model.value;
    if (!model) {
      appendErrorMessage("モデルが選ばれていません。「再確認」で接続を確かめてください。");
      return;
    }
    history.push({ role: "user", content: text });
    appendUserMessage(text);
    const view = appendAssistantMessage(model);

    const temperatureText = elements.temperature.value.trim();
    const body = buildChatRequest({
      model,
      systemPrompt: elements.systemPrompt.value,
      history,
      temperature: temperatureText === "" ? NaN : Number(temperatureText),
      maxTokens: Number(elements.maxTokens.value),
      thinking: elements.thinking.checked,
    });

    abortController = new AbortController();
    setBusy(true);
    const startedAt = performance.now();
    let firstTokenAt = null;
    let content = "";
    let reasoningChars = 0;
    let completionTokens = null;
    let finishReason = null;
    const notes = [];

    try {
      const response = await fetchRelay("/api/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Session-Id": sessionId },
        body: JSON.stringify(body),
        signal: abortController.signal,
      });
      if (!response.ok) throw new Error(await readErrorResponse(response));
      const node = response.headers.get("X-Vllm-Node");
      if (node) view.setNode(node, response.headers.get("X-Vllm-Route"));

      let streamError = null;
      const parser = createSseParser((chunk) => {
        const part = readChunk(chunk);
        if (part.error) {
          streamError = part.error;
          return;
        }
        if ((part.reasoning || part.content) && firstTokenAt == null) firstTokenAt = performance.now();
        if (part.reasoning) {
          reasoningChars += part.reasoning.length;
          view.addReasoning(part.reasoning);
        }
        if (part.content) {
          content += part.content;
          view.addContent(part.content);
        }
        if (part.usage) completionTokens = part.usage.completion_tokens ?? completionTokens;
        if (part.finishReason) finishReason = part.finishReason;
      });

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        parser.push(decoder.decode(value, { stream: true }));
      }
      parser.push(decoder.decode());
      parser.end();
      if (streamError) throw new Error(streamError);

      if (finishReason === "length") notes.push("max_tokens に達したため、途中で切れています。");
      if (!content && reasoningChars) {
        notes.push("回答が空です。思考だけで max_tokens を使い切った可能性があります。max_tokens を増やしてください。");
      }
    } catch (error) {
      if (error.name === "AbortError") {
        notes.push("停止しました。");
      } else {
        view.finish("", []);
        // 失敗した発言は履歴から外し、入力欄に戻して送り直せるようにする
        history.pop();
        if (!elements.input.value) elements.input.value = text;
        appendErrorMessage(error.message);
        return;
      }
    } finally {
      abortController = null;
      setBusy(false);
    }

    // 停止したときも、途中までの回答は履歴に残して会話を続けられるようにする
    if (content) {
      history.push({ role: "assistant", content });
    } else {
      history.pop();
    }
    view.finish(
      formatMetrics({
        firstTokenMs: firstTokenAt == null ? null : firstTokenAt - startedAt,
        totalMs: performance.now() - startedAt,
        completionTokens,
      }),
      notes,
    );
  }

  elements.composer.addEventListener("submit", (event) => {
    event.preventDefault();
    const text = elements.input.value.trim();
    if (!text || abortController) return;
    elements.input.value = "";
    sendMessage(text);
  });

  elements.input.addEventListener("keydown", (event) => {
    // 日本語入力の変換確定（isComposing / keyCode 229）のEnterでは送らない
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
      event.preventDefault();
      elements.composer.requestSubmit();
    }
  });

  elements.stop.addEventListener("click", () => {
    if (abortController) abortController.abort();
  });

  elements.clear.addEventListener("click", () => {
    history = [];
    sessionId = crypto.randomUUID();
    elements.log.replaceChildren(el("p", "empty", "メッセージを送ると、ここに会話が表示されます。"));
    elements.input.focus();
  });

  elements.refresh.addEventListener("click", () => checkConnection({ reportInLog: true }));

  checkConnection({ reportInLog: true });
  elements.input.focus();
}
