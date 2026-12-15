"""Import explicitly selected local JSONL logs and search the redacted messages."""

import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, Literal

from mika import db
from mika.config import AgentLogs
from mika.search import SEARCH_DEFAULT, SEARCH_MAX, SEGMENT_MAX, Cursor, paginate

Source = Literal["claude_code", "codex"]
logger = logging.getLogger(__name__)

_REDACTED = "[REDACTED]"
_PRIVATE_KEY = re.compile(
    r"-----BEGIN ([A-Z0-9 ]*PRIVATE KEY)-----.*?(?:-----END \1-----|\Z)", re.DOTALL
)
_AUTH_SCHEME_PATTERN = r"\b(?i:Bearer|Basic)\s++"
_AUTH_SCHEME = re.compile(_AUTH_SCHEME_PATTERN)
_ESCAPED_WHITESPACE_PATTERN = r"(?<!\\)\\[nrt]"
_ESCAPED_WHITESPACE = re.compile(_ESCAPED_WHITESPACE_PATTERN)
_BASIC_PAYLOAD = re.compile(
    r"""(?P<quote>\\"|["'])?(?=[A-Za-z0-9+/=]{8})[A-Za-z0-9+/]++={0,2}+"""
    rf"""(?(quote)(?P=quote)|(?=\\"|[\s"'<>\[\]{{}},;&)]|{_ESCAPED_WHITESPACE_PATTERN}|\Z))"""
)
_TOKEN_SUFFIX_EXCLUSIONS = ("s", "[_.-]?count", "izer", "[_.-]type", "[_.-]limit", "[_.-]usage")
_AUTH_NAME_EXCLUSIONS = ("author", "authored")
_CONFIG_SUFFIX_EXCLUSIONS = ("url", "uri", "endpoint", "policy")
_SECRET_NAME = re.compile(
    r"(?:password|passwd|passphrase|secret|api[_.-]?key|access[_.-]?key|private[_.-]?key|"
    r"credentials?+|cookie|session[_.-]?id|"
    rf"token(?!{'|'.join(_TOKEN_SUFFIX_EXCLUSIONS)})|"
    rf"(?!(?:{'|'.join(_AUTH_NAME_EXCLUSIONS)})(?:[_.-]|\Z))auth(?:orization)?+)"
    rf"(?![_.-]?(?:{'|'.join(_CONFIG_SUFFIX_EXCLUSIONS)})\Z)",
    re.IGNORECASE,
)
# A bare key can only start at the beginning of a key-character run. Quoted
# keys have their own start delimiter, including when a JSON string escapes it.
_ASSIGNMENT_PATTERN = (
    r"""(?:(?P<quote>\\"|["'])|(?<![\w.\\-]))"""
    r"""(?(quote)[ \t]*+)(?P<name>[\w.-]++(?(quote)(?:[ \t]++[\w.-]++)*+))"""
    r"""(?(quote)[ \t]*+(?P=quote))\s*+"""
    r"""(?P<operator>:=|[:=])(?P<spacing>\s*+)"""
)
_ASSIGNMENT = re.compile(_ASSIGNMENT_PATTERN)
_REDACTION_START = re.compile(
    r"(?P<url>(?<![\w.+-])[a-zA-Z][a-zA-Z0-9.+-]*+://)|"
    r"(?P<option>(?<![\w.-])--[a-zA-Z0-9][\w.-]*+)(?:[^\S\r\n]*+=[^\S\r\n]*+|[^\S\r\n]++)|"
    rf"{_ASSIGNMENT_PATTERN}|(?P<scheme>{_AUTH_SCHEME_PATTERN})|"
    r"""(?P<netrc_entry>(?:(?<![^\r\n])|(?<=\"))[ \t]*+(?i:machine|default)(?!\S))|"""
    r"(?:(?<!\S)|(?<=\\[nr])(?<!\\\\[nr]))(?P<netrc>(?i:password|passwd|passphrase))[^\S\r\n]++"
)
_URL_AUTHORITY = re.compile(r"""[^/?#\s"<>\\`]*+""")
_NETRC_CONTEXT = re.compile(r"(?<!\S)(?:machine|default)(?!\S)", re.IGNORECASE)
_NETRC_FIELD = r"(?:login|account|password|passwd|passphrase)(?=[ \t])"
_NETRC_CONTINUATION = re.compile(
    rf"[^\r\n]*+(?:(?:(?:\r\n|[\r\n])[ \t]*+)++{_NETRC_FIELD}[^\r\n]*+)*+",
    re.IGNORECASE,
)
_ESCAPED_NETRC_LINE = r'[^"\\\r\n]*+(?:\\[^nr\r\n][^"\\\r\n]*+)*+'
_ESCAPED_NETRC_CONTINUATION = re.compile(
    rf"{_ESCAPED_NETRC_LINE}(?:(?:(?:\\r\\n|\\[nr])[ \t]*+)++"
    rf"{_NETRC_FIELD}{_ESCAPED_NETRC_LINE})++",
    re.IGNORECASE,
)
_LINE_END = re.compile(r"[\r\n]")
_INDENT = re.compile(r"[^\S\r\n]*+")
_WEBHOOK = re.compile(
    r"""(?i:https://(?:ptb\.|canary\.)?discord(?:app)?\.com)/api/webhooks/[^\s"'<>]+"""
)
_TOKEN = re.compile(
    r"(?<![^\W_])(?:sk-|xox[bp]-|AKIA)[A-Za-z0-9_./+=~-]{12,}"
    r"|(?<![A-Za-z0-9])(?:(?:ghp_|github_pat_)[A-Za-z0-9_./+=~-]{12,}"
    r"|gh[ousr]_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{20,})"
)
_BARE_SEPARATOR = re.compile(r"""\\"|[\s,;&"']""")
_AUTH_SEPARATOR = re.compile(r"""\\"|[\s,;&"'<>\[\]{}]|""" + _ESCAPED_WHITESPACE_PATTERN)
_CLI_SEPARATOR = re.compile(r"""\\"|\\(?:\r\n|[\s;&'|<>()\\])|[\s;&"'|<>()]""")
_NETRC_SEPARATOR = re.compile(r"""\\"|\\(?:\r\n|[\s\\])|[\s"']""")
_ESCAPED_NETRC_SEPARATOR = re.compile(_NETRC_SEPARATOR.pattern + r"|(?<!\\)\\[nr]")
_QUOTES = ('"', "'", r"\"")
_VALUE_END = ",;&}])"
_ESCAPED_QUOTE = re.compile(r'(?<!\\)(\\++)"')
_QUOTE_OR_LINE_END = re.compile(r"""(?<!\\)(\\*+)(["'])|[\r\n]""")
_JSON_SCALAR = re.compile(
    r"(?:null|true|false|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?"
    r"(?:[eE][+-]?[0-9]+)?)(?=[\s,}\]]|\Z)"
)
_CLOSER = {"{": "}", "[": "]"}
_CHECKPOINT_BYTES = 4096
_MAX_LINE_BYTES = 8 * 1024 * 1024
_DRAIN_BYTES = 64 * 1024
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _quote_close(text: str, pos: int, quote: str) -> int:
    if quote == r"\"":
        # One level of JSON escaping turns a closing quote into \" and a
        # backslash-escaped quote into \\\". Any further backslashes come in fours.
        for match in _ESCAPED_QUOTE.finditer(text, pos):
            if len(match[1]) % 4 == 1:
                return match.end() - len(quote)
        return len(text)
    while pos < len(text):
        if text[pos] == quote:
            return pos
        pos += 2 if text[pos] == "\\" else 1
    return len(text)


def _joined_quote_close(text: str, pos: int, quote: str, wrapper: str) -> int:
    # Look for the fragment's close and the enclosing string's close in one pass.
    for match in _QUOTE_OR_LINE_END.finditer(text, pos):
        if match[1] is None:
            break
        backslashes = len(match[1])
        delimiter = match[2]
        if backslashes % 2:
            if delimiter != '"' or backslashes % 4 != 1:
                continue
            delimiter = r"\""
        if delimiter == wrapper:
            break
        if delimiter == quote:
            return match.end() - len(quote)
    return len(text)


def _quoted_end(text: str, start: int) -> int:
    quote = r"\"" if text.startswith(r"\"", start) else text[start]
    return min(_quote_close(text, start + len(quote), quote) + len(quote), len(text))


def _structured_end(text: str, start: int, *, escaped: bool) -> int:
    # Find the end of a JSON-shaped value without decoding or recursing. Mask to the
    # end of the message if the structure is incomplete or has mismatched brackets.
    closers = [_CLOSER[text[start]]]
    pos = start + 1
    while pos < len(text):
        char = text[pos]
        quote = text.startswith(r"\"", pos) if escaped else char in "\"'"
        if quote:
            pos = _quoted_end(text, pos)
            continue
        if char in _CLOSER:
            closers.append(_CLOSER[char])
        elif char in "]}":
            if char != closers.pop():
                break
            if not closers:
                return pos + 1
        pos += 1
    return len(text)


def _ends_value(text: str, pos: int) -> bool:
    return pos == len(text) or text[pos].isspace() or text[pos] in _VALUE_END


def _argument_end(
    text: str,
    start: int,
    separators: re.Pattern[str],
    *,
    bare_stops: str = "",
    wrapper: str | None = None,
) -> int:
    # Adjacent quoted and bare pieces can form one shell argument. A quote
    # directly after a bare piece can instead close an enclosing header or string.
    pos = bare_start = start
    while (separator := separators.search(text, pos)) is not None:
        delimiter = separator[0]
        end = separator.start()
        if delimiter in _QUOTES:
            after_quote = separator.end()
            if end > bare_start and _ends_value(text, after_quote):
                # A balanced quote on this line can start an adjacent piece
                # with whitespace, even when the preceding piece was bare.
                if (
                    wrapper is None
                    or delimiter == wrapper
                    or not text[after_quote : after_quote + 1].isspace()
                ):
                    return end
                close = _joined_quote_close(text, after_quote, delimiter, wrapper)
                if close == len(text):
                    return end
                pos = close + len(delimiter)
                if wrapper and text.startswith(wrapper, pos):
                    return pos
            else:
                pos = _quoted_end(text, end)
            bare_start = pos
            if _ends_value(text, pos):
                return pos
            if separators is _AUTH_SEPARATOR:
                if _ESCAPED_WHITESPACE.match(text, pos):
                    return pos
                # Punctuation attached to a quoted credential is part of its tail.
                separators, bare_stops = _BARE_SEPARATOR, ""
        elif (
            delimiter.isspace()
            or delimiter in (r"\n", r"\r", r"\t")
            or delimiter in bare_stops
            or (delimiter in ",;&" and _ASSIGNMENT.match(text, separator.end()))
        ):
            return end
        else:
            pos = separator.end()
    return len(text)


def _auth_value_end(text: str, start: int) -> int:
    return _argument_end(text, start, _AUTH_SEPARATOR, bare_stops=",;<>[]{}")


def _value_end(text: str, assignment: re.Match[str]) -> int:
    start = assignment.end()
    quote = assignment["quote"]
    json_key = quote in ('"', r"\"") and assignment["operator"] == ":"
    wrapper = ""
    if not quote:
        # A shell-quoted assignment or header may have an outer closing quote.
        before = assignment.start()
        while before > 0 and text[before - 1] in " \t":
            before -= 1
        wrapper = text[before - 2 : before]
        if wrapper != r"\"":
            wrapper = text[before - 1 : before]
    if "cookie" in assignment["name"].lower() and not json_key:
        if wrapper in _QUOTES:
            return _quote_close(text, start, wrapper)
        if text[start] in "\"'" or text.startswith(r"\"", start):
            return _argument_end(text, start, _BARE_SEPARATOR)
        line_end = _LINE_END.search(text, start)
        return line_end.start() if line_end else len(text)

    if text[start] in _CLOSER:
        return _structured_end(text, start, escaped=quote == r"\"")
    if json_key and (scalar := _JSON_SCALAR.match(text, start)):
        return scalar.end()
    if scheme := _AUTH_SCHEME.match(text, start):
        end = _auth_value_end(text, scheme.end())
        if end > scheme.end():
            return end

    return _argument_end(text, start, _BARE_SEPARATOR, wrapper=wrapper)


def _is_secret(assignment: re.Match[str]) -> bool:
    name = "_".join(assignment["name"].split())
    return _SECRET_NAME.search(name) is not None


def _redact_values(text: str) -> str:
    chunks = []
    written = 0
    pos = 0
    netrc_line_end = netrc_first_word = netrc_entry_end = -1
    netrc_context = escaped_netrc = False
    while (match := _REDACTION_START.search(text, pos)) is not None:
        pos = match.end()
        start = pos
        if match["url"] is not None:
            # Use the last @ in the authority, which ends before the path or query.
            authority = _URL_AUTHORITY.match(text, pos)[0]
            userinfo, _, host = authority.rpartition("@")
            user, colon, password = userinfo.partition(":")
            if not colon:
                continue
            start = pos + len(user) + 1
            end = start + len(password)
            # A single quote is valid in userinfo but can close a quoted URL
            # after the host.
            pos = end + 1 + len(host.split("'", 1)[0])
        elif match["scheme"] is not None:
            if match["scheme"][:5].lower() == "basic" and not _BASIC_PAYLOAD.match(text, pos):
                continue
            end = _auth_value_end(text, pos)
            if end == pos:
                continue
        elif match["option"] is not None:
            if pos == len(text) or not _SECRET_NAME.search(match["option"]):
                continue
            end = _argument_end(text, pos, _CLI_SEPARATOR, bare_stops=";&|<>()")
        elif match["netrc_entry"] is not None:
            escaped_netrc = match.start() > 0 and text[match.start() - 1] == '"'
            continuation = _ESCAPED_NETRC_CONTINUATION if escaped_netrc else _NETRC_CONTINUATION
            entry = continuation.match(text, pos)
            netrc_entry_end = entry.end() if entry else -1
            continue
        elif match["netrc"] is not None:
            in_netrc_entry = match.start() < netrc_entry_end
            in_escaped_entry = in_netrc_entry and escaped_netrc
            if not in_escaped_entry and match.start() > 0 and not text[match.start() - 1].isspace():
                continue
            if in_netrc_entry:
                if pos >= netrc_entry_end:
                    continue
            else:
                # Cache the context so many candidates on one line only scan it once.
                if match.start() > netrc_line_end:
                    line_start = 1 + max(
                        text.rfind("\n", max(0, netrc_line_end), match.start()),
                        text.rfind("\r", max(0, netrc_line_end), match.start()),
                    )
                    line_end = _LINE_END.search(text, pos)
                    netrc_line_end = line_end.start() if line_end else len(text)
                    netrc_first_word = _INDENT.match(text, line_start).end()
                    netrc_context = bool(_NETRC_CONTEXT.search(text, line_start, netrc_line_end))
                if pos == netrc_line_end or (
                    not netrc_context and match.start() != netrc_first_word
                ):
                    continue
            separators = _ESCAPED_NETRC_SEPARATOR if in_escaped_entry else _NETRC_SEPARATOR
            end = _argument_end(text, pos, separators)
        else:
            # A quoted key can contain a standalone credential. Let the scheme
            # matcher see it before the assignment advances past the key.
            if match["quote"] and (scheme := _AUTH_SCHEME.search(text, *match.span("name"))):
                if scheme[0][:5].lower() != "basic" or _BASIC_PAYLOAD.match(text, scheme.end()):
                    pos = scheme.start()
                    continue
            if pos == len(text) or not _is_secret(match):
                continue
            if (
                _LINE_END.search(match["spacing"])
                and (following := _ASSIGNMENT.match(text, pos))
                and _is_secret(following)
            ):
                # Let the next assignment handle its own value after an empty one.
                continue
            end = _value_end(text, match)
        chunks.extend((text[written:start], _REDACTED))
        written = end
        pos = max(pos, end)
    chunks.append(text[written:])
    return "".join(chunks)


def redact(text: str) -> str:
    text = _PRIVATE_KEY.sub(_REDACTED, text)
    text = _WEBHOOK.sub(_REDACTED, text)
    text = _redact_values(text)
    return _TOKEN.sub(_REDACTED, text)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _provenance(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    clean = redact(value)
    if (
        clean != value
        or len(value) > 256
        or "/" in value
        or "\\" in value
        or not value.isprintable()
        or value.startswith("sha256:")
    ):
        return "sha256:" + _digest(value.encode("utf-8", errors="surrogatepass"))
    return clean


@dataclass
class _Counts:
    imported: int = 0
    skipped_rows: int = 0
    skipped_blocks: int = 0
    oversized_rows: int = 0


def _text(source: Source, content: object, counts: _Counts) -> str:
    if source == "claude_code" and isinstance(content, str):
        return content
    kinds = ("text",) if source == "claude_code" else ("input_text", "output_text")
    blocks = []
    if isinstance(content, list):
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") in kinds
                and isinstance(block.get("text"), str)
            ):
                blocks.append(block["text"])
            else:
                counts.skipped_blocks += 1
    return "\n".join(blocks)


def _checkpoint(file: BinaryIO, offset: int) -> str:
    """Fingerprint both ends of the committed prefix without rereading it all."""
    file.seek(0)
    head = file.read(min(offset, _CHECKPOINT_BYTES))
    file.seek(max(len(head), offset - _CHECKPOINT_BYTES))
    tail = file.read(offset - file.tell())
    return _digest(head + tail)


def _import_file(conn: sqlite3.Connection, source: Source, path: str, counts: _Counts) -> None:
    path_key = _digest(os.fsencode(path))
    saved = conn.execute(
        "SELECT * FROM agent_log_positions WHERE source=? AND path_key=?", (source, path_key)
    ).fetchone()

    # Opening a configured FIFO must not block an unattended import.
    with open(path, "rb", opener=_open_nonblocking) as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError("expected a regular JSONL file")
        file_id = f"{info.st_dev}:{info.st_ino}:{getattr(info, 'st_birthtime', '')}"
        offset = 0
        conversation = None
        if saved and saved["file_id"] == file_id and saved["byte_offset"] <= info.st_size:
            if _checkpoint(file, saved["byte_offset"]) == saved["checkpoint"]:
                offset = saved["byte_offset"]
                conversation = saved["conversation_id"]

        file.seek(offset)
        while offset < info.st_size:
            line = file.readline(min(_MAX_LINE_BYTES + 1, info.st_size - offset))
            if len(line) > _MAX_LINE_BYTES:
                # Commit the skipped row only after its newline, just like other rows.
                while not line.endswith(b"\n") and file.tell() < info.st_size:
                    line = file.readline(min(_DRAIN_BYTES, info.st_size - file.tell()))
                    if not line:
                        break
                if not line.endswith(b"\n"):
                    break
                offset = file.tell()
                counts.oversized_rows += 1
                if source == "codex":
                    # The skipped row may have started a different conversation.
                    conversation = None
                continue
            if not line.endswith(b"\n"):
                break
            offset += len(line)
            conversation = _import_line(conn, source, line, conversation, counts)

        checkpoint = _checkpoint(file, offset)
        latest = os.fstat(file.fileno())
        if latest.st_size < info.st_size or (
            latest.st_size == info.st_size and latest.st_mtime_ns != info.st_mtime_ns
        ):
            raise OSError("JSONL file changed during import")
        conn.execute(
            """INSERT INTO agent_log_positions VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (source, path_key) DO UPDATE SET file_id=excluded.file_id,
              byte_offset=excluded.byte_offset, checkpoint=excluded.checkpoint,
              conversation_id=excluded.conversation_id""",
            (source, path_key, file_id, offset, checkpoint, conversation),
        )


def _open_nonblocking(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NONBLOCK)


def _import_line(
    conn: sqlite3.Connection,
    source: Source,
    line: bytes,
    conversation: str | None,
    counts: _Counts,
) -> str | None:
    try:
        row = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        row = None
    if not isinstance(row, dict):
        counts.skipped_rows += 1
        return conversation

    kind = row.get("type")
    if source == "claude_code" and kind in ("user", "assistant"):
        payload = row.get("message")
        session = _provenance(row.get("sessionId"))
        message = _provenance(row.get("uuid"))
        role = kind
    elif source == "codex" and kind == "session_meta":
        payload = row.get("payload")
        session = _provenance(payload.get("id")) if isinstance(payload, dict) else None
        if session is None:
            counts.skipped_rows += 1
        return session
    elif source == "codex" and kind == "response_item":
        payload = row.get("payload")
        session = conversation
        role = payload.get("role") if isinstance(payload, dict) else None
        message = _provenance(payload.get("id")) if isinstance(payload, dict) else None
        if isinstance(payload, dict) and payload.get("type") != "message":
            payload = None
    else:
        counts.skipped_rows += 1
        return conversation

    timestamp = _provenance(row.get("timestamp"))
    if isinstance(payload, dict) and role in ("user", "assistant") and session and timestamp:
        text = _text(source, payload.get("content"), counts)
        if text.strip():
            clean = redact(text).replace("\x00", "�").encode("utf-8", "replace").decode()
            if source == "codex" and message is None:
                # Rollout response items often lack an ID. Keep their identity stable
                # across file copies and rewrites using the event's own fields. Hash
                # only stored values so the ID cannot confirm a guess of a redacted one.
                identity = json.dumps([timestamp, role, clean]).encode("ascii")
                message = "sha256:" + _digest(identity)
            if message:
                counts.imported += conn.execute(
                    """INSERT INTO agent_messages(
                        source, conversation_id, message_id, timestamp, role, text
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT (source, conversation_id, message_id) DO NOTHING""",
                    (source, session, message, timestamp, role, clean),
                ).rowcount
                return conversation

    counts.skipped_rows += 1
    return conversation


def import_agent_logs(db_path: Path, settings: AgentLogs) -> int:
    sources = settings.enabled_sources()
    inputs = [(source, path) for source in sources for path in getattr(settings, source + "_paths")]
    if not inputs:
        return 0

    counts = {source: _Counts() for source in sources}
    failure = "database"
    error = None
    try:
        with db.open_db(db_path) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            for source, path in inputs:
                failure = source
                _import_file(conn, source, path, counts[source])
            failure = "database"
    except db.MigrationWALSetupError:
        error = db.MigrationWALSetupError()
    except (OSError, sqlite3.Error):
        error = OSError(f"agent log import failed ({failure})")
    if error is not None:
        raise error

    for source, result in counts.items():
        if result.oversized_rows:
            logger.warning("%s: skipped %d oversized JSONL rows", source, result.oversized_rows)
        if result.skipped_rows or result.skipped_blocks:
            logger.warning(
                "%s: skipped %d unsupported or malformed rows and %d non-text blocks",
                source,
                result.skipped_rows,
                result.skipped_blocks,
            )
    return sum(result.imported for result in counts.values())


@dataclass(frozen=True)
class Message:
    source: Source
    conversation_id: str
    message_id: str
    timestamp: str
    role: str
    text: str
    text_offset: int


@dataclass(frozen=True)
class MessagePage:
    messages: list[Message]
    truncated: bool = False
    next_cursor: Cursor | None = None


def _message(row: sqlite3.Row, text: str, start: int) -> Message:
    return Message(
        row["source"],
        row["conversation_id"],
        row["message_id"],
        row["timestamp"],
        row["role"],
        text,
        start,
    )


def _utc_microseconds(value: str) -> int:
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        # Older imports accepted any nonblank string. Keep those messages readable.
        return 2**63 - 1
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)
    delta = timestamp - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


class AgentLogSearch:
    def __init__(self, path: Path, settings: AgentLogs):
        self.path = path
        self.sources = settings.enabled_sources()

    def search(
        self, query: str, limit: int = SEARCH_DEFAULT, cursor: Cursor = Cursor()
    ) -> MessagePage:
        if limit < 1:
            raise ValueError("limit must be positive")
        if not self.sources or not (query := db.clip_query(query)) or "\x00" in query:
            # Imported text never contains NUL (it is replaced), and FTS5 rejects it.
            return MessagePage([])
        limit = min(limit, SEARCH_MAX)
        placeholders = ", ".join("?" for _ in self.sources)
        join, predicate, score, parameter = db.literal_match(query, "agent_messages_fts")
        return self._page(
            f"""SELECT s.id FROM agent_messages s {join}
            WHERE s.source IN ({placeholders}) AND {predicate}
            ORDER BY {score}, mika_utc_microseconds(s.timestamp), s.id""",
            (*self.sources, parameter),
            cursor,
            limit,
        )

    def read(self, source: Source, conversation_id: str, cursor: Cursor = Cursor()) -> MessagePage:
        # Imported conversation IDs are never blank, so a blank ID matches nothing.
        if source not in self.sources or not conversation_id.strip():
            return MessagePage([])
        return self._page(
            """SELECT id FROM agent_messages WHERE source=? AND conversation_id=?
            ORDER BY mika_utc_microseconds(timestamp), id""",
            (source, conversation_id),
            cursor,
            SEGMENT_MAX,
        )

    def _page(self, query: str, parameters: tuple, cursor: Cursor, limit: int) -> MessagePage:
        with db.open_db(self.path, read_only=True) as conn:
            conn.create_function("mika_utc_microseconds", 1, _utc_microseconds, deterministic=True)
            conn.execute("BEGIN")
            ids = conn.execute(
                query + " LIMIT ? OFFSET ?", (*parameters, limit + 1, cursor.offset)
            ).fetchall()
            rows = (
                conn.execute("SELECT * FROM agent_messages WHERE id=?", row).fetchone()
                for row in ids
            )
            messages, next_cursor = paginate(rows, cursor, limit, _message)
            return MessagePage(messages, next_cursor is not None, next_cursor)
