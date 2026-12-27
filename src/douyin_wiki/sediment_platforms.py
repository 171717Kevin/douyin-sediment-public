"""Platform-specific checklist conventions."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from .adapters.egress import DOUYIN_EGRESS, XIAOHONGSHU_EGRESS, EgressPolicy
from .errors import CollectionPausedError


@dataclass(frozen=True)
class Platform:
    key: str
    checklist: str
    title: str
    marker: str
    id_pattern: str
    hint: str
    egress: EgressPolicy
    profile_env: str
    label: str
    sources: str
    pause_messages: Mapping[str, str] = field(hash=False)
    old_hints: tuple[str, ...] = ()


DOUYIN = Platform(
    key="douyin",
    label="抖音",
    sources="05 知识库/10-原始资料/抖音",
    pause_messages=MappingProxyType(CollectionPausedError.messages),
    egress=DOUYIN_EGRESS,
    profile_env="DOUYIN_WIKI_BROWSER_PROFILE",
    checklist="00 收件箱/抖音待选清单.md",
    title="抖音待选清单",
    marker="dy",
    id_pattern=r"[0-9]+",
    hint="勾选想沉淀的，然后回 Codex 说「处理已勾选的」",
)
XIAOHONGSHU = Platform(
    key="xiaohongshu",
    label="小红书",
    sources="05 知识库/10-原始资料/小红书",
    pause_messages=MappingProxyType({
        "login": (
            "小红书还没登录或登录已失效，处理已暂停，勾选和已完成的笔记都保留。"
            "请在终端运行小红书登录命令重新扫码，然后说「继续」。我不会自己重试。"
        ),
        "captcha": (
            "小红书要求安全验证，处理已暂停，勾选和已完成的笔记都保留。"
            "请先在手机小红书 App 里确认账号状态，过一段时间再说「继续」。我不会自己重试。"
        ),
        "rate_limit": (
            "小红书限制了访问频率，处理已暂停，勾选和已完成的笔记都保留。"
            "请先在手机小红书 App 里确认账号状态，过一段时间再说「继续」。我不会自己重试。"
        ),
        "account": (
            "现在登录的小红书账号和之前绑定的不是同一个，处理已暂停，勾选都保留。"
            "请换回原账号登录，然后说「继续」。"
        ),
        "link_expired": (
            "小红书的访问链接已过期，处理已暂停，勾选都保留。"
            "请先说「刷新小红书收藏清单」，刷新完再说「继续」。"
        ),
        "page_changed": (
            "小红书的笔记页面认不出来，可能是网页改版了，处理已暂停，勾选都保留。"
            "请把这句话发给负责开发的 AI 排查。"
        ),
        "unavailable_streak": (
            "连续两条小红书笔记打不开，为安全起见已暂停，勾选都保留。"
            "请先在手机小红书 App 里看看账号和这几条笔记，再说「继续」。"
            "前一条可能已标成「⚠️ 不可用」；如果它在 App 里还能打开，"
            "删掉清单那一行的「⚠️ 不可用 · 」就能重新处理。"
        ),
        "busy": "小红书专用浏览器正在使用，请等它结束后再说「继续」。",
        "browser": (
            "小红书专用浏览器没能正常运行，处理已暂停，勾选都保留。"
            "请过一会儿再说「继续」。我不会自己重试。"
        ),
    }),
    egress=XIAOHONGSHU_EGRESS,
    profile_env="DOUYIN_SEDIMENT_XHS_PROFILE",
    checklist="00 收件箱/小红书待选清单.md",
    title="小红书待选清单",
    marker="xhs",
    id_pattern=r"[0-9a-f]{16,32}",
    hint="勾选想沉淀的，然后回 Codex 说「处理已勾选的小红书」",
    old_hints=("勾选想沉淀的。小红书的处理在 v0.4.1 提供，现在可以先勾选。",),
)
PLATFORMS = {platform.key: platform for platform in (DOUYIN, XIAOHONGSHU)}
