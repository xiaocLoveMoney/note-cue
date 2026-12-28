"""按平台创建客户端。"""

from zoneinfo import ZoneInfo

import httpx

from note_cue.consts.study_consts import StudyPlatform
from note_cue.manager.study.chaoxing_client import ChaoxingClient
from note_cue.manager.study.types import StudyClient
from note_cue.manager.study.unipus_client import UnipusClient


def build_study_client(platform: StudyPlatform, http: httpx.AsyncClient, tz: ZoneInfo) -> StudyClient:
    """创建一次登录或同步用的客户端；学习通的返回值同时实现 ``QrLoginClient``。

    Args:
        platform: 平台。
        http: 按用户的出口代理建好的客户端；由调用方负责关闭。
        tz: 站点时区。两个平台页面上的时刻固定是北京时间，按 UTC+8 解析，不随它变，所以这里用不到。
    """
    del tz
    if platform is StudyPlatform.CHAOXING:
        return ChaoxingClient(http)
    return UnipusClient(http)
