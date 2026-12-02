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
        assert lab.udp_echo(self.udp, self.client)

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
            gid = user.change("create", Kind="share", End=now + days * 86400)
            profile = user.call(user.delivery(gid)["Primary"])["proxies"][0]
            samples.append((gid, profile, Stream(stack, profile, ports)))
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
            gid = user.change("create", Kind="share", End=int(time.time()) + 7*86400)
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
