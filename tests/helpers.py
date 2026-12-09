from datetime import date

from bankfetch.prompter import FakePrompter
from bankfetch.providers.base import Context


def make_ctx(cfg=None, state=None, codes=None, since=None):
    t = [0.0]

    def sleep(s):
        t[0] += s

    prompter = FakePrompter(codes)
    ctx = Context(
        cfg=cfg or {},
        state={} if state is None else state,
        prompter=prompter,
        since_for=lambda slug: since if isinstance(since, date | type(None)) else since.get(slug),
        sleep=sleep,
        clock=lambda: t[0],
    )
    return ctx, prompter
