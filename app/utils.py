"""工具：同步迭代器 -> 异步迭代器（上游大多是同步 requests）。"""
from __future__ import annotations

import asyncio
import threading
from typing import Any, AsyncIterator, Iterator

_SENTINEL = object()


async def to_async(gen: Iterator[Any], maxsize: int = 128) -> AsyncIterator[Any]:
    """在线程里跑同步生成器，按块转成异步生成器，不阻塞事件循环。"""
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue(maxsize=maxsize)

    def worker() -> None:
        try:
            for item in gen:
                asyncio.run_coroutine_threadsafe(q.put(("v", item)), loop).result()
        except BaseException as e:  # noqa: BLE001
            asyncio.run_coroutine_threadsafe(q.put(("e", e)), loop).result()
        finally:
            asyncio.run_coroutine_threadsafe(q.put(("end", None)), loop).result()

    threading.Thread(target=worker, name="sync-iter", daemon=True).start()

    while True:
        kind, value = await q.get()
        if kind == "v":
            yield value
        elif kind == "e":
            raise value
        else:
            break
