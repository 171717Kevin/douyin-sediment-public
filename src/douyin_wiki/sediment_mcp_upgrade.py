"""Register sediment tools with startup failure and upgrade notice handling."""

import asyncio
from functools import wraps

from .sediment_state import take_notice


def upgrade_tool(mcp, get_runtime):
    def register(tool):
        return mcp.tool()(_with_upgrade(tool, get_runtime))

    return register


def _with_upgrade(tool, get_runtime):
    def finish(runtime, result):
        message = runtime.upgrade_notice or take_notice(runtime.batches.db.path)
        if message:
            result["upgrade_notice"] = message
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
        runtime = get_runtime()
        if runtime.upgrade_error:
            return {"status": "upgrade_failed", "message": runtime.upgrade_error}
        return finish(runtime, await tool(*args, **kwargs))

    return asynchronous if asyncio.iscoroutinefunction(tool) else sync
