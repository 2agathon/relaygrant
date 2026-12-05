"""双节点共用的订阅执行程序。配置与数据库仅对本机服务账号开放。"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import html
import errno
import hashlib
import hmac
import http.server
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

GRACE = 48 * 3600
SYNC_PROCESS = secrets.token_hex(16)
GRANT_ID = re.compile(r"RG-[0-9]{4,8}\Z")


@dataclasses.dataclass(frozen=True)
class Decision:
    ID: str
    State: str
    Key: str
    Rev: int
    Version: int
    Port: int
    End: int
    Verified: int
    Artifact: dict | None
    PreserveArtifact: bool = False
    NodeID: str = ""
    RetiredVersion: int = 0
    EdgeRev: int = 0

    def validate(self, cfg):
        if not GRANT_ID.fullmatch(self.ID) or self.State not in ("active", "revoked", "expired", "edge", "removed"):
            raise ValueError("授权记录无效")
        if cfg.get("node_id") != self.NodeID and (cfg.get("node_id") or self.NodeID):
            raise ValueError("决定属于其他节点")
        if not cfg["port_min"] <= self.Port <= cfg["port_max"] or min(self.Rev, self.Version) < 1:
            raise ValueError("端口或版本无效")
        if self.State == "active" and len(self.Key) < 32:
            raise ValueError("节点凭据无效")


def db(cfg):
    cx = sqlite3.connect(Path(cfg["directory"]) / "node.db", timeout=3)
    cx.row_factory = sqlite3.Row
    return cx


def init(cfg):
    Path(cfg["directory"]).mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.closing(db(cfg)) as cx:
        cx.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS grants(
                id TEXT PRIMARY KEY, rev INTEGER, version INTEGER, port INTEGER,
                state TEXT, secret TEXT, deadline INTEGER, verified INTEGER, epoch TEXT,
                token TEXT UNIQUE, content TEXT, until_at INTEGER, digest TEXT);
            CREATE TABLE IF NOT EXISTS boot(epoch TEXT);
            CREATE TABLE IF NOT EXISTS leases(
                id TEXT PRIMARY KEY REFERENCES grants(id), epoch TEXT NOT NULL,
                sequence INTEGER NOT NULL, bound REAL NOT NULL, seal TEXT NOT NULL);
        """)


def boot_id():
    try:
        return str(uuid.UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip()))
    except (OSError, ValueError):
        return None


def boot_seconds():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def lease_seal(cfg, values):
    payload = json.dumps(values, separators=(",", ":"), ensure_ascii=True).encode()
    return hmac.new(cfg["token"].encode(), payload, hashlib.sha256).hexdigest()


def current(cfg, gid):
    with contextlib.closing(db(cfg)) as cx:
        r = cx.execute("""SELECT g.*, l.epoch AS boot_epoch, l.sequence, l.bound, l.seal
                         FROM grants g LEFT JOIN leases l ON l.id=g.id WHERE g.id=?""", (gid,)).fetchone()
    if r is None:
        return None
    row = dict(r)
    fields = tuple(row[k] for k in ("id", "rev", "version", "port", "state", "secret", "deadline",
                                   "verified", "epoch", "token", "content", "until_at", "digest", "sequence", "bound"))
    row["trusted"] = bool(row["epoch"] and row["boot_epoch"] == row["epoch"] and row["seal"] and
                          hmac.compare_digest(row["seal"], lease_seal(cfg, fields)))
    row["fresh"] = row["trusted"] and boot_id() == row["epoch"]
    return row


def live_lease(row, now):
    return bool(row and row["fresh"] and
                now < min(row["deadline"], row["verified"] + GRACE) and boot_seconds() < row["bound"])


def live_download(row, now):
    if not live_lease(row, now) or now >= row["until_at"]:
        return False
    # 同一封存快照为两个截止提供相同的单调时间起点。
    deadline = min(row["deadline"], row["verified"] + GRACE)
    return boot_seconds() < row["bound"] - max(0, deadline - row["until_at"])


def allowed(row, now):
    return live_lease(row, now) and row["state"] == "active"


def stats_key(cfg, row):
    return hmac.new(cfg["token"].encode(), f'{row["id"]}/{row["version"]}'.encode(), hashlib.sha256).hexdigest()


def udp_free(cfg, port):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.bind((cfg["bind"], port))
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                return False
            raise
        return True


def local_online(cfg, row):
    req = urllib.request.Request(f'http://127.0.0.1:{row["port"]}/online', headers={"Authorization": stats_key(cfg, row)})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=0.5) as res:
        return int(json.load(res).get("subscriber", 0))


def server_settings(cfg, row):
    params = {
        "listen": f'{cfg["bind"]}:{row["port"]}', "tls": {"cert": cfg["cert"], "key": cfg["key"]},
        # 探针使用独立身份。订阅者的在线采样不会把节点自检算进去。
        "auth": {"type": "userpass", "userpass": {"subscriber": row["secret"], "health": stats_key(cfg, row)}},
        "trafficStats": {"listen": f'127.0.0.1:{row["port"]}', "secret": stats_key(cfg, row)},
        "acl": {"inline": ["reject(" + cidr + ")" for cidr in (
            "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
            "169.254.0.0/16", "0.0.0.0/8", "100.64.0.0/10", "::1", "fc00::/7", "fe80::/10")]},
    }
    # 回环实验只允许显式登记的回显端口，生产配置不开放内网目的地。
    if cfg.get("lab_echo_ports"):
        if cfg["bind"] != "127.0.0.1":
            raise ValueError("回显实验只能使用回环监听")
        params["acl"]["inline"][:0] = [f"direct(127.0.0.1, */{int(n)})" for n in cfg["lab_echo_ports"]]
    return params


def verify_auth(cfg, row):
    # 官方客户端在完成 QUIC 鉴权后才开放本地转发监听；探针不访问第三方目的地。
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        check_port = reservation.getsockname()[1]
    address = "127.0.0.1" if cfg["bind"] == "0.0.0.0" else cfg["bind"]
    spec = {"server": f'{address}:{row["port"]}', "auth": "health:" + stats_key(cfg, row),
            "tls": {"sni": cfg["sni"], "ca": cfg.get("probe_ca", cfg["cert"])},
            "tcpForwarding": [{"listen": f"127.0.0.1:{check_port}", "remote": "127.0.0.1:1"}]}
    with tempfile.NamedTemporaryFile(dir=cfg["directory"], mode="w", suffix=".json") as tmp:
        json.dump(spec, tmp)
        tmp.flush()
        probe = subprocess.Popen([cfg["binary"], "client", "--disable-update-check", "-c", tmp.name],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            end = time.monotonic() + 4
            while probe.poll() is None and time.monotonic() < end:
                try:
                    with socket.create_connection(("127.0.0.1", check_port), .15):
                        return
                except OSError:
                    time.sleep(.04)
            raise RuntimeError("新凭据的 TLS 连接验证失败")
        finally:
            if probe.poll() is None:
                probe.kill()
            probe.wait(2)


def instance(cfg, gid):
    row = current(cfg, gid)
    if not allowed(row, time.time()):
        return
    version, epoch = row["version"], row["epoch"]
    with tempfile.NamedTemporaryFile(dir=cfg["directory"], mode="w", suffix=".json") as tmp:
        json.dump(server_settings(cfg, row), tmp)
        tmp.flush()
        child = subprocess.Popen([cfg["binary"], "server", "--disable-update-check", "-c", tmp.name],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        done = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: done.set())
        try:
            while child.poll() is None and not done.is_set():
                row = current(cfg, gid)
                if not allowed(row, time.time()) or row["epoch"] != epoch or row["version"] != version:
                    break
                done.wait(max(0, min(0.15, min(row["deadline"], row["verified"] + GRACE) - time.time())))
        finally:
            if child.poll() is None:
                child.terminate()
            try:
                child.wait(2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


class Supervisor:
    def __init__(self, cfg, path):
        self.cfg, self.path = cfg, path
        self.children = {}
        self.verified = {}
        self.unit = cfg.get("unit", "relaygrant-grant")
        if not re.fullmatch(r"relaygrant-grant(?:-[a-z]+)?", self.unit):
            raise ValueError("服务单元名称无效")
        self.local = cfg.get("local_children", False)
        if self.local and cfg["bind"] != "127.0.0.1":
            raise ValueError("本机子进程模式要求回环监听")

    def stop(self, gid):
        if self.local:
            p = self.children.pop(gid, None)
            if p and p.poll() is None:
                p.terminate()
                p.wait(5)
        else:
            subprocess.run(["systemctl", "stop", f"{self.unit}@{gid}.service"], check=True, timeout=12,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def start(self, gid):
        if self.local:
            self.children[gid] = subprocess.Popen([sys.executable, __file__, "instance", self.path, gid])
        else:
            subprocess.run(["systemctl", "start", f"{self.unit}@{gid}.service"], check=True, timeout=12,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stage(self, d, seq, request_boot=None):
        d.validate(self.cfg)
        now = time.time()
        if d.Verified != seq // 1000000000:
            raise ValueError("授权核对时间无效")
        old = current(self.cfg, d.ID)
        epoch = boot_id()
        if not epoch or (old and old["trusted"] and seq <= old["sequence"]):
            raise ValueError("启动标识或授权快照序号无法核实")
        if old and old["trusted"] and (d.Rev < old["rev"] or d.Version < old["version"] or d.Verified < old["verified"] or
                    (old["state"] in ("revoked", "expired") and d.State == "active")):
            raise ValueError("拒绝回退授权")
        token = content = fingerprint = None
        until = 0
        if d.Artifact and d.State in ("active", "edge", "removed"):
            a = d.Artifact
            token, content, until = a["Token"], a["Content"], a["Until"]
            payload = f"{token}\n{until}\n{content}"
            mode = a.get("Mode")
            if "Mode" not in a:
                if until > d.End:
                    raise ValueError("下载截止超出授权")
            else:
                role = self.cfg.get("download_role")
                if d.End != d.Verified + GRACE or not (
                    (role == "primary" and mode == "primary-lease" and until == 0) or
                    (role == "backup" and mode == "backup-fixed" and 0 < until <= d.Verified + 7 * 86400)
                ):
                    raise ValueError("长期下载用途或期限无效")
                payload = f"open-v1/{mode}\n{payload}"
                # 文件身份固定，缓存的实际放行时间随本次封存许可截短。
                until = d.End if mode == "primary-lease" else min(until, d.End)
            fingerprint = hashlib.sha256(payload.encode()).hexdigest()
            if not hmac.compare_digest(fingerprint, a["Digest"]):
                raise ValueError("交付内容核对失败")
            token = hashlib.sha256(token.encode()).hexdigest()
        if d.PreserveArtifact and old and old["fresh"] and old["state"] == "active" and old["version"] == d.Version and old["rev"] == d.Rev:
            token, content, until, fingerprint = old["token"], old["content"], old["until_at"], old["digest"]
        # 先持久化本次授权和入口隔离，进程退出后才能回报完成。
        # 请求发出时采样。传输、排队和时钟回拨均不能给同一次核对增加宽限。
        tick = boot_seconds()
        anchor = tick if request_boot is None else request_boot
        bound = float(min(anchor + min(d.End - d.Verified, GRACE),
                          tick + min(d.End, d.Verified + GRACE) - now))
        values = (d.ID, d.Rev, d.Version, d.Port, d.State, d.Key, d.End, d.Verified, epoch,
                  token, content, until, fingerprint)
        with contextlib.closing(db(self.cfg)) as cx, cx:
            cx.execute("INSERT OR REPLACE INTO grants VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       values)
            cx.execute("INSERT OR REPLACE INTO leases VALUES(?,?,?,?,?)",
                       (d.ID, epoch, seq, bound, lease_seal(self.cfg, (*values, seq, bound))))
        row = current(self.cfg, d.ID)
        report = dict(ID=d.ID, NodeID=d.NodeID, RetiredVersion=d.RetiredVersion, EdgeRev=d.EdgeRev, Rev=d.Rev, Version=d.Version, Sequence=seq, Failed=False,
                      DisabledSaved=True, OldExited=False, PortReleased=False, NewReady=False,
                      Online=None, Digest=fingerprint or "")
        if allowed(row, now):
            try:
                online = local_online(self.cfg, row)
            except (OSError, ValueError):
                if old and old["version"] == d.Version and old["fresh"] and not udp_free(self.cfg, d.Port):
                    # 观测短时失效时保留健康连接；下轮核实端口归属与实例状态。
                    raise RuntimeError("等待核对既有实例")
                self.stop(d.ID)
                if not udp_free(self.cfg, d.Port):
                    raise RuntimeError("旧监听仍被占用")
                self.verified.pop(d.ID, None)
                self.start(d.ID)
                deadline = time.monotonic() + 4
                while True:
                    try:
                        online = local_online(self.cfg, row)
                        if not udp_free(self.cfg, d.Port):
                            break
                    except (OSError, ValueError):
                        pass
                    if time.monotonic() >= deadline:
                        raise RuntimeError("新实例未就绪")
                    time.sleep(0.05)
            if self.verified.get(d.ID) != (d.Version, row["epoch"]):
                verify_auth(self.cfg, row)
                self.verified[d.ID] = (d.Version, row["epoch"])
            report.update(NewReady=True, Online=online)
        else:
            self.verified.pop(d.ID, None)
            self.stop(d.ID)
            if not udp_free(self.cfg, d.Port):
                raise RuntimeError("停用后端口仍被占用")
            report["Online"] = 0
        report.update(OldExited=True, PortReleased=True)
        return report


def edge_handler(cfg):
    class Downloads(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            match = re.fullmatch(r"/d/([A-Za-z0-9_-]{43})", self.path)
            found = None
            if match:
                token = hashlib.sha256(match.group(1).encode()).hexdigest()
                now = time.time()
                with contextlib.closing(db(cfg)) as cx:
                    match = cx.execute("SELECT id FROM grants WHERE token=?", (token,)).fetchone()
                if match:
                    row = current(cfg, match[0])
                    if live_download(row, now) and row["state"] in ("active", "edge", "removed") and row["token"] == token:
                        found = (row["content"],)
            browser = "text/html" in self.headers.get("Accept", "")
            if found:
                body = found[0].encode()
            elif browser:
                target = html.escape(cfg.get("public_url", cfg["manager"]), quote=True)
                body = (f'<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
                        f'<title>订阅地址已失效 · Relaygrant</title><link rel="stylesheet" href="{target}/style.css">'
                        '<header><span class="brand"><i class="mark"></i>relaygrant</span><small>订阅领取与取回</small></header>'
                        '<main class="public"><h1>订阅地址已失效</h1><p>已下载的配置按订阅授权运行。匿名分享请向管理者报出订阅编号。'
                        '已验证领取的账号可以从独立入口取回。</p>'
                        f'<form action="{target}/"><label for="recover">订阅编号</label><input id="recover" name="recover" required pattern="RG-[0-9]{{4,8}}">'
                        '<div class="actions"><button class="primary">验证原领取账号</button></div></form></main></html>').encode()
            else:
                body = "此地址已失效，请通过管理者或原领取账号重新取回。".encode()
            self.send_response(200 if found else 410)
            self.send_header("Content-Type", ("application/yaml" if found else ("text/html" if browser else "text/plain")) + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    return Downloads


def exchange(cfg, reports=None):
    boot = boot_id()
    stamp = hmac.new(cfg["token"].encode(), boot.encode(), hashlib.sha256).hexdigest() if boot else ""
    req = urllib.request.Request(cfg["manager"] + "/node/v2/sync",
                                 headers={"Authorization": "Bearer " + cfg["token"], "Content-Type": "application/json",
                                          "X-Relaygrant-Term": "open-v1/" + cfg.get("download_role", "unconfigured"),
                                          "X-Relaygrant-Boot": stamp, "X-Relaygrant-Process": SYNC_PROCESS},
                                 data=None if reports is None else json.dumps(reports).encode())
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None
    with urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({})).open(req, timeout=6) as res:
        return json.load(res)


def run(cfg, path):
    init(cfg)
    supervisor = Supervisor(cfg, path)
    edge = http.server.ThreadingHTTPServer(("127.0.0.1", cfg["edge_port"]), edge_handler(cfg))
    threading.Thread(target=edge.serve_forever, daemon=True).start()
    done = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: done.set())
    last_error = False
    try:
        while not done.is_set():
            try:
                request_boot = boot_seconds()
                snapshot = exchange(cfg)
                if abs(time.time() - snapshot["Sequence"] / 1000000000) > 30:
                    raise ValueError("收到过期的管理快照")
                reports = []
                for raw in sorted(snapshot["Decisions"], key=lambda item: isinstance(item, dict) and item.get("State") == "active"):
                    try:
                        d = Decision(**raw)
                    except TypeError:
                        continue
                    try:
                        reports.append(supervisor.stage(d, snapshot["Sequence"], request_boot))
                    except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
                        reports.append(dict(ID=d.ID, NodeID=d.NodeID, RetiredVersion=d.RetiredVersion, EdgeRev=d.EdgeRev, Rev=d.Rev, Version=d.Version, Sequence=snapshot["Sequence"], Failed=True))
                exchange(cfg, reports)
                last_error = False
            except (OSError, ValueError, KeyError, sqlite3.Error):
                if not last_error:
                    print("管理通信暂不可用，按本地授权期限执行", flush=True)
                last_error = True
            done.wait(2)
    finally:
        edge.shutdown()
        for gid in list(supervisor.children):
            supervisor.stop(gid)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("serve", "instance"))
    parser.add_argument("config")
    parser.add_argument("id", nargs="?")
    args = parser.parse_args()
    cfg = json.loads(Path(args.config).read_text())
    origin = urllib.parse.urlsplit(cfg["manager"])
    if origin.scheme != "https" and not (origin.scheme == "http" and ipaddress.ip_address(origin.hostname).is_loopback):
        raise ValueError("管理通信要求 HTTPS")
    if args.mode == "instance":
        if not GRANT_ID.fullmatch(args.id or ""):
            raise ValueError("实例编号无效")
        instance(cfg, args.id)
    else:
        run(cfg, args.config)
