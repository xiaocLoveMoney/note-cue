#!/usr/bin/env bash
# 初始化管理后台的服务器：目录、账号、网络、部署入口、sudo 规则、配置文件与自托管 runner。要 root，可以重复执行。
#
# 用法：
#   setup-server.sh install --owner-username <名> --owner-email <邮箱> [--domain <域名>] [--port <端口>]
#   setup-server.sh register-runner        从标准输入读 runner 注册令牌
# 退出码：0 完成    1 失败    2 参数不对
#
# 已有的 .env.hub、.env.gateway 与 deploy.conf 一个字都不改。生成的密钥只写进文件，不打印。
# 改了 deploy-entry.sh、runner-job-guard.sh 或 note-cue-runner.service 后要重新运行，它们不随部署自动更新。
#
# DESTDIR：文件写到这个目录下面，供测试用；正式安装时不要设置。
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly script_dir

readonly DESTDIR="${DESTDIR:-}"
readonly ENTRY_PATH="/usr/local/sbin/note-cue-hub-deploy"
readonly GUARD_DIR="/usr/local/libexec/note-cue-hub"
readonly HUB_DIR="$DESTDIR/opt/note-cue-hub"
readonly MIRROR_DIR="$DESTDIR/opt/note-cue-mirror"
readonly CONFIG_DIR="$DESTDIR/etc/note-cue-hub"
readonly STATE_DIR="$DESTDIR/var/lib/note-cue-hub"
readonly LOG_DIR="$DESTDIR/var/log/note-cue-hub"
readonly SUDOERS_DIR="$DESTDIR/etc/sudoers.d"
readonly UNIT_NAME="note-cue-runner.service"
readonly UNIT_PATH="$DESTDIR/etc/systemd/system/$UNIT_NAME"

readonly RUNNER_USER="note-cue-runner"
readonly RUNNER_HOME="/var/lib/note-cue-runner"
readonly RUNNER_DIR="$DESTDIR$RUNNER_HOME/actions-runner"
readonly RUNNER_LABEL="note-cue-hub"
# 只用于第一次下载，之后 runner 自动更新
readonly RUNNER_VERSION="2.339.1"
readonly RUNNER_SHA256="54f810059f43463d2caf9d57fec2fc04fab8f57fd207c6d77be57ff7f07ba11f"
readonly RUNNER_ARCHIVE="actions-runner-linux-x64-$RUNNER_VERSION.tar.gz"
readonly RUNNER_URL="https://github.com/actions/runner/releases/download/v$RUNNER_VERSION/$RUNNER_ARCHIVE"
readonly RUNNER_NAME_LIMIT=64
readonly DOWNLOAD_TIMEOUT_SECONDS=900
readonly DOWNLOAD_RETRIES=3

readonly HUB_PROJECT="note-cue-hub"
readonly HUB_NETWORK="note-cue-hub_edge"
readonly HUB_SUBNET="172.30.251.0/28"
readonly MIRROR_NETWORK="note-cue-mirror"
readonly MIRROR_SUBNET="172.30.252.0/28"
readonly HUB_PORT=8010
readonly HUB_UID=1000

readonly DEFAULT_DOMAIN="notice.xiaoclab.top"
readonly DEFAULT_PORT=8443
readonly MAX_PORT=65535
readonly SECRET_BYTES=32
readonly INITIAL_PASSWORD_BYTES=16
readonly REQUIRED_COMMANDS=(docker git flock timeout python3 curl tar sudo visudo systemctl runuser useradd ss ip)

readonly USERNAME_PATTERN='^[a-z0-9_]{3,32}$'
readonly EMAIL_PATTERN='^[A-Za-z0-9._+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$'
readonly DOMAIN_PATTERN='^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$'
readonly PORT_PATTERN='^[1-9][0-9]{0,4}$'
readonly REPOSITORY_PATTERN='^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$'
readonly TOKEN_PATTERN='^[A-Za-z0-9_-]{10,255}$'

# 从标准输入读网络与路由，检查固定网段是否与别的网络重叠；冲突时打印对方的名字
readonly OVERLAP_SCRIPT='
import ipaddress
import sys

own = dict(argument.split("=") for argument in sys.argv[1:])
conflicts = []
for line in sys.stdin:
    name, *subnets = line.split()
    for text in subnets:
        try:
            network = ipaddress.ip_network(text, strict=False)
        except ValueError:
            continue
        for own_name, own_text in own.items():
            own_network = ipaddress.ip_network(own_text)
            if name == own_name and network == own_network:
                continue
            if network.version == own_network.version and (name == own_name or network.overlaps(own_network)):
                conflicts.append(f"{own_text} 与 {name}（{text}）")
if conflicts:
    sys.exit("；".join(conflicts))
'

usage() {
  echo "用法：setup-server.sh install --owner-username <名> --owner-email <邮箱> [--domain <域名>] [--port <端口>]" >&2
  echo "      setup-server.sh register-runner    （从标准输入读注册令牌）" >&2
  exit 2
}

report_done() { echo "${1}：完成"; }
report_skipped() { echo "${1}：已存在，跳过"; }
die() {
  echo "失败：$1" >&2
  exit 1
}

# ---------- 文件与目录 ----------

# 用法：ensure_directory <路径> <权限> <属主>。已存在时只校正权限与属主：归 root 的目录不能被别的账号写
ensure_directory() {
  local is_new=false
  [[ ! -L "$1" ]] || die "$1 是符号链接"
  if [[ ! -d "$1" ]]; then
    mkdir -p "$1"
    is_new=true
  fi
  chown "$3" "$1"
  chmod "$2" "$1"
  if [[ "$is_new" == true ]]; then report_done "目录 $1"; else report_skipped "目录 $1"; fi
}

# 把标准输入的内容原子地写到 <路径>，归 root；内容相同就不动。用法：install_content <路径> <权限> < 内容
install_content() {
  local temporary="$1.new"
  (umask 077 && cat >"$temporary")
  if [[ -f "$1" ]] && cmp -s "$temporary" "$1"; then
    rm -f "${temporary:?}"
    report_skipped "$1"
    return 0
  fi
  chown 0:0 "$temporary"
  chmod "$2" "$temporary"
  mv "$temporary" "$1"
  report_done "$1"
}

config_value() { sed -n "s/^$2=//p" "$1" | tail -n 1; }

# <字节数> 字节的随机数，十六进制
random_hex() { od -An -v -N "$1" -tx1 /dev/urandom | tr -d ' \n'; }

# ---------- install ----------

parse_install_options() {
  owner_username=""
  owner_email=""
  domain="$DEFAULT_DOMAIN"
  port="$DEFAULT_PORT"
  while (($# > 0)); do
    (($# >= 2)) || usage
    case "$1" in
      --owner-username) owner_username="$2" ;;
      --owner-email) owner_email="$2" ;;
      --domain) domain="$2" ;;
      --port) port="$2" ;;
      *) usage ;;
    esac
    shift 2
  done
  [[ "$owner_username" =~ $USERNAME_PATTERN ]] || usage
  [[ "$owner_email" =~ $EMAIL_PATTERN ]] || usage
  [[ "$domain" =~ $DOMAIN_PATTERN ]] || usage
  [[ "$port" =~ $PORT_PATTERN ]] || usage
  ((port <= MAX_PORT)) || usage
  # 80 与 443 归这台服务器上的另一个项目
  case "$port" in 80 | 443) usage ;; esac
}

check_system() {
  local name missing=()
  [[ "$(uname -s)" == Linux ]] || die "只支持 Linux"
  [[ "$(uname -m)" == x86_64 ]] || die "只支持 x86_64，runner 的下载地址与校验值是按它写的"
  for name in "${REQUIRED_COMMANDS[@]}"; do
    if ! command -v "$name" >/dev/null; then missing+=("$name"); fi
  done
  if ((${#missing[@]} > 0)); then die "缺少命令：${missing[*]}"; fi
  docker compose version >/dev/null || die "docker compose 不可用"
  docker info >/dev/null || die "连不上 Docker"
  report_done "检查系统"
}

# 端口空着，或者占用它的就是管理后台自己
check_port() {
  local listening own
  listening="$(ss -H -ltn "sport = :$1")" || die "查不到端口占用情况"
  if [[ -z "$listening" ]]; then return 0; fi
  own="$(docker ps --quiet --filter "label=com.docker.compose.project=$HUB_PROJECT" --filter "publish=$1")" \
    || die "docker 命令执行失败"
  [[ -n "$own" ]] || die "端口 $1 已被别的程序占用"
}

check_networks() {
  local ids networks routes conflict
  ids="$(docker network ls --quiet)" || die "docker 命令执行失败"
  # shellcheck disable=SC2086  # 网络 ID 不含空格，按空白拆成多个参数
  networks="$(docker network inspect --format '{{.Name}}{{range .IPAM.Config}} {{.Subnet}}{{end}}' $ids)" \
    || die "docker 命令执行失败"
  # Docker 自己的网桥上面已经查过；其余路由的第一列是目的网段
  routes="$(ip -4 -o route show)" || die "查不到路由表"
  routes="$(awk '$1 != "default" && !/ dev (br-|docker)/ { print "路由", $1 }' <<<"$routes")"
  conflict="$(printf '%s\n%s\n' "$networks" "$routes" | sed '/^[[:space:]]*$/d' \
    | python3 -I -c "$OVERLAP_SCRIPT" "$HUB_NETWORK=$HUB_SUBNET" "$MIRROR_NETWORK=$MIRROR_SUBNET" 2>&1)" \
    || die "网段冲突：$conflict"
  report_done "检查端口与网段"
}

create_directories() {
  local name
  ensure_directory "$HUB_DIR" 0755 0:0
  for name in releases deploy deploy/hub data data/hub; do ensure_directory "$HUB_DIR/$name" 0755 0:0; done
  ensure_directory "$HUB_DIR/data/hub/app" 0700 "$HUB_UID:$HUB_UID"
  for name in data/hub/gateway data/hub/gateway/data data/hub/gateway/config backups; do
    ensure_directory "$HUB_DIR/$name" 0700 0:0
  done
  ensure_directory "$CONFIG_DIR" 0755 0:0
  ensure_directory "$STATE_DIR" 0755 0:0
  ensure_directory "$LOG_DIR" 0700 0:0
  ensure_directory "$DESTDIR/usr/local/libexec" 0755 0:0
  ensure_directory "$DESTDIR$GUARD_DIR" 0755 0:0
  ensure_directory "$MIRROR_DIR" 0755 0:0
  # 镜像站的安装脚本会接管它并改属主，已存在时不能改回去
  if [[ -d "$MIRROR_DIR/releases" ]]; then
    report_skipped "目录 $MIRROR_DIR/releases"
  else
    ensure_directory "$MIRROR_DIR/releases" 0755 0:0
  fi
}

create_runner_account() {
  if id -u "$RUNNER_USER" >/dev/null 2>&1; then
    # 进了 docker、sudo、adm 之类的组，就等于拿到了这台服务器
    [[ "$(id -Gn "$RUNNER_USER")" == "$RUNNER_USER" ]] || die "账号 $RUNNER_USER 有附加组，请先移除"
    report_skipped "账号 $RUNNER_USER"
  else
    useradd --system --user-group --no-create-home --home-dir "$RUNNER_HOME" --shell /usr/sbin/nologin "$RUNNER_USER"
    report_done "账号 $RUNNER_USER"
  fi
  ensure_directory "$DESTDIR$RUNNER_HOME" 0700 "$RUNNER_USER:$RUNNER_USER"
}

create_network() {
  if docker network inspect "$MIRROR_NETWORK" >/dev/null 2>&1; then
    report_skipped "网络 $MIRROR_NETWORK"
    return 0
  fi
  docker network create --driver bridge --subnet "$MIRROR_SUBNET" "$MIRROR_NETWORK" >/dev/null
  report_done "网络 $MIRROR_NETWORK"
}

install_programs() {
  install_content "$DESTDIR$ENTRY_PATH" 0755 <"$script_dir/deploy-entry.sh"
  install_content "$DESTDIR$GUARD_DIR/runner-job-guard.sh" 0755 <"$script_dir/runner-job-guard.sh"
  if [[ -e "$CONFIG_DIR/deploy.conf" ]]; then
    report_skipped "$CONFIG_DIR/deploy.conf"
  else
    install_content "$CONFIG_DIR/deploy.conf" 0644 <"$script_dir/deploy.conf.example"
  fi
}

# runner 账号唯一的 sudo 规则。命令后面不写参数：参数由部署入口自己校验
install_sudo_rule() {
  local target="$SUDOERS_DIR/$RUNNER_USER" tag="NOPASSWD" rule candidate
  rule="$RUNNER_USER ALL=(root) $tag: $ENTRY_PATH"
  [[ -d "$SUDOERS_DIR" ]] || die "没有目录 $SUDOERS_DIR"
  # sudo 不读名字里带点的文件，核对完之前不会生效
  candidate="$SUDOERS_DIR/.$RUNNER_USER.check"
  (umask 077 && printf '%s\n' "$rule" >"$candidate")
  if ! visudo -c -f "$candidate" >/dev/null; then
    rm -f "${candidate:?}"
    die "sudo 规则没有通过 visudo 检查"
  fi
  install_content "$target" 0440 <"$candidate"
  rm -f "${candidate:?}"
}

# 照示例文件生成配置，填上几项的值。只用内建命令处理密钥，免得出现在进程参数里
render_hub_env() {
  local line
  while IFS= read -r line; do
    case "$line" in
      SESSION_SECRET=) line+="$(random_hex "$SECRET_BYTES")" ;;
      DASHBOARD_PASSWORD=) line+="$(random_hex "$INITIAL_PASSWORD_BYTES")" ;;
      PUBLIC_BASE_URL=) line+="https://$domain" ;;
      OWNER_USERNAME=) line+="$owner_username" ;;
      OWNER_EMAIL=) line+="$owner_email" ;;
    esac
    printf '%s\n' "$line"
  done <"$script_dir/env.hub.example"
}

render_gateway_env() {
  local line
  while IFS= read -r line; do
    case "$line" in
      GATEWAY_DOMAIN=*) line="GATEWAY_DOMAIN=$domain" ;;
      GATEWAY_PORT=*) line="GATEWAY_PORT=$port" ;;
      GATEWAY_ORIGIN_SECRET=) line+="$(random_hex "$SECRET_BYTES")" ;;
    esac
    printf '%s\n' "$line"
  done <"$script_dir/env.gateway.example"
}

# 用法：create_env_file <文件名> <生成内容的函数>
create_env_file() {
  local content
  if [[ -e "$HUB_DIR/$1" ]]; then
    report_skipped "$HUB_DIR/$1"
    return 0
  fi
  # 先在内存里全部生成好再写，中途出错不留下半个文件
  content="$("$2")" || die "生成 $1 出错"
  printf '%s\n' "$content" | install_content "$HUB_DIR/$1" 0600
}

run_install() {
  parse_install_options "$@"
  check_system
  # 已有配置时以它的端口为准
  if [[ -f "$HUB_DIR/.env.gateway" ]]; then port="$(config_value "$HUB_DIR/.env.gateway" GATEWAY_PORT)"; fi
  check_port "${port:-$DEFAULT_PORT}"
  check_port "$HUB_PORT"
  check_networks
  create_directories
  create_runner_account
  create_network
  install_programs
  install_sudo_rule
  create_env_file .env.hub render_hub_env
  create_env_file .env.gateway render_gateway_env
  cat <<EOF

初始化完成。接下来：
  1. 初始口令在 $HUB_DIR/.env.hub 的 DASHBOARD_PASSWORD，用户名在 OWNER_USERNAME
  2. 回源密钥在 $HUB_DIR/.env.gateway 的 GATEWAY_ORIGIN_SECRET，填到 CDN 的回源请求头 X-Origin-Auth
  3. 运行 setup-server.sh register-runner，从标准输入送入注册令牌
EOF
}

# ---------- register-runner ----------

staging=""
remove_staging() {
  if [[ -n "$staging" ]]; then rm -rf "${staging:?}"; fi
}

read_token() {
  token=""
  if [[ -t 0 ]]; then
    read -r -s -p "runner 注册令牌：" token || true
    echo
  else
    read -r token || true
  fi
  [[ "$token" =~ $TOKEN_PATTERN ]] || die "没有从标准输入读到合格的注册令牌"
}

sha256_of() {
  if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d ' ' -f 1
}

# 下载、核对、解压、装依赖都在 root 的目录里做，最后才交给 runner 账号：
# root 不能执行 runner 账号改得了的文件。没注册成功的旧目录直接换掉，同样不执行里面的任何东西。
download_runner() {
  local archive source
  staging="$(mktemp -d "$STATE_DIR/runner-install.XXXXXX")"
  archive="$staging/$RUNNER_ARCHIVE"
  source="$staging/actions-runner"
  curl --fail --silent --show-error --location --proto '=https' --retry "$DOWNLOAD_RETRIES" \
    --max-time "$DOWNLOAD_TIMEOUT_SECONDS" --output "$archive" "$RUNNER_URL" || die "下载 runner 失败"
  [[ "$(sha256_of "$archive")" == "$RUNNER_SHA256" ]] || die "runner 压缩包的校验值不符，没有解压"
  mkdir "$source"
  tar -xzf "$archive" --no-same-owner -C "$source"
  report_done "下载并核对 runner $RUNNER_VERSION"
  (cd "$source" && ./bin/installdependencies.sh) || die "安装 runner 的依赖失败"
  report_done "安装 runner 的依赖"
  chown -Rh "$RUNNER_USER:$RUNNER_USER" "$source"
  rm -rf "${RUNNER_DIR:?}"
  mv "$source" "$RUNNER_DIR"
}

# 令牌经环境变量传给 config.sh：写成参数会出现在 ps 里。先清空环境，root 的变量不带给 runner 账号
configure_runner() {
  local repository name path="$PATH"
  repository="$(config_value "$CONFIG_DIR/deploy.conf" REPOSITORY_NAME)"
  [[ "$repository" =~ $REPOSITORY_PATTERN ]] || die "deploy.conf 里的 REPOSITORY_NAME 不合格"
  name="$(uname -n)-$RUNNER_LABEL"
  (
    cd "$RUNNER_DIR"
    for variable in $(compgen -e); do unset "$variable"; done
    export PATH="$path" HOME="$RUNNER_HOME" USER="$RUNNER_USER" LOGNAME="$RUNNER_USER" LANG=C.UTF-8
    export ACTIONS_RUNNER_INPUT_TOKEN="$token"
    runuser -u "$RUNNER_USER" -- ./config.sh --unattended --url "https://github.com/$repository" \
      --name "${name:0:RUNNER_NAME_LIMIT}" --labels "$RUNNER_LABEL" --work _work --replace
  ) || die "注册 runner 失败，令牌可能已过期"
  report_done "注册 runner"
}

start_runner() {
  install_content "$UNIT_PATH" 0644 <"$script_dir/$UNIT_NAME"
  systemctl daemon-reload
  systemctl enable --now "$UNIT_NAME"
  systemctl is-active --quiet "$UNIT_NAME" || die "runner 服务没有运行，查看 journalctl -u $UNIT_NAME"
  report_done "启动 $UNIT_NAME"
}

run_register() {
  (($# == 0)) || usage
  if ! id -u "$RUNNER_USER" >/dev/null 2>&1 || [[ ! -x "$DESTDIR$ENTRY_PATH" || ! -f "$CONFIG_DIR/deploy.conf" ]]; then
    die "请先运行 setup-server.sh install"
  fi
  if [[ -e "$RUNNER_DIR/.runner" ]]; then
    report_skipped "runner 注册信息"
  else
    read_token
    trap remove_staging EXIT
    download_runner
    configure_runner
  fi
  start_runner
}

# ---------- 主流程 ----------

(($# > 0)) || usage
action="$1"
shift
case "$action" in
  install | register-runner) ;;
  *) usage ;;
esac
[[ "$(id -u)" == 0 ]] || die "要用 root 运行"
umask 022
case "$action" in
  install) run_install "$@" ;;
  register-runner) run_register "$@" ;;
esac
