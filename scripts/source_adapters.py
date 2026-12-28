#!/usr/bin/env python3
"""Explicit source adapters: convert the bytes of one selected file to bounded plain text.

`convert` is a pure function of those bytes: it opens no file, follows no link or reference and uses no
network. Errors are fixed messages with positions and counts; they never quote the source. Only
`local_capture.py` calls it, for `capture-inspect` and `capture-apply` with `--adapter`.
"""
from __future__ import annotations

import codecs
import csv
from datetime import datetime
from email import errors as email_errors, header as email_header, message_from_bytes, policy
import hashlib
import io
import json
import re
import unicodedata
from typing import Any

ADAPTERS = ("eml", "chat", "structured")
VERSION = 1  # bump when the same input would convert to different text

# eml
MAX_PARTS = 100
MAX_DEPTH = 10
MAX_CONTAINERS = 50  # "multipart/" and "message/" mentions; bounds parser nesting before it runs
MAX_HEADERS = 500
MAX_HEADER_CHARS = 16_384
# chat and structured
MAX_MESSAGES = 5_000
MAX_ROWS = 10_000
MAX_FIELDS = 100
MAX_SELECTED_FIELDS = 50
MAX_FIELD_NAME = 200
MAX_JSON_DEPTH = 20

KEPT_HEADERS = ("From", "To", "Cc", "Date", "Subject", "Message-ID")
_SINGLE_PART_HEADERS = ("content-type", "content-transfer-encoding", "content-disposition")
_TRANSFER_ENCODINGS = {"", "7bit", "8bit", "binary", "quoted-printable", "base64"}
# Python codecs that are not mail charsets; punycode and idna decoding is also quadratic.
_REFUSED_CODECS = {"punycode", "idna", "unicode-escape", "raw-unicode-escape", "undefined"}
_CONTENT_TYPE = re.compile(r"\s*[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+\s*(?:;|\Z)")
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,9})?)?(Z|[+-]\d{2}:?\d{2})\Z")


class AdapterError(ValueError):
    pass


def _lines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _has_control(text: str) -> bool:
    """A control or line-separator character (tab excepted) that could forge a line of the stored text."""
    return any(char != "\t" and unicodedata.category(char) in {"Cc", "Zl", "Zp"} for char in text)


def _utf8(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise AdapterError("this adapter needs valid UTF-8 text") from None


# --- eml -----------------------------------------------------------------------------------------

def _decode(data: bytes, charset: str) -> str:
    try:
        codec = codecs.lookup(charset.split("*")[0]).name
        if codec in _REFUSED_CODECS:
            raise LookupError
        return data.decode(codec)
    except (LookupError, ValueError):
        raise AdapterError("a text part or header does not decode with its declared charset") from None


def _header_value(raw: str) -> str:
    if len(raw) > MAX_HEADER_CHARS:
        raise AdapterError(f"a kept header exceeds {MAX_HEADER_CHARS} characters")
    # Undeclared 8-bit header bytes must be UTF-8 (RFC 6532).
    text = _utf8(raw.encode("ascii", "surrogateescape"))
    chunks = email_header.decode_header(text.replace("\r", "").replace("\n", "").strip())
    value = "".join(chunk if isinstance(chunk, str) else
                    # decode_header itself encodes the unencoded runs with raw-unicode-escape and no charset.
                    chunk.decode("raw-unicode-escape") if charset is None else _decode(chunk, charset)
                    for chunk, charset in chunks)
    if _has_control(value):
        raise AdapterError("a header decodes to a control character or line break")
    return value


def _eml(data: bytes) -> tuple[str, dict[str, int]]:
    data = data.removeprefix(codecs.BOM_UTF8)
    if data.startswith(b"From "):
        raise AdapterError("this looks like an mbox file; export one message as .eml")
    lowered = data.lower()
    if lowered.count(b"multipart/") + lowered.count(b"message/") > MAX_CONTAINERS:
        raise AdapterError(f"the message mentions more than {MAX_CONTAINERS} multipart or nested message types")
    message = message_from_bytes(data, policy=policy.compat32)
    headers = list(message.raw_items())
    if len(headers) > MAX_HEADERS:
        raise AdapterError(f"the message has more than {MAX_HEADERS} headers")
    kept = []
    for name in KEPT_HEADERS:
        values = [value for key, value in headers if key.lower() == name.lower()]
        if len(values) > 1:
            raise AdapterError(f"the message repeats the {name} header")
        if not values and name in {"From", "Date"}:
            raise AdapterError("this is not an email message: the From and Date headers are required")
        kept.extend((name, _header_value(value)) for value in values)
    counts = {"omittedHeaders": len(headers) - len(kept), "attachments": 0, "inlineImages": 0,
              "htmlParts": 0, "nestedMessages": 0, "otherParts": 0}
    bodies: list[str] = []
    parts = 0

    def refuse_defects(part) -> None:
        if part.defects:  # compat32 records only structural and transfer-encoding defects
            raise AdapterError("malformed MIME structure or encoding")

    def walk(part, depth: int) -> None:
        nonlocal parts
        parts += 1
        if parts > MAX_PARTS:
            raise AdapterError(f"the message has more than {MAX_PARTS} MIME parts")
        if depth > MAX_DEPTH:
            raise AdapterError(f"MIME parts are nested more than {MAX_DEPTH} deep")
        if any(len(part.get_all(name, [])) > 1 for name in _SINGLE_PART_HEADERS):
            raise AdapterError("a MIME part repeats a Content- header")
        refuse_defects(part)
        # The parser reads an invalid type as text/plain, which would store attachments or raw MIME as the body.
        if "content-type" in part and not _CONTENT_TYPE.match(str(part["content-type"])):
            raise AdapterError("a MIME part has an invalid Content-Type")
        maintype = part.get_content_maintype()
        if maintype == "message":  # nested or external messages are counted, never opened
            counts["nestedMessages"] += 1
            return
        if part.is_multipart():
            for child in part.get_payload():
                walk(child, depth + 1)
            return
        disposition = part.get_content_disposition()
        if disposition not in {None, "inline"}:
            counts["attachments"] += 1
        elif maintype == "image":
            counts["inlineImages"] += 1
        elif part.get_filename() is not None:
            counts["attachments"] += 1
        elif part.get_content_type() == "text/html":
            counts["htmlParts"] += 1
        elif part.get_content_type() == "text/plain":
            encoding = str(part.get("content-transfer-encoding", "")).strip().lower()
            if encoding not in _TRANSFER_ENCODINGS:
                raise AdapterError("a text part uses an unsupported transfer encoding")
            body = part.get_payload(decode=True)
            refuse_defects(part)
            charset = part.get_content_charset()
            bodies.append(_lines(_decode(body, charset or "utf-8")))
        else:
            counts["otherParts"] += 1

    walk(message, 0)
    if counts["htmlParts"] and not any(body.strip() for body in bodies):
        raise AdapterError("HTML-only message: HTML is not converted; save the text you want as a plain-text file")
    if not bodies:
        raise AdapterError("the message has no plain-text body")
    text = "".join(f"{name}: {value}\n" for name, value in kept) + "\n" + "\n\n".join(bodies)
    return text, counts


# --- JSON shared by chat and structured ----------------------------------------------------------

def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise AdapterError("a JSON object repeats a key")
    return result


class _Number(str):
    """A JSON number kept exactly as written."""


def _constant(_value: str) -> None:
    raise AdapterError("JSON NaN and Infinity are not supported")


def _json(text: str) -> Any:
    depth = 0
    # Count brackets outside strings before the recursive decoder sees them.
    for bracket in re.findall(r"[\[\]{}]", re.sub(r'"(?:[^"\\]|\\.)*+"?', "", text)):
        depth += 1 if bracket in "[{" else -1
        if depth > MAX_JSON_DEPTH:
            raise AdapterError(f"JSON is nested more than {MAX_JSON_DEPTH} deep")
    try:
        return json.loads(text, object_pairs_hook=_unique, parse_int=_Number, parse_float=_Number,
                          parse_constant=_constant)
    except json.JSONDecodeError as exc:
        raise AdapterError(f"invalid JSON at line {exc.lineno}, column {exc.colno}") from None


# --- chat ----------------------------------------------------------------------------------------

def _chat(data: bytes) -> tuple[str, dict[str, int]]:
    document = _json(_utf8(data))
    omitted = 0
    if isinstance(document, dict):
        omitted = len(document) - ("messages" in document)
        document = document.get("messages")
    if not isinstance(document, list) or not document:
        raise AdapterError("chat input is a nonempty list of messages, or an object with that list in 'messages'")
    if len(document) > MAX_MESSAGES:
        raise AdapterError(f"the chat has more than {MAX_MESSAGES} messages")
    blocks = []
    for number, message in enumerate(document, 1):
        if not isinstance(message, dict):
            raise AdapterError(f"message {number} is not an object")
        author, body, stamp = message.get("author"), message.get("text"), message.get("timestamp")
        # `type(...) is str`: a number kept as written is not a string.
        if type(author) is not str or not author.strip() or _has_control(author):
            raise AdapterError(f"message {number}: 'author' must be a nonempty single-line string")
        if type(body) is not str:
            raise AdapterError(f"message {number}: 'text' must be a string")
        if stamp is not None:
            try:
                if type(stamp) is not str or not _TIMESTAMP.match(stamp):
                    raise ValueError
                datetime.fromisoformat(stamp)
            except ValueError:
                raise AdapterError(f"message {number}: 'timestamp' must be ISO 8601 with a time zone") from None
        omitted += len(message.keys() - {"author", "text", "timestamp"})
        # The indentation keeps message text from looking like another message's first line.
        indented = "".join(f"  {line}\n" for line in _lines(body).split("\n"))
        blocks.append(f"[{stamp or 'no timestamp'}] {author}\n{indented}")
    return "\n".join(blocks), {"messages": len(blocks), "omittedFields": omitted}


# --- structured ----------------------------------------------------------------------------------

def _csv_records(text: str) -> tuple[list[str], list[dict[str, str]]]:
    try:
        rows = []
        for row in csv.reader(io.StringIO(text, newline=""), strict=True):
            rows.append(row)
            if len(rows) > MAX_ROWS + 1:
                raise AdapterError(f"more than {MAX_ROWS} records")
    except csv.Error:
        raise AdapterError("invalid CSV quoting or an oversized CSV field") from None
    while rows and not rows[-1]:
        rows.pop()
    if not rows:
        raise AdapterError("CSV needs a header row")
    header = rows[0]
    if len(header) > MAX_FIELDS:
        raise AdapterError(f"more than {MAX_FIELDS} fields")
    if len(set(header)) != len(header):
        raise AdapterError("the CSV header repeats a name")
    for number, row in enumerate(rows[1:], 1):
        if len(row) != len(header):
            raise AdapterError(f"record {number} does not have as many values as the header")
    return header, [dict(zip(header, row)) for row in rows[1:]]


def _json_records(text: str, *, lines: bool) -> tuple[list[str], list[dict[str, Any]]]:
    if lines:
        # Split on LF only: U+2028 is legal inside a JSON string.
        documents = [line for line in text.split("\n") if line.strip()]
        if len(documents) > MAX_ROWS:
            raise AdapterError(f"more than {MAX_ROWS} records")
        records = []
        for number, line in enumerate(documents, 1):
            try:
                records.append(_json(line))
            except AdapterError as exc:
                raise AdapterError(f"record {number}: {exc}") from None
    else:
        records = _json(text)
        if not isinstance(records, list):
            raise AdapterError("a .json file must hold an array of records")
        if len(records) > MAX_ROWS:
            raise AdapterError(f"more than {MAX_ROWS} records")
    names: dict[str, None] = {}
    for number, record in enumerate(records, 1):
        if not isinstance(record, dict) or any(isinstance(value, (dict, list)) for value in record.values()):
            raise AdapterError(f"record {number} is not a flat object")
        if len(record) > MAX_FIELDS:
            raise AdapterError(f"record {number} has more than {MAX_FIELDS} fields")
        names.update(dict.fromkeys(record))
    return list(names), records


def _structured(data: bytes, suffix: str, fields: tuple[str, ...]) -> tuple[str, dict[str, int]]:
    if (not fields or len(fields) > MAX_SELECTED_FIELDS or len(set(fields)) != len(fields)
            or any(len(name) > MAX_FIELD_NAME or _has_control(name) for name in fields)):
        raise AdapterError(f"name 1 to {MAX_SELECTED_FIELDS} different fields with --field "
                           f"(single-line, at most {MAX_FIELD_NAME} characters)")
    if suffix not in {".csv", ".json", ".jsonl", ".ndjson"}:
        raise AdapterError("the structured adapter reads .csv, .json, .jsonl or .ndjson files")
    text = _utf8(data)
    names, records = (_csv_records(text) if suffix == ".csv"
                      else _json_records(text, lines=suffix != ".json"))
    if not records:
        raise AdapterError("no records")
    blocks = []
    for number, record in enumerate(records, 1):
        block = [f"record {number}\n"]
        for position, name in enumerate(fields, 1):
            if name not in record:
                raise AdapterError(f"record {number} lacks the field named by --field number {position}")
            value = record[name]
            value = ("null" if value is None else "true" if value is True else
                     "false" if value is False else str(value))
            # Continuation lines are indented further than field lines.
            block.append(f"  {name}: " + _lines(value).replace("\n", "\n    ") + "\n")
        blocks.append("".join(block))
    return "\n".join(blocks), {"records": len(records), "omittedFields": len(set(names) - set(fields))}


# -------------------------------------------------------------------------------------------------

def convert(adapter: str, data: bytes, *, suffix: str, fields: tuple[str, ...], limit: int) -> tuple[bytes, dict[str, Any]]:
    """Return the payload to capture and a content-free report about it.

    The caller has already bounded `data` and refused NUL bytes. `suffix` is used by `structured` only.
    """
    original = hashlib.sha256(data).hexdigest()
    try:
        if adapter == "eml":
            text, counts = _eml(data)
        elif adapter == "chat":
            text, counts = _chat(data)
        else:
            text, counts = _structured(data, suffix.lower(), fields)
        if "\x00" in text:
            raise AdapterError("the converted text would contain a NUL character")
        payload = (f"source-adapter: {adapter}\nadapter-version: {VERSION}\noriginal-sha256: {original}\n\n"
                   f"{text.rstrip(chr(10))}\n").encode("utf-8")
    except AdapterError:
        raise
    except Exception as exc:
        # The standard-library parsers can raise on hostile input; their messages may quote it.
        kind = "MIME" if isinstance(exc, email_errors.MessageError) else "input"
        raise AdapterError(f"the {kind} could not be parsed safely") from None
    if len(payload) > limit:
        raise AdapterError(f"the converted text exceeds the {limit}-byte per-file limit")
    return payload, {"name": adapter, "version": VERSION, "originalHash": original,
                     "originalBytes": len(data), "counts": counts}
