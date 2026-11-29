#!/usr/bin/env bash
# lb-front（HTTPS）の証明書を作る。社内の認証局（CA）が無い場合に、この構成専用の小さな認証局を作って使う。
#
# 使い方（gb10-node-1 の /srv/vllm-lb で。できた server.crt・server.key は gb10-node-2 にも写す）:
#   bash tls/make-certs.sh 192.168.1.10 192.168.1.11 192.168.1.12 gb10-node-1 gb10-node-2
#
#   引数: 開発PCがつなぐときに使うアドレスと名前をすべて並べる。先頭は仮想IP（keepalived の VIP）。
#         直接つなぐ確認のために、2台のGB10のアドレスと名前も入れておく。
#         証明書は、ここに並べたもの以外の名前では「名前が違う」として拒否される。
#
# 作るもの（tls/ の中）:
#   ca.crt      認証局の証明書。開発PCに配り、Claude Code に信頼させる（NODE_EXTRA_CA_CERTS）。秘密ではない
#   ca.key      認証局の秘密鍵。これがあれば偽の証明書を作れるので、作り終えたら安全な場所へ移す
#   server.crt  lb-front の証明書（有効期間825日）
#   server.key  lb-front の秘密鍵
#
# ca.key が tls/ にあれば、それを使って server.crt だけを作り直す（開発PCに ca.crt を配り直さずに済む）。
set -euo pipefail

if [ "$#" -lt 1 ]; then
  echo "使い方: bash tls/make-certs.sh <アドレスか名前> [<アドレスか名前> ...]" >&2
  echo "  例:   bash tls/make-certs.sh 192.168.1.10 192.168.1.11 192.168.1.12 gb10-node-1 gb10-node-2" >&2
  exit 2
fi

san=""
for name in "$@"; do
  if [[ "$name" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]]; then
    san+="IP:${name},"
  elif [[ "$name" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]]; then
    san+="DNS:${name},"
  else
    echo "アドレスか名前として使えません: ${name}" >&2
    exit 2
  fi
done
san="${san%,}"

cd "$(dirname "$0")"
# 作る秘密鍵を、ほかのユーザーが読めないようにする
umask 077

if [ -f ca.crt ] && [ ! -f ca.key ]; then
  echo "ca.crt はあるが ca.key がありません。保管してある ca.key を tls/ に戻してから実行してください" >&2
  echo "（新しい認証局で作り直すなら、ca.crt を消してから実行し、開発PCに新しい ca.crt を配り直す）" >&2
  exit 1
fi

if [ ! -f ca.key ]; then
  echo "認証局を作ります（ca.key・ca.crt。有効期間10年）"
  openssl req -x509 -newkey rsa:3072 -nodes -sha256 -days 3650 \
    -keyout ca.key -out ca.crt \
    -subj "/CN=GB10 vLLM private CA" \
    -addext "basicConstraints=critical,CA:TRUE" \
    -addext "keyUsage=critical,keyCertSign,cRLSign"
fi

echo "lb-front の証明書を作ります（server.key・server.crt）: ${san}"
# 一時ファイルは tls/ の中に作る（umask 077 で本人だけが読める。終わったら消す）
extensions="server.ext"
trap 'rm -f "$extensions" server.csr' EXIT
printf '%s\n' \
  "subjectAltName=${san}" \
  "basicConstraints=critical,CA:FALSE" \
  "keyUsage=critical,digitalSignature,keyEncipherment" \
  "extendedKeyUsage=serverAuth" > "$extensions"
openssl req -newkey rsa:3072 -nodes -sha256 -keyout server.key -out server.csr -subj "/CN=$1"
openssl x509 -req -sha256 -days 825 -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -extfile "$extensions" -out server.crt

# 証明書は秘密ではない（開発PCに配る ca.crt も含む）
chmod 644 ca.crt server.crt
openssl verify -CAfile ca.crt server.crt
echo "できました。ca.key は安全な場所へ移し、ca.crt を開発PCに配ってください（手順書の11章）"
