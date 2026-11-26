import pytest

from universal_inbox.processing import PREVIEW_CHARS, analyse_original, classify


@pytest.mark.parametrize(("filename", "data", "family", "code"), [
    ("script.txt", b"#!/bin/sh\n", "dangerous", "dangerous_type_blocked"),
    ("app.txt", b"\x7fELF", "dangerous", "dangerous_type_blocked"),
    ("app.exe", b"plain fixture", "dangerous", "dangerous_type_blocked"),
    ("fake.txt", b"%PDF-1.7", "text", "type_mismatch"),
    ("fake.txt", b"PK\x03\x04", "text", "type_mismatch"),
    ("fake.pdf", b"plain fixture", "document", "type_mismatch"),
    ("real.pdf", b"%PDF-1.7", "document", "document_parser_isolation_unavailable"),
    ("real.docx", b"PK\x03\x04", "document", "document_parser_isolation_unavailable"),
    ("markup.html", b"<script>void 0</script>", "text", "metadata_only"),
])
def test_blocked_and_metadata_only_inputs_remain_inert(tmp_path, filename, data, family, code):
    original = tmp_path / "opaque"
    original.write_bytes(data)
    assert classify(filename, data).family == family
    result = analyse_original(original, filename)
    assert result.status == "needs_review"
    assert result.reasons == (code,)
    assert not result.text
    assert original.read_bytes() == data


def test_utf8_truncation_handles_split_character_at_byte_limit(tmp_path):
    original = tmp_path / "opaque"
    emoji = "\U0001f4c1"
    original.write_bytes((emoji * (PREVIEW_CHARS - 1) + "ab" + emoji).encode())
    result = analyse_original(original, "unicode.txt")
    assert result.status == "ready"
    assert result.truncated
    assert result.reasons == ("preview_truncated",)
    assert result.text == emoji * (PREVIEW_CHARS - 1) + "a"


@pytest.mark.parametrize(("payload", "code"), [
    (b"", "text_empty"), (b"fixture\xff", "text_encoding_unsupported"),
    (b"fixture\x1b", "type_mismatch"),
])
def test_invalid_or_empty_text_requires_review(tmp_path, payload, code):
    original = tmp_path / "opaque"
    original.write_bytes(payload)
    result = analyse_original(original, "fixture.txt")
    assert result.status == "needs_review"
    assert result.reasons == (code,)
    assert not result.text
