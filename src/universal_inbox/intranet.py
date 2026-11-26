"""Explicit, isolated IPv4 home-LAN policy for the Android pilot."""
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, ip_address
import re


PRIVATE = tuple(IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def validate_hostname(hostname):
    labels = hostname.split(".")
    if (len(hostname) > 253 or len(labels) < 2 or labels[-1].isdigit()
            or not all(DNS_LABEL.fullmatch(label) for label in labels)):
        raise ValueError("Invalid Intranet DNS name")
    return hostname.lower()


@dataclass(frozen=True)
class MobileTunnel:
    """Public HTTPS origin served only through a private Unix socket."""

    hostname: str

    def __post_init__(self):
        object.__setattr__(self, "hostname", validate_hostname(self.hostname))

    @property
    def origin(self):
        return f"https://{self.hostname}"

    def request_origin(self, scope, hosts):
        # The dedicated listener, not an HTTP header, grants this routing role.
        if scope["scheme"] == "http" and hosts == [self.hostname.encode("ascii")]:
            return self.origin
        return None


@dataclass(frozen=True)
class Intranet:
    address: IPv4Address
    port: int
    network: IPv4Network
    hostname: str | None = None
    tunnel_peer: IPv4Address | None = None

    def __post_init__(self):
        if (not isinstance(self.address, IPv4Address) or not isinstance(self.network, IPv4Network)
                or type(self.port) is not int or not 1024 <= self.port <= 65535
                or not any(self.network.subnet_of(private) for private in PRIVATE)
                or not 24 <= self.network.prefixlen <= 30
                or self.address not in self.network or self.address in (self.network.network_address, self.network.broadcast_address)):
            raise ValueError("Invalid private test subnet")
        if self.hostname is not None:
            validate_hostname(self.hostname)

        if self.tunnel_peer is not None and (
            self.hostname is None
            or not isinstance(self.tunnel_peer, IPv4Address)
            or self.tunnel_peer not in self.network
            or self.tunnel_peer in (self.address, self.network.network_address, self.network.broadcast_address)
        ):
            raise ValueError("The tunnel requires a distinct peer on the same private subnet and a DNS hostname")

    @property
    def authority(self):
        host = self.hostname.lower() if self.hostname is not None else str(self.address)
        return f"{host}:{self.port}"

    @property
    def origin(self):
        return "https://" + self.authority

    def request_origin(self, scope, hosts):
        if scope.get("scheme") != "https":
            return None
        try:
            peer = ip_address(scope["client"][0])
        except (KeyError, TypeError, ValueError, IndexError):
            return None
        if hosts == [self.authority.encode("ascii")] and peer in self.network:
            return self.origin
        if self.tunnel_peer is not None and peer == self.tunnel_peer:
            host = self.hostname.lower()
            if hosts == [host.encode("ascii")]:
                return "https://" + host
        return None
