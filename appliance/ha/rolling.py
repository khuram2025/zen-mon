"""Operate one controller at a time. No shell, package handling or implicit retries."""
import time


def roles(state):
    return {(s["site_id"], s["role"]) for s in state["sites"] if s["role"]}


def healthy(state, nodes, drained=None):
    members = state["members"]
    return (len(members) == 2 and {m["node"] for m in members} == set(nodes)
            and all(m["online"] and m["diagnostics"].get("redundant") is True
                    and m["draining"] == (m["node"] == drained) for m in members))


def maintain(nodes, status, drain, probe, service, verify, *, timeout=150):
    """Callers supply authenticated adapters. Any failure stops the sequence.
    The service adapter must verify its own artifact. This does not authorize OTA.
    An interrupted step leaves the affected controller drained for inspection.
    """
    if len(set(nodes)) != 2 or len(nodes) != 2:
        raise ValueError("Two distinct nodes required")
    start = status()
    expected = roles(start)
    if (not healthy(start, nodes) or not expected or len(expected) != len(start["sites"])
            or any(s["owner"] not in nodes for s in start["sites"])):
        raise RuntimeError("Restore both nodes and all assigned roles before maintenance")

    def check(peer, drained):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = status()
            if roles(state) != expected or len(state["sites"]) != len(expected):
                raise RuntimeError("Role assignments changed during maintenance")
            if (healthy(state, nodes, drained)
                    and all(s["owner"] == peer for s in state["sites"])
                    and all(probe(peer, site, role) for site, role in sorted(expected))):
                return
            time.sleep(2)
        raise TimeoutError("Peer routing or replication incomplete")

    for target, peer in (nodes, nodes[::-1]):
        drain(target, True)
        check(peer, target)
        service(target)
        check(peer, target)
        if not verify(target):
            raise RuntimeError("Member check failed. Inspect before resuming")
        drain(target, False)
        check(peer, None)
    # Return to preferred placement is always an explicit operator choice.
