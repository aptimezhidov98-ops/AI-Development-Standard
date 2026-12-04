class Client:
    """HTTP client with an additive, backwards-compatible timeout option."""

    def __init__(self, endpoint):
        self.endpoint = endpoint.rstrip("/")
        self.last_timeout_ms = None

    def request(self, method, path, payload=None, *, timeout_ms=None):
        if timeout_ms is not None and (
            isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms <= 0
        ):
            raise ValueError("timeout_ms must be None or a positive integer")
        self.last_timeout_ms = timeout_ms
        return {
            "method": method.upper(),
            "url": f"{self.endpoint}/{path.lstrip('/')}",
            "payload": payload,
        }
