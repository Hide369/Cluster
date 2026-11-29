#!/usr/bin/env bash
# keepalived（ロードバランサーの自動切り替え）を設定する。2台のGB10の両方で実行する。
#
# 仕組み:
#   2台のGB10は、1つの仮想IP（VIP）を持ち合う。開発PCの Claude Code は仮想IPにつなぐ。
#   仮想IPを持つGB10は、数秒ごとに check_lb.py で自分のロードバランサーを確かめる。
#   確かめに失敗するか、GB10ごと止まると、もう1台が仮想IPを引き取る（数秒）。
#   一度移った仮想IPは、元のGB10が直っても戻さない（nopreempt。戻すたびに処理中の応答が切れるため）。
#
# 使い方（/srv/vllm-lb で。keepalived/keepalived.env を用意してから）:
#   bash keepalived/setup-keepalived.sh render node-1 ./preview    # 設定ファイルを作るだけ（中身の確認用）
#   sudo bash keepalived/setup-keepalived.sh install node-1         # gb10-node-1 で
#   sudo bash keepalived/setup-keepalived.sh install node-2         # gb10-node-2 で
set -euo pipefail

script_dir="$(cd "$(dirname "$0")" && pwd)"
env_file="${script_dir}/keepalived.env"
conf_dir="/etc/keepalived"
# keepalived が check_lb.py を動かすときのユーザー（root では動かさない）
script_user="keepalived_script"

die() {
  echo "エラー: $*" >&2
  exit 1
}

usage() {
  echo "使い方: bash $0 render <node-1|node-2> <出力先フォルダ>" >&2
  echo "        sudo bash $0 install <node-1|node-2>" >&2
  exit 2
}

# keepalived.env を読む（source はしない。書かれた内容をコマンドとして実行しないため）
read_env() {
  [ -f "$env_file" ] || die "${env_file} がありません。keepalived.env.example をコピーして値を書いてください"
  local line key value
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    case "$line" in '' | '#'*) continue ;; esac
    [[ "$line" =~ ^([A-Z0-9_]+)=(.*)$ ]] || die "keepalived.env の書き方が違います: ${line}"
    key="${BASH_REMATCH[1]}"
    value="${BASH_REMATCH[2]}"
    case "$key" in
      VIP | INTERFACE | NODE1_IP | NODE2_IP | VRID | AUTH_PASS | LB_HEALTH_PORT) printf -v "$key" '%s' "$value" ;;
      *) die "keepalived.env に知らない項目があります: ${key}" ;;
    esac
  done < "$env_file"
}

is_ipv4() {
  [[ "$1" =~ ^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$ ]] || return 1
  local part
  for part in "${BASH_REMATCH[@]:1}"; do
    [ "$part" -le 255 ] || return 1
  done
}

validate() {
  local name
  for name in VIP NODE1_IP NODE2_IP; do
    is_ipv4 "${!name:-}" || die "keepalived.env の ${name} をIPv4アドレスにしてください（現在: ${!name:-空}）"
  done
  [ "$VIP" != "$NODE1_IP" ] && [ "$VIP" != "$NODE2_IP" ] && [ "$NODE1_IP" != "$NODE2_IP" ] \
    || die "VIP・NODE1_IP・NODE2_IP は、すべて別のアドレスにしてください"
  [[ "${INTERFACE:-}" =~ ^[A-Za-z0-9._-]{1,15}$ ]] \
    || die "keepalived.env の INTERFACE を書いてください（ip -br addr で確かめた名前。現在: ${INTERFACE:-空}）"
  [[ "${VRID:-}" =~ ^[0-9]{1,3}$ ]] && [ "$VRID" -ge 1 ] && [ "$VRID" -le 255 ] \
    || die "keepalived.env の VRID は1〜255にしてください（現在: ${VRID:-空}）"
  [[ "${AUTH_PASS:-}" =~ ^[A-Za-z0-9]{1,8}$ ]] \
    || die "keepalived.env の AUTH_PASS を英数字1〜8文字で書いてください（python3 -c \"import secrets; print(secrets.token_hex(4))\"）"
  LB_HEALTH_PORT="${LB_HEALTH_PORT:-8444}"
  [[ "$LB_HEALTH_PORT" =~ ^[0-9]{1,5}$ ]] && [ "$LB_HEALTH_PORT" -ge 1 ] && [ "$LB_HEALTH_PORT" -le 65535 ] \
    || die "keepalived.env の LB_HEALTH_PORT は1〜65535にしてください"
}

select_role() {
  case "$1" in
    node-1) self_ip="$NODE1_IP"; peer_ip="$NODE2_IP"; priority=150 ;;
    node-2) self_ip="$NODE2_IP"; peer_ip="$NODE1_IP"; priority=100 ;;
    *) usage ;;
  esac
  router_id="gb10-$1"
}

# 設定ファイル（keepalived.conf と check_lb.py）を、指定のフォルダに作る
render() {
  local out_dir="$1"
  mkdir -p "$out_dir"
  cat > "${out_dir}/keepalived.conf" <<EOF
# setup-keepalived.sh が作った設定（${router_id}）。直接書き換えず、keepalived.env を直して作り直す。
global_defs {
    router_id ${router_id}
    # check_lb.py を root でなく ${script_user} で動かす。スクリプトを他人が書き換えられないことも確かめる
    enable_script_security
    script_user ${script_user}
    # 仮想IPを持っている間、ときどき自分が持ち主だと知らせ直す（スイッチや開発PCの古い情報を直す）
    vrrp_garp_master_refresh 60
}

vrrp_script chk_lb {
    script "/usr/bin/python3 ${conf_dir}/check_lb.py ${LB_HEALTH_PORT}"
    interval 3
    timeout 5
    # 2回続けて失敗したら手放し、2回続けて成功したら持てる状態に戻る（一瞬の遅れで切り替えない）
    fall 2
    rise 2
}

vrrp_instance GB10_LB {
    # 2台とも BACKUP から始める。どちらも持っていなければ、priority の高いほう（node-1）が持つ。
    # nopreempt: すでにどちらかが持っていれば、priority が高くても取り返さない
    # （取り返すたびに処理中の応答が切れるため）。そのため、最初の持ち主は起動の順番で決まる
    state BACKUP
    nopreempt
    interface ${INTERFACE}
    virtual_router_id ${VRID}
    priority ${priority}
    advert_int 1

    # マルチキャストを使わず、相手のGB10とだけやり取りする。相手のアドレス以外からのやり取りは受け付けない
    unicast_src_ip ${self_ip}
    unicast_peer {
        ${peer_ip}
    }
    check_unicast_src

    authentication {
        auth_type PASS
        auth_pass ${AUTH_PASS}
    }

    # /32 で載せる。GB10からの通信の送信元アドレスは、これまでどおり固定のアドレス（${self_ip}）のまま
    # （ノードの gateway は LB_ALLOW_CIDR で送信元を見ているため）
    virtual_ipaddress {
        ${VIP}/32 dev ${INTERFACE}
    }

    track_script {
        chk_lb
    }
}
EOF
  cp "${script_dir}/check_lb.py" "${out_dir}/check_lb.py"
}

install_keepalived() {
  [ "$(id -u)" -eq 0 ] || die "install は sudo で実行してください"
  ip link show "$INTERFACE" > /dev/null 2>&1 || die "インターフェース ${INTERFACE} がありません（ip -br addr で確かめる）"
  ip -4 -o addr show dev "$INTERFACE" | grep -q " ${self_ip}/" \
    || die "${INTERFACE} に ${self_ip} が付いていません。node-1 と node-2 を取り違えていないか確かめてください"
  command -v python3 > /dev/null || die "python3 がありません"

  if ! command -v keepalived > /dev/null; then
    echo "keepalived を入れます"
    apt-get update
    apt-get install -y keepalived
  fi
  id "$script_user" > /dev/null 2>&1 \
    || useradd --system --no-create-home --shell /usr/sbin/nologin "$script_user"

  mkdir -p "$conf_dir"
  if [ -f "${conf_dir}/keepalived.conf" ]; then
    cp -p "${conf_dir}/keepalived.conf" "${conf_dir}/keepalived.conf.bak.$(date +%Y%m%d%H%M%S)"
  fi
  render "$conf_dir"
  # 合言葉を含むので root だけが読める。check_lb.py は root のもので、他人は書き換えられない
  chown root:root "${conf_dir}/keepalived.conf" "${conf_dir}/check_lb.py"
  chmod 600 "${conf_dir}/keepalived.conf"
  chmod 755 "${conf_dir}/check_lb.py"

  keepalived -t -f "${conf_dir}/keepalived.conf" || die "keepalived.conf の確認に失敗しました（上のメッセージを見る）"
  systemctl enable keepalived
  systemctl restart keepalived
  sleep 5
  systemctl --no-pager --lines=0 status keepalived || true
  echo
  if ip -4 -o addr show dev "$INTERFACE" | grep -q " ${VIP}/"; then
    echo "このGB10（${router_id}）が仮想IP ${VIP} を持っています"
  else
    echo "このGB10（${router_id}）は仮想IP ${VIP} を持っていません（もう1台が持っているか、確認に失敗している）"
  fi
  echo "状態の移り変わり: journalctl -u keepalived -f"
}

[ "$#" -ge 2 ] || usage
command="$1"
role="$2"
read_env
validate
select_role "$role"
case "$command" in
  render)
    [ "$#" -eq 3 ] || usage
    render "$3"
    echo "${3}/keepalived.conf と ${3}/check_lb.py を作りました（${router_id}）"
    ;;
  install) install_keepalived ;;
  *) usage ;;
esac
