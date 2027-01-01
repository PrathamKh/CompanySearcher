"""Typed exceptions carrying user-facing messages and optional fix commands."""


class CompanySearcherError(Exception):
    def __init__(self, message: str, fix_command: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.fix_command = fix_command

    def __str__(self) -> str:
        if self.fix_command:
            return f"{self.message} Fix: {self.fix_command}"
        return self.message


class ConfigError(CompanySearcherError):
    pass


class ModelUnavailableError(CompanySearcherError):
    pass


class LLMConnectionError(CompanySearcherError):
    pass


class GroundingViolation(CompanySearcherError):
    pass


class SourceBlockedError(CompanySearcherError):
    def __init__(self, source: str, reason: str) -> None:
        super().__init__(f"Source '{source}' blocked: {reason}")
        self.source = source
        self.reason = reason
