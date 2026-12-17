"""DPVS / VXLAN 多租户双向索引教学。Python 3.9+，本地运行 python vtep_lab.py。

只做确定性内存推演，不发包。VNI 到段简化为一个承载网络下的静态映射。
不模拟真实 DPDK、TCP 时序、NAT 端口池、并发内存序和硬件队列。
"""
from dataclasses import dataclass, replace
import sys
import unittest
from zlib import crc32

REQUEST = ("IPv4", "TCP", "192.0.2.23", 53124, "192.0.2.100", 443)
TO_RS = ("IPv4", "TCP", "10.0.0.200", 40002, "10.0.0.11", 8443)
FRONT_PEER, BACK_PEER = "198.51.100.21", "198.51.100.31"


def reverse(t):
    return t[:2] + t[4:] + t[2:4]


def describe(t):
    af, proto, src, sport, dst, dport = t
    return f"{af} {proto} {src}:{sport} → {dst}:{dport}"


@dataclass(frozen=True)
class Domain:
    name: str
    vni: int
    epoch: int = 1


@dataclass(frozen=True)
class Conn:
    tenant: str
    front: Domain
    back: Domain
    request: tuple
    to_rs: tuple
    owner: int
    cookie: int

    @property
    def incoming(self):
        return (self.front, self.request)

    @property
    def returning(self):
        return (self.back, reverse(self.to_rs))


class Lab:
    def __init__(self, shared=False, cores=4):
        self.cores = cores
        self.revision = 41
        self.front = {t: Domain(t+".front", 10001+i) for i, t in enumerate("AB")}
        self.back = {t: Domain(t+".back", 20001+i) for i, t in enumerate("AB")}
        if shared:
            common = Domain("shared.back", 0)  # 0 仅在本程序里代指无标签入口
            self.back = dict.fromkeys("AB", common)
        self.mapping = {(FRONT_PEER, d.vni): d for d in self.front.values()}
        self.mapping.update({(BACK_PEER, d.vni): d for d in self.back.values()})
        self.services = {d: t for t, d in self.front.items()}
        self.local = [dict() for _ in range(cores)]
        self.owners = {}
        self.serial = 0
        self.draining = set()

    def domain(self, peer, vni):
        if (peer, vni) not in self.mapping:
            raise KeyError("此入口无有效绑定")
        return self.mapping[peer, vni]

    def open(self, front_vni, lp=40002, request=REQUEST):
        front = self.domain(FRONT_PEER, front_vni)
        key = (front, request)
        # 用稳定散列示意请求归属，不复刻 DPVS jhash。
        owner = crc32(repr(key).encode()) % self.cores
        if key in self.local[owner]:
            return self.local[owner][key]
        tenant = self.services[front]
        if tenant in self.draining:
            raise ValueError("只允许存量连接")
        wire = TO_RS[:3] + (lp,) + TO_RS[4:]
        c = Conn(tenant, front, self.back[tenant], request, wire, owner, self.serial+1)
        if c.returning in self.owners:
            raise ValueError("回包不可区分，需更换回程域或 LIP:LP")
        self.serial += 1
        self.local[owner][c.incoming] = c
        self.local[owner][c.returning] = c
        self.owners[c.returning] = (owner, c.cookie)
        return c

    def dispatch(self, back_vni, reply):
        key = (self.domain(BACK_PEER, back_vni), reply)
        owner, cookie = self.owners[key]
        return owner, cookie, key

    def consume(self, queued, rx_core):
        owner, cookie, key = queued
        c = self.local[owner].get(key)
        if not c or c.cookie != cookie or self.owners.get(key) != (owner, cookie):
            raise ValueError("旧的队列项失效")
        return c.front.vni, reverse(c.request), owner != rx_core

    def close(self, c):
        if self.owners.get(c.returning) != (c.owner, c.cookie):
            return False
        del self.owners[c.returning]
        del self.local[c.owner][c.returning]
        del self.local[c.owner][c.incoming]
        return True

    def renew_back(self, tenant):
        old = self.back[tenant]
        if any(k[0] == old for k in self.owners) or old.name == "shared.back":
            raise ValueError("请先排空独立域")
        new = replace(old, epoch=old.epoch+1)
        self.back[tenant] = self.mapping[BACK_PEER, old.vni] = new
        # 只管内部对象代际。线上同 VNI 同五元组的迟到帧不能靠此区分。


class Tests(unittest.TestCase):
    def test_two_identical_tuples(self):
        m = Lab(cores=1)
        a, b = m.open(10001), m.open(10002)
        self.assertEqual((a.request, a.to_rs), (b.request, b.to_rs))
        self.assertEqual(len(m.local[0]), 4)
        self.assertNotEqual(a.incoming, b.incoming)
        self.assertNotEqual(a.returning, b.returning)

    def test_interleaved_replies(self):
        m = Lab()
        a, b = m.open(10001), m.open(10002)
        for c in (b, a, b, a):
            queued = m.dispatch(c.back.vni, reverse(TO_RS))
            self.assertEqual(m.consume(queued, c.owner), (c.front.vni, reverse(REQUEST), False))

    def test_unknown_binding(self):
        m = Lab()
        for peer, vni in [(FRONT_PEER, 10003), (BACK_PEER, 10001)]:
            with self.assertRaises(KeyError):
                m.domain(peer, vni)

    def test_wrong_core(self):
        m = Lab()
        a = m.open(10001)
        queued = m.dispatch(20001, reverse(TO_RS))
        self.assertEqual(queued[0], a.owner)
        self.assertTrue(m.consume(queued, (a.owner+1) % 4)[2])

    def test_duplicate_syn(self):
        m = Lab()
        self.assertIs(m.open(10001), m.open(10001))
        self.assertEqual(m.serial, 1)

    def test_shared_back_collision(self):
        m = Lab(shared=True)
        m.open(10001)
        with self.assertRaisesRegex(ValueError, "不可区分"):
            m.open(10002)
        self.assertEqual(sum(map(len, m.local)), 2)

    def test_unique_port_on_shared_network(self):
        m = Lab(shared=True)
        for c in (m.open(10001), m.open(10002, 40003)):
            self.assertEqual(m.consume(m.dispatch(0, reverse(c.to_rs)), 0)[0], c.front.vni)

    def test_delete_one(self):
        m = Lab()
        a, b = m.open(10001), m.open(10002)
        self.assertTrue(m.close(a))
        self.assertIs(m.open(10002), b)
        self.assertEqual(len(m.owners), 1)

    def test_stale_cookie(self):
        m = Lab()
        a = m.open(10001)
        q = m.dispatch(20001, reverse(TO_RS))
        m.close(a)
        m.open(10001)
        self.assertFalse(m.close(a))
        with self.assertRaises(ValueError):
            m.consume(q, 0)

    def test_revision_and_drain(self):
        m = Lab()
        a = m.open(10001)
        m.revision += 1
        m.draining.add("A")
        self.assertIs(a, m.open(10001))
        with self.assertRaises(ValueError):
            m.open(10001, request=REQUEST[:3]+(53125,)+REQUEST[4:])
        self.assertEqual(m.open(10002).tenant, "B")

    def test_epoch_changed_after_drain(self):
        m = Lab()
        a = m.open(10001)
        q = m.dispatch(20001, reverse(TO_RS))
        with self.assertRaises(ValueError):
            m.renew_back("A")
        m.close(a)
        m.renew_back("A")
        newer = m.open(10001)
        self.assertNotEqual(a.returning, newer.returning)
        with self.assertRaises(ValueError):
            m.consume(q, 0)
        self.assertEqual(m.dispatch(20001, reverse(TO_RS))[1], newer.cookie)

    def test_wire_vni_and_mtu(self):
        vxlan = bytes.fromhex("08 00 00 00 00 27 11 00")
        self.assertEqual(int.from_bytes(vxlan[4:7], "big"), 10001)
        self.assertTrue(vxlan[0] & 8)
        self.assertEqual(1500 - (20+8+8+14), 1450)


def demo():
    print("实验一 · 两个独立后端段，同一内层五元组\n")
    m = Lab()
    for c in (m.open(10001), m.open(10002)):
        q = m.dispatch(c.back.vni, reverse(c.to_rs))
        out, reply, moved = m.consume(q, (c.owner+1) % m.cores)
        print(f"{c.tenant}  连接 {c.cookie}，归属核 {c.owner}")
        print(f"    收 {c.front.vni}  {describe(c.request)}")
        print(f"    发 {c.back.vni}  {describe(c.to_rs)}")
        print(f"    收 {c.back.vni}  {describe(reverse(c.to_rs))}，跨核 {moved}")
        print(f"    发 {out}  {describe(reply)}\n")
    print("实验二 · 同一无标签后端入口")
    shared = Lab(shared=True)
    shared.open(10001)
    try:
        shared.open(10002)
    except ValueError as error:
        print("拒绝第二次绑定，原因是", error)
    print("为 B 单独分配 40003 后成功，", describe(shared.open(10002, 40003).to_rs))
    print("\n以下仅为教学模型测试，未运行 DPVS。", flush=True)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    demo()
    unittest.main(verbosity=2)
