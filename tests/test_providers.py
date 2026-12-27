import asyncio
import json
from io import BytesIO

import httpx
import pytest

from papercrow import credentials
from papercrow.model import ChatReader
from papercrow.providers import api_root, compatible_target, service
from papercrow.source import Problem


@pytest.mark.parametrize(
    "name,status,body,expected",
    [
        ("deepseek", 200, {"object": "list", "data": []}, 0),
        ("deepseek", 200, {"error": "invalid"}, 10),
        ("deepseek", 401, {}, 6),
        ("deepseek", 429, {}, 7),
        ("deepseek", 302, {}, 10),
        ("mineru", 200, {"code": -60012}, 0),
        ("mineru", 404, {"code": "-60012"}, 0),
        ("mineru", 404, {}, 10),
        ("mineru", 200, {"code": "A0202"}, 6),
        ("mineru", 200, {"code": "A0211"}, 6),
        ("mineru", 403, {}, 6),
        ("mineru", 500, {"code": -60012}, 10),
    ],
)
def test_setup_checks_only_the_selected_service(monkeypatch, name, status, body, expected):
    from uuid import UUID

    monkeypatch.setattr(credentials, "stored", lambda *a, **k: pytest.fail("unexpected key read"))
    monkeypatch.setattr(credentials, "save", lambda *a: pytest.fail("unexpected key write"))
    calls = []

    def respond(request):
        calls.append(request)
        assert request.method == "GET" and not request.content and not request.url.query
        assert request.headers["authorization"] == "Bearer temporary"
        if name == "deepseek":
            assert str(request.url) == "https://api.deepseek.com/models"
        else:
            uid = UUID(request.url.path.split("/")[-1])
            assert uid.version == 4
            assert str(request.url) == f"https://mineru.net/api/v4/extract/task/{uid}"
        return httpx.Response(status, json=body, headers={"location": "https://invalid.example/"})

    result = credentials.probe_service(
        name, BytesIO(b"temporary"), transport=httpx.MockTransport(respond)
    )
    assert result == expected and len(calls) == 1


def test_setup_missing_invalid_and_saved_key(monkeypatch):
    def timeout(request):
        assert request.headers["authorization"] == "Bearer saved"
        raise httpx.ReadTimeout("test")

    def probe(value):
        return credentials.probe_service(
            "deepseek", BytesIO(value), transport=httpx.MockTransport(timeout)
        )

    monkeypatch.setattr(credentials, "stored", lambda name, strict: "")
    assert probe(b"") == 5
    assert probe(b"invalid key") == probe(b"x" * 1025) == 4
    monkeypatch.setattr(credentials, "stored", lambda name, strict: "saved")
    assert probe(b"") == 8


@pytest.mark.parametrize(
    "url",
    [
        "http://api.example/v1",
        "https://bad:443@host/v1",
        "https://a/v1?key=private",
        "https://a/v1#key",
        "http://localhost.example/v1",
        "https://a/../b",
        "https://a:99999",
        "file:///v1",
        "https://example.org/\n",
        "https://a\\@b",
    ],
)
def test_reject_bad_api_root(url):
    with pytest.raises(Problem, match="model_config_invalid"):
        ChatReader(url, "test", "fake")


def test_compatible_uses_standard_chat_completions_without_extra_flags():
    requests = []

    def handler(request):
        requests.append(request)
        assert str(request.url) == "https://example.org/gateway/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer fake"
        assert json.loads(request.content) == {"model": "org/name:latest", "messages": messages}
        content = chr(96) * 3 + 'json\n{"ok":true}\n' + chr(96) * 3
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    messages = [{"role": "user", "content": "only a fixture"}]
    base = "https://EXAMPLE.org/gateway/v1/chat/completions/"
    reader = ChatReader(base, "org/name:latest", "fake", httpx.MockTransport(handler))
    text, _ = asyncio.run(reader.complete(messages))
    assert json.loads(text) == {"ok": True} and len(requests) == 1
    assert ChatReader("http://[::1]:8888/v1", "local").key == ""
    assert api_root(base) == "https://example.org/gateway/v1"


def test_compatible_credentials_scoped_by_endpoint(monkeypatch):
    keys = {}
    monkeypatch.setattr(credentials, "save", lambda name, value: keys.update({name: value}))
    monkeypatch.setattr(credentials, "stored", lambda name, **_: keys.get(name, ""))

    def call(op, target, key=""):
        raw = json.dumps(dict(target, key=key)).encode()
        return credentials.compatible_input("compatible-" + op, BytesIO(raw))

    base = "https://api.deepseek.com"
    target = compatible_target(base, "deepseek-flash")
    assert call("probe", target) == 16
    assert call("save", target, "fixture") == 0
    assert call("probe", compatible_target(base + "/chat/completions", "different")) == 17
    for other in [base + "/v1", base + ".example", "https://api.example/v1"]:
        assert call("probe", compatible_target(other, "different")) == 16
    assert credentials.target_name(service(target)).startswith("PaperCrow/Compatible/")
    assert keys == {service(target): "fixture"}
    with pytest.raises(ValueError):
        call("save", target, "invalid\nvalue")

    async def respond(self, messages):
        assert self.key == "temporary"
        assert messages == [dict(role="user", content='Return only this JSON object: {"ok":true}')]
        return '{"ok":true}', {}

    monkeypatch.setattr(ChatReader, "complete", respond)
    assert call("test", target, "temporary") == 0
    assert keys == {service(target): "fixture"}
