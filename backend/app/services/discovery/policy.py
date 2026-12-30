from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network
import re
from urllib.parse import urlsplit

import psutil

from app.core.config import DiscoveryScopeConfig


@dataclass(frozen=True)
class Interface:
    name: str
    address: IPv4Address
    network: IPv4Network


@dataclass(frozen=True)
class Targets:
    first: int
    last: int

    def contains(self, address: IPv4Address) -> bool:
        return self.first <= int(address) <= self.last

    def addresses(self):
        return (IPv4Address(value) for value in range(self.first, self.last + 1))


def server_interfaces() -> list[Interface]:
    import socket

    status = psutil.net_if_stats()
    interfaces = []
    for name, addresses in psutil.net_if_addrs().items():
        if name not in status or not status[name].isup:
            continue
        for item in addresses:
            if item.family == socket.AF_INET and item.netmask:
                address = IPv4Address(item.address)
                interfaces.append(Interface(name, address, IPv4Network((str(address), item.netmask), strict=False)))
    return interfaces


def selected_interface(scope: DiscoveryScopeConfig, interfaces: list[Interface]) -> Interface | None:
    return next((item for item in interfaces if item.name == scope.interface and item.address == scope.address), None)


def parse_range(text: str, allowed: list[IPv4Network], max_hosts: int) -> Targets:
    try:
        if "-" in text:
            lower, upper = text.split("-", 1)
            first, last = IPv4Address(lower.strip()), IPv4Address(upper.strip())
        else:
            network = IPv4Network(text.strip())
            first, last = network.network_address, network.broadcast_address
            if network.prefixlen < 31:
                first, last = first + 1, last - 1
    except ValueError:
        raise ValueError("Enter an IPv4 address, an aligned CIDR, or a start–end IPv4 range.") from None
    count = int(last) - int(first) + 1
    if count < 1:
        raise ValueError("The start address must come before the end address.")
    if not any(first in network and last in network for network in allowed):
        raise ValueError("The entire range must be inside one approved subnet.")
    if count > max_hosts:
        raise ValueError(f"The scan exceeds the configured limit of {max_hosts} addresses.")
    return Targets(int(first), int(last))


def safe_target(address: IPv4Address, local: set[IPv4Address], denied: list[IPv4Network]) -> bool:
    return not (
        address in local or address.is_loopback or address.is_link_local or address.is_multicast
        or address.is_unspecified or address.is_reserved or address in IPv4Network("0.0.0.0/8")
        or any(address in network for network in denied)
    )


def network_endpoints(network: IPv4Network) -> set[IPv4Address]:
    if network.prefixlen >= 31:
        return set()
    return {network.network_address, network.broadcast_address}


def service_endpoint(value: str, address: IPv4Address, scope: DiscoveryScopeConfig) -> str | None:
    """Canonicalize an ONVIF endpoint only when it stays on the observed device."""
    if len(value) > 512 or any(ord(character) < 33 or ord(character) > 126 for character in value):
        return None
    try:
        url = urlsplit(value)
        if url.hostname != str(address) or url.username is not None or url.query or url.fragment:
            return None
        if url.scheme == "http":
            ports, default = scope.http_ports, 80
        elif url.scheme == "https":
            ports, default = scope.https_ports, 443
        else:
            return None
        port = url.port if url.port is not None else default
        if port not in ports or not re.fullmatch(r"/[a-zA-Z0-9_/.-]{1,200}", url.path):
            return None
        if any(part in {".", ".."} for part in url.path.split("/")):
            return None
        return f"{url.scheme}://{address}:{port}{url.path}"
    except ValueError:
        return None
