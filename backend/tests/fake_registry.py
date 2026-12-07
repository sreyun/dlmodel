"""In-memory OCI registry for tests (served through respx).

Implements the slice of the distribution API the sync engine and edges use:
Bearer token challenge, manifests (GET/HEAD/PUT), blobs (HEAD/GET with an
object-storage redirect), and uploads (POST / PATCH with Content-Range / PUT
?digest= with digest verification).
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid

import httpx

MEDIA_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
MEDIA_INDEX = "application/vnd.oci.image.index.v1+json"


def digest_of(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


class FakeRegistry:
    def __init__(self, host: str, *, auth: bool = True, objects_host: str | None = None):
        self.host = host
        self.auth = auth
        self.objects_host = objects_host or f"objects.{host}"
        self.blobs: dict[tuple[str, str], bytes] = {}
        self.manifests: dict[tuple[str, str], tuple[bytes, str]] = {}
        self.uploads: dict[str, bytearray] = {}
        self.patches = 0
        self.token_requests: list[str] = []

    # ---- seeding helpers ----
    def add_blob(self, repo: str, data: bytes) -> str:
        d = digest_of(data)
        self.blobs[(repo, d)] = data
        return d

    def add_manifest(self, repo: str, ref: str, body: bytes, media: str = MEDIA_MANIFEST) -> str:
        d = digest_of(body)
        self.manifests[(repo, ref)] = (body, media)
        self.manifests[(repo, d)] = (body, media)
        return d

    def add_image(self, repo: str, tag: str, layers: list[bytes]) -> str:
        config = json.dumps({"architecture": "amd64"}).encode()
        doc = {
            "schemaVersion": 2,
            "mediaType": MEDIA_MANIFEST,
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": self.add_blob(repo, config),
                "size": len(config),
            },
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": self.add_blob(repo, data),
                    "size": len(data),
                }
                for data in layers
            ],
        }
        return self.add_manifest(repo, tag, json.dumps(doc).encode())

    # ---- request handling ----
    def handle(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.host == self.objects_host:
            key = url.path.lstrip("/")
            repo, _, digest = key.rpartition("/")
            data = self.blobs.get((repo, digest))
            return httpx.Response(200, content=data) if data is not None else httpx.Response(404)
        if url.path == "/token":
            self.token_requests.append(url.params.get("scope", ""))
            return httpx.Response(200, json={"token": "fake-token"})
        if self.auth and request.headers.get("authorization") != "Bearer fake-token":
            scope = "repository:x:pull"
            return httpx.Response(
                401,
                headers={
                    "www-authenticate": f'Bearer realm="https://{self.host}/token",service="fake",scope="{scope}"'
                },
            )
        path = url.path
        m = re.match(r"^/v2/(.+)/manifests/([^/]+)$", path)
        if m:
            repo, ref = m.groups()
            if request.method == "PUT":
                body = request.content
                media = request.headers.get("content-type", MEDIA_MANIFEST)
                d = self.add_manifest(repo, ref, body, media)
                return httpx.Response(201, headers={"docker-content-digest": d})
            hit = self.manifests.get((repo, ref))
            if hit is None:
                return httpx.Response(404, json={"errors": [{"code": "MANIFEST_UNKNOWN"}]})
            body, media = hit
            headers = {"content-type": media, "docker-content-digest": digest_of(body)}
            return httpx.Response(
                200, headers=headers, content=b"" if request.method == "HEAD" else body
            )
        m = re.match(r"^/v2/(.+)/blobs/uploads/([^/]*)$", path)
        if m:
            repo, upload = m.groups()
            if request.method == "POST":
                uid = uuid.uuid4().hex
                self.uploads[uid] = bytearray()
                return httpx.Response(202, headers={"location": f"/v2/{repo}/blobs/uploads/{uid}"})
            buf = self.uploads.get(upload)
            if buf is None:
                return httpx.Response(404)
            if request.method == "PATCH":
                start = int(request.headers["content-range"].split("-")[0])
                assert start == len(buf), "out-of-order chunk"
                buf += request.content
                self.patches += 1
                return httpx.Response(
                    202, headers={"location": f"/v2/{repo}/blobs/uploads/{upload}"}
                )
            if request.method == "PUT":
                buf += request.content
                want = url.params["digest"]
                if digest_of(bytes(buf)) != want:
                    return httpx.Response(400, json={"errors": [{"code": "DIGEST_INVALID"}]})
                self.blobs[(repo, want)] = bytes(buf)
                del self.uploads[upload]
                return httpx.Response(201, headers={"docker-content-digest": want})
        m = re.match(r"^/v2/(.+)/blobs/(sha256:[a-f0-9]{64})$", path)
        if m:
            repo, digest = m.groups()
            data = self.blobs.get((repo, digest))
            if data is None:
                return httpx.Response(404)
            if request.method == "HEAD":
                return httpx.Response(200, headers={"content-length": str(len(data))})
            return httpx.Response(
                307, headers={"location": f"https://{self.objects_host}/{repo}/{digest}?sig=1"}
            )
        if path == "/v2/":
            return httpx.Response(200)
        return httpx.Response(404)

    def mount(self, router) -> None:
        router.route(host=self.host).mock(side_effect=self.handle)
        router.route(host=self.objects_host).mock(side_effect=self.handle)
