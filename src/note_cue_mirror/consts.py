"""镜像站的常量与默认值。规范见 ``docs/design/hub-ops/CONTRACT.md`` 5.3 节。"""

from pathlib import Path

PROGRAM_NAME = "note-cue-mirror"

SYNC_INTERVAL_MINUTES = 30
SYNC_JITTER_MINUTES = 5
"""与 ``deploy/mirror/note-cue-mirror-sync.timer`` 相同，由测试核对。"""

DEFAULT_HISTORY_VERSIONS = 3
MAX_HISTORY_VERSIONS = 20
DEFAULT_CACHE_TTL = "24h"
DEFAULT_UPSTREAM_RELEASES_URL = "https://github.com/xiaocLoveMoney/note-cue/releases"
DEFAULT_UPSTREAM_API_URL = "https://api.github.com/repos/xiaocLoveMoney/note-cue/releases"
DEFAULT_UPSTREAM_IMAGE_PREFIX = "ghcr.io/xiaoclovemoney"
DEFAULT_PINNED_IMAGE_PREFIX = "127.0.0.1:5010/xiaoclovemoney"
PINNED_REGISTRY_HOST = "127.0.0.1"

RELEASES_DIR = Path("/opt/note-cue-mirror/releases")
STATE_DIR = Path("/var/lib/note-cue-mirror")
LOCK_PATH = Path("/run/note-cue-mirror/lock")
ALLOWED_SIGNERS_PATH = Path("/opt/note-cue-hub/current/deploy/node/allowed_signers")
GC_MARKER_NAME = "gc-requested"

RELEASES_PER_PAGE = 100
MAX_RELEASE_PAGES = 10
MAX_RELEASE_PAGE_BYTES = 8 * 1024 * 1024

IMAGE_COPY_TIMEOUT_SECONDS = 1800
IMAGE_COPY_RETRIES = 3
REGISTRY_TIMEOUT_SECONDS = 30
BYTES_PER_GB = 1024**3
MIN_FREE_DISK_GB = 5

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 64
EXIT_BUSY = 75
