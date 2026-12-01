"""系统级中断：RESET_SYSTEM 让所有正在阻塞等待设备的调用立刻退出。

重置的优先级高于任何项目任务，而且不能指望每个项目都把自己的停止标志传对，
所以中断做在所有项目共用的底层：机器人 action / service 等待、导航轮询、
通用 HTTP、PLC 等待、流程引擎的节点间检查。项目代码不需要任何配合。

机制是一个全局代次：

- 阻塞调用开始时用 ``token()`` 记下当前代次；
- 重置时 ``trigger()`` 把代次加一，所有记着旧代次的 token 立即变成「已中断」；
- 之后新开始的调用拿到新代次，不受上一次重置影响。

因此没有「清除中断」这一步，也就不存在重置后忘了清标志、系统再也起不来的问题。

``busy()`` 登记正在阻塞的调用，重置方用 ``wait_idle()`` 给它们留出发 cancel、
退出的时间；等不完也照样往下重置，只记下哪些没退出。
"""

from __future__ import annotations

import itertools
import threading
import time
from contextlib import contextmanager
from typing import Dict, Iterator, List, Optional

_cond = threading.Condition()
_generation = 0
_reason = ""
_active: Dict[int, str] = {}
_ids = itertools.count(1)

# 合并等待时检查系统中断的间隔：项目自己的 stop_event 和系统中断不是同一个
# 原语，没法同时阻塞在两者上，只能分片轮询。
_SLICE = 0.05


class SystemInterrupted(Exception):
    """阻塞调用因系统重置被打断。"""


class Token:
    """记住创建时的代次，之后发生过系统重置即为已置位。

    接口与 ``threading.Event`` 的 ``is_set`` / ``wait`` 一致，可以直接交给只认
    Event 的等待函数（例如 PLC 的 ``wait(stop_event=...)``）。
    """

    __slots__ = ("_generation",)

    def __init__(self) -> None:
        with _cond:
            self._generation = _generation

    def is_set(self) -> bool:
        return _generation != self._generation

    def wait(self, timeout: Optional[float] = None) -> bool:
        with _cond:
            return _cond.wait_for(lambda: _generation != self._generation, timeout)


class _AnyOf:
    """系统中断或项目自己的停止标志，任一置位即为置位。"""

    __slots__ = ("_token", "_other")

    def __init__(self, token: Token, other) -> None:
        self._token = token
        self._other = other

    def is_set(self) -> bool:
        return self._token.is_set() or self._other.is_set()

    def wait(self, timeout: Optional[float] = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            if deadline is None:
                self._other.wait(_SLICE)
                continue
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            self._other.wait(min(_SLICE, left))
        return True


def token() -> Token:
    return Token()


def stop_signal(stop_event=None):
    """系统中断与可选的项目 stop_event 合成一个 Event 风格的停止信号。"""
    t = Token()
    return t if stop_event is None else _AnyOf(t, stop_event)


def reason() -> str:
    return _reason


def interrupted_message() -> str:
    return f"系统重置（{_reason or 'RESET_SYSTEM'}），已中断"


def trigger(why: str) -> int:
    """中断所有在此之前开始的阻塞调用，返回新代次。"""
    global _generation, _reason
    with _cond:
        _generation += 1
        _reason = why
        _cond.notify_all()
        return _generation


@contextmanager
def busy(description: str) -> Iterator[None]:
    """登记一个正在阻塞等待设备的调用，供 wait_idle 统计。"""
    with _cond:
        call_id = next(_ids)
        _active[call_id] = description
    try:
        yield
    finally:
        with _cond:
            _active.pop(call_id, None)
            _cond.notify_all()


def wait_idle(timeout: float) -> List[str]:
    """等所有登记的调用退出，返回超时后仍未退出的调用描述（为空表示已全部退出）。"""
    with _cond:
        _cond.wait_for(lambda: not _active, timeout)
        return list(_active.values())
