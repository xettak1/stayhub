class BookingError(Exception):
    """A booking rule was broken. ``status`` is the HTTP status callers return."""

    def __init__(self, message, status=409):
        super().__init__(message)
        self.message = message
        self.status = status
