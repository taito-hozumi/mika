import builtins
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from timeit import repeat

import pytest
from legacy_db import create_v1_database, create_v4_database

from mika import agent_logs, db
from mika.agent_logs import AgentLogSearch, import_agent_logs, redact
from mika.cli import main
from mika.config import AgentLogs, ConfigError, load_config
from mika.search import PAGE_TEXT_MAX, TEXT_MAX, Cursor

FIXTURES = Path(__file__).parent / "fixtures" / "agent_logs"
ASSIGNMENTS = (
    ("DB_PASSWORD=", "synthetic-db-password"),
    ("OPENAI_API_KEY=", "synthetic-provider-key"),
    ("access_token: ", "synthetic-access-token"),
    ("AWS_SECRET_ACCESS_KEY=", "synthetic-aws-key"),
    ("api-key=", "synthetic-hyphenated-key"),
    ('"token_backup": ', "synthetic-backup-token"),
    ("export service_passwd=", "synthetic-service-password"),
    ("apiKey=", "synthetic-camel-case-key"),
    ("password := ", "synthetic-walrus-password"),
    ("secret:=", "synthetic-walrus-secret"),
    ("x-api-key: ", "synthetic-header-key"),
    ("X-API-Key: ", "synthetic-uppercase-header-key"),
    ("GITHUB_TOKEN=", "ghx_synthetic_github_token"),
)
DUMMY_VALUES = (
    "sk-synthetic-openai",
    "ghp_synthetic_github",
    "github_pat_synthetic_fine_grained",
    "xoxb-synthetic-bot",
    "xoxp-synthetic-user",
    "AKIASYNTHETICKEYVALUE",
    "synthetic.bearer~value",
    "synthetic-private-key-payload",
    "synthetic password with spaces",
    "synthetic-token-value",
    "synthetic-secret-value",
    "synthetic-api-key-value",
    *(value for _, value in ASSIGNMENTS),
)
SECRET_TEXT = (
    "visible before " + " ".join(DUMMY_VALUES[:6]) + f" Bearer {DUMMY_VALUES[6]}\n"
    f"-----BEGIN RSA PRIVATE KEY-----\n{DUMMY_VALUES[7]}\n-----END RSA PRIVATE KEY-----\n"
    f'password="{DUMMY_VALUES[8]}" token={DUMMY_VALUES[9]} '
    f"'secret': '{DUMMY_VALUES[10]}' api_key={DUMMY_VALUES[11]}\n"
    + "\n".join(prefix + value for prefix, value in ASSIGNMENTS)
    + " visible after"
)


def claude_row(message_id, text, *, conversation="claude-session"):
    return {
        "type": "user",
        "sessionId": conversation,
        "uuid": message_id,
        "timestamp": "2026-01-01T00:00:02Z",
        "message": {"role": "user", "content": text},
    }


def json_line(row):
    return json.dumps(row).encode() + b"\n"


def append(path, data):
    with path.open("ab") as file:
        file.write(data)


@pytest.fixture
def logs(tmp_path):
    for source in ("claude_code", "codex"):
        shutil.copyfile(FIXTURES / f"{source}.jsonl", tmp_path / f"{source}.jsonl")
    return AgentLogs(
        enabled=True,
        claude_code=True,
        codex=True,
        claude_code_paths=(str(tmp_path / "claude_code.jsonl"),),
        codex_paths=(str(tmp_path / "codex.jsonl"),),
    )


def test_codex_derived_message_id_hashes_only_stored_values(logs, tmp_path):
    timestamp = "2026-01-01T00:01:04Z"
    raw = "deploy --password synthetic-guessable-pass"
    append(
        Path(logs.codex_paths[0]),
        json_line(
            {
                "type": "response_item",
                "timestamp": timestamp,
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": raw}],
                },
            }
        ),
    )
    path = tmp_path / "mika.sqlite3"
    import_agent_logs(path, logs)
    message = AgentLogSearch(path, logs).read("codex", "codex-session").messages[-1]
    assert message.text == "deploy --password [REDACTED]"

    def derived(text):
        identity = json.dumps([timestamp, "user", text]).encode("ascii")
        return "sha256:" + agent_logs._digest(identity)

    assert message.message_id == derived(message.text)
    assert message.message_id != derived(raw)


def test_explicit_import_and_provenance(logs, tmp_path):
    path = tmp_path / "mika.sqlite3"
    inputs = [Path(name) for name in (*logs.claude_code_paths, *logs.codex_paths)]
    originals = {file: file.read_bytes() for file in inputs}
    sidecar = inputs[0].with_suffix(".jsonl.bak")
    sidecar.write_bytes(b"sidecar")
    assert import_agent_logs(path, logs) == 4
    assert import_agent_logs(path, logs) == 0
    search = AgentLogSearch(path, logs)
    by_source = {m.source: m for m in search.search("shared phrase").messages}
    assert set(by_source) == {"claude_code", "codex"}
    claude, codex = by_source["claude_code"], by_source["codex"]
    assert (claude.source, claude.conversation_id, claude.message_id, claude.timestamp) == (
        "claude_code",
        "claude-session",
        "claude-user",
        "2026-01-01T00:00:00Z",
    )
    assert (codex.source, codex.conversation_id, codex.message_id, codex.timestamp) == (
        "codex",
        "codex-session",
        "codex-user",
        "2026-01-01T00:01:01Z",
    )
    assert [m.message_id for m in search.read("claude_code", "claude-session").messages] == [
        "claude-user",
        "claude-reply",
    ]
    reply = search.read("codex", "codex-session").messages[-1]
    assert reply.message_id.startswith("sha256:")
    assert reply.role == "assistant" and reply.text == "Codex reply"
    assert {file: file.read_bytes() for file in inputs} == originals
    assert sidecar.read_bytes() == b"sidecar"


@pytest.mark.parametrize(("enabled", "codex", "count"), [(False, True, 0), (True, False, 2)])
def test_disabled_paths_are_never_touched(logs, tmp_path, monkeypatch, enabled, codex, count):
    denied = {*logs.codex_paths}
    if not enabled:
        denied.update(logs.claude_code_paths)

    def guard(operation):
        enumerates = operation in (os.scandir, os.listdir)

        def checked(path, *args, **kwargs):
            if isinstance(path, (Path, str)):
                candidate = str(path)
                assert candidate not in denied
                if enumerates:
                    assert candidate != str(tmp_path)
            return operation(path, *args, **kwargs)

        return checked

    for module, name in (
        (os, "stat"),
        (os, "lstat"),
        (os, "open"),
        (os, "scandir"),
        (os, "listdir"),
        (builtins, "open"),
        (io, "open"),
    ):
        monkeypatch.setattr(module, name, guard(getattr(module, name)))
    assert (
        import_agent_logs(tmp_path / "mika.sqlite3", replace(logs, enabled=enabled, codex=codex))
        == count
    )


def test_redaction_and_diagnostics(logs, tmp_path, caplog):
    source = Path(logs.claude_code_paths[0])
    private_id = str(tmp_path / DUMMY_VALUES[1])
    append(source, json_line(claude_row(private_id, SECRET_TEXT, conversation=DUMMY_VALUES[0])))
    append(source, json_line({"type": DUMMY_VALUES[1]}))
    append(source, b"invalid " + DUMMY_VALUES[2].encode() + b"\n")
    append(
        source,
        json_line(
            claude_row(
                "mixed",
                [
                    {"type": "tool_use", "input": DUMMY_VALUES[3]},
                    {"type": "text", "text": "visible block"},
                ],
            )
        ),
    )
    path = tmp_path / "mika.sqlite3"
    assert import_agent_logs(path, logs) == 6
    assert "skipped 2 unsupported or malformed rows and 1 non-text blocks" in caplog.text
    with db.open_db(path, read_only=True) as conn:
        database_dump = "\n".join(conn.iterdump())
        for value in DUMMY_VALUES:
            assert not conn.execute(
                "SELECT rowid FROM agent_messages_fts WHERE agent_messages_fts MATCH ?",
                (f'"{value}"',),
            ).fetchall()
            assert value not in database_dump
            assert value.encode() not in path.read_bytes()
            assert value not in caplog.text
        assert str(tmp_path) not in database_dump
    search = AgentLogSearch(path, logs)
    for phrase in ("visible before", "visible after", "visible block"):
        assert len(search.search(phrase).messages) == 1
    message = search.search("visible after").messages[0]
    assert "[REDACTED]" in message.text
    assert message.conversation_id.startswith("sha256:")
    assert message.message_id.startswith("sha256:")
    assert search.read("claude_code", message.conversation_id).messages == [message]


@pytest.mark.parametrize(
    ("line", "expected", "secret_fragment"),
    [
        pytest.param(
            " ".join(
                prefix + "syntheticproviderprobe"
                for prefix in ("AIza", "ghu_", "https://canary.discord.com/api/webhooks/0/")
            ),
            "[REDACTED] [REDACTED] [REDACTED]",
            "syntheticproviderprobe",
            id="provider-credentials",
        ),
        pytest.param(
            'password=abc" synthetic double"ghi label=visible',
            "password=[REDACTED] label=visible",
            "synthetic double",
            id="joined-double-quote",
        ),
        pytest.param(
            "secret=x' synthetic single' label=visible",
            "secret=[REDACTED] label=visible",
            "synthetic single",
            id="joined-single-quote",
        ),
        pytest.param(
            "machine example.com login u password ab;cd&syntheticnetrc",
            "machine example.com login u password [REDACTED]",
            "syntheticnetrc",
            id="netrc-punctuation",
        ),
        pytest.param(
            "machine example.com\n  login u\n  password syntheticstandalone",
            "machine example.com\n  login u\n  password [REDACTED]",
            "syntheticstandalone",
            id="netrc-password-on-own-line",
        ),
        pytest.param(
            "machine example.com\n  login u password syntheticcontinued",
            "machine example.com\n  login u password [REDACTED]",
            "syntheticcontinued",
            id="netrc-continued-fields",
        ),
        pytest.param(
            "https://o'brien:syntheticurl@example.com/visible",
            "https://o'brien:[REDACTED]@example.com/visible",
            "syntheticurl",
            id="url-apostrophe-in-user",
        ),
        pytest.param(
            "https://user:p'syntheticurl@example.com/visible",
            "https://user:[REDACTED]@example.com/visible",
            "syntheticurl",
            id="url-apostrophe-in-password",
        ),
        # The authorization field already masks this form. Exercise the standalone
        # Basic recognizer too, which has its own length check.
        pytest.param(
            "Authorization: Basic dXNlcjo=\nBasic dXNlcjo=",
            "Authorization: [REDACTED]\nBasic [REDACTED]",
            "dXNlcjo=",
            id="basic-eight-characters-with-padding",
        ),
        *(
            pytest.param(
                f'{{"{key}": "SYNTHETICKEY123456", "label": "visible"}}',
                f'{{"{key}": [REDACTED], "label": "visible"}}',
                "SYNTHETICKEY123456",
                id=key.replace(" ", "-"),
            )
            for key in ("access key", "api key", "secret key")
        ),
        pytest.param(
            '{"Basic dXNlcjpwYXNz":"public"}',
            '{"Basic [REDACTED]"}',
            "dXNlcjpwYXNz",
            id="basic-in-json-key",
        ),
        pytest.param(
            """{"cmd":"secret=x' y z'","max_tokens":2048,"model":"local-model"}\n"""
            """{"cmd":"secret=wrapprobe' tail","label":"' public"}""",
            '{"cmd":"secret=[REDACTED]","max_tokens":2048,"model":"local-model"}\n'
            """{"cmd":"secret=[REDACTED]' tail","label":"' public"}""",
            "y z",
            id="joined-quote-inside-json-value",
        ),
        pytest.param(
            'password=abc"\u3000wideprobe tail"',
            "password=[REDACTED]",
            "wideprobe",
            id="joined-quote-starting-with-unicode-space",
        ),
        pytest.param(
            "machine example.com\n\n  login u password blankprobe",
            "machine example.com\n\n  login u password [REDACTED]",
            "blankprobe",
            id="netrc-continued-after-blank-line",
        ),
        pytest.param(
            r'{"text":"machine example.com\n  login u\n  password s3cretvalue"}'
            "\n"
            r'{"text":"machine example.com\r\npassword s3cretvalue\r\nlogin u","label":"public"}',
            r'{"text":"machine example.com\n  login u\n  password [REDACTED]"}'
            "\n"
            r'{"text":"machine example.com\r\npassword [REDACTED]\r\nlogin u","label":"public"}',
            "s3cretvalue",
            id="netrc-inside-json-string",
        ),
        pytest.param(
            "\n".join(rf'"Basic dXNlcjo=\{escape}next"' for escape in "nrt"),
            "\n".join(rf'"Basic [REDACTED]\{escape}next"' for escape in "nrt"),
            "dXNlcjo=",
            id="basic-before-json-escaped-newline",
        ),
        pytest.param(
            '{"access key ":"keyprobe"," access key":"keyprobe"," token count ":2}',
            '{"access key ":[REDACTED]," access key":[REDACTED]," token count ":2}',
            "keyprobe",
            id="space-at-edge-of-json-key",
        ),
    ],
)
def test_redaction_regressions_in_import_fts_and_mcp(
    logs, tmp_path, line, expected, secret_fragment
):
    import anyio
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    config = load_config()
    config.config_path.parent.mkdir()
    config.config_path.write_text(
        "[agent_logs]\nenabled = true\nclaude_code = true\ncodex = true\n"
        f"claude_code_paths = {json.dumps(logs.claude_code_paths)}\n"
        f"codex_paths = {json.dumps(logs.codex_paths)}\n"
    )
    message_id = "regression"
    marker = "visible regression marker"
    public = '{"max_tokens":2048,"token_count":2,"model":"local-model"}'
    message_text = f"{marker}\n{line}\n{public}"
    expected_text = f"{marker}\n{expected}\n{public}"
    append(Path(logs.claude_code_paths[0]), json_line(claude_row(message_id, message_text)))
    append(
        Path(logs.codex_paths[0]),
        json_line(
            {
                "type": "response_item",
                "timestamp": "2026-01-01T00:01:03Z",
                "payload": {
                    "type": "message",
                    "id": message_id,
                    "role": "user",
                    "content": [{"type": "input_text", "text": message_text}],
                },
            }
        ),
    )
    path = tmp_path / "mika.sqlite3"
    assert import_agent_logs(path, logs) == 6
    sources = {"claude_code", "codex"}
    with db.open_db(path, read_only=True) as conn:
        rows = conn.execute(
            "SELECT source, text FROM agent_messages WHERE message_id = ? ORDER BY source",
            (message_id,),
        )
        assert [tuple(row) for row in rows] == [
            (source, expected_text) for source in sorted(sources)
        ]
        assert not conn.execute(
            "SELECT rowid FROM agent_messages_fts WHERE agent_messages_fts MATCH ?",
            (f'"{secret_fragment}"',),
        ).fetchall()
    assert secret_fragment.encode() not in path.read_bytes()

    async def exercise(errlog):
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "mika", "mcp", "--db", str(path)],
            env={"HOME": os.environ["HOME"], "MIKA_CONFIG": str(config.config_path)},
        )
        with anyio.fail_after(20):
            async with stdio_client(params, errlog=errlog) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    result = await client.call_tool("search_agent_logs", {"query": marker})
                    assert not result.is_error
                    messages = result.structured_content["messages"]
                    assert {message["source"] for message in messages} == sources
                    for message in messages:
                        assert message["text"] == expected_text
                        result = await client.call_tool(
                            "read_agent_session",
                            {
                                "source": message["source"],
                                "conversation_id": message["conversation_id"],
                            },
                        )
                        assert not result.is_error
                        assert message in result.structured_content["messages"]
                        assert secret_fragment not in result.model_dump_json()

    with (tmp_path / "mcp.stderr").open("w") as errlog:
        anyio.run(exercise, errlog)


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ('token=Bearer "quoted bearer" tail', "token=[REDACTED] tail"),
        ("""token="first"second'with spaces'third tail""", "token=[REDACTED] tail"),
        ('Bearer "first"second tail', "Bearer [REDACTED] tail"),
        ('token="abc"-tail', "token=[REDACTED]"),
        ('token="abc"_tail', "token=[REDACTED]"),
        ("""token="abc"'def'""", "token=[REDACTED]"),
        ('token=abc"def"', "token=[REDACTED]"),
        ('Authorization: Bearer "abc"def', "Authorization: [REDACTED]"),
        ('Authorization: Basic "abc"-tail', "Authorization: [REDACTED]"),
        ('Bearer "abc".def/path', "Bearer [REDACTED]"),
        ('Bearer "abc"<tail>more', "Bearer [REDACTED]"),
        ('(Bearer "abc") next', "(Bearer [REDACTED]) next"),
        ('token=first"second with spaces"third tail', "token=[REDACTED] tail"),
        (r'password="Bearer \"escaped\" continuation" tail', "password=[REDACTED] tail"),
        ('secret="synthetic value' + "\\", "secret=[REDACTED]"),
        ("Bearer\nopaque-value tail", "Bearer\n[REDACTED] tail"),
        (
            '{"password": ["a", {"nested": "b]"}, ["c"]], "label": "visible"}',
            '{"password": [REDACTED], "label": "visible"}',
        ),
        (r'token={"x":"y\"}z","q":[2,3]} tail', "token=[REDACTED] tail"),
        ("secret={incomplete [shape", "secret=[REDACTED]"),
        ("api_key=first,second;third[tail]<end> after", "api_key=[REDACTED] after"),
        ('token=first:"payload with spaces" tail', "token=[REDACTED] tail"),
        ('token=first,secret="another value" tail', "token=[REDACTED],secret=[REDACTED] tail"),
        ('start token=\npassword="synthetic value" tail', "start token=\npassword=[REDACTED] tail"),
    ],
)
def test_redaction_of_quoted_and_overlapping_values(line, expected):
    assert redact(line) == expected


def test_synthetic_provider_secrets_and_webhooks():
    fake = "dummy_" * 4
    tokens = ["AIza" + fake + "-x", "github_pat_" + fake]
    tokens.extend(f"gh{kind}_{fake}" for kind in "pousr")
    urls = [
        f"https://{prefix}{host}.com/api/webhooks/0000/{fake}?wait=true"
        for prefix in ("", "ptb.", "canary.")
        for host in ("discord", "discordapp")
    ]
    for secret in tokens + urls:
        assert redact(f'before "{secret}" after') == 'before "[REDACTED]" after'
        assert redact(f"例は{secret} です") == "例は[REDACTED] です"
    assert redact(" ".join(tokens)) == " ".join(["[REDACTED]"] * len(tokens))
    public = "AIza_example gho_short https://discord.com/api/users/1"
    assert redact(public) == public


def test_only_standalone_long_token_prefixes_are_redacted():
    words = "task-list risk-management desk-top ask-me sk-short unmask-abcdefghijklmnop"
    assert redact(words) == words
    for token in DUMMY_VALUES[:6]:
        assert redact(f"({token})") == "([REDACTED])"
        assert redact(f"prefix{token}") == f"prefix{token}"


@pytest.mark.parametrize(("prefix", "value"), ASSIGNMENTS)
def test_redaction_of_compound_assignment_names(prefix, value):
    assert redact(f"before {prefix}{value} after") == f"before {prefix}[REDACTED] after"


@pytest.mark.parametrize(
    "value", ['"dummy"', "-2.5e+10", "true", "false", "null", '["dummy"]', '{"nested": "dummy"}']
)
def test_redaction_stops_at_the_end_of_each_json_value(value):
    assert redact(f'{{"ReFrEsH-ToKeN":{value},"label":"visible"}}') == (
        '{"ReFrEsH-ToKeN":[REDACTED],"label":"visible"}'
    )
    assert redact(f'{{"token":{value}}}') == '{"token":[REDACTED]}'


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("x-api-key: abc123def456", "x-api-key: [REDACTED]"),
        ('X-API-Key: "abc"', "X-API-Key: [REDACTED]"),
        ("GITHUB_TOKEN=ghx_abc", "GITHUB_TOKEN=[REDACTED]"),
        ("OPENAI_API_KEY=abc", "OPENAI_API_KEY=[REDACTED]"),
        ("export AWS_SECRET_ACCESS_KEY=abc", "export AWS_SECRET_ACCESS_KEY=[REDACTED]"),
        ("apiKey: abc", "apiKey: [REDACTED]"),
        ('"password": "p@ss"', '"password": [REDACTED]'),
        ('"Password": ["a","b"]', '"Password": [REDACTED]'),
        ('"token": {"x": "y"}', '"token": [REDACTED]'),
        ("token: abc", "token: [REDACTED]"),
        ("DB_PASSWORD='a b'", "DB_PASSWORD=[REDACTED]"),
        ('token="abc"def', "token=[REDACTED]"),
        ('"token": "abc"def', '"token": [REDACTED]'),
        ("Authorization: Bearer abc.def", "Authorization: [REDACTED]"),
        ("Authorization: Basic dXNlcjpwYXNz", "Authorization: [REDACTED]"),
        ('"Authorization": "Bearer abc"', '"Authorization": [REDACTED]'),
        ("Cookie: sid=abc", "Cookie: [REDACTED]"),
        ("Cookie: lang=en; sid=abc\nnext", "Cookie: [REDACTED]\nnext"),
        ("Set-Cookie: lang=en;sid=abc", "Set-Cookie: [REDACTED]"),
        ("set-cookie: id=abc; Secure; HttpOnly; Path=/", "set-cookie: [REDACTED]"),
        (
            'curl -H "Cookie: lang=en; sid=abc" https://example.com/path',
            'curl -H "Cookie: [REDACTED]" https://example.com/path',
        ),
        ('Cookie: "lang=en;sid=abc" next', "Cookie: [REDACTED] next"),
        (
            '{"cookie":"lang=en;sid=abc","label":"visible"}',
            '{"cookie":[REDACTED],"label":"visible"}',
        ),
        (
            '{"set-cookie":["lang=en","sid=abc"],"label":"visible"}',
            '{"set-cookie":[REDACTED],"label":"visible"}',
        ),
        ('"session_id": "abc"', '"session_id": [REDACTED]'),
        ('"token": 123456', '"token": [REDACTED]'),
        ('"token": null', '"token": [REDACTED]'),
        (r'"{\"token\": \"abc\"}"', r'"{\"token\": [REDACTED]}"'),
        (
            r'"{\"token\":\"abc\\\"def\",\"label\":\"x\"}"',
            r'"{\"token\":[REDACTED],\"label\":\"x\"}"',
        ),
        (
            r'"{\"token\":{\"x\":\"a}b\"},\"label\":\"x\"}"',
            r'"{\"token\":[REDACTED],\"label\":\"x\"}"',
        ),
        (
            "-----BEGIN PRIVATE KEY-----\nopaque\n-----END PRIVATE KEY-----\ntail",
            "[REDACTED]\ntail",
        ),
        *((token, "[REDACTED]") for token in DUMMY_VALUES[:6]),
        ('{"token":null,"label":"visible"}', '{"token":[REDACTED],"label":"visible"}'),
        (
            '{"Authorization":"Bearer abc","label":"visible"}',
            '{"Authorization":[REDACTED],"label":"visible"}',
        ),
        (
            'curl -H "Authorization: Bearer abc" https://example.com/path',
            'curl -H "Authorization: [REDACTED]" https://example.com/path',
        ),
        (
            'curl -H "X-API-Key: abc" https://example.com/path',
            'curl -H "X-API-Key: [REDACTED]" https://example.com/path',
        ),
        (
            'curl -H "X-API-Key: abc" "https://example.com/path"',
            'curl -H "X-API-Key: [REDACTED]" "https://example.com/path"',
        ),
        ("token=abc&label=visible", "token=[REDACTED]&label=visible"),
        ("token=abc,label:visible", "token=[REDACTED],label:visible"),
        ("token=abc;label:visible", "token=[REDACTED];label:visible"),
        ("token=abc&label:visible", "token=[REDACTED]&label:visible"),
        ('token=abc,"label":"visible"', 'token=[REDACTED],"label":"visible"'),
        ("token=abc;label=visible", "token=[REDACTED];label=visible"),
        ('token="abc"&label=visible', "token=[REDACTED]&label=visible"),
        ('token="abc";label=visible', "token=[REDACTED];label=visible"),
        ('token="abc"}', "token=[REDACTED]}"),
        ('token="abc"]', "token=[REDACTED]]"),
        ('token="abc",tail', "token=[REDACTED],tail"),
        ("token=abc&more,sensitive;tail", "token=[REDACTED]"),
        ("Bearer opaque;tail", "Bearer [REDACTED];tail"),
        ("Basic dXNlcjpwYXNz<tail>", "Basic [REDACTED]<tail>"),
        ('Basic "dXNlcjpwYXNz"def', "Basic [REDACTED]"),
        ("Basic YWJjZGVmZw== next", "Basic [REDACTED] next"),
        ("Authorization: Basic abc next", "Authorization: [REDACTED] next"),
        (r"Bearer \"abc\"def", "Bearer [REDACTED]"),
        ("tool --password abc next", "tool --password [REDACTED] next"),
        ("tool --password=abc next", "tool --password=[REDACTED] next"),
        ('tool --db-password "a b" next', "tool --db-password [REDACTED] next"),
        (r"tool --password a\ b next", "tool --password [REDACTED] next"),
        (
            "tool --token abc --api-key abc --secret abc",
            ("tool --token [REDACTED] --api-key [REDACTED] --secret [REDACTED]"),
        ),
        ("machine host login user password abc", "machine host login user password [REDACTED]"),
        ("default login user passwd abc", "default login user passwd [REDACTED]"),
        (
            'machine host\n  login user\n  passphrase "a b"\nnext',
            ("machine host\n  login user\n  passphrase [REDACTED]\nnext"),
        ),
        ("password abc\nlabel visible", "password [REDACTED]\nlabel visible"),
        ("login user password abc default", "login user password [REDACTED] default"),
        ("https://user:pass@host/path", "https://user:[REDACTED]@host/path"),
        ("postgres://user:pa:ss@wo@host:1234/path", ("postgres://user:[REDACTED]@host:1234/path")),
        (
            "redis+tls://user:pass@[::1]/path?label=visible",
            ("redis+tls://user:[REDACTED]@[::1]/path?label=visible"),
        ),
        (
            "https://user:pass@host/path?email=user@example.com",
            ("https://user:[REDACTED]@host/path?email=user@example.com"),
        ),
        ("https://password:pass@host/path", "https://password:[REDACTED]@host/path"),
        ('"password_hint": "opaque"', '"password_hint": [REDACTED]'),
        ("foo.token=opaque client.secret=opaque", "foo.token=[REDACTED] client.secret=[REDACTED]"),
        ("authorization=opaque", "authorization=[REDACTED]"),
    ],
)
def test_redaction_secret_names_and_value_boundaries(line, expected):
    assert redact(line) == expected


@pytest.mark.parametrize(
    "name",
    [
        "password",
        "passwd",
        "passphrase",
        "secret",
        "api_key",
        "api-key",
        "api.key",
        "apikey",
        "access_key",
        "access-key",
        "access.key",
        "accesskey",
        "private_key",
        "private-key",
        "private.key",
        "privatekey",
        "credential",
        "credentials",
        "auth",
        "authorization",
        "x-auth-token",
        "cookie",
        "session_id",
        "session-id",
        "session.id",
        "sessionid",
        "token",
        "author_token",
        "tokenizer_secret",
    ],
)
def test_redaction_matches_secret_words_within_names(name):
    assert redact(f"prefix.{name.upper()}_suffix=opaque") == (
        f"prefix.{name.upper()}_suffix=[REDACTED]"
    )


@pytest.mark.parametrize(
    "line",
    [
        '{"max_tokens":2048,"model":"local-model"}',
        'tokens=["word"]',
        "input_tokens=2048",
        "token_count=2",
        "access_token_count=2",
        "tokenCount=2",
        "tokenizer=local",
        "token_type=string",
        "token_limit=2048",
        "token_usage=100",
        "authorization_url=https://example.com/authorize",
        "token_endpoint=https://example.com/token",
        "cookie_policy=strict",
        "tokenUrl=https://example.com/token",
        "authorizationURI=https://example.com/authorize",
        "api-key.uri=https://example.com/api",
        "passphrase-policy=strict",
        "credential_endpoint=https://example.com/credentials",
        "tool --token-url https://example.com/token --cookiePolicy strict --token-count 2",
        "tool -p abc",
        "the password reset flow",
        "Set a passphrase for the key",
        "the word machine-learning precedes password reset",
        "machine example.com\n  login u\npublic text about password reset",
        "Basic usage",
        "Basic opaque<tail>",
        "Basic abcde=",
        "Basic setup follows",
        'Basic "examples follow"',
        "https://host:1234/path https://user@host/path",
        '{"token count":2,"authorization url":"https://example.com/authorize"}',
        "author=writer",
        "AUTHORED=true",
        "message.author_id=writer",
        "task-list risk-management desk-top ask-me",
    ],
)
def test_redaction_keeps_public_settings(line):
    assert redact(line) == line


def redaction_timing_blocks():
    public = '{"max_tokens":2048,"model":"local-model"}\n'
    private = 'token="first"second;third tail\n'
    near_match = '"' + "a" * 8192 + "\\\\,\n"
    block = ((public + private) * 64 + near_match) * 96
    expected = ((public + "token=[REDACTED] tail\n") * 64 + near_match) * 96
    return block, expected


def test_redaction_scales_with_input_size():
    block, expected = redaction_timing_blocks()
    large = block * 4
    assert redact(large) == expected * 4
    small_time = min(repeat(lambda: redact(block), repeat=3, number=1))
    large_time = min(repeat(lambda: redact(large), repeat=3, number=1))
    assert large_time <= 4.5 * small_time + 0.02, (small_time, large_time)


def test_incremental_resume_and_replacement(logs, tmp_path):
    path = tmp_path / "mika.sqlite3"
    source = Path(logs.codex_paths[0])
    item = json_line(
        {
            "type": "response_item",
            "timestamp": "2026-01-01T00:01:03Z",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "追記された発言"}],
            },
        }
    )
    assert import_agent_logs(path, logs) == 4
    split = item.index(b"\\u") + 3
    append(source, item[:split])
    assert import_agent_logs(path, logs) == 0
    append(source, item[split:])
    assert import_agent_logs(path, logs) == 1
    assert import_agent_logs(path, logs) == 0
    # Repack existing events with different byte positions and atomically replace the file.
    original = source.read_bytes()
    replacement = source.with_suffix(".replacement")
    metadata, _, events = original.partition(b"\n")
    another = item.replace(b"00:01:03", b"00:01:04")
    replacement.write_bytes(metadata + b"\n" + another + events)
    replacement.replace(source)
    assert import_agent_logs(path, logs) == 1
    assert len(AgentLogSearch(path, logs).read("codex", "codex-session").messages) == 4
    # Truncate and regrow the same inode past the old position with changed contents.
    source.write_bytes(source.read_bytes().replace(b"codex-session", b"new-codex-session") + b"\n")
    assert import_agent_logs(path, logs) == 4
    assert len(AgentLogSearch(path, logs).read("codex", "new-codex-session").messages) == 4


def test_long_jsonl_rows_are_skipped_once_when_the_newline_arrives(
    logs, tmp_path, caplog, monkeypatch
):
    path = tmp_path / "mika.sqlite3"
    source = Path(logs.claude_code_paths[0])
    boundary = json_line(claude_row("at-limit", "多" * 50))
    monkeypatch.setattr(agent_logs, "_MAX_LINE_BYTES", len(boundary))
    monkeypatch.setattr(agent_logs, "_DRAIN_BYTES", 64)
    append(source, boundary + b"synthetic-private-data" * 150)
    assert import_agent_logs(path, logs) == 5
    assert "oversized JSONL" not in caplog.text
    over_boundary = json_line(claude_row("too-long", "多" * 50 + "x"))
    assert len(over_boundary) == len(boundary) + 1
    append(source, b"\n" + over_boundary + json_line(claude_row("after-long", "after long line")))
    assert import_agent_logs(path, logs) == 1
    assert import_agent_logs(path, logs) == 0
    assert caplog.text.count("skipped 2 oversized JSONL rows") == 1
    assert "synthetic-private-data" not in caplog.text
    assert (
        AgentLogSearch(path, logs).search("after long line").messages[0].message_id == "after-long"
    )


def test_codex_oversized_header_clears_the_incremental_conversation(logs, tmp_path, caplog):
    path = tmp_path / "mika.sqlite3"
    source = Path(logs.codex_paths[0])
    first_message = json.loads(source.read_bytes().splitlines()[1])
    assert import_agent_logs(path, logs) == 4
    offset = source.stat().st_size
    header = {"type": "session_meta", "payload": {"id": "oversized", "extra": "x" * (8 * 1024**2)}}
    append(source, json_line(header)[:-1])
    assert import_agent_logs(path, logs) == 0
    assert "oversized JSONL" not in caplog.text
    with db.open_db(path, read_only=True) as conn:
        saved = conn.execute(
            "SELECT byte_offset, conversation_id FROM agent_log_positions WHERE source='codex'"
        ).fetchone()
        assert tuple(saved) == (offset, "codex-session")

    first_message["payload"]["id"] = "orphan"
    first_message["payload"]["content"][0]["text"] = "orphan synthetic text"
    item = json_line(first_message)
    append(source, b"\n" + item)
    assert import_agent_logs(path, logs) == 0
    append(source, item)
    assert import_agent_logs(path, logs) == 0
    assert import_agent_logs(path, logs) == 0
    assert caplog.text.count("skipped 1 oversized JSONL rows") == 1
    assert caplog.text.count("skipped 1 unsupported or malformed rows") == 2
    assert "orphan synthetic text" not in caplog.text
    search = AgentLogSearch(path, logs)
    assert len(search.read("codex", "codex-session").messages) == 2
    assert not search.read("codex", "oversized").messages
    assert not search.search("orphan synthetic text").messages

    header["payload"] = {"id": "recovered"}
    append(source, json_line(header) + item)
    assert import_agent_logs(path, logs) == 1
    assert [m.message_id for m in search.read("codex", "recovered").messages] == ["orphan"]


def test_agent_messages_are_ordered_by_utc_in_search_and_paginated_read(logs, tmp_path):
    path = tmp_path / "mika.sqlite3"
    source = Path(logs.claude_code_paths[0])
    timestamps = [
        ("later", "2026-01-01T00:00:00.500Z"),
        ("whole", "2026-01-01T00:00:00Z"),
        ("shifted", "2026-01-01T01:00:00.000002+01:00"),
        ("early", "2026-01-01T00:00:00.000001Z"),
        ("tie", "2025-12-31T23:00:00-01:00"),
        ("legacy", "unparseable"),
    ]
    source.write_bytes(
        b"".join(
            json_line({**claude_row(name, "needle"), "timestamp": timestamp})
            for name, timestamp in timestamps
        )
    )
    assert import_agent_logs(path, logs) == 8
    search = AgentLogSearch(path, logs)
    values = dict(timestamps)
    expected = [
        (name, values[name]) for name in ("whole", "tie", "early", "shifted", "later", "legacy")
    ]
    first = search.search("needle", limit=3)
    assert first.next_cursor == Cursor(3, 0)
    second = search.search("needle", cursor=first.next_cursor)
    read = search.read("claude_code", "claude-session")
    resumed = search.read("claude_code", "claude-session", Cursor(3, 0))
    for messages in (first.messages + second.messages, read.messages):
        assert [(message.message_id, message.timestamp) for message in messages] == expected
    assert resumed.messages == read.messages[3:]


def test_agent_search_truncates_literal_query(logs, tmp_path):
    path = tmp_path / "mika.sqlite3"
    source = Path(logs.claude_code_paths[0])
    phrase = "青" * db.QUERY_MAX_CHARS
    append(source, json_line(claude_row("at-cap", phrase)))
    assert import_agent_logs(path, logs) == 5
    search = AgentLogSearch(path, logs)
    expected = search.search(phrase)
    assert expected.messages[0].message_id == "at-cap"
    assert search.search(phrase + "語") == expected


def test_import_failure_rolls_back_text_fts_and_positions(logs, tmp_path, capsys):
    path = tmp_path / "mika.sqlite3"
    first = Path(logs.claude_code_paths[0])
    second = Path(logs.codex_paths[0])
    assert import_agent_logs(path, logs) == 4
    with db.open_db(path, read_only=True) as conn:
        positions = conn.execute("SELECT * FROM agent_log_positions ORDER BY source").fetchall()
    append(first, json_line(claude_row("new-message", SECRET_TEXT)))
    failure = second.with_name(DUMMY_VALUES[4])
    second.rename(failure)
    failing = replace(logs, codex_paths=(str(second.with_name(DUMMY_VALUES[5])),))
    with pytest.raises(OSError, match="agent log import failed") as exc:
        import_agent_logs(path, failing)
    assert exc.value.__context__ is None
    assert all(value not in str(exc.value) for value in DUMMY_VALUES)
    with db.open_db(path, read_only=True) as conn:
        assert (
            conn.execute("SELECT * FROM agent_log_positions ORDER BY source").fetchall()
            == positions
        )
        assert conn.execute("SELECT count(*) FROM agent_messages").fetchone()[0] == 4
    assert not AgentLogSearch(path, logs).search("visible after").messages
    failure.rename(second)
    assert import_agent_logs(path, logs) == 1
    assert AgentLogSearch(path, logs).search("visible after").messages
    assert capsys.readouterr().err == ""


def test_import_command_hides_filenames_and_rejects_t3code():
    config = load_config()
    config.config_path.parent.mkdir()
    filename = DUMMY_VALUES[0] + ".jsonl"
    config.config_path.write_text(
        f'[agent_logs]\nenabled = true\nclaude_code = true\nclaude_code_paths = ["{filename}"]\n'
    )
    assert load_config().agent_logs.claude_code_paths == (
        str(config.config_path.parent / filename),
    )
    command = [sys.executable, "-m", "mika", "import-agent-logs"]
    failed = subprocess.run(command, capture_output=True, text=True, timeout=10, env=os.environ)
    assert failed.returncode == 1 and failed.stdout == ""
    assert "agent log import failed (claude_code)" in failed.stderr
    assert filename not in failed.stderr
    (config.config_path.parent / filename).write_bytes(json_line(claude_row("new", SECRET_TEXT)))
    done = subprocess.run(command, capture_output=True, text=True, timeout=10, env=os.environ)
    assert done.returncode == 0 and done.stderr == ""
    assert done.stdout == "Imported 1 agent messages.\n"
    config.config_path.write_text("[agent_logs]\nt3code = true\n")
    with pytest.raises(ConfigError, match="unknown setting: agent_logs.t3code"):
        load_config()


def test_import_command_reports_wal_retry_after_v4_migration(tmp_path, monkeypatch, capsys):
    config = load_config()
    config.config_path.parent.mkdir()
    config.config_path.write_text(
        "[agent_logs]\nenabled = true\nclaude_code = true\n"
        'claude_code_paths = ["synthetic.jsonl"]\n'
    )
    source = config.config_path.parent / "synthetic.jsonl"
    source.write_bytes(json_line(claude_row("new", SECRET_TEXT)))
    path, _, segment = create_v4_database(tmp_path)
    config.db_path.parent.mkdir()
    path.rename(config.db_path)

    def fail(*_):
        raise sqlite3.OperationalError(str(source))

    with monkeypatch.context() as patch:
        patch.setattr(db, "_enable_wal", fail)
        assert main(["import-agent-logs"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "mika: Schema migration completed. SQLite WAL setup failed. "
        "Retry the command to enable WAL.\n"
    )
    with db.open_db(config.db_path, read_only=True) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        assert conn.execute("SELECT id FROM segments").fetchone()[0] == segment
        assert conn.execute("SELECT count(*) FROM agent_messages").fetchone()[0] == 0
    assert main(["import-agent-logs"]) == 0
    assert capsys.readouterr().out == "Imported 1 agent messages.\n"
    with db.open_db(config.db_path, read_only=True) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_pagination_uses_recording_limits(logs, tmp_path):
    path = tmp_path / "mika.sqlite3"
    file = Path(logs.claude_code_paths[0])
    text = "long phrase " + "文" * 2200
    append(file, json_line(claude_row("long", text)))
    append(
        file, b"".join(json_line(claude_row(f"short-{i}", "another phrase")) for i in range(205))
    )
    volume = "文" * 1800
    append(
        file,
        b"".join(
            json_line(claude_row(f"volume-{i}", volume, conversation="volume")) for i in range(25)
        ),
    )
    assert import_agent_logs(path, logs) == 235
    search = AgentLogSearch(path, logs)
    first = search.search("long phrase")
    assert first.truncated and first.next_cursor == Cursor(0, TEXT_MAX)
    rest = search.search("long phrase", cursor=first.next_cursor)
    assert first.messages[0].text + rest.messages[0].text == text
    assert rest.messages[0].text_offset == TEXT_MAX and not rest.truncated
    found = search.search("another phrase", limit=100)
    assert len(found.messages) == 50 and found.truncated
    page = search.read("claude_code", "claude-session")
    assert page.truncated
    page = search.read("claude_code", "claude-session", page.next_cursor)
    assert len(page.messages) == 200 and page.truncated
    page = search.read("claude_code", "claude-session", page.next_cursor)
    assert len(page.messages) == 6 and not page.truncated
    page = search.read("claude_code", "volume")
    assert sum(len(message.text) for message in page.messages) == PAGE_TEXT_MAX
    assert page.truncated and page.next_cursor is not None
    continued = search.read("claude_code", "volume", page.next_cursor)
    assert page.messages[-1].message_id == continued.messages[0].message_id
    assert page.messages[-1].text + continued.messages[0].text == volume


@pytest.mark.parametrize("fail", [False, True])
def test_migrate_v2_recordings_atomically(tmp_path, monkeypatch, fail):
    path, recording, segment = create_v1_database(tmp_path)
    with closing(sqlite3.connect(path)) as conn, conn:
        for statement in db._MIGRATE_V1_TO_V2:
            conn.execute(statement)
        conn.execute("INSERT INTO segment_embeddings VALUES (?, 'fake', 'hash', '[1]')", (segment,))
        conn.execute("PRAGMA user_version = 2")
    if fail:
        monkeypatch.setattr(db, "_MIGRATE_V2_TO_V3", (*db._MIGRATE_V2_TO_V3, "BAD SQL"))
        with pytest.raises(sqlite3.OperationalError):
            with db.open_db(path):
                pytest.fail("failed migration yielded a connection")
    else:
        with pytest.raises(sqlite3.OperationalError, match="schema version 2.*migrate"):
            with db.open_db(path, read_only=True):
                pytest.fail("reader migrated the database")
        with db.open_db(path):
            pass
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        assert conn.execute("PRAGMA user_version").fetchone()[0] == (
            2 if fail else db.SCHEMA_VERSION
        )
        found = db.search_segments(conn, "青いノート")
        assert [(r["id"], r["recording_id"], r["text"]) for r in found] == [
            (segment, recording, "移行前の青いノート")
        ]
        assert db.get_recording(conn, recording)["deleted_at"] == 200
        expected_vector = "[1]" if fail else db.struct.pack("<1e", 1.0)
        assert tuple(conn.execute("SELECT * FROM segment_embeddings").fetchone()) == (
            segment,
            "fake",
            "hash",
            expected_vector,
        )
        tables = conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'agent_%'").fetchall()
        assert bool(tables) is not fail


def test_agent_messages_fts_triggers_handle_update_and_delete(tmp_path):
    path = tmp_path / "agent.sqlite3"
    with db.open_db(path) as conn, conn:
        conn.execute(
            """INSERT INTO agent_messages(
                source, conversation_id, message_id, timestamp, role, text
            ) VALUES ('claude_code', 'c1', 'm1', '2026-01-01T00:00:00Z', 'user', '古い設計メモ')"""
        )
        conn.execute("UPDATE agent_messages SET text='新しい設計メモ' WHERE message_id='m1'")
        fts_count = "SELECT COUNT(*) FROM agent_messages_fts WHERE agent_messages_fts MATCH ?"
        assert conn.execute(fts_count, ('"古い設計"',)).fetchone()[0] == 0
        assert conn.execute(fts_count, ('"新しい設計"',)).fetchone()[0] == 1
        conn.execute("DELETE FROM agent_messages WHERE message_id='m1'")
        assert conn.execute(fts_count, ('"新しい設計"',)).fetchone()[0] == 0
        # Integrity check must pass cleanly after update and delete.
        conn.execute(
            "INSERT INTO agent_messages_fts(agent_messages_fts) VALUES ('integrity-check')"
        )


def test_search_with_nul_bytes_returns_no_messages(logs, tmp_path):
    path = tmp_path / "mika.sqlite3"
    assert import_agent_logs(path, logs) == 4
    search = AgentLogSearch(path, logs)
    assert search.search("shared phrase").messages
    for query in ("shared\x00phrase", "\x00", "sh\x00"):
        assert search.search(query).messages == []
