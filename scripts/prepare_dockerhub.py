"""Verify the release namespace and private Docker Hub repository before pushing."""

import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

HUB = "https://hub.docker.com"
NAMESPACE = "calof"
REPOSITORY = "energaize-fail-safe"
REPOSITORIES = f"/v2/namespaces/{NAMESPACE}/repositories"


class HubError(RuntimeError):
    def __init__(self, status, path):
        self.status = status
        super().__init__(f"Docker Hub returned HTTP {status} for {path}")


def request(path, *, method="GET", token=None, body=None):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    payload = json.dumps(body).encode() if body is not None else None
    try:
        with urlopen(Request(HUB + path, payload, headers, method=method), timeout=20) as reply:
            return json.load(reply)
    except HTTPError as error:
        raise HubError(error.code, path) from None


def prepare(username, secret, tag):
    if username != NAMESPACE or not secret:
        raise RuntimeError("Set DOCKERHUB_USERNAME to calof and add DOCKERHUB_TOKEN as an Actions secret")
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise RuntimeError("Publish from a version tag such as v0.1.0")
    token = request("/v2/auth/token", method="POST", body={"identifier": username, "secret": secret})["access_token"]
    path = f"{REPOSITORIES}/{REPOSITORY}"
    try:
        repository = request(path, token=token)
    except HubError as error:
        if error.status != 404:
            raise
        request(REPOSITORIES, method="POST", token=token, body={
            "name": REPOSITORY, "namespace": NAMESPACE, "registry": "docker.io", "is_private": True,
            "description": "EnergAIze CPU fail-safe for Percepta pre-dispatch verification",
        })
        repository = request(path, token=token)
    if repository.get("is_private") is not True:
        raise RuntimeError(f"{NAMESPACE}/{REPOSITORY} must be private before publishing the source-bearing image")
    try:
        request(f"{path}/tags/{tag}", token=token)
    except HubError as error:
        if error.status != 404:
            raise
    else:
        raise RuntimeError(f"{NAMESPACE}/{REPOSITORY}:{tag} already exists; use a new version tag")
    print(f"Ready to publish {NAMESPACE}/{REPOSITORY}:{tag} to the private repository")


if __name__ == "__main__":
    try:
        prepare(os.getenv("DOCKERHUB_USERNAME"), os.getenv("DOCKERHUB_TOKEN"), os.getenv("RELEASE_TAG", ""))
    except (RuntimeError, KeyError, URLError) as error:
        raise SystemExit(str(error)) from None
