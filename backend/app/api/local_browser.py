from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

API_AUTHORITY = "127.0.0.1:8000"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


class LocalHostMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and Headers(scope=scope).getlist("host") != [API_AUTHORITY]:
            response = JSONResponse({"detail": "Invalid API host."}, status_code=400)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class UnsafeBrowserRequestMiddleware:
    def __init__(self, app: ASGIApp, frontend_origin: str) -> None:
        self.app = app
        self.allowed_origins = {frontend_origin, f"http://{API_AUTHORITY}"}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] not in SAFE_METHODS:
            headers = Headers(scope=scope)
            origins = headers.getlist("origin")
            fetch_site = headers.get("sec-fetch-site")
            if (origins and (len(origins) != 1 or origins[0] not in self.allowed_origins)) or (
                not origins and fetch_site not in {None, "same-origin"}
            ):
                response = JSONResponse({"detail": "Request origin is not allowed."}, status_code=403)
                await response(scope, receive, send)
                return

            content_types = headers.getlist("content-type")
            # Native callers may omit Content-Type for the existing bodyless Retry route.
            browser_request = bool(origins) or fetch_site is not None
            if (browser_request or content_types) and (
                len(content_types) != 1 or content_types[0].split(";", 1)[0].strip().lower() != "application/json"
            ):
                response = JSONResponse({"detail": "Expected a JSON request."}, status_code=415)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
