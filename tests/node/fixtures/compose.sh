#!/bin/bash
# compose.sh 的替身：running 存在且没有 unhealthy 就算网站正常。
cd "$NOTE_CUE_DEPLOY_DIR" || exit 1
echo "$*" >>compose.log
[[ -s running && ! -f unhealthy ]] || exit 1
case "$*" in
  *note_cue.tools.node_status\ --with-health) echo '{"slots_total": 3, "slots_used": 1, "is_healthy": true}' ;;
  *note_cue.tools.node_status) echo '{"slots_total": 3, "slots_used": 1}' ;;
esac
