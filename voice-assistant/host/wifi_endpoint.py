"""Remember the ESP's last verified LAN address for networks that block UDP discovery.

This file contains an IP address only. Wi-Fi credentials stay in the private
configuration file and on the ESP; a stale address is allowed to fail quickly
before broadcast discovery and USB fallback are attempted.
"""

from __future__ import annotations

from ipaddress import IPv4Address, AddressValueError
from pathlib import Path


CACHE_PATH = Path(__file__).with_name(".wifi_last_ip")


def valid_host(value: str) -> str | None:
    """Accept only usable IPv4 addresses from an ESP status receipt."""
    try:
        address = IPv4Address(value.strip())
    except AddressValueError:
        return None
    if address.is_unspecified or address.is_multicast or address.is_loopback:
        return None
    return str(address)


def remembered_host() -> str | None:
    """Return the last verified ESP address, ignoring missing or damaged cache."""
    try:
        return valid_host(CACHE_PATH.read_text(encoding="ascii"))
    except (OSError, UnicodeError):
        return None


def remember_host(value: str) -> bool:
    """Store only a valid address after the board reports Wi-Fi connected."""
    address = valid_host(value)
    if address is None:
        return False
    CACHE_PATH.write_text(address + "\n", encoding="ascii")
    return True


def forget_host() -> None:
    """Remove the address hint when the board's network settings are erased."""
    CACHE_PATH.unlink(missing_ok=True)
