"""Ordered, operator-managed public addresses for a node's XHTTP profile."""

import re
from ipaddress import IPv4Address

MAX_IPV4_POOL_SIZE = 10


def parse_ipv4_pool(value: str) -> list[str]:
    if value.strip() == "-":
        return []
    entries = [part for part in re.split(r"[,;\s]+", value) if part]
    if not 1 <= len(entries) <= MAX_IPV4_POOL_SIZE:
        raise ValueError(f"Укажите от 1 до {MAX_IPV4_POOL_SIZE} адресов или - для сброса.")
    parsed = []
    for part in entries:
        try:
            address = IPv4Address(part)
        except ValueError:
            raise ValueError("Нужны IPv4 без портов, масок и доменных имён.") from None
        if not address.is_global or address.is_multicast:
            raise ValueError("Разрешены только публичные IPv4-адреса.")
        parsed.append(str(address))
    if len(set(parsed)) != len(parsed):
        raise ValueError("Уберите повторяющиеся адреса.")
    return parsed
