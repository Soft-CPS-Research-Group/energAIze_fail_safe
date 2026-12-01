import hmac
import json
import os
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter

from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .authority import standalone_deadline
from .configure import compile_configuration
from .contracts import DomainConfig, EvaluationRequest, EvaluationResult
from .service import FailSafe, Rejected

MAX_REQUEST_BYTES = 128 * 1024
bearer = HTTPBearer(auto_error=False)
EVALUATE_PATH = "/v1/evaluations"


class RequestLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or (scope["method"], scope["path"]) != ("POST", EVALUATE_PATH):
            await self.app(scope, receive, send)
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > MAX_REQUEST_BYTES:
                await JSONResponse({"detail": {"code": "request_too_large"}}, 413)(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body"):
                break

        delivered = False

        async def replay():
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)


def standalone_configuration():
    candidate = DomainConfig.model_validate_json(Path(os.environ["FAIL_SAFE_CONFIG"]).read_bytes())
    if candidate.mode == "off":
        return candidate
    context = json.loads(Path(os.environ["FAIL_SAFE_INSTALLATION"]).read_bytes())
    policy = json.loads(Path(os.environ["FAIL_SAFE_POLICY"]).read_bytes())
    verified = compile_configuration(context, policy)
    if verified != candidate:
        raise ValueError("Compiled configuration differs from the mounted installation and policy")
    return verified


def create_app(*, compiled_config: DomainConfig | None = None, authorization_deadline=None):
    config = compiled_config if compiled_config is not None else standalone_configuration()
    token_path = Path(os.environ["FAIL_SAFE_TOKEN_FILE"])
    state_path = Path(os.environ["FAIL_SAFE_STATE"])
    lease_path = os.environ.get("FAIL_SAFE_LEASE_FILE")
    token = token_path.read_bytes().strip()
    if not 24 <= len(token) <= 256 or not token.isascii() or any(c < 33 or c > 126 for c in token):
        raise ValueError("Use a 24–256 character printable ASCII token with no whitespace")

    @asynccontextmanager
    async def lifespan(app):
        service = FailSafe(config, state_path, authorization_deadline=authorization_deadline or (lambda: standalone_deadline(lease_path, config)))
        app.state.service = service
        try:
            yield
        finally:
            service.journal.close()

    app = FastAPI(title="EnergAIze fail-safe", version="1.0.0", lifespan=lifespan, redirect_slashes=False)
    app.add_middleware(RequestLimit)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request, error):
        fields = [{"location": issue["loc"], "type": issue["type"]} for issue in error.errors()]
        return JSONResponse({"detail": {"code": "invalid_request", "fields": fields}}, 422)

    def authorize(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
        provided = credentials.credentials.encode() if credentials is not None else b""
        if not hmac.compare_digest(token, provided):
            raise HTTPException(401, detail={"code": "invalid_percepta_credential"},
                                headers={"WWW-Authenticate": "Bearer"})

    @app.get("/healthz", include_in_schema=False)
    def health():
        return {"status": "alive"}

    @app.get("/readyz")
    def readiness():
        try:
            if not app.state.service.ready():
                raise HTTPException(503, detail={"code": "state_unavailable"})
        except Rejected as exc:
            raise HTTPException(exc.status, detail={"code": exc.code}) from exc
        except sqlite3.Error as exc:
            raise HTTPException(503, detail={"code": "state_unavailable"}) from exc
        return {"status": "ready"}

    @app.get("/v1/configuration", dependencies=[Depends(authorize)])
    def configuration():
        return config.model_dump(include={"site_id", "protection_domain_id", "context_revision", "rules_revision", "mode"})

    @app.post(EVALUATE_PATH, response_model=EvaluationResult, dependencies=[Depends(authorize)])
    def evaluate(request: EvaluationRequest, response: Response):
        started = perf_counter()
        try:
            result = app.state.service.evaluate(request)
            response.headers["Server-Timing"] = f"evaluation;dur={(perf_counter() - started) * 1000:.3f}"
            return result
        except Rejected as exc:
            raise HTTPException(exc.status, detail={"code": exc.code}) from exc
        except sqlite3.Error as exc:
            raise HTTPException(503, detail={"code": "state_unavailable"}) from exc

    return app
