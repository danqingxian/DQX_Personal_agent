"""Small shared types for the inert bundle preview."""

from typing import Any

type Data = dict[str, Any]


class BundleError(ValueError):
    """An invalid bundle or unsupported operation. Messages omit user data."""
