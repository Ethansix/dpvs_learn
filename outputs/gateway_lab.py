"""Offline gateway lesson. Python 3.8+. No sockets. Run with -v for tests."""
import unittest
import sys

VIP = "192.0.2.100"
POOL = "203.0.113.10"
FLOW = ("tcp", "10.0.0.7", 53124, VIP, 443)
BIND = {10001: ("198.51.100.21", "10.0.0.7"), 10002: ("198.51.100.22", "10.0.0.7")}

def flip(flow):
    proto, src, sp, dst, dp = flow
    return proto, dst, dp, src, sp

class Gateway:
    """One worker. Unique ports per active flow. No timers or port recycling."""
    def __init__(self, ports=(40001, 40002)):
        self.ports = iter(ports)
        self.forward, self.reverse = {}, {}

    def send(self, peer, vni, flow=FLOW):
        if BIND.get(vni) != (peer, flow[1]) or flow[3:] != (VIP, 443):
            raise PermissionError("binding or service denied")
        key = vni, flow
        if key not in self.forward:
            port = next(self.ports, None)
            if port is None:
                raise BufferError("pool exhausted")
            wire = flow[0], POOL, port, *flow[3:]
            reply = flip(wire)
            if reply in self.reverse:
                raise ValueError("reverse tuple collision")
            self.reverse[reply] = peer, vni, flip(flow)
            self.forward[key] = wire
        return self.forward[key]

    def receive(self, wire):
        return self.reverse.get(wire)  # None means drop

def request(g, i):
    return g.send(BIND[i][0], i)

class Checks(unittest.TestCase):
    def test_transparent_collision(self):
        self.assertEqual(len({flip(FLOW) for i in BIND}), 1)
        self.assertEqual(len({(i, flip(FLOW)) for i in BIND}), 2)

    def test_restore_out_of_order(self):
        g = Gateway()
        out = {i:request(g, i) for i in BIND}
        self.assertEqual(len(set(out.values())), 2)
        for i in reversed(BIND):
            self.assertEqual(g.receive(flip(out[i])), (BIND[i][0], i, flip(FLOW)))

    def test_retransmit(self):
        g = Gateway()
        self.assertEqual(request(g, 10001), request(g, 10001))
        self.assertEqual(len(g.reverse), 1)

    def test_wrong_peer(self):
        with self.assertRaises(PermissionError):
            Gateway().send(BIND[10002][0], 10001)

    def test_exhaustion(self):
        g = Gateway((40001,))
        request(g, 10001)
        with self.assertRaises(BufferError):
            request(g, 10002)
        self.assertEqual(len(g.forward), 1)

    def test_no_overwrite(self):
        g = Gateway((40001, 40001))
        wire = request(g, 10001)
        with self.assertRaises(ValueError):
            request(g, 10002)
        self.assertEqual(g.receive(flip(wire))[1], 10001)

    def test_wrong_node_or_changed_reply(self):
        g = Gateway()
        reply = flip(request(g, 10001))
        self.assertIsNone(Gateway().receive(reply))
        self.assertIsNone(g.receive((reply[0], "192.0.2.99", *reply[2:])))

if __name__ == "__main__":
    if len(sys.argv) > 1:
        unittest.main()
    else:
        print("Shared untagged return key for BOTH tenants:", flip(FLOW))
        gateway = Gateway()
        for vni in BIND:
            tx = request(gateway, vni)
            print("VNI", vni, "LB-A ingress", tx, "LB-B egress", flip(tx),
                  "restored", gateway.receive(flip(tx)), sep="\n  ")
