from fastapi.testclient import TestClient as FastAPITestClient


class LocalTestClient(FastAPITestClient):
    def __init__(self, app, **kwargs):
        super().__init__(app, base_url="http://127.0.0.1:8000", **kwargs)
