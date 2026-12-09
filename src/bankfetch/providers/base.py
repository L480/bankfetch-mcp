import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

import httpx

from ..errors import ProviderError
from ..http import http_status, make_client
from ..model import AccountData, Json
from ..prompter import Prompter

TWO_FA_TIMEOUT = 300


@dataclass(frozen=True)
class ProviderInfo:
    name: str
    label: str
    defaults: Json
    secret_keys: frozenset[str] = frozenset()
    login: str = ""


@dataclass
class Context:
    cfg: Json
    state: Json
    prompter: Prompter
    since_for: Callable[[str], date | None]
    debug: bool = False
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    log: Callable[[str], None] | None = None
    file_log: Callable[[str], None] | None = None
    client_kwargs: Json = field(default_factory=dict)
    secrets: tuple[str, ...] = ()

    def client(self, **kw: Any) -> httpx.Client:
        return make_client(
            self.debug, self.log, self.file_log, self.secrets, **{**self.client_kwargs, **kw}
        )

    def wait_for(
        self,
        check: Callable[[], Any],
        what: str,
        interval: float = 5,
        timeout: float = TWO_FA_TIMEOUT,
    ) -> Any:
        deadline = self.clock() + timeout
        while True:
            result = check()
            if result:
                return result
            if self.clock() >= deadline:
                raise ProviderError(f"Timeout ({timeout // 60:.0f} min) waiting for {what}.")
            self.sleep(interval)


def jloads(text: str) -> Any:
    import json

    return json.loads(text, parse_float=Decimal)


def json_of(resp: httpx.Response) -> Any:
    try:
        return jloads(resp.text)
    except ValueError as exc:
        raise ProviderError(f"Response is not valid JSON ({http_status(resp)}).") from exc


__all__ = ["AccountData", "Context", "ProviderInfo", "jloads", "json_of"]
