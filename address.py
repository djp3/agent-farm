"""
Where the grange is: the address and the port of the API agent-farm reports to.

A grange serves its API on its own computer, 127.0.0.1, and that is where agent-farm sends
until it is told another place: a computer on the same network that has opened its grange's
port, a container beside agent-farm's, the near end of a tunnel. What may be given for the
address is an IP address of either kind, or a host's name. The port is a TCP port.

    host_of("192.168.1.20")        "192.168.1.20"
    host_of("[fd7a::5]")           "fd7a::5"
    host_of("Grange.local")        "grange.local"
    host_of("192.168.1")           None: not an address, and no host has a number for its last name
    port_of("17981")               17981
    parse("192.168.1.20:17981")    ("192.168.1.20", 17981)
    parse("[fd7a::5]:17981")       ("fd7a::5", 17981)
    parse("grange")                ("grange", None)
    parse(":17981")                (None, 17981)
    written("fd7a::5", 7788)       "[fd7a::5]:7788"

An address is typed by a person, read from a file, or taken from the environment, and it is
drawn on the screen. So what is taken for one is narrow: nothing with a space or a control
character in it is an address, and none is ever passed on as it came.

agent-grange-viz has the same module, for the grange it reads: the two take the same words
for an address, so that what names a grange to one names it to the other.
"""
from __future__ import annotations

import ipaddress
import re
from typing import Optional

PORT_MOST = 65535
NAME_MOST = 253                          # a host's whole name is at most this long,
LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")      # and each part of it at most 63. The
                                         # underscore is no part of a host's name by the book, and is in
                                         # the names containers give each other
PLAIN = re.compile(r"[0-9A-Za-z:.%_\[\]-]+")       # every character an address or a name is written in
ADDRESS_WORDS = "an IP address or a host's name"
PORT_WORDS = f"a number from 1 to {PORT_MOST}"


def host_of(text) -> Optional[str]:
    """The address in what was given, as it is kept and drawn, or None when it is not one. An
    IPv6 address may be in brackets, as it is written before a port; a name is kept in lower
    case, without the dot that may end it."""
    if not isinstance(text, str):
        return None
    text = text.strip()
    if not PLAIN.fullmatch(text):                    # an IPv6 address may name its interface after a %,
        return None                                  # in any characters at all: only these are taken
    if text.startswith("[") and text.endswith("]"):
        try:
            return str(ipaddress.IPv6Address(text[1:-1]))
        except ValueError:
            return None
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        pass
    name = (text[:-1] if text.endswith(".") else text).lower()
    parts = name.split(".")
    if not name or len(name) > NAME_MOST or not all(LABEL.fullmatch(part) for part in parts):
        return None
    return None if parts[-1].isdigit() else name     # 192.168.1, or 300.1.1.1: an address mistyped


def port_of(value) -> Optional[int]:
    """The port in what was given, a number or its digits, or None when it is not one."""
    if isinstance(value, bool):                      # True is 1 to Python, and is no port
        return None
    if isinstance(value, str):
        digits = value.strip()
        if not (digits.isascii() and digits.isdigit() and len(digits) <= 5):
            return None
        value = int(digits)
    if not isinstance(value, int):
        return None
    return value if 1 <= value <= PORT_MOST else None


def parse(text: str) -> tuple:
    """(address, port) from what names a grange in one piece: an address, an address and a
    port with a colon between, or a colon and a port. Each is None where it was not given. An
    IPv6 address is in brackets before a port. ValueError, saying what is wrong, when any of
    what was given is not what it should be: half of it is not taken without the rest."""
    text = text.strip()
    if text.startswith("["):
        host, bracket, rest = text.partition("]")
        host, port = host + bracket, rest[1:] if rest.startswith(":") else None
        if rest and port is None:
            raise ValueError("after the ] comes a colon and the port, or nothing")
    elif text.count(":") == 1:
        host, port = text.split(":")
    else:
        host, port = text, None                      # no colon, or an IPv6 address alone, which has several
    found = (host_of(host) if host else None, port_of(port) if port is not None else None)
    if host and found[0] is None:
        raise ValueError(f"the address is not {ADDRESS_WORDS}")
    if port is not None and found[1] is None:
        raise ValueError(f"the port is not {PORT_WORDS}")
    if found == (None, None):
        raise ValueError("it names neither an address nor a port")
    return found


def written(host: str, port: int) -> str:
    """An address and a port as they are written together: 127.0.0.1:7788, and [fd7a::5]:7788
    for an IPv6 address, whose own colons would hide the one before the port."""
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def is_here(host: str) -> bool:
    """Whether the address is this computer's own: 127.0.0.1 and the rest of its block, ::1,
    and localhost. Anywhere else a grange has to have opened its port to be reached."""
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_number(host: str) -> bool:
    """Whether the address is an IP address, which needs no looking up, and not a host's name."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True
