"""学习通的合成页面：结构按公开资料拼出，课程、作业与 id 全部虚构。"""

from typing import Any

LOGIN_PAGE = '<html><head><title>用户登录</title></head><body><button id="loginBtn">登录</button></body></html>'
EMPTY_WORK_PAGE = '<html><body><ul class="nav"></ul><script>var haveMore = "0";</script></body></html>'
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def qr_page(uuid: str, enc: str) -> str:
    """实测页面里等号两侧有空格，属性先后也不固定。"""
    return (
        f'<html><body><input type = "hidden" value="{uuid}" id = "uuid"/>'
        f'<input type = "hidden" value="{enc}" id = "enc"/></body></html>'
    )


def courses(*rows: tuple[int, int, str]) -> dict[str, Any]:
    """``(courseId, clazzId, 课程名)``。"""
    channels = [
        {"key": clazz, "content": {"id": clazz, "cpi": 9001, "course": {"data": [{"id": course, "name": name}]}}}
        for course, clazz, name in rows
    ]
    return {"result": 1, "channelList": channels}


def detail_url(task: int, course: int = 101, clazz: int = 201, enc: str = "sig") -> str:
    return (
        "https://mooc1-api.chaoxing.com/mooc-ans/android/mtaskmsgspecial"
        f"?taskrefId={task}&msgId=0&courseId={course}&userId=1&clazzId={clazz}&type=work&enc_task={enc}"
    )


def work_item(url: str, title: str, status: str, course: str = "《高等数学》", remaining: str = "") -> str:
    left = f"剩余时间{remaining}" if remaining else ""
    label = f"作业名称{title}作业状态{status}所属课程{course}{left}"
    return (
        f'<li onclick="goTask(this);" data="{url.replace("&", "&amp;")}">'
        f'<div role="option" aria-label="{label}"><p>{title}</p><span>{status}</span></div></li>'
    )


def work_page(*items: str, more: str = "0") -> str:
    return f'<html><body><ul class="nav">{"".join(items)}</ul><script>var haveMore = "{more}";</script></body></html>'


def detail_page(times: str) -> str:
    return f"<html><head><title>作业</title></head><body><h1>作业</h1><p>{times}</p></body></html>"
