#!/bin/bash
# deploy.sh --node 的替身：按同一份接口写步骤与结果文件，用几个文本文件代替容器与数据库。
#   running   正在运行的版本        database  数据库内容（迁移会改它）
#   journal/  切换途中的现场        last/     上一次成功部署之前的样子，回滚用
#   fault     「故障 步骤」，只触发一次：
#             fail    这一步失败     crash   脚本自己被杀
#             outage  脚本与更新程序一起被杀（断电）    orphan  只有更新程序被杀，脚本继续
#             silent  不写结果就退出  broken  恢复也失败
set -u
cd "$NOTE_CUE_DEPLOY_DIR" || exit 1
echo "$*" >>calls.log
env >>environment.log

write_atomic() { printf '%s\n' "$2" >"$1.tmp" && mv "$1.tmp" "$1"; }

finish() {
  write_atomic "$NOTE_CUE_RESULT_FILE" "{\"result\": \"$1\", \"error_code\": \"$2\"}"
  [[ "$1" == succeeded ]]
  exit
}

restore() {
  if [[ -f unrestorable ]]; then finish failed restore_failed; fi
  cp journal/database database
  cp journal/running running
  rm -rf journal
  finish rolled_back "$1"
}

enter() {
  local kind="" at="" code="$1_failed"
  write_atomic "$NOTE_CUE_STEP_FILE" "$1"
  if [[ -f fault ]]; then read -r kind at <fault; fi
  if [[ "$at" != "$1" ]]; then return; fi
  rm fault
  case "$kind" in
    fail)
      if [[ "$1" == download ]]; then finish failed pull_failed; fi
      restore "$code"
      ;;
    crash) kill -9 $$ ;;
    outage) kill -9 $PPID $$ ;;
    orphan)
      kill -9 $PPID
      sleep 0.3
      ;;
    silent) exit 0 ;;
    broken)
      touch unrestorable
      restore "$code"
      ;;
  esac
}

save_journal() {
  rm -rf journal.tmp
  mkdir journal.tmp
  touch running database
  cp running database journal.tmp/
  mv journal.tmp journal
}

commit_journal() {
  rm -rf last
  mv journal last
}

shift
case "$1" in
  --recover)
    if [[ -f unrecoverable ]]; then exit 1; fi
    if [[ -d journal ]]; then restore ""; fi
    if [[ "$(cat running 2>/dev/null)" == "$2" ]]; then finish succeeded ""; fi
    finish failed ""
    ;;
  --rollback)
    if [[ ! -d last ]]; then finish failed ""; fi
    save_journal
    enter start
    cp last/database database
    cp last/running running
    enter health
    rm -rf last journal
    finish succeeded ""
    ;;
esac
[[ -f "$NOTE_CUE_MANIFEST" && -f "releases/$1/compose.yaml" ]] || finish failed internal
enter download
save_journal
enter backup
echo "migrated by $1" >>database
enter migrate
mkdir -p deploy
cp "releases/$1/deploy/compose.sh" deploy/compose.sh
echo "$1" >running
enter start
enter health
commit_journal
finish succeeded ""
