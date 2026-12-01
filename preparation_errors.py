"""Shared, public-safe errors for bounded preparation handlers."""


class PreparationError(Exception):
    def __init__(self, code, message, retryable=False):
        self.code = code
        self.message = message
        self.retryable = bool(retryable)
        super().__init__(message)
