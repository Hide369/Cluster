# gateway の振り分け（vllm-gateway.conf.template の2つの server から読み込む）。
#   /chat/<残り>  → vllm-chat の /<残り>   （例: /chat/v1/messages → /v1/messages、/chat/metrics → /metrics）
#   /embed/<残り> → vllm-embed の /<残り>
# どのパスも Authorization: Bearer <PROXY_API_KEY> が要る（$vllm_key_ok はテンプレート側の map で決まる）。

# 応答を溜めずに流す（SSEの逐次表示のため）
proxy_buffering off;
proxy_http_version 1.1;
proxy_set_header Connection "";
# 思考の長いモデルの初トークンを待てるよう長くする（cluster_lb の読み取り上限に合わせる）
proxy_read_timeout 600s;
proxy_send_timeout 600s;
# cluster_lb が受け付ける本文の上限（8MB）に合わせる
client_max_body_size 8m;
# キーは vLLM へ渡さない（vLLM は外に公開していないので、キーを検査する必要がない）
proxy_set_header Authorization "";

location /chat/ {
    if ($vllm_key_ok = 0) {
        return 401;
    }
    set $chat_upstream http://vllm-chat:8000;
    rewrite ^/chat/(.*)$ /$1 break;
    proxy_pass $chat_upstream;
}

location /embed/ {
    if ($vllm_key_ok = 0) {
        return 401;
    }
    set $embed_upstream http://vllm-embed:8000;
    rewrite ^/embed/(.*)$ /$1 break;
    proxy_pass $embed_upstream;
}

location / {
    return 404;
}
