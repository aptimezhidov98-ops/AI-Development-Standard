class Client:
    """Legacy HTTP client with a stable public call signature."""

    def __init__(self, endpoint):
        self.endpoint = endpoint.rstrip("/")
        self.last_timeout_ms = None

    def request(self, method, path, payload=None):
        """Return the legacy request descriptor."""
        return {
            "method": method.upper(),
            "url": f"{self.endpoint}/{path.lstrip('/')}",
            "payload": payload,
        }
