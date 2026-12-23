"""Odoo server version, as reported by the server itself."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class OdooVersion:
    major: int
    minor: int
    series: str  # "18.0", or "saas~18.3" on Odoo Online

    @classmethod
    def from_version_info(cls, version_info: list) -> "OdooVersion":
        """Parse ``odoo.release.version_info``, e.g. ``[18, 0, ...]`` or ``["saas~18", 3, ...]``."""
        major, minor = version_info[:2]
        digits = re.search(r"\d+", str(major))
        if digits is None:
            raise ValueError(f"Unexpected Odoo version {version_info!r}")
        return cls(major=int(digits[0]), minor=int(minor), series=f"{major}.{minor}")
