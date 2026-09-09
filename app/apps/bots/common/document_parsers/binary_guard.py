"""Reject executable binaries disguised as UTF-8 text documents."""

from __future__ import annotations

from apps.bots.common.document_parsers.errors import DocumentParseError

_EXECUTABLE_SIGNATURES = (
    b"MZ",
    b"\x7fELF",
    b"\xfe\xed\xfa\xce",
    b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
)


def reject_executable_binary(data: bytes, format_name: str) -> None:
    """Raise when *data* starts with a known executable magic signature."""
    if data.startswith(_EXECUTABLE_SIGNATURES):
        msg = f"{format_name} document has an executable binary signature"
        raise DocumentParseError(msg)
