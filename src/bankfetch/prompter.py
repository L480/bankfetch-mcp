import getpass
import sys
from typing import Protocol

from .errors import ProviderError


class Prompter(Protocol):
    def info(self, msg: str) -> None: ...
    def ask_code(self, msg: str, digits: int | None = None) -> str: ...
    def show_qr(self, data: str, msg: str) -> None: ...
    def wait(self, msg: str) -> None: ...


class TerminalPrompter:
    def info(self, msg: str) -> None:
        print(msg, file=sys.stderr, flush=True)

    def ask_code(self, msg: str, digits: int | None = None) -> str:
        while True:
            print(msg, file=sys.stderr, flush=True)
            code = getpass.getpass("Code: ").strip()
            if not code:
                raise ProviderError("Input cancelled.")
            if digits is None or (code.isdigit() and len(code) == digits):
                return code
            print(f"Please enter exactly {digits} digits.", file=sys.stderr)

    def show_qr(self, data: str, msg: str) -> None:
        import qrcode

        print(msg, file=sys.stderr, flush=True)
        qr = qrcode.QRCode(border=1)
        qr.add_data(data)
        qr.make(fit=True)
        qr.print_ascii(out=sys.stderr, invert=True)

    def wait(self, msg: str) -> None:
        print(msg, file=sys.stderr, flush=True)
        input("Press Enter to continue ...")


class FakePrompter:
    def __init__(self, codes: list[str] | None = None):
        self.codes = list(codes or [])
        self.messages: list[str] = []
        self.qrs: list[str] = []

    def info(self, msg: str) -> None:
        self.messages.append(msg)

    def ask_code(self, msg: str, digits: int | None = None) -> str:
        self.messages.append(msg)
        if not self.codes:
            raise ProviderError("Input cancelled.")
        return self.codes.pop(0)

    def show_qr(self, data: str, msg: str) -> None:
        self.qrs.append(data)
        self.messages.append(msg)

    def wait(self, msg: str) -> None:
        self.messages.append(msg)
