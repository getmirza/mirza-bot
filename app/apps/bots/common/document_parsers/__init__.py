"""Safe parsers for raw text and Office documents."""

from apps.bots.common.document_parsers.dispatch import (
    SUPPORTED_EXTENSIONS,
    parse_document,
)
from apps.bots.common.document_parsers.errors import DocumentParseError

__all__ = ["SUPPORTED_EXTENSIONS", "DocumentParseError", "parse_document"]
