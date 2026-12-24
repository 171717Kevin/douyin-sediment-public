"""Platform-specific checklist conventions."""

from dataclasses import dataclass

from .adapters.egress import DOUYIN_EGRESS, XIAOHONGSHU_EGRESS, EgressPolicy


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


DOUYIN = Platform(
    key="douyin",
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
    egress=XIAOHONGSHU_EGRESS,
    profile_env="DOUYIN_SEDIMENT_XHS_PROFILE",
    checklist="00 收件箱/小红书待选清单.md",
    title="小红书待选清单",
    marker="xhs",
    id_pattern=r"[0-9a-f]{16,32}",
    hint="勾选想沉淀的。小红书的处理在 v0.4.1 提供，现在可以先勾选。",
)
PLATFORMS = {platform.key: platform for platform in (DOUYIN, XIAOHONGSHU)}
