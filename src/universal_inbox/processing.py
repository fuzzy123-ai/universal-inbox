"""Advisory intake classification and bounded, inert text extraction."""

from dataclasses import dataclass
from pathlib import Path
import codecs
import unicodedata

from .core.universal_inbox_file_types import classify_universal_inbox_file


SAMPLE_BYTES = 8192
TEXT_BYTES = 128 * 1024
PREVIEW_CHARS = 32_768
PLAIN_TEXT_SUFFIXES = frozenset({".txt", ".md", ".markdown", ".csv", ".tsv"})
EXECUTABLE_SIGNATURES = (
    b"MZ", b"\x7fELF", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe",
    b"\xca\xfe\xba\xbf", b"\xbe\xba\xfe\xca", b"\xbf\xba\xfe\xca",
    b"\x00asm", b"dex\n", b"#!",
)
NON_TEXT_SIGNATURES = (
    b"%PDF", b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08",
    b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", b"\x1f\x8b", b"7z\xbc\xaf\x27\x1c",
    b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a",
    b"RIFF", b"OggS", b"ID3", b"fLaC", b"glTF", b"{\\rtf",
)


@dataclass(frozen=True)
class Classification:
    family: str
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class Analysis:
    status: str
    reasons: tuple[str, ...]
    text: str = ""
    truncated: bool = False


def classify(filename: str, sample: bytes) -> Classification:
    decision = classify_universal_inbox_file(filename, sample=sample)
    if decision.blocked or sample.startswith(EXECUTABLE_SIGNATURES):
        return Classification("dangerous", ("dangerous_type_blocked",))
    if decision.suffix in PLAIN_TEXT_SUFFIXES:
        if sample.startswith(NON_TEXT_SIGNATURES) or b"\0" in sample:
            return Classification(decision.family, ("type_mismatch",))
        return Classification(decision.family, ())
    if decision.suffix in {".pdf", ".docx"}:
        signatures = (b"%PDF-",) if decision.suffix == ".pdf" else (b"PK\x03\x04",)
        if not sample.startswith(signatures):
            return Classification(decision.family, ("type_mismatch",))
        return Classification(decision.family, ("document_parser_isolation_unavailable",))
    return Classification(decision.family, decision.reason_codes or ("metadata_only",))


def analyse_original(path: Path, filename: str) -> Analysis:
    # Only the UTF-8 decoder handles uploaded bytes. Imported document/structured
    # parsers remain inactive until a hard sandbox is available and verified.
    try:
        with path.open("rb") as source:
            data = source.read(TEXT_BYTES + 1)
    except OSError:
        return Analysis("failed", ("original_read_failed",))

    decision = classify(filename, data[:SAMPLE_BYTES])
    if decision.reasons:
        return Analysis("needs_review", decision.reasons)
    truncated = len(data) > TEXT_BYTES
    try:
        decoder = codecs.getincrementaldecoder("utf-8-sig")()
        text = decoder.decode(data[:TEXT_BYTES], final=not truncated)
    except UnicodeError:
        return Analysis("needs_review", ("text_encoding_unsupported",))
    if any(char not in "\t\r\n" and unicodedata.category(char) == "Cc" for char in text):
        return Analysis("needs_review", ("type_mismatch",))

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        return Analysis("needs_review", ("text_empty",))
    truncated = truncated or len(text) > PREVIEW_CHARS
    return Analysis("ready", ("preview_truncated",) if truncated else (), text[:PREVIEW_CHARS], truncated)
