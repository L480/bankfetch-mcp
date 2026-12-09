class BankfetchError(Exception):
    exit_code = 2


class WrongPassword(BankfetchError):
    def __init__(self) -> None:
        super().__init__("Wrong password (or configuration corrupt).")


class ConfigError(BankfetchError):
    pass


class ProviderError(Exception):
    """Expected provider failure with a user-facing message."""
