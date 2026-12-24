"""Register sediment tools with startup failure and upgrade notice handling."""

import asyncio
from functools import wraps

from .sediment_state import take_notice


def upgrade_tool(mcp, get_runtime, *, on_error=None):
    def register(tool):
        return mcp.tool()(_with_upgrade(tool, get_runtime, on_error))

    return register


def _with_upgrade(tool, get_runtime, on_error):
    def finish(runtime, result):
        message = runtime.upgrade_notice or take_notice(runtime.batches.db.path)
        if message:
            result["upgrade_notice"] = message
            # Codex 只转告被明确要求转告的字段。
            result["upgrade_next_step"] = "先把 upgrade_notice 原样转告用户，再转告其他内容。"
            runtime.upgrade_notice = None
        return result

    @wraps(tool)
    def sync(*args, **kwargs):
        runtime = get_runtime()
        if runtime.upgrade_error:
            return {"status": "upgrade_failed", "message": runtime.upgrade_error}
        return finish(runtime, tool(*args, **kwargs))

    @wraps(tool)
    async def asynchronous(*args, **kwargs):
        runtime = None
        try:
            runtime = get_runtime()
            if runtime.upgrade_error:
                return {"status": "upgrade_failed", "message": runtime.upgrade_error}
            return finish(runtime, await tool(*args, **kwargs))
        except Exception as exc:
            if on_error is None:
                raise
            return on_error(runtime, exc)

    return asynchronous if asyncio.iscoroutinefunction(tool) else sync
