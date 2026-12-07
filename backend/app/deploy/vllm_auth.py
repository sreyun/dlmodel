"""ASGI middleware dlmodel injects into vLLM deployments (``--middleware``).

vLLM's own ``--api-key`` / ``VLLM_API_KEY`` check only covers ``/v1/*``; routes
such as ``/metrics``, ``/tokenize``, ``/pooling`` or ``/invocations`` (which runs
inference) stay open on the published port. This middleware requires the same
key on every route except the liveness probes, so the key handed to callers is
the only way in. It must stay dependency-free: it runs inside the vLLM image.
"""

MODULE_SOURCE = '''"""Written by dlmodel: require the deployment API key on every route."""
import hmac
import json
import os

_OPEN_PATHS = {"/health", "/ping"}


class ApiKeyMiddleware:
    def __init__(self, app):
        self.app = app
        key = os.environ.get("VLLM_API_KEY", "")
        self.enabled = bool(key)
        self.expected = ("Bearer " + key).encode()

    async def __call__(self, scope, receive, send):
        if (
            scope.get("type") != "http"
            or not self.enabled
            or scope.get("path") in _OPEN_PATHS
            or scope.get("method") == "OPTIONS"
        ):
            await self.app(scope, receive, send)
            return
        given = b""
        for name, value in scope.get("headers") or []:
            if name == b"authorization":
                given = value
                break
        if hmac.compare_digest(given, self.expected):
            await self.app(scope, receive, send)
            return
        error = {"message": "Invalid or missing API key", "code": 401}
        body = json.dumps({"error": error}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
'''

MODULE_NAME = "dlmodel_auth"
MIDDLEWARE = f"{MODULE_NAME}.ApiKeyMiddleware"
CONTAINER_DIR = "/opt/dlmodel"
# Under MODEL_ROOT so the Docker host can see it (it is bind-mounted read-only).
RELATIVE_DIR = ".dlmodel/vllm_auth"
