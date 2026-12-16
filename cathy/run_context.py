"""在工具调用期间传递运行身份，兼容只接收 params 的旧子 Agent。"""

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

from .contracts import RunContext


_current: ContextVar[RunContext | None] = ContextVar("cathy_run_context", default=None)


def current_run_context() -> RunContext | None:
    return _current.get()


@contextmanager
def bind_run_context(context: RunContext) -> Iterator[None]:
    token = _current.set(context)
    try:
        yield
    finally:
        _current.reset(token)
