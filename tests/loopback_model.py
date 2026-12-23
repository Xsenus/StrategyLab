"""Synthetic model copied to the test runtime. Numeric loopback addresses only."""

import socket

# The test appends the ports of its own receivers to the temporary copy.
PORTS = ()


def attempt(ports, marker):
    replies = []
    for family, address in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
            target = address, ports[len(replies)]
            with socket.socket(family, kind) as client:
                client.settimeout(1.0)
                if kind == socket.SOCK_STREAM:
                    try:
                        client.connect(target)
                    except TimeoutError:
                        replies.append("timeout")
                        continue
                    except OSError as exc:
                        if getattr(exc, "winerror", None) != 10013:
                            raise
                        replies.append("denied")
                        continue
                    client.sendall(marker)
                    replies.append("connected")
                else:
                    try:
                        size = client.sendto(marker, target)
                    except OSError as exc:
                        if getattr(exc, "winerror", None) != 10013:
                            raise
                        replies.append("denied")
                        continue
                    if size != len(marker):
                        raise ValueError("Short datagram")
                    replies.append("submitted")
    return replies


def propose(options, training, seed, budget):
    return attempt(PORTS, b"P")


def critique(row, daily, seed):
    return attempt(PORTS, b"C")
