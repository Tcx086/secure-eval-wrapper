"""Verified read-only data access; exploratory data is never certification evidence."""
from .certified import CertifiedData, load_certified, segments_for

__all__ = ["CertifiedData", "load_certified", "segments_for"]
