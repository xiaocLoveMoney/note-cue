#!/usr/bin/env bash
# note-cue 节点安装脚本：在你自己的服务器上装好更新程序，再由它安装网站。
#
# 用法：sudo bash note-cue-install.sh https://<管理后台> [--release-base-url <网址>] [--image-prefix <前缀>]
#            [--adopt <旧目录> [--check | --rehearse] [--domain <域名>] [--owner-username <名>] [--owner-email <邮箱>]]
# 完整命令由管理后台的网页给出；安装码在提示时粘贴，不要写进命令。说明见 docs/node.md。
# --adopt 把这台服务器上原来的部署接管过来，说明见 docs/adopt.md；--check 只检查，--rehearse 用数据副本演练。
# 可以重复运行：已经做完的部分会跳过，已有的 .env 不会被覆盖。
#
# 国内下载 Docker 很慢时，可以换成镜像站：
#   sudo NOTE_CUE_DOCKER_APT_URL=https://mirrors.aliyun.com/docker-ce/linux bash note-cue-install.sh https://<管理后台>
#
# 这个文件由 tools/build_release.py 从 deploy/node/install.template.sh 生成，版本、发布页地址与验签公钥都内嵌在里面。
# 全部代码在函数里、最后一行才调用：下载不完整时什么都不会执行。
set -euo pipefail

readonly VERSION="@@VERSION@@"
readonly SEQUENCE="@@SEQUENCE@@"
readonly DEFAULT_RELEASE_BASE_URL="@@RELEASE_BASE_URL@@"
readonly DEFAULT_IMAGE_PREFIX="@@IMAGE_PREFIX@@"

readonly DEPLOY_DIR="/opt/note-cue"
readonly CONFIG_DIR="/etc/note-cue-node"
readonly STATE_DIR="/var/lib/note-cue-node"
readonly LOG_DIR="/var/log/note-cue-node"
readonly PROGRAM="/usr/local/sbin/note-cue-node"
readonly UNIT_DIR="/etc/systemd/system"
readonly OS_RELEASE_FILE="/etc/os-release"
readonly MEMINFO_FILE="/proc/meminfo"
readonly TCP_FILES=(/proc/net/tcp /proc/net/tcp6)
readonly SYSTEMD_MARK="/run/systemd/system"
readonly INSTALL_LOG="$LOG_DIR/install.log"

readonly STEP_COUNT=7
readonly APP_UID=1000
# 估计值，见 docs/node.md「需要什么样的服务器」
readonly MIN_FREE_DISK_KB=$((10 * 1024 * 1024))
readonly MIN_MEMORY_KB=1757812
readonly MIN_DOCKER_VERSION="25.0"
# compose 文件里的 !override 从这一版开始支持
readonly MIN_COMPOSE_VERSION="2.24.4"
readonly DEFAULT_DOCKER_APT_URL="https://download.docker.com/linux"
# Docker 官方软件源公钥的校验值，Ubuntu 与 Debian 用同一份；从镜像站安装时靠它确认软件包来自 Docker
readonly DOCKER_KEY_SHA256="1500c1f56fa9e26b9b8f42452a553675796ade0807cdce11975eb98170b3a570"
readonly DOCKER_KEY_FILE="/etc/apt/keyrings/docker.asc"
readonly DOCKER_SOURCE_FILE="/etc/apt/sources.list.d/docker.sources"
readonly APT_LOCK_TIMEOUT_SECONDS=300

readonly SIGNER_IDENTITY="note-cue-release"
readonly SIGNATURE_NAMESPACE="release@note-cue"
readonly MAX_MANIFEST_BYTES=65536
readonly MAX_SIGNATURE_BYTES=4096
readonly MAX_BUNDLE_BYTES=$((8 * 1024 * 1024))
readonly DOWNLOAD_TIMEOUT_SECONDS=300
readonly MAX_REDIRECTS=3
readonly URL_PATTERN='^https://[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?(/[A-Za-z0-9._/-]*)?$'
# 与 note_cue_release 的 is_image_prefix 相同，由测试核对
readonly IMAGE_PREFIX_PATTERN='^[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{1,5})?(/[a-z0-9]([a-z0-9._-]*[a-z0-9])?)*$'
readonly MAX_IMAGE_PREFIX_LENGTH=255
readonly INSTALL_CODE_PATTERN='^[A-Za-z0-9_-]{43}$'
readonly MAX_ANSWER_ATTEMPTS=5
readonly EXIT_USAGE=64
readonly CA_FILE="/etc/ssl/certs/ca-certificates.crt"

release_base_url="$DEFAULT_RELEASE_BASE_URL"
image_prefix="$DEFAULT_IMAGE_PREFIX"
# 接管旧部署时才有值；adopt_mode 为空表示正式接管
adopt_dir=""
adopt_mode=""
owner_options=()
work_dir=""
step_number=0
has_reported_failure=false

# 核对签名用的公钥。它随脚本从发布页下载，不经过管理后台
write_allowed_signers() {
  cat <<'SIGNERS'
@@ALLOWED_SIGNERS@@
SIGNERS
}

# ---------- 输出 ----------

begin_step() {
  step_number="$1"
  echo
  echo "第 $1 步，共 $STEP_COUNT 步：$2"
}

finish_step() { echo "完成${1:+：$1}"; }

# 用法：fail <原因> <下一步>
fail() {
  has_reported_failure=true
  echo "失败：${1}。下一步：$2" >&2
  exit 1
}

on_exit() {
  local status=$?
  trap - EXIT
  if [[ -n "$work_dir" ]]; then rm -rf "$work_dir"; fi
  if ((status != 0)) && [[ "$has_reported_failure" == false ]]; then
    echo "失败：第 $step_number 步意外中断。下一步：再运行一次同样的命令；仍不行就把上面几行和 $INSTALL_LOG 发给管理员" >&2
  fi
  exit "$status"
}

usage() {
  echo "用法：sudo bash note-cue-install.sh https://<管理后台>；请从网页复制完整的命令${1:+（${1}）}" >&2
  exit "$EXIT_USAGE"
}

# 运行一条输出很多的命令，输出写进日志；标准输入留给后面的提问
run_logged() { "$@" >>"$INSTALL_LOG" 2>&1 </dev/null; }

# ---------- 第 1 步：检查服务器 ----------

os_value() { sed -n "s/^$1=//p" "$OS_RELEASE_FILE" | head -n 1 | tr -d "\"'"; }

check_system() {
  local name
  name="$(os_value ID) $(os_value VERSION_ID)"
  case "$name" in
    "ubuntu 22.04" | "ubuntu 24.04" | "debian 12" | "debian 13") ;;
    "ubuntu 26.04")
      # Docker 官方软件源对它的支持没有核对过，不替用户安装
      command -v docker >/dev/null \
        || fail "Ubuntu 26.04 上要先自己装好 Docker" "按 Docker 官方文档装好 Docker，再运行一次同样的命令"
      ;;
    *) fail "不支持这个系统（${name}）" "换一台装 Ubuntu 22.04、24.04、26.04 或 Debian 12、13 的服务器" ;;
  esac
  case "$(uname -m)" in
    x86_64 | aarch64) ;;
    *) fail "不支持这种 CPU（$(uname -m)）" "换一台 amd64 或 arm64 的服务器" ;;
  esac
  [[ -d "$SYSTEMD_MARK" ]] || fail "系统没有用 systemd 启动" "换一台普通的云服务器，不要在容器里安装"
}

check_memory() {
  local total
  total="$(awk '/^MemTotal:/ { print $2 }' "$MEMINFO_FILE")"
  ((total >= MIN_MEMORY_KB)) || fail "内存只有 $((total / 1024)) MB" "换一台内存至少 2 GB 的服务器"
}

# 目录（可能还没建）所在磁盘的剩余 KB
free_disk_kb() {
  local path="$1"
  while [[ ! -d "$path" ]]; do path="$(dirname "$path")"; done
  df -Pk "$path" | awk 'NR == 2 { print $4 }'
}

check_disk() {
  local path
  for path in "$DEPLOY_DIR" /var/lib/docker; do
    if (($(free_disk_kb "$path") < MIN_FREE_DISK_KB)); then
      fail "硬盘剩余空间不够" "清理出至少 $((MIN_FREE_DISK_KB / 1024 / 1024)) GB，再运行一次同样的命令"
    fi
  done
}

# 有没有程序在监听这个 TCP 端口。直接读内核的表，不依赖 ss
is_port_used() {
  local port file
  port="$(printf ':%04X' "$1")"
  for file in "${TCP_FILES[@]}"; do
    if [[ -r "$file" ]] && awk -v port="$port" \
      '$4 == "0A" && substr($2, length($2) - 4) == port { found = 1 } END { exit !found }' "$file"; then
      return 0
    fi
  done
  return 1
}

is_own_site_running() {
  command -v docker >/dev/null || return 1
  [[ -n "$(docker ps --quiet --filter label=com.docker.compose.project=note-cue \
    --filter label=com.docker.compose.service=caddy 2>/dev/null)" ]]
}

# 前面是本机已有的反向代理，80 与 443 本来就由它占着
is_behind_external_proxy() {
  [[ -f "$DEPLOY_DIR/.env" ]] && grep -q '^DEPLOY_EXTERNAL_PROXY=true$' "$DEPLOY_DIR/.env"
}

check_ports() {
  local port
  if is_own_site_running || is_behind_external_proxy; then return 0; fi
  for port in 80 443; do
    if is_port_used "$port"; then
      fail "$port 端口已经被别的程序占用" "停掉占用它的程序（用 sudo ss -ltnp 查看），或换一台空的服务器"
    fi
  done
}

# 已经装过更新的版本时，这个旧脚本不能把更新程序换旧
check_not_older() {
  local highest
  if [[ ! -f "$STATE_DIR/state.json" ]]; then return 0; fi
  highest="$(python3 -I -c 'import json, sys
value = json.load(open(sys.argv[1], encoding="utf-8")).get("highest_sequence")
print(value if isinstance(value, int) else 0)' "$STATE_DIR/state.json")" \
    || fail "$STATE_DIR/state.json 读不懂" "把这句话发给管理员"
  if ((highest > SEQUENCE)); then
    fail "这台服务器装过更新的版本，不能用旧的安装命令" "运行 sudo note-cue-node setup；要重新登记就回网页生成新的命令"
  fi
}

# ---------- 接管旧部署 ----------

# 上次接管走到了哪一步；没有接管过时输出空串
adoption_stage() {
  if [[ ! -f "$STATE_DIR/adopt.json" ]]; then return 0; fi
  python3 -I -c 'import json, sys
print(json.load(open(sys.argv[1], encoding="utf-8"))["stage"])' "$STATE_DIR/adopt.json"
}

# 直接装的话会另建一个空的网站，旧数据留在原处
refuse_other_deployment() {
  local directory
  command -v docker >/dev/null || return 0
  directory="$(docker ps --all --filter label=com.docker.compose.project=note-cue \
    --format '{{.Label "com.docker.compose.project.working_dir"}}' 2>/dev/null \
    | awk -v own="$DEPLOY_DIR" 'NF && $0 != own && !found { print; found = 1 }')" || return 0
  if [[ -z "$directory" ]]; then return 0; fi
  fail "这台服务器上已经有一份 note-cue，在 $directory" \
    "要接管它，在同样的命令末尾加上 --adopt ${directory}；先再加上 --check 运行一次，只检查，不改动"
}

# 做到一半的接管要靠旧目录与部署目录的现状恢复，这时不能新建任何东西
refuse_unfinished_adoption() {
  local stage
  stage="$(adoption_stage)" || fail "$STATE_DIR/adopt.json 读不懂" "把这句话发给管理员"
  case "$stage" in
    "" | done | undone) ;;
    *) fail "上次接管旧部署没有做完" "先恢复旧部署：sudo note-cue-node adopt --undo" ;;
  esac
}

# 用法：finish_adoption <退出码>；原因由 note-cue-node 说明，这里不再重复
finish_adoption() {
  has_reported_failure=true
  exit "$1"
}

# 用法：run_adopt [选项…]；返回 note-cue-node 的退出码
run_adopt() {
  "$PROGRAM" adopt "$@" --from "$adopt_dir" --version "$VERSION" --sequence "$SEQUENCE" \
    ${owner_options[@]+"${owner_options[@]}"}
}

# 只检查或演练：还没登记，所以带上地址
run_adopt_trial() {
  run_adopt "$1" --release-base-url "$release_base_url" --image-prefix "$image_prefix" --hub-url "$hub_url"
}

# 上次接管已经开始过：不再下载与安装，由已经装好的更新程序按现场处理
continue_adoption() {
  local stage status=0
  stage="$(adoption_stage)" || fail "$STATE_DIR/adopt.json 读不懂" "把这句话发给管理员"
  if [[ -z "$stage" || "$stage" == undone ]]; then
    [[ ! -e "$DEPLOY_DIR" && ! -L "$DEPLOY_DIR" ]] || fail "$DEPLOY_DIR 已经存在，不能接管" "把这句话发给管理员"
    return 0
  fi
  if [[ -n "$adopt_mode" ]]; then
    run_adopt_trial "--$adopt_mode" || status=$?
  else
    run_adopt || status=$?
  fi
  finish_adoption "$status"
}

# 生产服务器上还有别的服务：不安装、不升级、不启动任何东西，缺什么只说明
check_adopt_tools() {
  local name version
  for name in curl python3 ssh-keygen docker; do
    command -v "$name" >/dev/null || fail "缺少 $name" "自己装好它，再运行一次同样的命令"
  done
  [[ -f "$CA_FILE" ]] || fail "缺少系统的根证书" "自己装好 ca-certificates，再运行一次同样的命令"
  check_docker_versions
}

# 接管的登记：先检查，通过了才读安装码，免得白白用掉
register_for_adoption() {
  local status=0
  if [[ -f "$CONFIG_DIR/config.json" ]]; then
    echo "已经登记过，跳过"
    return 0
  fi
  run_adopt_trial --check || status=$?
  if ((status != 0)); then finish_adoption "$status"; fi
  register_node
}

# ---------- 第 2 步：安装需要的软件 ----------

apt_get() {
  run_logged env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a \
    apt-get -o "DPkg::Lock::Timeout=$APT_LOCK_TIMEOUT_SECONDS" "$@"
}

# 用法：install_packages <软件包…>；不允许为了安装而卸掉已有的软件
install_packages() {
  apt_get install --yes --no-install-recommends --no-remove "$@" \
    || fail "没能装上 $*" "检查网络后再运行一次同样的命令；原因在 $INSTALL_LOG"
}

update_package_list() {
  apt_get update || fail "没能更新软件列表" "检查网络和系统的软件源后，再运行一次同样的命令；原因在 $INSTALL_LOG"
}

install_tools() {
  local missing=()
  command -v curl >/dev/null || missing+=(curl)
  command -v python3 >/dev/null || missing+=(python3)
  command -v ssh-keygen >/dev/null || missing+=(openssh-client)
  [[ -f "$CA_FILE" ]] || missing+=(ca-certificates)
  if ((${#missing[@]} == 0)); then return 0; fi
  echo "正在安装 ${missing[*]}……"
  update_package_list
  install_packages "${missing[@]}"
}

# 步骤来自 Docker 官方文档「Install using the apt repository」
install_docker() {
  local base_url codename key_file
  base_url="${NOTE_CUE_DOCKER_APT_URL:-$DEFAULT_DOCKER_APT_URL}"
  [[ "$base_url" =~ $URL_PATTERN ]] || fail "NOTE_CUE_DOCKER_APT_URL 不是 https 网址" "改正后再运行一次"
  base_url="${base_url%/}/$(os_value ID)"
  codename="$(os_value VERSION_CODENAME)"
  echo "正在安装 Docker，通常要几分钟……"
  key_file="$work_dir/docker.asc"
  download "$base_url/gpg" "$key_file" "$MAX_MANIFEST_BYTES" \
    || fail "没能从 $base_url 下载 Docker" "检查网络后再试；国内服务器可以换镜像站，见脚本开头的说明"
  [[ "$(sha256sum "$key_file" | cut -d ' ' -f 1)" == "$DOCKER_KEY_SHA256" ]] \
    || fail "$base_url 给出的公钥不是 Docker 官方的，已经停止安装" "换回官方地址再试；仍然这样就按 Docker 官方文档装好 Docker，再运行一次同样的命令"
  install -m 0755 -d "$(dirname "$DOCKER_KEY_FILE")"
  install -m 0644 "$key_file" "$DOCKER_KEY_FILE"
  cat >"$DOCKER_SOURCE_FILE" <<SOURCE
Types: deb
URIs: $base_url
Suites: $codename
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: $DOCKER_KEY_FILE
SOURCE
  update_package_list
  install_packages docker-ce docker-ce-cli containerd.io docker-compose-plugin
}

# 用法：is_version_at_least <现有版本> <最低版本>
is_version_at_least() {
  [[ -n "$1" && "$(printf '%s\n' "$2" "$1" | sort -V | head -n 1)" == "$2" ]]
}

compose_version() { docker compose version --short 2>/dev/null | sed 's/^v//' || true; }

install_compose_plugin() {
  update_package_list
  # 前一个来自 Docker 官方源，后一个来自 Ubuntu 与 Debian 自己的源
  apt_get install --yes --no-install-recommends --no-remove docker-compose-plugin \
    || apt_get install --yes --no-install-recommends --no-remove docker-compose-v2 \
    || fail "Docker 缺少 compose 插件，而且没能自动装上" "按 Docker 官方文档装好 compose 插件，再运行一次同样的命令"
}

check_docker() {
  if [[ -z "$(compose_version)" ]]; then install_compose_plugin; fi
  run_logged systemctl enable --now docker || fail "Docker 没能启动" "运行 sudo systemctl status docker 查看原因"
  check_docker_versions
}

check_docker_versions() {
  local version
  version="$(docker version --format '{{.Server.Version}}' 2>/dev/null || true)"
  is_version_at_least "$version" "$MIN_DOCKER_VERSION" \
    || fail "Docker 没有运行或版本太旧（${version:-未知}），至少要 $MIN_DOCKER_VERSION" "按 Docker 官方文档升级后，再运行一次同样的命令"
  version="$(compose_version)"
  is_version_at_least "$version" "$MIN_COMPOSE_VERSION" \
    || fail "Docker Compose 版本太旧（${version:-未知}），至少要 $MIN_COMPOSE_VERSION" "按 Docker 官方文档升级后，再运行一次同样的命令"
}

# ---------- 第 3 步：下载并核对 ----------

# 用法：download <网址> <保存到> <最多多少字节>；只走 HTTPS
download() {
  curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
    --max-redirs "$MAX_REDIRECTS" --max-filesize "$3" --max-time "$DOWNLOAD_TIMEOUT_SECONDS" \
    --retry 3 --retry-all-errors --output "$2" "$1" </dev/null 2>>"$INSTALL_LOG" || return 1
  # 服务器没有事先报出大小时，旧版本的 curl 不检查上限
  (($(stat -c %s "$2") <= $3))
}

download_release_file() {
  download "$release_base_url/download/$VERSION/$1" "$work_dir/$1" "$2" \
    || fail "没能下载 $1" "多半是网络不稳定，再运行一次同样的命令"
}

# 先核对签名，通过后才读清单；再按清单核对发布包并解开
verify_release() {
  write_allowed_signers >"$work_dir/allowed_signers"
  ssh-keygen -Y verify -f "$work_dir/allowed_signers" -I "$SIGNER_IDENTITY" -n "$SIGNATURE_NAMESPACE" \
    -s "$work_dir/manifest.json.sig" <"$work_dir/manifest.json" >>"$INSTALL_LOG" 2>&1 \
    || fail "收到的文件核对不通过，已经停止安装" "联系管理员，不要继续"
  python3 -I - "$work_dir" "$VERSION" "$SEQUENCE" >>"$INSTALL_LOG" 2>&1 <<'PYTHON' \
    || fail "收到的文件核对不通过，已经停止安装" "联系管理员，不要继续"
"""核对清单的版本与发布包的校验值，再解开发布包。只接受普通文件与目录。"""
import hashlib
import json
import sys
import tarfile
from pathlib import Path, PurePosixPath

MAX_UNPACKED_BYTES = 64 * 1024 * 1024
MAX_MEMBERS = 500
EXECUTABLE_BITS = 0o111

work, version, sequence = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
manifest = json.loads((work / "manifest.json").read_bytes())
if (manifest["version"], manifest["sequence"]) != (version, sequence):
    sys.exit("清单的版本与安装脚本不一致")
expected = manifest["files"]["bundle.tar.gz"]
content = (work / "bundle.tar.gz").read_bytes()
if len(content) != expected["size"] or hashlib.sha256(content).hexdigest() != expected["sha256"]:
    sys.exit("发布包的校验值不对")
target = work / "bundle"
target.mkdir()
total = 0
with tarfile.open(work / "bundle.tar.gz", "r:gz") as archive:
    for count, member in enumerate(archive, start=1):
        name = PurePosixPath(member.name)
        total += member.size
        is_plain = member.isreg() or member.isdir()
        if not is_plain or name.is_absolute() or ".." in name.parts:
            sys.exit("发布包里有不允许的内容")
        if count > MAX_MEMBERS or total > MAX_UNPACKED_BYTES:
            sys.exit("发布包太大")
        path = target / name
        if member.isdir():
            path.mkdir(parents=True, exist_ok=True)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(archive.extractfile(member).read())
        path.chmod(0o755 if member.mode & EXECUTABLE_BITS else 0o644)
PYTHON
}

# 用法：install_file <权限> <来源> <目标>；先写临时文件再改名，中途断开不会留下半个文件
install_file() {
  install -m "$1" "$2" "$3.new"
  mv -f "$3.new" "$3"
}

install_program() {
  local unit bundle="$work_dir/bundle"
  # 经 python3 运行：有的服务器不允许执行 /tmp 里的文件
  run_logged python3 -I "$bundle/note-cue-node" --self-test \
    || fail "更新程序在这台服务器上运行不了" "把 $INSTALL_LOG 发给管理员"
  install -m 0755 -d "$(dirname "$PROGRAM")"
  install_file 0644 "$work_dir/allowed_signers" "$CONFIG_DIR/allowed_signers"
  install_file 0755 "$bundle/note-cue-node" "$PROGRAM"
  for unit in note-cue-node.{service,timer,path} note-cue-slot-watchdog.{service,timer}; do
    install_file 0644 "$bundle/deploy/node/$unit" "$UNIT_DIR/$unit"
  done
  run_logged systemctl daemon-reload || fail "systemd 没有接受新的设置" "把 $INSTALL_LOG 发给管理员"
}

# ---------- 第 4 步：基本设置 ----------

# 读一行回答；没有可读的输入时直接失败，不空转
read_answer() {
  answer=""
  read -r -p "$1" answer || [[ -n "$answer" ]] \
    || fail "没有读到回答" "在服务器的终端里直接运行这条命令"
  answer="${answer//[[:space:]]/}"
}

random_hex() { python3 -I -c 'import secrets; print(secrets.token_hex(32))'; }

choose_database() {
  local attempt
  echo "用哪种数据库？"
  echo "  1  轻量：5 个人以内、内存 2 GB 选这个"
  echo "  2  重型：人多、内存 4 GB 以上选这个"
  for ((attempt = 1; attempt <= MAX_ANSWER_ATTEMPTS; attempt++)); do
    read_answer "输入 1 或 2，直接回车选 1："
    case "$answer" in
      "" | 1) database=sqlite && return 0 ;;
      2) database=postgres && return 0 ;;
      *) echo "只能输入 1 或 2" ;;
    esac
  done
  fail "没有选好数据库" "再运行一次同样的命令"
}

# 密钥只经过 shell 变量与这个文件，不出现在任何命令的参数里
write_env_file() {
  local temporary="$DEPLOY_DIR/.env.new" session_secret database_password
  # 单独赋值：写在 echo 里的话，生成失败会悄悄留下空的密钥
  session_secret="$(random_hex)"
  database_password="$(random_hex)"
  (
    umask 077
    {
      echo "# 由安装脚本生成。改动后运行 sudo bash $DEPLOY_DIR/deploy/compose.sh up -d --no-build 生效。"
      echo "# SESSION_SECRET 用来加密你保存的各种口令：丢了就解不开，备份时要一起备份，不要更换。"
      echo "APP_ENV=prod"
      echo "NODE_MODE=true"
      echo "SESSION_SECRET=$session_secret"
      echo "WEB_HTTPS_ONLY=true"
      echo "SLOT_MANIFEST_PATH=data/llbot-slots/slots.json"
      if [[ "$database" == postgres ]]; then
        echo "DEPLOY_PG=true"
        echo "POSTGRES_PASSWORD=$database_password"
        echo "DATABASE_URL=postgresql+asyncpg://note_cue:$database_password@postgres:5432/note_cue"
      fi
      echo "# 以下由 note-cue-node 填写"
      echo "DEPLOY_PUBLIC=true"
      echo "NOTE_CUE_DOMAIN="
      echo "PUBLIC_BASE_URL="
      echo "SETUP_CODE_HASH="
    } >"$temporary"
  )
  mv -f "$temporary" "$DEPLOY_DIR/.env"
}

create_state_directories() {
  install -m 0755 -d "$CONFIG_DIR" "$STATE_DIR" "$STATE_DIR/public"
  # 前台容器以 uid 1000 运行
  install -m 0700 -o "$APP_UID" -g "$APP_UID" -d "$STATE_DIR/requests"
}

create_deploy_directories() {
  install -m 0755 -d "$DEPLOY_DIR" "$DEPLOY_DIR/deploy" "$DEPLOY_DIR/releases" "$DEPLOY_DIR/config"
  if [[ ! -d "$DEPLOY_DIR/data" ]]; then
    install -m 0755 -o "$APP_UID" -g "$APP_UID" -d "$DEPLOY_DIR/data"
  fi
}

create_slots() {
  if [[ -f "$DEPLOY_DIR/deploy/compose.slots.yaml" && -f "$DEPLOY_DIR/data/llbot-slots/slots.json" ]]; then return 0; fi
  (cd "$DEPLOY_DIR" && run_logged python3 -I "$work_dir/bundle/deploy/gen_slots.py" --node) \
    || fail "没能生成 QQ 槽位的设置" "把 $INSTALL_LOG 发给管理员"
  chown -R "$APP_UID:$APP_UID" "$DEPLOY_DIR/data/llbot-slots" "$DEPLOY_DIR/data/proxy-slots"
}

# ---------- 第 5 步：登记 ----------

register_node() {
  local attempt
  for ((attempt = 1; attempt <= MAX_ANSWER_ATTEMPTS; attempt++)); do
    read_answer "请粘贴网页上的安装码，然后按回车："
    if [[ "$answer" =~ $INSTALL_CODE_PATTERN ]]; then break; fi
    echo "安装码格式不对，请回网页点「复制」再粘贴"
    answer=""
  done
  [[ -n "$answer" ]] || fail "没有收到安装码" "回网页复制安装码，再运行一次同样的命令"
  # printf 是 bash 内置命令，安装码不会出现在进程列表里
  printf '%s\n' "$answer" | "$PROGRAM" enroll "$hub_url" --release-base-url "$release_base_url" \
    --image-prefix "$image_prefix" \
    || fail "登记没有成功" "回网页重新生成安装码，再运行一次同样的命令"
}

enable_units() {
  run_logged systemctl enable --now note-cue-node.timer note-cue-node.path \
    || fail "没能打开定时检查" "运行 sudo systemctl status note-cue-node.timer 查看原因"
  # 网站装好之前它什么都不做
  run_logged systemctl enable --now note-cue-slot-watchdog.timer \
    || fail "没能打开 QQ 的断网检查" "运行 sudo systemctl status note-cue-slot-watchdog.timer 查看原因"
}

# ---------- 主流程 ----------

# 用法：set_adopt_mode <check|rehearse>
set_adopt_mode() {
  [[ -z "$adopt_mode" ]] || usage "--check 与 --rehearse 只能选一个"
  adopt_mode="$1"
}

parse_arguments() {
  if (($# == 0)) || [[ ! "$1" =~ $URL_PATTERN ]]; then usage; fi
  hub_url="${1%/}"
  shift
  while (($# > 0)); do
    case "$1" in
      --check | --rehearse)
        set_adopt_mode "${1#--}"
        shift
        continue
        ;;
      --release-base-url | --image-prefix | --adopt | --domain | --owner-username | --owner-email) ;;
      *) usage "不认识的参数" ;;
    esac
    if (($# < 2)) || [[ -z "$2" ]]; then usage "$1 后面缺少取值"; fi
    case "$1" in
      --release-base-url) release_base_url="${2%/}" ;;
      --image-prefix) image_prefix="$2" ;;
      --adopt) adopt_dir="$2" ;;
      *) owner_options+=("$1" "$2") ;;
    esac
    shift 2
  done
  [[ "$release_base_url" =~ $URL_PATTERN ]] || usage "--release-base-url 要是 https 网址"
  if [[ ! "$image_prefix" =~ $IMAGE_PREFIX_PATTERN ]] || ((${#image_prefix} > MAX_IMAGE_PREFIX_LENGTH)); then
    usage "--image-prefix 的格式不对"
  fi
  if [[ -n "$adopt_dir" ]]; then
    [[ "$adopt_dir" == /?* ]] || usage "--adopt 要写绝对路径"
  elif [[ -n "$adopt_mode" ]] || ((${#owner_options[@]} > 0)); then
    usage "缺少 --adopt <旧目录>"
  fi
}

prepare_environment() {
  [[ "$(id -u)" == 0 ]] || fail "权限不够" "在命令前面加上 sudo 再运行"
  # 不沿用调用者的设置：PATH 里可能有别人能写的目录，umask 太严时容器读不到文件
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
  umask 022
}

prepare_log() {
  install -m 0700 -d "$LOG_DIR"
  work_dir="$(mktemp -d)"
}

download_release() {
  create_state_directories
  download_release_file manifest.json "$MAX_MANIFEST_BYTES"
  download_release_file manifest.json.sig "$MAX_SIGNATURE_BYTES"
  download_release_file bundle.tar.gz "$MAX_BUNDLE_BYTES"
  verify_release
  install_program
}

run_adoption() {
  local status=0
  begin_step 1 "检查服务器"
  prepare_environment
  continue_adoption
  prepare_log
  check_system
  check_memory
  finish_step

  begin_step 2 "检查需要的软件"
  check_adopt_tools
  check_not_older
  finish_step

  begin_step 3 "下载并核对 note-cue $VERSION"
  download_release
  finish_step
  if [[ -n "$adopt_mode" ]]; then
    run_adopt_trial "--$adopt_mode" || status=$?
    finish_adoption "$status"
  fi

  begin_step 4 "基本设置"
  finish_step "沿用旧部署的设置"

  begin_step 5 "向管理后台登记"
  # 定时器由 note-cue-node 在接管成功之后打开
  register_for_adoption
  finish_step

  begin_step 6 "接管旧部署"
  run_adopt || status=$?
  finish_adoption "$status"
}

run_installation() {
  begin_step 1 "检查服务器"
  prepare_environment
  refuse_unfinished_adoption
  refuse_other_deployment
  prepare_log
  check_system
  check_memory
  # 已经登记过说明之前检查过，镜像与数据占掉的空间不能算作不够
  if [[ ! -f "$CONFIG_DIR/config.json" ]]; then check_disk; fi
  check_ports
  finish_step

  begin_step 2 "安装需要的软件"
  install_tools
  check_not_older
  if ! command -v docker >/dev/null; then install_docker; fi
  check_docker
  # Docker 刚才可能没有运行，现在才查得到
  refuse_other_deployment
  finish_step

  begin_step 3 "下载并核对 note-cue $VERSION"
  create_deploy_directories
  download_release
  finish_step

  begin_step 4 "基本设置"
  if [[ -f "$DEPLOY_DIR/.env" ]]; then
    echo "已有设置，保持不变"
  else
    choose_database
    write_env_file
  fi
  create_slots
  finish_step

  begin_step 5 "向管理后台登记"
  if [[ -f "$CONFIG_DIR/config.json" ]]; then
    echo "已经登记过，跳过（要重新登记，运行 sudo note-cue-node enroll ${hub_url}）"
  else
    register_node
  fi
  enable_units
  finish_step

  begin_step 6 "填写域名并安装网站"
  "$PROGRAM" setup --version "$VERSION" --sequence "$SEQUENCE" \
    || fail "网站还没有装好，原因见上" "按上面的提示处理后，运行 sudo note-cue-node setup"
  finish_step

  begin_step 7 "创建你的账号"
  finish_step "用浏览器打开上面的网址，填开通码，设置你自己的用户名和密码；以前创建过的直接登录"
}

main() {
  parse_arguments "$@"
  trap on_exit EXIT
  if [[ -n "$adopt_dir" ]]; then
    run_adoption
  else
    run_installation
  fi
}

main "$@"
