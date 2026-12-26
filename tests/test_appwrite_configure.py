"""The Appwrite deploy step: nothing live is lost while updating it."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import httpx
import pytest

PATH = Path(__file__).parent.parent / "scripts" / "appwrite_configure.py"
spec = importlib.util.spec_from_file_location("appwrite_configure", PATH)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

ENV = {"DATABASE_URL": "db", "SOCIALQ_SECRET_KEY": "key", "R2_BUCKET": ""}


class Appwrite:
    def __init__(self, live=None, variables=(), refuse=None):
        self.live, self.variables, self.refuse = live, variables, refuse
        self.writes = []

    def __call__(self, request):
        path = request.url.path
        if request.method == "GET":
            if path.endswith("/variables"):
                return httpx.Response(200, json={"variables": [
                    {"$id": f"id-{key}", "key": key} for key in self.variables]})
            return httpx.Response(200 if self.live else 404, json=self.live or {})
        if self.refuse:
            return httpx.Response(403, json={"message": self.refuse})
        self.writes.append((request.method, path, json.loads(request.content)))
        return httpx.Response(200, json={})


def run(appwrite, dry_run=False, env=ENV):
    client = httpx.Client(base_url="https://x/v1",
                          transport=httpx.MockTransport(appwrite))
    module.configure(client, "worker", 60, 600, env, dry_run)
    return appwrite.writes


LIVE = {"name": "socialq worker", "runtime": "python-3.12",
        "entrypoint": "main.py", "commands": module.COMMANDS, "timeout": 600,
        "enabled": True, "interval": 60, "execute": ["users"],
        "runtimeSpecification": "s-0.5vcpu-512mb"}


def test_settings_that_already_match_are_left_alone():
    writes = run(Appwrite(LIVE, ["DATABASE_URL", "SOCIALQ_SECRET_KEY", "COMMAND"]))
    assert [(m, p.rsplit("/", 1)[1]) for m, p, _ in writes] == [
        ("PUT", "id-DATABASE_URL"), ("PUT", "id-SOCIALQ_SECRET_KEY"),
        ("PUT", "id-COMMAND")]


def test_a_changed_interval_carries_the_other_settings_over():
    method, path, body = run(Appwrite({**LIVE, "interval": 5}))[0]
    assert (method, path) == ("PUT", "/v1/functions/worker")
    assert body["interval"] == 60
    assert body["execute"] == ["users"]
    assert body["runtimeSpecification"] == "s-0.5vcpu-512mb"


def test_a_new_function_is_created_with_secret_variables():
    writes = run(Appwrite())
    assert writes[0][2]["functionId"] == "worker"
    assert [w[2]["variableId"] for w in writes[1:]] == [
        "worker-database-url", "worker-socialq-secret-key", "worker-command"]
    assert all(w[2]["secret"] for w in writes[1:])


def test_a_dry_run_writes_nothing():
    assert run(Appwrite({**LIVE, "interval": 5}), dry_run=True) == []


def test_a_refusal_stops_with_the_reason():
    with pytest.raises(SystemExit, match="60 minutes or longer"):
        run(Appwrite({**LIVE, "interval": 5}, refuse="60 minutes or longer"))


def test_a_missing_secret_stops_before_anything_is_written():
    appwrite = Appwrite(LIVE)
    with pytest.raises(SystemExit, match="SOCIALQ_SECRET_KEY"):
        run(appwrite, env={"DATABASE_URL": "db"})
    assert appwrite.writes == []
