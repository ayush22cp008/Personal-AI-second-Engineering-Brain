from secrets import compare_digest

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class HostedAccessMiddleware:
    def __init__(self, app: ASGIApp, *, authority: str, frontend_origin: str, gateway_token: str) -> None:
        self.app = app
        self.authority = authority
        self.frontend_origin = frontend_origin
        self.authorization = f"Bearer {gateway_token}".encode("ascii")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def no_store(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        headers = Headers(scope=scope)
        method = scope["method"]
        denial = None
        if headers.getlist("host") != [self.authority]:
            denial = JSONResponse({"detail": "Invalid API host."}, status_code=400)
        elif method == "GET" and scope["path"] == "/api/v1/health":
            await self.app(scope, receive, no_store)
            return
        else:
            authorization = [value for name, value in scope["headers"] if name == b"authorization"]
            if len(authorization) != 1 or not compare_digest(authorization[0], self.authorization):
                denial = JSONResponse({"detail": "Gateway authorization is required."}, status_code=401)
            elif method not in {"GET", "HEAD", "OPTIONS"}:
                content_types = headers.getlist("content-type")
                if headers.getlist("origin") != [self.frontend_origin]:
                    denial = JSONResponse({"detail": "Request origin is not allowed."}, status_code=403)
                elif (len(content_types) != 1 or
                      content_types[0].split(";", 1)[0].strip().lower() != "application/json"):
                    denial = JSONResponse({"detail": "Expected a JSON request."}, status_code=415)
        if denial is not None:
            await denial(scope, receive, no_store)
        else:
            await self.app(scope, receive, no_store)
