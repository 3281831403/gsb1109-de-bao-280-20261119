"""Export tldextract's public interface."""

from . import _version, attestation
from .tldextract import ExtractResult, TLDExtract, extract, update

__version__: str = _version.version

__all__ = [
    "__version__",
    "attestation",
    "extract",
    "ExtractResult",
    "TLDExtract",
    "update",
]
