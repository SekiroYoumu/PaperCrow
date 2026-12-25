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
