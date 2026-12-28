from __future__ import annotations

import base64
from email.message import EmailMessage
import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from module_loading import load_source
MODULE = load_source("source_adapters_capture_test", str(ROOT / "scripts/local_capture.py"))
ADAPTERS = MODULE.ADAPTERS
BASE = b"From: Ann <ann@example.test>\nDate: Mon, 06 Jan 2025 10:00:00 +0000\n"

_AUDIT: list | None = None


def _audit(event, args):
    if _AUDIT is not None and (event == "open" or event.startswith(("socket.", "os.scandir", "os.listdir", "subprocess."))):
        _AUDIT.append((event, args[0] if args else None))


sys.addaudithook(_audit)


def convert(adapter, data, *, suffix="", fields=()):
    payload, report = ADAPTERS.convert(adapter, data, suffix=suffix, fields=fields, limit=MODULE.MAX_SOURCE_BYTES)
    header, _, text = payload.decode("utf-8").partition("\n\n")
    assert header == (f"source-adapter: {adapter}\nadapter-version: 1\n"
                      f"original-sha256: {hashlib.sha256(data).hexdigest()}"), header
    return text, report["counts"]


def mail(attachment: bytes = b"PRIVATE-ATTACHMENT", body: str = "Plain body line\n") -> bytes:
    message = EmailMessage()
    message["From"] = "Ann Example <ann@example.test>"
    message["To"] = "bob@example.test"
    message["Cc"] = "carol@example.test"
    message["Bcc"] = "hidden@example.test"
    message["Date"] = "Mon, 06 Jan 2025 10:00:00 +0000"
    message["Subject"] = "Planning"
    message["Message-ID"] = "<1@example.test>"
    message["Received"] = "from secret-host.example.test"
    message["X-Private"] = "PRIVATE-HEADER"
    message.set_content(body)
    message.add_alternative("<p>PRIVATE-HTML</p>", subtype="html")
    message.add_attachment(attachment, maintype="application", subtype="octet-stream", filename="PRIVATE-NAME.bin")
    message.set_boundary("outer")
    return message.as_bytes()


class EmlTests(unittest.TestCase):
    def refused(self, data: bytes, pattern: str):
        with self.assertRaisesRegex(ADAPTERS.AdapterError, pattern) as caught:
            convert("eml", data)
        self.assertNotIn("CANARY", str(caught.exception))

    def test_keeps_listed_headers_and_plain_text_and_counts_the_rest(self):
        text, counts = convert("eml", mail())
        self.assertEqual(text, "From: Ann Example <ann@example.test>\nTo: bob@example.test\n"
                               "Cc: carol@example.test\nDate: Mon, 06 Jan 2025 10:00:00 +0000\n"
                               "Subject: Planning\nMessage-ID: <1@example.test>\n\nPlain body line\n")
        for private in ("hidden@", "secret-host", "PRIVATE"):
            self.assertNotIn(private, text)
        # Bcc, Received, X-Private, MIME-Version and Content-Type.
        self.assertEqual(counts, {"omittedHeaders": 5, "attachments": 1, "inlineImages": 0, "htmlParts": 1,
                                  "nestedMessages": 0, "otherParts": 0})

    def test_inline_images_nested_messages_external_references_and_other_parts_are_left_out(self):
        data = (BASE + b"Content-Type: multipart/mixed; boundary=b\n\n--b\n\nshown\n"
                b"--b\nContent-Type: image/png\nContent-Disposition: inline\n\nPRIVATE\n"
                b"--b\nContent-Type: message/rfc822\n\nBcc: PRIVATE@example.test\nSubject: PRIVATE\n\nPRIVATE\n"
                b"--b\nContent-Type: message/external-body; access-type=local-file; name=\"/etc/passwd\"\n\n\n"
                b"--b\nContent-Type: text/plain\nContent-Disposition: attachment\n\nPRIVATE\n"
                b"--b\nContent-Type: text/plain; name=notes.txt\n\nPRIVATE\n"
                b"--b\nContent-Type: text/calendar\n\nPRIVATE\n--b--\n")
        text, counts = convert("eml", data)
        self.assertTrue(text.endswith("\nshown\n"))
        self.assertNotIn("PRIVATE", text)
        self.assertEqual((counts["inlineImages"], counts["nestedMessages"], counts["attachments"],
                          counts["otherParts"]), (1, 2, 2, 1))

    def test_charsets_encoded_words_transfer_encodings_bom_and_line_endings(self):
        cases = (
            (b"Content-Type: text/plain; charset=iso-8859-1\nContent-Transfer-Encoding: 8bit\n\ncaf\xe9\n", "café"),
            (b"Content-Type: text/plain; charset=utf-8\nContent-Transfer-Encoding: quoted-printable\n\ncaf=C3=A9\n", "café"),
            (b"Content-Type: text/plain; charset=utf-8\nContent-Transfer-Encoding: base64\n\n"
             + base64.b64encode("café".encode()) + b"\n", "café"),
            (b"\n" + "café".encode() + b"\n", "café"),
        )
        for rest, body in cases:
            with self.subTest(rest=rest):
                self.assertTrue(convert("eml", BASE + rest)[0].endswith(f"\n{body}\n"))
        # A character split across two encoded words, and undeclared UTF-8 header bytes (RFC 6532).
        data = BASE + (b"Subject: =?utf-8?q?caf=C3?=\n =?utf-8?q?=A9?= literal\nTo: Jos\xc3\xa9 <j@example.test>\n\nx\n")
        text = convert("eml", data)[0]
        self.assertIn("Subject: café literal\n", text)
        self.assertIn("To: José <j@example.test>\n", text)
        plain = BASE + b"Subject: long\n folded\n\nfirst\nsecond\n"
        crlf = b"\xef\xbb\xbf" + plain.replace(b"\n", b"\r\n")
        self.assertEqual(convert("eml", plain)[0], convert("eml", crlf)[0])
        self.assertEqual(convert("eml", plain), convert("eml", plain))

    def test_html_only_and_bodyless_messages_are_refused(self):
        self.refused(BASE + b"Content-Type: text/html\n\n<p>CANARY</p>\n", "HTML-only")
        self.refused(BASE + b"Content-Type: multipart/alternative; boundary=b\n\n--b\n\n \n--b\n"
                            b"Content-Type: text/html\n\n<p>CANARY</p>\n--b--\n", "HTML-only")
        self.refused(BASE + b"Content-Type: application/pdf\n\nCANARY\n", "no plain-text body")

    def test_malformed_and_ambiguous_input_is_refused_without_quoting_it(self):
        multipart = BASE + b"Content-Type: multipart/mixed; boundary=b\n\n"
        for data, pattern in (
            (multipart + b"--b\n\nCANARY\n", "malformed"),
            (multipart + b"CANARY\n", "malformed"),
            (BASE + b"Content-Type: multipart/mixed\n\n--b\n\nCANARY\n", "malformed"),
            # A line without a colon would turn the headers after it into body text.
            (BASE + b"CANARY broken\nBcc: hidden@example.test\n\nbody\n", "malformed"),
            (BASE + b"Content-Transfer-Encoding: base64\n\n!!!!CANARY\n", "malformed"),
            (BASE + b"Content-Transfer-Encoding: CANARY\n\nx\n", "transfer encoding"),
            (BASE + b"Content-Type: text/plain; charset=CANARY\n\nx\n", "charset"),
            (BASE + b"Content-Type: text/plain; charset=punycode\n\nabc-", "charset"),
            (BASE + b"Content-Type: text/plain; charset=unicode_escape\n\nCANARY\\n", "charset"),
            (BASE + b"Content-Type: text/plain; charset=us-ascii\n\nCANARY\xe9\n", "charset"),
            (BASE + b"Subject: =?CANARY?q?a?=\n\nx\n", "charset"),
            (BASE + b"Subject: CANARY\xe9\n\nx\n", "UTF-8"),
            (BASE + b"Subject: =?utf-8?b?a?= CANARY\n\nx\n", "parsed safely"),
            (BASE + b"Subject: =?utf-8?q?a=0ABcc:_CANARY?=\n\nx\n", "line break"),
            (BASE + b"Subject: =?utf-8?q?a=00?=\n\nx\n", "control character"),
            (BASE + b"From: CANARY@example.test\n\nx\n", "repeats the From"),
            (BASE + b"Content-Type: text/plain\nContent-Type: text/html\n\nx\n", "repeats a Content"),
            (b"Date: now\n\nCANARY\n", "not an email"),
            (b"From: a@example.test\n\nCANARY\n", "not an email"),
            (b'[{"author": "CANARY", "text": "x"}]', "not an email|malformed"),
            (b"plain CANARY notes\n", "not an email|malformed"),
            (b"From ann@example.test Mon Jan 6 2025\n" + BASE + b"\nCANARY\n", "mbox"),
            (BASE + b"\nCANARY\x00\n", "would contain a NUL"),
            (BASE + b"Content-Transfer-Encoding: base64\n\n" + base64.b64encode(b"a\x00b") + b"\n", "NUL"),
        ):
            with self.subTest(data=data):
                self.refused(data, pattern)

    def test_an_invalid_content_type_never_turns_other_content_into_the_body(self):
        parts = (b"\n--b\nContent-Type: %s\n\nCANARY\n--b\nContent-Type: text/plain\n\nBody\n--b--\n")
        for value in (b"html", b"application.pdf", b"text/plain charset=utf-8", b"a/b/c", b"/", b""):
            with self.subTest(nested=value):
                self.refused(BASE + b"Content-Type: multipart/mixed; boundary=b\n" + parts % value, "invalid Content-Type")
        for value in (b"multipart; boundary=b", b"mixed", b""):
            with self.subTest(top=value):
                self.refused(BASE + b"Content-Type: " + value + b"\n" + parts % b"application/pdf", "invalid Content-Type")
        text, _ = convert("eml", BASE + b"Content-Type: multipart/mixed;\n boundary=b\n" + parts % b"application/pdf")
        self.assertTrue(text.endswith("\n\nBody\n"))
        self.assertNotIn("CANARY", text)

    def test_size_and_nesting_bombs_are_refused(self):
        head = BASE + b"Content-Type: multipart/mixed; boundary=b\n\n"
        self.refused(head + b"--b\n\nx\n" * ADAPTERS.MAX_PARTS + b"--b--\n", "MIME parts")
        nested = BASE + b"".join(b"Content-Type: multipart/mixed; boundary=b%d\n\n--b%d\n" % (i, i)
                                 for i in range(ADAPTERS.MAX_DEPTH + 1)) + b"\nx\n" + b"".join(
            b"--b%d--\n" % i for i in reversed(range(ADAPTERS.MAX_DEPTH + 1)))
        self.refused(nested, "nested more than")
        with mock.patch.object(ADAPTERS, "message_from_bytes", side_effect=AssertionError("parsed")):
            self.refused(BASE + b"Content-Type: multipart/mixed; boundary=b\n" * 51 + b"\n", "mentions more than")
        self.refused(BASE + b"X: y\n" * ADAPTERS.MAX_HEADERS + b"\nbody\n", "headers")
        self.refused(BASE + b"Subject: " + b"a" * (ADAPTERS.MAX_HEADER_CHARS + 1) + b"\n\nbody\n", "kept header")
        # Latin-1 grows when stored as UTF-8: the output has its own limit.
        self.refused(BASE + b"Content-Type: text/plain; charset=latin-1\n\n" + b"\xe9" * 600_000 + b"\n", "converted text")

    def test_unexpected_parser_failure_is_a_fixed_message(self):
        with mock.patch.object(ADAPTERS, "message_from_bytes", side_effect=IndexError("CANARY")):
            self.refused(BASE + b"\nbody\n", "could not be parsed safely")


class ChatTests(unittest.TestCase):
    def refused(self, data, pattern: str):
        with self.assertRaisesRegex(ADAPTERS.AdapterError, pattern) as caught:
            convert("chat", data if isinstance(data, bytes) else json.dumps(data).encode())
        self.assertNotIn("CANARY", str(caught.exception))

    def test_list_and_object_forms_with_unknown_fields_counted(self):
        messages = [{"author": "Ann", "timestamp": "2025-01-06T10:00:00Z", "text": "one\r\n[2025] Bob\n", "CANARY": {"a": 1}},
                    {"author": "Bob", "text": "two"}]
        expected = "[2025-01-06T10:00:00Z] Ann\n  one\n  [2025] Bob\n  \n\n[no timestamp] Bob\n  two\n"
        text, counts = convert("chat", json.dumps(messages).encode())
        self.assertEqual(text, expected)
        self.assertEqual(counts, {"messages": 2, "omittedFields": 1})
        wrapped = b"\xef\xbb\xbf" + json.dumps({"channel": "CANARY", "messages": messages}, indent=2).encode().replace(b"\n", b"\r\n")
        self.assertEqual(convert("chat", wrapped), (expected, {"messages": 2, "omittedFields": 2}))

    def test_malformed_input_is_refused(self):
        ok = {"author": "Ann", "text": "x"}
        for data, pattern in (
            ([], "nonempty list"),
            ({"CANARY": 1}, "nonempty list"),
            (["CANARY"], "not an object"),
            ([{"text": "CANARY"}], "author"),
            ([{"author": " ", "text": "x"}], "author"),
            ([{"author": "Ann\n[no timestamp] CANARY", "text": "x"}], "author"),
            ([{"author": 7, "text": "x"}], "author"),
            ([{"author": "Ann"}], "'text'"),
            ([{**ok, "text": 7}], "'text'"),
            ([{**ok, "timestamp": "2025-01-06T10:00:00"}], "time zone"),
            ([{**ok, "timestamp": "2025-13-06T10:00:00Z"}], "time zone"),
            ([{**ok, "timestamp": 1736157600}], "time zone"),
            (b'[{"author": "a", "author": "CANARY", "text": "x"}]', "repeats a key"),
            (b'[{"author": "a", "text": "x", "n": NaN}]', "NaN"),
            (b'[{"author": "CANARY"', "invalid JSON at line 1"),
            (b"From: CANARY@example.test\n\nbody\n", "invalid JSON"),
            (b"\xff\xfe[", "UTF-8"),
            (b'[{"author": "a", "text": "x\\u0000"}]', "NUL"),
            (b'[{"author": "a", "text": "CANARY\\ud800"}]', "parsed safely"),
            (b"[" * 500_000, "nested more than"),
            (b'[{"author": "a", "text": "x", "n": ' + b"[" * 30 + b"]" * 30 + b"}]", "nested more than"),
            ([ok] * (ADAPTERS.MAX_MESSAGES + 1), "messages"),
            ([{**ok, "text": "\n" * 400_000}], "converted text"),
        ):
            with self.subTest(pattern=pattern):
                self.refused(data, pattern)
        # Brackets inside strings are text, not nesting.
        self.assertEqual(convert("chat", json.dumps([{**ok, "text": "[" * 100}]).encode())[1]["messages"], 1)


class StructuredTests(unittest.TestCase):
    def run_one(self, data: bytes, suffix: str, *fields: str):
        return convert("structured", data, suffix=suffix, fields=fields)

    def refused(self, data: bytes, suffix: str, pattern: str, fields=("name",)):
        with self.assertRaisesRegex(ADAPTERS.AdapterError, pattern) as caught:
            self.run_one(data, suffix, *fields)
        self.assertNotIn("CANARY", str(caught.exception))

    def test_csv_json_and_json_lines_keep_only_named_fields_in_the_named_order(self):
        text, counts = self.run_one(b'\xef\xbb\xbfname,CANARY,note\r\nAnn,PRIVATE,"a\r\nrecord 2"\r\nBob,PRIVATE,\r\n\r\n',
                                    ".CSV", "note", "name")
        self.assertEqual(text, "record 1\n  note: a\n    record 2\n  name: Ann\n\nrecord 2\n  note: \n  name: Bob\n")
        self.assertEqual(counts, {"records": 2, "omittedFields": 1})
        lines = ('{"a": 1.10, "b": true, "c": null, "d": "x\u2028y", "CANARY": "PRIVATE"}\n\n'
                 '{"a": 12345678901234567890, "b": false, "c": "", "d": "z", "other": 1}\n').encode()
        expected = ("record 1\n  a: 1.10\n  b: true\n  c: null\n  d: x\u2028y\n\n"
                    "record 2\n  a: 12345678901234567890\n  b: false\n  c: \n  d: z\n")
        for suffix in (".jsonl", ".ndjson"):
            text, counts = self.run_one(lines, suffix, "a", "b", "c", "d")
            self.assertEqual((text, counts), (expected, {"records": 2, "omittedFields": 2}))
        array = json.dumps([{"name": "Ann", "CANARY": "PRIVATE"}]).encode()
        self.assertEqual(self.run_one(array, ".json", "name")[0], "record 1\n  name: Ann\n")

    def test_missing_nested_duplicate_ragged_and_oversized_input_is_refused(self):
        for data, suffix, pattern in (
            (b"other\nCANARY\n", ".csv", "number 1"),
            (b'{"name": "a"}\n{"CANARY": 1}\n', ".jsonl", "record 2 lacks"),
            (b'[{"name": {"CANARY": 1}}]', ".json", "record 1 is not a flat"),
            (b'[{"name": "a", "extra": [1]}]', ".json", "record 1 is not a flat"),
            (b'["CANARY"]', ".json", "record 1 is not a flat"),
            (b'{"name": "CANARY"}', ".json", "array"),
            (b"name,name\nCANARY,b\n", ".csv", "repeats a name"),
            (b'{"name": "a", "name": "CANARY"}\n', ".jsonl", "record 1: a JSON object repeats"),
            (b"name,x\nCANARY\n", ".csv", "record 1 does not have"),
            (b"name\nCANARY,extra\n", ".csv", "record 1 does not have"),
            (b"name\n\nCANARY\n", ".csv", "record 1 does not have"),
            (b'name\n"CANARY\n', ".csv", "invalid CSV"),
            (b'name\n"a"CANARY\n', ".csv", "invalid CSV"),
            (b"name\n" + b"x" * 200_000 + b"\n", ".csv", "oversized CSV field"),
            (b"name\n", ".csv", "no records"),
            (b"\n", ".csv", "header row"),
            (b"name\n" + b"x\n" * (ADAPTERS.MAX_ROWS + 1), ".csv", "records"),
            (b'{"name":1}\n' * (ADAPTERS.MAX_ROWS + 1), ".jsonl", "records"),
            (json.dumps([{"name": 1}] * (ADAPTERS.MAX_ROWS + 1)).encode(), ".json", "records"),
            (",".join(f"f{i}" for i in range(ADAPTERS.MAX_FIELDS + 1)).encode() + b"\n", ".csv", "fields"),
            (json.dumps([{f"f{i}": 1 for i in range(ADAPTERS.MAX_FIELDS + 1)}]).encode(), ".json", "fields"),
            (b"name\nCANARY\n", ".txt", "reads .csv"),
            (b"name\nCANARY\x00\n", ".csv", "NUL"),
            (b"name\n\xffCANARY\n", ".csv", "UTF-8"),
        ):
            with self.subTest(data=data[:60], suffix=suffix):
                self.refused(data, suffix, pattern)
        data = b"name\nCANARY\n"
        for fields in ((), ("name", "name"), ("a\nb",), ("x" * 201,), tuple(map(str, range(51)))):
            with self.subTest(fields=fields[:3]):
                self.refused(data, ".csv", "name 1 to 50 different fields", fields)


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.vault = self.root / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        self.inbox = self.root / "private-inbox"
        self.inbox.mkdir()
        self.source = self.inbox / "message.eml"
        self.source.write_bytes(mail())
        self.config = self.root / "properties.json"
        self.config.write_text(json.dumps({"vaultPath": str(self.vault)}), encoding="utf-8")

    def inspect(self, source=None, **kwargs):
        return MODULE.inspect(self.vault, [source or self.source], self.config, **{"adapter": "eml", **kwargs})

    def apply(self, review, **kwargs):
        return MODULE.apply(self.vault, [self.source], self.config, review["planHash"], **{"adapter": "eml", **kwargs})

    def captured(self):
        return sorted((self.vault / ".raw").rglob("*"))

    def test_preview_shows_exactly_what_apply_stores_and_prints_no_content_by_default(self):
        review = self.inspect()
        rendered = json.dumps(review)
        for private in ("Plain body", "ann@example", "private-inbox", "PRIVATE"):
            self.assertNotIn(private, rendered)
        shown = self.inspect(show_text=True)
        self.assertEqual(shown["planHash"], review["planHash"])
        self.assertFalse((self.vault / ".raw").exists())
        self.assertFalse((self.vault / ".vault-meta").exists())
        result = self.apply(review)
        stored = (self.vault / result["targets"][0]).read_bytes()
        self.assertEqual(stored, shown["sources"][0]["text"].encode("utf-8"))
        self.assertEqual(stored, ADAPTERS.convert("eml", self.source.read_bytes(), suffix=".eml", fields=(),
                                                  limit=MODULE.MAX_SOURCE_BYTES)[0])
        info = result["sources"][0]["adapter"]
        self.assertEqual((info["name"], info["originalBytes"], info["counts"]["attachments"]),
                         ("eml", len(self.source.read_bytes()), 1))
        self.assertEqual(result["sourceBytes"], len(stored))

    def test_resubmission_is_identical_and_a_changed_omitted_attachment_is_changed(self):
        review = self.inspect()
        self.assertEqual(review["sources"][0]["submission"], "new")
        first = self.apply(review)
        again = self.inspect()
        self.assertEqual((again["noop"], again["sources"][0]["submission"]), (True, "identical"))
        before = {path: path.read_bytes() for path in self.captured() if path.is_file()}
        self.source.write_bytes(mail(attachment=b"another attachment"))
        changed = self.inspect()
        self.assertEqual((changed["noop"], changed["sources"][0]["submission"]), (False, "changed"))
        self.assertEqual(changed["sources"][0]["earlierContentHashes"], [first["sources"][0]["contentHash"]])
        self.apply(changed)
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        # The same file without the adapter stores other bytes, so it is another revision of this path.
        self.source.write_bytes(b"plain text now\n")
        raw = MODULE.inspect(self.vault, [self.source], self.config)
        self.assertEqual((raw["sources"][0]["submission"], raw["sources"][0]["earlierContentCount"]), ("changed", 2))

    def test_a_file_changed_after_inspect_is_refused_without_writes(self):
        review = self.inspect()
        self.source.write_bytes(mail(attachment=b"changed after review"))
        with self.assertRaisesRegex(MODULE.CaptureError, "approval hash"):
            self.apply(review)
        self.assertFalse((self.vault / ".raw").exists())

    def test_fields_and_adapter_are_bound_to_the_approval(self):
        self.source = self.inbox / "people.csv"
        self.source.write_bytes(b"name,email\nAnn,ann@example.test\n")
        review = self.inspect(adapter="structured", fields=("name",))
        with self.assertRaisesRegex(MODULE.CaptureError, "approval hash"):
            self.apply(review, adapter="structured", fields=("name", "email"))
        with self.assertRaisesRegex(MODULE.CaptureError, "approval hash"):
            self.apply(review, adapter=None)
        self.assertFalse((self.vault / ".raw").exists())

    def test_adapter_options_are_refused_where_they_do_not_apply(self):
        for kwargs, pattern in (({"adapter": None, "fields": ("a",)}, "structured"),
                                ({"adapter": "eml", "fields": ("a",)}, "structured"),
                                ({"adapter": "other"}, "unknown"),
                                ({"adapter": None, "show_text": True}, "adapter")):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(MODULE.CaptureError, pattern):
                self.inspect(**kwargs)

    def test_refusals_name_the_selection_position_not_the_path_or_content(self):
        bad = self.inbox / "CANARY.eml"
        bad.write_bytes(b"CANARY not mail\n")
        with self.assertRaisesRegex(MODULE.CaptureError, "selected source 2: ") as caught:
            MODULE.inspect(self.vault, [self.source, bad], self.config, adapter="eml")
        missing = self.inbox / "CANARY-missing.eml"
        with self.assertRaisesRegex(MODULE.CaptureError, "cannot read selected source") as absent:
            self.inspect(missing)
        for error in (caught, absent):
            self.assertNotIn("CANARY", str(error.exception))
            self.assertNotIn("private-inbox", str(error.exception))

    def test_converted_total_limit(self):
        limit = len(mail()) + 1
        source = self.inbox / "chat.json"
        source.write_text(json.dumps([{"author": "a", "text": "\n" * 100}]), encoding="utf-8")
        with mock.patch.object(MODULE, "MAX_TOTAL_BYTES", source.stat().st_size + 1):
            self.assertLess(source.stat().st_size, limit)
            with self.assertRaisesRegex(MODULE.CaptureError, "converted sources exceed"):
                self.inspect(source, adapter="chat")

    def test_secret_scan_reads_the_converted_text_before_anything_is_written(self):
        token = "ghp_" + "A1b2C3d4E5" * 4
        self.source.write_bytes(BASE + b"Content-Transfer-Encoding: base64\n\n"
                                + base64.b64encode(f"token {token}\n".encode()) + b"\n")
        review = self.inspect()
        self.assertFalse((self.vault / ".raw").exists())
        self.assertEqual(len(review["warnings"]), 1)
        self.assertIn("GitHub token", review["warnings"][0])
        self.assertNotIn(token, json.dumps(review))
        # Only stored text is scanned: an omitted header is neither stored nor reported.
        self.source.write_bytes(BASE + f"X-Key: {token}\n\nbody\n".encode())
        self.assertNotIn("warnings", self.inspect())

    def test_a_conflicting_target_is_refused(self):
        review = self.inspect()
        target = self.vault / review["targets"][0]
        target.parent.mkdir(parents=True)
        target.write_text("user file\n", encoding="utf-8")
        for action in (self.inspect, lambda: self.apply(review)):
            with self.assertRaisesRegex(MODULE.CaptureError, "drifted"):
                action()
        self.assertEqual(target.read_text(encoding="utf-8"), "user file\n")
        self.assertEqual(len(self.captured()), 2)  # the directory and the user's file

    def test_an_interrupted_adapter_capture_rolls_back(self):
        review = self.inspect()
        publish = MODULE.BATCH._publish_entries

        def interrupted(vault, journal, selected_config=None):
            publish(vault, journal, selected_config)
            raise MODULE.BATCH.BatchError("interrupted")

        with mock.patch.object(MODULE.BATCH, "_publish_entries", interrupted):
            with self.assertRaisesRegex(MODULE.BATCH.BatchError, "interrupted"):
                self.apply(review)
        self.assertTrue(all((self.vault / target).exists() for target in review["targets"]))
        batch_id = MODULE.BATCH.source_capture_history(self.vault)[0]["batchId"]
        with self.assertRaisesRegex(MODULE.CaptureError, batch_id):
            self.inspect()
        self.assertTrue(MODULE.BATCH.rollback(self.vault, batch_id, self.config)["rolledBack"])
        self.assertFalse(any((self.vault / target).exists() for target in review["targets"]))
        again = self.inspect()
        self.assertEqual((again["noop"], again["sources"][0]["submission"]), (False, "new"))


class NoAutomaticCollectionTests(unittest.TestCase):
    def test_adapters_are_reachable_only_from_explicit_capture(self):
        users = {}
        for name in ("source_adapters", "local_capture"):
            pattern = re.compile(rf"""\b{name}(\.py)?["']|\b(import|from) {name}\b""")
            users[name] = sorted(
                str(path.relative_to(ROOT)) for folder in ("scripts", "extensions", "hooks", "skills", ".claude-plugin", "agents")
                for path in (ROOT / folder).rglob("*")
                if path.suffix in {".py", ".mjs", ".ts", ".sh", ".json"} and path.stem != name
                and pattern.search(path.read_text(encoding="utf-8")))
        self.assertEqual(users, {"source_adapters": ["scripts/local_capture.py"],
                                 "local_capture": ["scripts/obsidian-second-brain.py"]})

    def test_conversion_opens_no_file_and_capture_reads_only_the_named_one(self):
        global _AUDIT
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            vault, inbox = root / "vault", root / "inbox"
            (vault / "wiki").mkdir(parents=True)
            inbox.mkdir()
            sibling = inbox / "other.eml"
            sibling.write_bytes(mail())
            source = inbox / "named.eml"
            data = (BASE + f"Content-Type: multipart/mixed; boundary=b\n\n--b\n\nsee file://{sibling} and "
                    f"https://example.test/x\n--b\nContent-Type: message/external-body; access-type=local-file; "
                    f"name=\"{sibling}\"\n\n\n--b--\n".encode())
            source.write_bytes(data)
            config = root / "properties.json"
            config.write_text(json.dumps({"vaultPath": str(vault)}), encoding="utf-8")
            ADAPTERS.convert("eml", data, suffix=".eml", fields=(), limit=MODULE.MAX_SOURCE_BYTES)  # load codecs
            try:
                _AUDIT = events = []
                ADAPTERS.convert("eml", data, suffix=".eml", fields=(), limit=MODULE.MAX_SOURCE_BYTES)
                self.assertEqual(events, [])
                MODULE.inspect(vault, [source], config, adapter="eml", show_text=True)
            finally:
                _AUDIT = None
            self.assertEqual([event for event, _ in events if event.startswith(("socket.", "subprocess."))], [])
            touched = {str(value) for _, value in events if str(value).startswith(str(inbox))}
            self.assertEqual(touched, {str(source)})


if __name__ == "__main__":
    unittest.main()
