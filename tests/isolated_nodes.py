"""在无外网、以 systemd 为 PID 1 的 Linux 测试容器内运行双节点验收。"""
import concurrent.futures
import contextlib
import hashlib
import http.cookiejar
import json
import os
from pathlib import Path
import secrets
import select
import shutil
import socket
import socketserver
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = Path("/var/lib/rg-lab")
TOOLS = Path("/opt/rg-lab")
NAMES = ["osaka", "losangeles"]
BASE = "http://127.0.0.1:21510"
OWNER = "owner@example.invalid"


def wait(fn, seconds=20):
    limit = time.monotonic() + seconds
    while True:
        value = fn()
        if value:
            return value
        if time.monotonic() >= limit:
            raise AssertionError("等待条件超时：" + fn.__name__)
        time.sleep(.12)


class Browser:
    def __init__(self):
        self.open = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(self, path, body=None, expected=200):
        url = path if path.startswith("http:") else BASE + "/api/" + path
        req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            res = self.open.open(req, timeout=4)
        except urllib.error.HTTPError as exc:
            assert exc.code == expected, (path.split("?")[0].split("/d/")[0], exc.code, expected)
            return None
        with res:
            assert res.status == expected
            return json.load(res)

    def login(self, email, invite="", gid=""):
        self.call("code", dict(Email=email, Invite=invite, ID=gid))
        code = (ROOT / (hashlib.sha256(email.encode()).hexdigest()+".mail")).read_text()
        self.call("login", dict(Email=email, Code=code))

    def grant(self, gid):
        return next(g for g in self.call("list")["Grants"] if g["ID"] == gid)

    def change(self, op, gid="", **fields):
        if op == "create" and "Scope" not in fields:
            fields["Scope"] = ["osaka", "los-angeles"]
        rev = self.grant(gid)["Rev"] if gid else 0
        return self.call("change", dict(Op=op, ID=gid, Expected=rev, Request=secrets.token_hex(16), **fields))

    def delivery(self, gid):
        def ready():
            view = self.grant(gid)
            return view["Ready"] and view["PrimaryReady"] and view["BackupReady"]
        wait(ready, 35)
        return self.call("delivery?id=" + gid)


class TCP(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class Echo(socketserver.BaseRequestHandler):
    def handle(self):
        while data := self.request.recv(4096):
            self.request.sendall(data)


class Datagram(socketserver.BaseRequestHandler):
    def handle(self):
        data, sock = self.request
        sock.sendto(data, self.client_address)


def system(*args):
    return subprocess.run(["systemctl", *args], check=True, capture_output=True, timeout=25)


def port(kind=socket.SOCK_STREAM):
    with socket.socket(socket.AF_INET, kind) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Client:
    def __init__(self, stack, proxy, echo_ports, via=None):
        self.tcp, self.udp = port(), port(socket.SOCK_DGRAM)
        self.remote = via or proxy["port"]
        cfg = dict(server="127.0.0.1:"+str(self.remote), auth=proxy["password"],
                   tls=dict(sni="localhost", ca=str(ROOT/"cert.pem")),
                   tcpForwarding=[dict(listen=f"127.0.0.1:{self.tcp}", remote=f"127.0.0.1:{echo_ports[0]}")],
                   udpForwarding=[dict(listen=f"127.0.0.1:{self.udp}", remote=f"127.0.0.1:{echo_ports[1]}")])
        tmp = stack.enter_context(tempfile.NamedTemporaryFile(mode="w", suffix=".json"))
        json.dump(cfg, tmp); tmp.flush()
        self.proc = subprocess.Popen([str(TOOLS/"hysteria"), "client", "--disable-update-check", "-c", tmp.name],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        stack.callback(self.close)

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(4)

    def connect(self):
        if self.proc.poll() is not None:
            raise AssertionError("客户端提前退出")
        try:
            return socket.create_connection(("127.0.0.1", self.tcp), .5)
        except OSError:
            return None


def tcp_echo(sock):
    token = os.urandom(37)
    try:
        sock.settimeout(1)
        sock.sendall(token)
        received = b""
        while len(received) < len(token):
            v = sock.recv(len(token)-len(received))
            if not v:
                return False
            received += v
        return token == received
    except OSError:
        return False


def udp_echo(sock, client):
    token=os.urandom(32)
    try:
        sock.settimeout(.6)
        sock.sendto(token, ("127.0.0.1",client.udp))
        return sock.recv(2048)==token
    except OSError:
        return False


class Flow:
    def __init__(self, stack, proxy, echo_ports):
        self.client = Client(stack, proxy, echo_ports)
        self.tcp = stack.enter_context(wait(self.client.connect, 6))
        self.udp = stack.enter_context(socket.socket(socket.AF_INET,socket.SOCK_DGRAM))
        assert tcp_echo(self.tcp) and udp_echo(self.udp,self.client)

    def check(self, ok=True):
        assert tcp_echo(self.tcp) == ok
        assert udp_echo(self.udp,self.client) == ok


class Handshake:
    """在服务端首个 QUIC 应答和客户端之间暂停，确保操作发生时确有建连在途。"""
    def __init__(self, stack, server_port):
        self.sock=stack.enter_context(socket.socket(socket.AF_INET,socket.SOCK_DGRAM))
        self.sock.bind(("127.0.0.1",0));self.port=self.sock.getsockname()[1]
        self.server=("127.0.0.1",server_port);self.waiting=threading.Event();self.release=threading.Event()
        self.done=threading.Event()
        stack.callback(self.done.set)
        threading.Thread(target=self.proxy,daemon=True).start()

    def proxy(self):
        peer=None
        while not self.done.is_set():
            try:
                if not select.select([self.sock],[],[],.2)[0]:
                    continue
                data,source=self.sock.recvfrom(65535)
                if source==self.server and peer:
                    self.waiting.set()
                    if self.release.wait(20):
                        self.sock.sendto(data,peer)
                elif source!=self.server:
                    peer=source;self.sock.sendto(data,self.server)
            except OSError:
                return


def launch_lab(stack, echo_ports):
    ROOT.mkdir(mode=0o700,parents=True,exist_ok=True)
    subprocess.run(["openssl","req","-x509","-newkey","rsa:2048","-nodes","-days","7",
                    "-subj","/CN=localhost","-addext","subjectAltName=DNS:localhost",
                    "-keyout",str(ROOT/"key.pem"),"-out",str(ROOT/"cert.pem")],check=True,capture_output=True)
    manager=subprocess.Popen([str(TOOLS/"controller.test"),"-test.run","^TestLoopbackFixture$","-test.timeout=0"],
                             env={**os.environ,"RELAYGRANT_TEST_DIR":str(ROOT)},stdout=subprocess.DEVNULL)
    stack.callback(manager.kill)
    settings=wait(lambda: json.loads((ROOT/"fixture.json").read_text()) if (ROOT/"fixture.json").exists() else None)
    hooks=ROOT/"test-clock";hooks.mkdir(exist_ok=True)
    (hooks/"sitecustomize.py").write_text("import time\nfrom pathlib import Path\nreal=time.time\ndef clock():\n try: return real()+int(Path('/var/lib/rg-lab/offset').read_text())\n except FileNotFoundError: return real()\ntime.time=clock\n")
    for i,name in enumerate(NAMES):
        cfg=dict(directory="/var/lib/relaygrant-"+name,binary=str(TOOLS/"hysteria"),cert=str(ROOT/"cert.pem"),key=str(ROOT/"key.pem"),
                 download_role=settings["Nodes"][i].get("Role",""),node_id=settings["Nodes"][i]["ID"],token=settings["Nodes"][i]["Token"],manager=BASE,edge_port=21511+i,port_min=23100+100*i,port_max=23123+100*i,
                 bind="127.0.0.1",sni="localhost",lab_echo_ports=echo_ports,unit="relaygrant-grant-"+name)
        cfgpath=ROOT/(name+".json");cfgpath.write_text(json.dumps(cfg))
        for source,target in [("relaygrant-node.service","relaygrant-"+name+".service"),("relaygrant-grant@.service",cfg["unit"]+"@.service")]:
            unit=(TOOLS/source).read_text().replace("/usr/local/lib/relaygrant/agent.py",str(TOOLS/"agent.py")).replace("/etc/relaygrant/node.json",str(cfgpath)).replace("relaygrant-node","relaygrant-"+name)
            unit=unit.replace("[Service]", "[Service]\nEnvironment=PYTHONPATH="+str(hooks))
            Path("/etc/systemd/system",target).write_text(unit)
    system("daemon-reload")
    for name in NAMES:
        system("start","relaygrant-"+name)
        stack.callback(system,"stop","relaygrant-"+name)
    return manager


def offset(value):
    temp=ROOT/"offset.tmp";temp.write_text(str(value));temp.replace(ROOT/"offset")


def disconnect(name, off=True):
    # 单独切断该测试节点对管理端的请求，保留原进程、转发和下载服务。
    unit="relaygrant-"+name+".service"
    pid=int(system("show","-p","MainPID","--value",unit).stdout)
    os.kill(pid, __import__("signal").SIGSTOP if off else __import__("signal").SIGCONT)


def denied(stack, proxy, echos):
    c=Client(stack,proxy,echos)
    def stopped():
        if c.proc.poll() is not None: return True
        s=c.connect()
        if s:
            with s: assert not tcp_echo(s), "旧凭据重新转发"
        return False
    # 未监听的 UDP 端口可能等待客户端超时，需同时核实监听已释放。
    try:
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1",proxy["port"]))
        time.sleep(.2)
        if c.proc.poll() is None:
            sock=c.connect()
            if sock:
                with sock: assert not tcp_echo(sock)
    except OSError:
        wait(stopped,12)


def main():
    with contextlib.ExitStack() as stack:
        echos=[]
        for cls,handler in [(TCP,Echo),(socketserver.UDPServer,Datagram)]:
            srv=stack.enter_context(cls(("127.0.0.1",0),handler))
            threading.Thread(target=srv.serve_forever,daemon=True).start();stack.callback(srv.shutdown)
            echos.append(srv.server_address[1])
        launch_lab(stack,echos)
        user=Browser();user.login(OWNER)
        now=int(time.time());end=now+12*86400
        alpha=user.change("create",Kind="personal",End=end);beta=user.change("create",Kind="share",End=end)
        gamma=user.change("create",Kind="share",End=end);invite_id=user.change("create",Kind="share",End=end,Verified=True)
        def profile(gid):
            d=user.delivery(gid);p=user.call(d["Primary"]);assert p==user.call(d["Backup"]);return d,p
        da,pa=profile(alpha);db,pb=profile(beta);dg,pg=profile(gamma)
        af=[Flow(stack,p,echos) for p in pa["proxies"]]
        bf=[Flow(stack,p,echos) for p in pb["proxies"]]
        cf=[Flow(stack,p,echos) for p in pg["proxies"]]
        # 始终沿同一 TCP 套接字和同一 UDP 客户端核对随机回显。
        failures=[];stop=threading.Event()
        def monitor():
            while not stop.wait(.12):
                try:
                    for flow in cf:flow.check()
                except (OSError,AssertionError):
                    failures.append("对照转发中断");return
        thread=threading.Thread(target=monitor,daemon=True);thread.start();stack.callback(stop.set)
        wait(lambda:all((r["Online"] or 0)>=1 for r in user.grant(alpha)["Nodes"]))
        # 修改公共规则，两份订阅保持原凭据、主备等价。
        (ROOT/"rules.json").write_text(json.dumps(["DOMAIN,example.invalid,DIRECT","MATCH,线路选择"]))
        wait(lambda:user.call(da["Primary"])["rules"][0]=="DOMAIN,example.invalid,DIRECT" and user.call(db["Backup"])["rules"][0]=="DOMAIN,example.invalid,DIRECT")
        for gid,prior in [(alpha,pa),(beta,pb)]:
            _,fresh=profile(gid);assert fresh["proxies"]==prior["proxies"] and user.grant(gid)["End"]==end
        print("A07 主备规则更新通过",flush=True)
        invited=user.delivery(invite_id)["Invite"].split("invite=")[1]
        readers=[Browser(),Browser()];emails=["one@example.invalid","two@example.invalid"]
        for client,email in zip(readers,emails):client.login(email,invited)
        def claim(idx):
            try:return readers[idx].call("claim",dict(Invite=invited))==invite_id
            except AssertionError as e:
                assert e.args[0][1]==409;return False
        with concurrent.futures.ThreadPoolExecutor(2) as pool:winners=list(pool.map(claim,[0,1]))
        assert sum(winners)==1;wi=winners.index(True);reader=readers[wi]
        assert reader.call("claim",dict(Invite=invited))==invite_id
        print("A08 并发领取与同账号重试通过",flush=True)
        user.change("rotate",alpha)
        wait(lambda:user.grant(alpha)["Ready"])
        for flow in af:flow.check(False)
        for proxy in pa["proxies"]:denied(stack,proxy,echos)
        for old in [da["Primary"],da["Backup"]]:user.call(old,expected=410)
        for f in bf:f.check()
        user.call("delivery?id="+alpha,expected=403)
        offset(65);user.login(OWNER)
        _,newa=profile(alpha);assert all(p["password"]!=old["password"] for p,old in zip(newa["proxies"],pa["proxies"]))
        for p in newa["proxies"]:Flow(stack,p,echos)
        print("A01/A03 个人配置转发、旧主备隔离与两地换密通过",flush=True)
        user.change("rotate",invite_id);wait(lambda:user.grant(invite_id)["Ready"])
        reader.call("delivery?id="+invite_id,expected=403);reader.login(emails[wi],gid=invite_id)
        reader.delivery(invite_id);readers[1-wi].call("delivery?id="+invite_id,expected=403)
        print("A10 独立身份恢复通过",flush=True)
        # 完全停止大阪测试入口，空缓存洛杉矶仍能独立工作。
        stop.set();thread.join(4)
        assert not failures, "定向换密影响了对照原连接"
        system("stop","relaygrant-osaka")
        bf[1].check()
        restored=Browser().call(db["Backup"]);assert len(restored["proxies"])==2
        Flow(stack,restored["proxies"][1],echos)
        system("start","relaygrant-osaka");wait(lambda:user.call(db["Primary"])==restored if available(db["Primary"]) else False)
        # 本轮整机故障有意停止了大阪所有实例；对照从故障恢复后重新建立，再独立监测定向收回。
        assert not failures
        bf=[Flow(stack,p,echos) for p in pb["proxies"]];cf=[Flow(stack,p,echos) for p in pg["proxies"]]
        failures.clear();stop.clear();thread=threading.Thread(target=monitor,daemon=True);thread.start()
        print("A04 大阪离线、洛杉矶空缓存恢复通过",flush=True)
        disconnect("osaka")
        gate=Handshake(stack,pb["proxies"][1]["port"]);pending=Client(stack,pb["proxies"][1],echos,via=gate.port)
        assert gate.waiting.wait(7)
        saved_rules=(ROOT/"rules.json").read_bytes()
        (ROOT/"rules.json").write_bytes(b"invalid")
        user.change("revoke",beta);wait(lambda:user.grant(beta)["Nodes"][1]["Execution"]=="已确认")
        assert not user.grant(beta)["Contained"] and user.grant(beta)["Nodes"][0]["Execution"]=="待确认"
        bf[0].check();bf[1].check(False);gate.release.set()
        denied(stack,pb["proxies"][1],echos)
        wait(lambda:pending.proc.poll() is not None,18)
        disconnect("osaka",False);wait(lambda:user.grant(beta)["Contained"])
        for f in bf:f.check(False)
        for p in pb["proxies"]:denied(stack,p,echos)
        assert not failures
        (ROOT/"rules.json").write_bytes(saved_rules)
        print("A02/A05 两地收回、在途握手与对照原连接通过",flush=True)
        stop.set();thread.join(3)
        # 先让短授权到期，再让其余授权的 48 小时宽限先到。
        short=user.change("create",Kind="share",End=now+7100);_,ps=profile(short)
        sf=[Flow(stack,p,echos) for p in ps["proxies"]]
        for name in NAMES:disconnect(name)
        offset(7200);time.sleep(.5)
        for f in sf:f.check(False)
        for p in ps["proxies"]:denied(stack,p,echos)
        for f in cf:f.check()
        offset(49*3600);time.sleep(.5)
        for f in cf:f.check(False)
        for p in pg["proxies"]:denied(stack,p,echos)
        # 保持洛杉矶管理端对两个节点都不可达，重启节点并核对没有监听。
        manager=next(p for p in Path("/proc").iterdir() if p.name.isdigit() and (p/"comm").read_text().strip()=="controller.test")
        os.kill(int(manager.name),__import__("signal").SIGSTOP)
        for name in NAMES:
            disconnect(name,False);system("restart","relaygrant-"+name)
        time.sleep(.5)
        for p in pg["proxies"]:denied(stack,p,echos)
        os.kill(int(manager.name),__import__("signal").SIGCONT)
        user.call("list",expected=403);user.login(OWNER)
        wait(lambda:available(dg["Backup"]))
        for p in pg["proxies"]:Flow(stack,p,echos)
        for p in ps["proxies"]:denied(stack,p,echos)
        for p in pb["proxies"]:denied(stack,p,echos)
        print("A06 截止、48 小时失联、离线重启和恢复通过",flush=True)
        # 时间只前进。刷新节点授权后越过备用地址而早于订阅截止。
        new_invite=user.change("create",Kind="share",End=end,Verified=True)
        stale_invite=user.delivery(new_invite)["Invite"].split("invite=")[1]
        surviving=[Flow(stack,p,echos) for p in pg["proxies"]]
        for step in [3,4,5,6,7,8]:
            offset(step*86400);time.sleep(3)
        user.login(OWNER);Browser().call(dg["Backup"],expected=410);assert Browser().call(dg["Primary"])
        user.call("claim",dict(Invite=stale_invite),expected=404)
        for p in pg["proxies"]:Flow(stack,p,echos)
        for f in surviving:f.check()
        print("A09 邀请、网页会话、备用地址与使用期限独立通过",flush=True)
        system("stop","relaygrant-osaka")
        user.change("backup",gamma)
        def new_backup():
            try:
                d=user.call("delivery?id="+gamma)
                return d["Backup"] if d["Backup"] and d["Backup"]!=dg["Backup"] else None
            except AssertionError:return None
        renewed=wait(new_backup)
        fresh=Browser().call(renewed)
        assert fresh["proxies"]==pg["proxies"]
        Flow(stack,fresh["proxies"][1],echos)
        print("大阪离线期间补发过期备用地址，洛杉矶空缓存导入和转发通过",flush=True)


def available(url):
    try:
        with urllib.request.urlopen(url,timeout=1) as r:return r.status==200
    except OSError:return False


if __name__=="__main__":
    os.umask(0o077)
    main()
