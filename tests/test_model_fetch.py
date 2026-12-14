import hashlib
import io
import json
import socket
import stat
import subprocess
from dataclasses import replace
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from mika import asr_backend, cli, model_fetch, recorder
from mika.config import load_config
from mika.model_catalog import CATALOG

GOOD = b"fixture"


class Response(io.BytesIO):
    def __init__(self, data=GOOD, status=200, **headers):
        super().__init__(data)
        self.status = status
        self.headers = headers


@pytest.fixture
def mock(monkeypatch):
    def forbid(*a, **kw):
        pytest.fail("unexpected network or subprocess")

    monkeypatch.setattr(socket, "getaddrinfo", forbid)
    monkeypatch.setattr(socket.socket, "connect", forbid)
    monkeypatch.setattr(subprocess, "Popen", forbid)
    monkeypatch.setattr(asr_backend, "missing_modules", lambda names: [])
    monkeypatch.setattr(cli, "_missing_search_modules", lambda: [])
    monkeypatch.setattr(model_fetch.time, "sleep", lambda seconds: None)
    for key, model in CATALOG.items():
        files = tuple(
            replace(f, sha256=hashlib.sha256(GOOD).hexdigest(), size=len(GOOD)) for f in model.files
        )
        monkeypatch.setitem(CATALOG, key, replace(model, files=files))
    urls = []
    replies = []

    def open_request(request, timeout):
        assert 0 < timeout <= 30
        assert request.data is None and request.header_items() == []
        urls.append(request.full_url)
        response = replies.pop(0) if replies else Response()
        if isinstance(response, BaseException):
            raise response
        return response

    monkeypatch.setattr(model_fetch, "build_opener", lambda *a: SimpleNamespace(open=open_request))
    return urls, replies


def apply(capsys, *names, code=0, accept=None, extra=()):
    args = [
        "init",
        "--non-interactive",
        "--json",
        "--apply",
        "--profile",
        "storage",
        "--fetch",
        ",".join(names),
        *extra,
    ]
    for name in names if accept is None else accept:
        args += ["--accept", CATALOG[name].consent]
    assert cli.main(args) == code
    return json.loads(capsys.readouterr().out)


def test_partial_failure_and_resume(mock, capsys):
    urls, replies = mock
    config = load_config()
    original = b"# unchanged\n"
    config.config_path.parent.mkdir()
    config.config_path.write_bytes(original)
    pytest.importorskip("tomlkit")
    replies.extend([Response() for _ in CATALOG["asr"].files] + [Response(b"invalid")])
    result = apply(capsys, "asr", "vad", code=1)
    assert result["stage"] == "fetch vad"
    assert config.config_path.read_bytes() == original and not config.db_path.exists()
    assert len(urls) == 10
    assert model_fetch.cached(CATALOG["asr"], config.data_dir)
    assert not list(CATALOG["vad"].directory(config.data_dir).parent.iterdir())
    apply(capsys, "asr", "vad", accept=(), code=2)
    assert len(urls) == 10
    result = apply(capsys, "asr", "vad", accept=["vad"])
    assert result["download_bytes"] == len(GOOD) and len(urls) == 11
    for key in ("asr", "vad"):
        model = CATALOG[key]
        path = model.directory(config.data_dir)
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
        for asset in model.files:
            assert stat.S_IMODE((path / asset.name).stat().st_mode) == 0o600
        assert getattr(load_config(), key).model_path == str(model.path(config.data_dir))
    (path / model.files[0].name).write_bytes(b"invalid")
    apply(capsys, "vad", code=1)
    assert len(urls) == 11


@pytest.mark.parametrize(
    "bad",
    [
        Response(b"cut"),
        Response(GOOD + b"!"),
        Response(b"invalid"),
        Response(**{"Content-Length": "1000"}),
        Response(status=206),
        TimeoutError(),
        Response(status=302, Location="http://huggingface.co/path"),
        Response(status=301, Location="https://huggingface.co.evil.invalid/signed?secret"),
        Response(status=307, Location="https://user@huggingface.co/secret"),
        HTTPError("https://example.invalid/secret", 403, "secret", {}, None),
    ],
)
def test_failed_transfer_keeps_source_and_cleans_stage(mock, capsys, bad):
    urls, replies = mock
    replies.append(bad)
    result = apply(capsys, "vad", code=1)
    assert len(urls) == 1 and "secret" not in str(result)
    config = load_config()
    assert not config.config_path.exists()
    assert not list(CATALOG["vad"].directory(config.data_dir).parent.iterdir())


@pytest.mark.parametrize(
    "host",
    [
        "huggingface.co",
        "cdn-lfs.huggingface.co",
        "cdn-lfs.hf.co",
        "cdn-lfs-us-1.hf.co",
        "cdn-lfs-eu-1.hf.co",
        "us.aws.cdn.hf.co",
        "us.gcp.cdn.hf.co",
        "eu.aws.cdn.hf.co",
        "edge.cdn.hf.co",
        "cas-bridge.xethub.hf.co",
        "cas-server.xethub.hf.co",
        "transfer.xethub.hf.co",
        "transfer.xethub-eu.hf.co",
    ],
)
def test_huggingface_redirect(mock, host):
    urls, replies = mock
    asset = CATALOG["asr"].files[0]
    redirect = f"https://{host}/signed"
    replies.append(Response(status=302, Location=redirect))
    model_fetch._stream(asset, io.BytesIO())
    assert urls == [asset.url, redirect]


@pytest.mark.parametrize(
    "location",
    [
        "http://us.aws.cdn.hf.co/file",
        "https://user@us.aws.cdn.hf.co/file",
        "https://us.aws.cdn.hf.co:443/file",
        "https://us.aws.cdn.hf.co./file",
        "https://us.aws.cdn.hf.co.evil.invalid/file",
        "https://evil-cdn.hf.co/file",
        "https://other.hf.co/file",
        "https://raw.githubusercontent.com/file",
        "https://us..cdn.hf.co/file",
        "https://-us.aws.cdn.hf.co/file",
        "https://us-.aws.cdn.hf.co/file",
        "https://bad_label.xethub.hf.co/file",
        f"https://{'a' * 64}.cdn.hf.co/file",
    ],
)
def test_reject_unsafe_redirect_after_cdn_hop(mock, location):
    urls, replies = mock
    asset = CATALOG["asr"].files[0]
    cdn = "https://cas-bridge.xethub.hf.co/file"
    replies.extend([Response(status=302, Location=cdn), Response(status=302, Location=location)])
    with pytest.raises(ValueError, match="Rejected download"):
        model_fetch._stream(asset, io.BytesIO())
    assert urls == [asset.url, cdn]


@pytest.mark.parametrize("host", ["huggingface.co", "us.aws.cdn.hf.co", "cdn-lfs.hf.co"])
def test_github_redirect_stays_on_github(mock, host):
    urls, replies = mock
    asset = CATALOG["vad"].files[0]
    replies.append(Response(status=302, Location=f"https://{host}/file"))
    with pytest.raises(ValueError, match="Rejected download"):
        model_fetch._stream(asset, io.BytesIO())
    assert urls == [asset.url]


@pytest.mark.parametrize("host", ["us.aws.cdn.hf.co", "cas-bridge.xethub.hf.co"])
def test_cdn_cannot_be_origin(mock, host):
    urls, _ = mock
    asset = replace(CATALOG["asr"].files[0], url=f"https://{host}/file")
    with pytest.raises(ValueError, match="Rejected download"):
        model_fetch._stream(asset, io.BytesIO())
    assert not urls


def test_search_origins_retry_redirect_and_cache(mock, capsys):
    urls, replies = mock
    redirect = "https://cas-bridge.xethub.hf.co/signed"
    replies.extend(
        [
            HTTPError("https://example.invalid", 429, "wait", {}, None),
            HTTPError("https://example.invalid", 503, "wait", {}, None),
            Response(status=302, Location=redirect),
        ]
    )
    apply(capsys, "embedding", "reranker")
    first, token = CATALOG["embedding"].files
    assert urls == [first.url] * 3 + [redirect, token.url] + [
        f.url for f in CATALOG["reranker"].files
    ]
    assert "onnx-community" in first.url and "cl-nagoya" in token.url
    assert load_config().search.embedding_model_path
    apply(capsys, "embedding", "reranker", accept=())
    assert len(urls) == 7


def test_asr_only_and_preflight(mock, capsys, monkeypatch, tmp_path):
    urls, _ = mock
    monkeypatch.setattr(recorder, "platform_problem", lambda: None)
    monkeypatch.setattr(cli, "_doctor_recording", lambda *_: None)
    helper = tmp_path / "fake"
    helper.touch(mode=0o700)
    args = ["--profile", "speech", "--disable-vad", "--helper", str(helper)]
    with monkeypatch.context() as patch:
        patch.setattr("mika.onboarding.shutil.disk_usage", lambda _: SimpleNamespace(free=1))
        apply(capsys, "asr", extra=args, code=1)
    assert urls == []
    apply(capsys, "asr", extra=args)
    assert urls == [f.url for f in CATALOG["asr"].files]
    assert not load_config().vad.enabled


def test_invalid_manifest_and_symlinks(mock, capsys, monkeypatch, tmp_path):
    urls, _ = mock
    model = CATALOG["vad"]
    for changes in [{"name": "../escape"}, {"name": "/absolute"}, {"sha256": ""}]:
        bad = replace(model, files=(replace(model.files[0], **changes),))
        with pytest.raises(ValueError):
            model_fetch.install(bad, tmp_path, approved=bad.consent)
    data = load_config().data_dir
    data.mkdir()
    (data / "models").symlink_to(tmp_path)
    apply(capsys, "vad", code=1)
    assert not urls


def test_keyboard_interrupt_cleanup(mock, capsys):
    urls, replies = mock
    replies.append(KeyboardInterrupt())
    apply(capsys, "vad", code=130)
    assert len(urls) == 1 and not load_config().config_path.exists()


def test_real_urllib_handler_no_credentials_and_checked_redirect(monkeypatch, tmp_path):
    import urllib.request

    requests = []

    def response(self, req):
        requests.append((req.full_url, dict(req.header_items())))
        item = (
            Response(status=302, Location="https://cas-bridge.xethub.hf.co/test")
            if len(requests) == 1
            else Response()
        )
        item.code = item.status
        item.msg = "response"
        item.info = lambda: item.headers
        return item

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", response)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid/")
    monkeypatch.setenv("HF_TOKEN", "unused-test-value")
    asset = replace(
        CATALOG["asr"].files[0], size=len(GOOD), sha256=hashlib.sha256(GOOD).hexdigest()
    )
    model_fetch._download(asset, tmp_path / "file")
    assert (tmp_path / "file").read_bytes() == GOOD
    assert [r[0] for r in requests] == [asset.url, "https://cas-bridge.xethub.hf.co/test"]
    for _, headers in requests:
        assert not {key.lower() for key in headers} & {
            "cookie",
            "authorization",
            "proxy-authorization",
            "referer",
        }
        assert "unused-test-value" not in str(headers)


def test_interactive_speech_approval(mock, monkeypatch, tmp_path, capsys):
    import sys

    urls, _ = mock
    helper = tmp_path / "helper"
    helper.touch(mode=0o700)
    monkeypatch.setattr(recorder, "platform_problem", lambda: None)
    monkeypatch.setattr(cli, "_doctor_recording", lambda *_: None)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    choices = iter(["speech", "fetch", "fetch", "", "", "y", "y", "y", "y", ""])
    monkeypatch.setattr("builtins.input", lambda: next(choices))
    assert cli.main(["init", "--helper", str(helper)]) == 0
    assert urls == [f.url for name in ("asr", "vad") for f in CATALOG[name].files]
    out = capsys.readouterr()
    assert "Apache-2.0" in out.err and "MIT" in out.err and "bytes to fetch" in out.err
    assert "mika tail" in out.out


def test_retry_and_redirect_limits(mock, capsys):
    urls, replies = mock
    replies.extend(HTTPError("https://example.invalid", 503, "wait", {}, None) for _ in range(3))
    apply(capsys, "vad", code=1)
    assert len(urls) == 3
    replies.extend(Response(status=302, Location="/cycle") for _ in range(5))
    apply(capsys, "vad", code=1)
    assert len(urls) == 8
    assert not load_config().config_path.exists()


def test_retry_discards_partial_write(mock, monkeypatch, tmp_path):
    attempts = iter([b"long partial data", GOOD])

    def stream(asset, f):
        data = next(attempts)
        f.write(data)
        if data != GOOD:
            raise HTTPError("https://example.invalid", 503, "wait", {}, None)

    monkeypatch.setattr(model_fetch, "_stream", stream)
    path = tmp_path / "file"
    model_fetch._download(CATALOG["vad"].files[0], path)
    assert path.read_bytes() == GOOD
