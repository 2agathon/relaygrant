"""A22。仅在专用 Linux 客机或隔离 systemd 实验容器运行，测试账户和回显均在回环。"""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import socketserver
import sqlite3
import subprocess
import sys
import threading
import time

import isolated_nodes as lab


class IdentifiedEcho(socketserver.StreamRequestHandler):
    def handle(self):
        identity = secrets.token_bytes(16)
        while data := self.rfile.read(32):
            self.wfile.write(identity + data)


class Stream:
    def __init__(self, stack, proxy, ports):
        self.client = lab.Client(stack, proxy, ports)
        self.sock = stack.enter_context(lab.wait(self.client.connect, 12))
        self.sock.settimeout(3)
        self.reader = stack.enter_context(self.sock.makefile("rb"))
        self.identity = self.challenge()
        self.udp = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        lab.wait(lambda: lab.udp_echo(self.udp, self.client), 10)

    def challenge(self):
        value = os.urandom(32)
        self.sock.sendall(value)
        data = self.reader.read(48)
        assert len(data) == 48 and data[16:] == value
        return data[:16]

    def check(self):
        assert self.challenge() == self.identity and lab.udp_echo(self.udp, self.client)


def echo_servers(stack, ports=(0, 0)):
    bound = []
    for cls, handler, port in zip((lab.TCP, socketserver.UDPServer), (IdentifiedEcho, lab.Datagram), ports):
        srv = stack.enter_context(cls(("127.0.0.1", port), handler))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        stack.callback(srv.shutdown)
        bound.append(srv.server_address[1])
    return bound


def lease(gid):
    with contextlib.closing(sqlite3.connect("/var/lib/relaygrant-osaka/node.db")) as db:
        return db.execute("SELECT epoch,sequence,bound FROM leases WHERE id=?", (gid,)).fetchone()


def unit_pid(unit):
    return int(lab.system("show", "-p", "MainPID", "--value", unit).stdout)


def restart_manager(stack):
    manager = subprocess.Popen([str(lab.TOOLS / "controller.test"), "-test.run", "^TestLoopbackFixture$", "-test.timeout=0"],
                               env={**os.environ, "RELAYGRANT_TEST_DIR": str(lab.ROOT)}, stdout=subprocess.DEVNULL)
    stack.callback(manager.kill)
    return manager


def same_boot():
    with contextlib.ExitStack() as stack:
        ports = echo_servers(stack)
        manager = lab.launch_lab(stack, ports)
        user = lab.Browser()
        user.login(lab.OWNER)
        now = int(time.time())
        samples = []
        for days in (1, 8):
            gid = user.change("create", Kind="share", **({"End": now + 86400} if days == 1 else {"TermMode": "open"}))
            profile = user.call(user.delivery(gid)["Primary"])["proxies"][0]
            samples.append((gid, profile, Stream(stack, profile, ports)))
        # 收回乙只影响乙；大阪暂时失联时，另一份长期分享原连接继续回显。
        target = user.change("create", Kind="share", TermMode="open")
        delivery = user.delivery(target)
        profiles = user.call(delivery["Primary"])["proxies"]
        victim = [Stream(stack, proxy, ports) for proxy in profiles]
        lab.disconnect("osaka")
        try:
            user.change("revoke", target)
            lab.wait(lambda: not unit_pid("relaygrant-grant-losangeles@" + target))
            assert not user.grant(target)["Contained"]
            victim[0].check()
            samples[1][2].check()
            try:
                victim[1].check()
            except (AssertionError, OSError):
                pass
            else:
                raise AssertionError("在线节点的已收回原连接仍在工作")
            lab.denied(stack, profiles[1], ports)
        finally:
            lab.disconnect("osaka", False)
        lab.wait(lambda: user.grant(target)["Contained"])
        lab.denied(stack, profiles[0], ports)
        samples[1][2].check()
        manager.terminate()
        manager.wait(6)
        time.sleep(1)
        old = [lease(gid) for gid, _, _ in samples]
        units = ["relaygrant-grant-osaka@" + gid for gid, _, _ in samples]
        pids = [unit_pid(unit) for unit in units]
        assert all(pids)
        failures, observations = [], []
        done = threading.Event()

        def monitor():
            try:
                while not done.is_set():
                    for _, _, stream in samples:
                        stream.check()
                    observations.append(time.monotonic())
                    done.wait(.12)
            except (AssertionError, OSError) as exc:
                failures.append(type(exc).__name__)

        thread = threading.Thread(target=monitor)
        thread.start()
        stack.callback(thread.join, 5)
        stack.callback(done.set)
        lab.wait(lambda: len(observations) >= 2)
        lab.system("restart", "relaygrant-osaka")
        sync = unit_pid("relaygrant-osaka")
        assert sync
        os.kill(sync, signal.SIGKILL)
        lab.wait(lambda: unit_pid("relaygrant-osaka") not in (0, sync), 20)
        assert [unit_pid(unit) for unit in units] == pids
        assert [lease(gid) for gid, _, _ in samples] == old
        for _, proxy, _ in samples:
            Stream(stack, proxy, ports).check()
        done.set()
        thread.join(5)
        assert not failures and len(observations) > 2
        gap = max(b-a for a, b in zip(observations, observations[1:]))
        assert gap < 3, gap
        # 负对照即使沿相同客户端新建 TCP，也必须取得不同的服务端连接编号。
        first = samples[0][2]
        with lab.wait(first.client.connect) as another, another.makefile("rb") as incoming:
            another.sendall(bytes(32))
            assert incoming.read(16) != first.identity
        for index, seconds in enumerate((86401, 48 * 3600 + 120)):
            lab.offset(seconds)
            gid, proxy, flow = samples[index]
            lab.wait(lambda: not unit_pid(units[index]))
            try:
                flow.check()
            except (AssertionError, OSError):
                pass
            else:
                raise AssertionError("原 TCP 在截止后仍放行")
            assert not lab.udp_echo(flow.udp, flow.client)
            lab.denied(stack, proxy, ports)
            if index == 0:
                samples[1][2].check()
        restart_manager(stack)
        lab.wait(lambda: unit_pid(units[1]) > 0)
        Stream(stack, samples[1][1], ports).check()
        lab.denied(stack, samples[0][1], ports)
        # 原连接跨过首次 48 小时，主文件和第 7 天前的备用文件均不换地址。
        start_offset = 48 * 3600 + 120
        user.login(lab.OWNER)
        long_id, proxy, _ = samples[1]
        d = user.delivery(long_id)
        stream = Stream(stack, proxy, ports)
        def advance(days):
            offset = start_offset + days * 86400
            lab.offset(offset)
            user.login(lab.OWNER)
            for name in lab.NAMES:
                if name == "osaka" and isolated:
                    continue
                def renewed():
                    with contextlib.closing(sqlite3.connect("/var/lib/relaygrant-"+name+"/node.db")) as cx:
                        row=cx.execute("select verified from grants where id=?", (long_id,)).fetchone()
                        return row and row[0] >= int(time.time()) + offset - 5
                lab.wait(renewed)
        isolated = False
        for day in range(1, 5):
            advance(day)
            assert lab.available(d["Primary"]) and lab.available(d["Backup"])
            stream.check()
        advance(5)
        assert lab.available(d["Primary"]) and not lab.available(d["Backup"])
        stream.check()
        target = user.change("create",Kind="share",TermMode="open")
        victim_d = user.delivery(target)
        victim_profile = user.call(victim_d["Primary"])["proxies"][0]
        victim_stream = Stream(stack,victim_profile,ports)
        control_la = Stream(stack,user.call(d["Primary"])["proxies"][1],ports)
        lab.disconnect("osaka")
        isolated = True
        try:
            user.change("revoke",target)
            victim_stream.check()
            for day in (6,7,8):
                advance(day)
                control_la.check()
            assert not user.grant(target)["Contained"]
            assert not lab.available(victim_d["Primary"]) and not lab.available(victim_d["Backup"])
            assert not lab.udp_echo(victim_stream.udp,victim_stream.client)
            lab.denied(stack,victim_profile,ports)
        finally:
            lab.disconnect("osaka",False)
        lab.wait(lambda:user.grant(target)["Contained"])
        lab.wait(lambda:lab.available(d["Primary"]))
        Stream(stack,proxy,ports).check()
        control_la.check()
        print("A27 主地址与原连接持续、备用第七天独立到期、失联超时仍待回执、恢复隔离通过。",flush=True)
        print(f"A22 同内核正常重启、异常恢复和两种截止通过。连续样本 {len(observations)}，最大间隔 {gap:.3f}s。", flush=True)


def cold_boot():
    marker = lab.ROOT / "kernel-reboot-fixture"
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    with contextlib.ExitStack() as stack:
        if not marker.exists():
            ports = echo_servers(stack)
            lab.launch_lab(stack, ports)
            user = lab.Browser()
            user.login(lab.OWNER)
            lab.wait(lambda: all(n["Seen"] for n in user.call("list")["Registry"]),90)
            gid = user.change("create", Kind="share", TermMode="open")
            proxy = user.call(user.delivery(gid)["Primary"])["proxies"][0]
            Stream(stack, proxy, ports).check()
            marker.write_text(json.dumps([boot, gid, proxy, ports, lease(gid)]))
            os.sync()
            print("A22_KERNEL_BEFORE " + hashlib.sha256(boot.encode()).hexdigest()[:12], flush=True)
            subprocess.run(["systemctl", "--no-block", "reboot"], check=True)
            while True:
                time.sleep(60)
        old_boot, gid, proxy, ports, old = json.loads(marker.read_text())
        assert old_boot != boot and old[0] == old_boot and list(lease(gid)) == old
        echo_servers(stack, ports)
        # 第二次启动保留原磁盘，客机没有外部网卡，也没有自动启动的管理端。
        with socket.socket() as test:
            assert test.connect_ex(("127.0.0.1", 21510)) != 0
        lab.system("start", "relaygrant-osaka")
        unit = "relaygrant-grant-osaka@" + gid
        lab.system("start", unit)
        lab.wait(lambda: not unit_pid(unit))
        lab.denied(stack, proxy, ports)
        assert list(lease(gid)) == old
        restart_manager(stack)
        lab.wait(lambda: unit_pid(unit) > 0, 60)
        lab.wait(lambda: lease(gid)[0] == boot)
        Stream(stack, proxy, ports).check()
        print("A22_KERNEL_AFTER " + hashlib.sha256(boot.encode()).hexdigest()[:12] +
              " 拒绝离线旧授权；新鲜核对后原文件恢复", flush=True)


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["guest"]:
        cold_boot()
    elif not sys.argv[1:]:
        same_boot()
    else:
        raise SystemExit(2)
