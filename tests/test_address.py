"""Where the grange is: what is taken for its address and its port, and how the two are
written together. The same rules as agent-grange-viz has for the grange it reads."""
import pytest

import address


@pytest.mark.parametrize("given, kept", [
    ("127.0.0.1", "127.0.0.1"), ("192.168.1.20", "192.168.1.20"), ("  10.0.0.5 ", "10.0.0.5"),
    ("grange\n", "grange"),                                     # what stands around it is not part of it
    ("::1", "::1"), ("fd7a:115c:a1e0::5", "fd7a:115c:a1e0::5"), ("[fd7a::5]", "fd7a::5"),
    ("FD7A::5", "fd7a::5"),                                      # an address is written one way
    ("fe80::1%en0", "fe80::1%en0"),                              # by its interface, as a link's own address is
    ("localhost", "localhost"), ("grange", "grange"), ("Grange.Local", "grange.local"),
    ("grange.tailnet.example.", "grange.tailnet.example"),      # the dot that ends a whole name
    ("agent_grange-1", "agent_grange-1"),                       # as one container names another
])
def test_an_ip_address_or_a_hosts_name_is_an_address(given, kept):
    assert address.host_of(given) == kept


@pytest.mark.parametrize("given", [
    "", " ", "192.168.1", "300.1.1.1", "1.2.3.4.5", "127.0.0.1.",      # an address mistyped is no host's name
    "a b", "gran\nge", "grange\x1b[2J", "gra\u202enge", "http://grange", "grange/", "grange:7788", "user@grange",
    "-grange", "grange-", "gr..ange", ".grange", "a" * 64, ".".join(["a" * 60] * 5),
    "[127.0.0.1]", "[grange]", "[fd7a::5", "fd7a::5]", "fe80::1%en 0", "fe80::1%\x07",
    None, 7788, b"grange",
])
def test_nothing_else_is(given):
    assert address.host_of(given) is None


def test_a_port_is_a_number_from_1_to_65535():
    assert [address.port_of(n) for n in (1, 7788, 65535, "7788", " 17981 ", "00080")] == [1, 7788, 65535, 7788, 17981, 80]
    for no in (0, -1, 65536, "0", "65536", "", "7788x", "77 88", "+7788", "7788.0", "٧٧٨٨", "123456", 7788.0, None,
               True, False):
        assert address.port_of(no) is None, no


@pytest.mark.parametrize("given, found", [
    ("192.168.1.20", ("192.168.1.20", None)), ("192.168.1.20:17981", ("192.168.1.20", 17981)),
    ("grange", ("grange", None)), ("grange:7788", ("grange", 7788)), (":17981", (None, 17981)),
    ("fd7a::5", ("fd7a::5", None)), ("[fd7a::5]", ("fd7a::5", None)), ("[fd7a::5]:17981", ("fd7a::5", 17981)),
    ("  Grange.Local:80  ", ("grange.local", 80)),
])
def test_a_grange_is_named_in_one_piece_by_its_address_its_port_or_both(given, found):
    assert address.parse(given) == found


@pytest.mark.parametrize("given, why", [
    ("", "neither an address nor a port"), ("192.168.1:7788", "the address is not"), ("a b", "the address is not"),
    ("grange:0", "the port is not"), ("grange:70000", "the port is not"), ("grange:", "the port is not"),
    (":", "the port is not"), ("grange:77:88", "the address is not"), ("[fd7a::5]7788", "after the ]"),
    ("[fd7a::5", "the address is not"), ("[grange]:7788", "the address is not"),
])
def test_what_names_no_grange_is_refused_whole_and_says_why(given, why):
    """Half of it is not taken: an address with a port that is none names nothing."""
    with pytest.raises(ValueError, match=why.replace("]", r"\]")):
        address.parse(given)


def test_why_it_was_refused_never_repeats_what_was_given():
    """It goes to the log, and what was given may be anything."""
    for given in ("gra\x1bnge", "secret-token-123 456", "[x]:1"):
        with pytest.raises(ValueError) as refused:
            address.parse(given)
        assert given not in str(refused.value) and "\x1b" not in str(refused.value)


def test_an_address_and_a_port_are_written_with_a_colon_and_ipv6_in_brackets():
    assert address.written("127.0.0.1", 7788) == "127.0.0.1:7788"
    assert address.written("grange.local", 80) == "grange.local:80"
    assert address.written("fd7a::5", 7788) == "[fd7a::5]:7788", "its own colons would hide the one before the port"
    for host, port in (("192.168.1.20", 17981), ("fd7a::5", 7788), ("grange", 1)):
        assert address.parse(address.written(host, port)) == (host, port), "and read back as they were"


def test_which_addresses_are_this_computers_own():
    assert all(address.is_here(host) for host in ("127.0.0.1", "127.0.0.2", "::1", "localhost", "grange.localhost"))
    assert not any(address.is_here(host) for host in ("192.168.1.20", "10.0.0.5", "fd7a::5", "grange", "0.0.0.0"))


def test_which_addresses_need_no_looking_up():
    """An IP address is written as it is reached. A host's name is looked up first, which can
    take as long as the name server likes."""
    assert all(address.is_number(host) for host in ("127.0.0.1", "192.168.1.20", "::1", "fd7a::5", "fe80::1%en0"))
    assert not any(address.is_number(host) for host in ("localhost", "grange", "grange.local", "agent_grange-1"))
