import asyncio
from collections.abc import Coroutine
from typing import Any


async def before_cleanup[T](operation: Coroutine[Any, Any, T]) -> T:
    """Do not close a resource under a thread still using it on cancellation."""
    task = asyncio.create_task(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise
