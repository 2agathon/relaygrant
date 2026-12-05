"""在现有 V1 两地旁路建立独立发布。仅通过宿主机管理员在指定的产品目录执行。"""
import argparse
import contextlib
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
import urllib.request

ETC = Path("/etc/relaygrant")
PRIVATE = ETC/"scoped"
LIB = Path("/usr/local/lib/relaygrant-scoped")
UNITS = Path("/etc/systemd/system")
MANAGER_STATE = Path("/var/lib/relaygrant-manager-scoped")
NODE_STATE = Path("/var/lib/relaygrant-node-scoped")
MANAGER = "relaygrant-manager-scoped"
NODE = "relaygrant-node-scoped"
GRANT = "relaygrant-grant-scoped"
WEB = "relaygrant-web"
PORT_MANAGER, PORT_EDGE = 18461, 18462


def command(*args):
    return subprocess.run(args,check=True,capture_output=True,timeout=45)


def active(name):
    return subprocess.run(["systemctl","is-active","--quiet",name],timeout=8).returncode==0


def atomic(path, content, mode, uid=0, gid=0):
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        tmp=Path(f.name)
        try:
            f.write(content);f.flush()
            os.fchmod(f.fileno(),mode);os.fchown(f.fileno(),uid,gid);os.fsync(f.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try: os.replace(tmp,path)
    finally: tmp.unlink(missing_ok=True)


def save_json(path,value,mode=0o600,**owner):
    atomic(path,json.dumps(value,ensure_ascii=False).encode(),mode,**owner)


def split_key(old,label):
    return hmac.new(old.encode(),("scoped/"+label).encode(),hashlib.sha256).hexdigest()


def issuance_fence(path, freeze, floor=0):
    """提交持久签发闸。先排空已有写事务，再核对库；旧 HTTP 请求不能在切流后提交。"""
    with contextlib.closing(sqlite3.connect(path,timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if freeze:
            if db.execute("SELECT count(*) FROM grants").fetchone()[0]:
                raise RuntimeError("待退出的管理库已有授权决定，保留该版本并重新核对")
            db.execute("""CREATE TRIGGER IF NOT EXISTS relaygrant_frozen BEFORE INSERT ON grants
                       BEGIN SELECT RAISE(ABORT,'签发已冻结'); END""")
        else:
            db.execute("UPDATE grant_numbers SET last_id=MAX(last_id,?)",(floor,))
            db.execute("DROP TRIGGER IF EXISTS relaygrant_frozen")
        return db.execute("SELECT last_id FROM grant_numbers").fetchone()[0]


def backup(root,manager):
    # 每次发布只写一次完整基线。失败后重试不能用候选文件覆盖基线。
    root.mkdir(parents=True,mode=0o700,exist_ok=True)
    if (root/"complete").is_file():return
    files=[ETC/"Caddyfile",ETC/"node.json",Path("/usr/local/lib/relaygrant/agent.py"),
           UNITS/"relaygrant-node.service",UNITS/"relaygrant-grant@.service",UNITS/(WEB+".service")]
    if manager:
        files += [ETC/"manager.json",ETC/"expired-backup.caddy",Path("/usr/local/lib/relaygrant/manager"),UNITS/"relaygrant-manager.service"]
    for source in files:
        dest=root/source.relative_to("/")
        dest.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(source,dest)
        os.chmod(dest,0o600)
        if hashlib.sha256(source.read_bytes()).digest()!=hashlib.sha256(dest.read_bytes()).digest():
            raise RuntimeError("回退副本摘要不一致")
    for label,filename in [("node",Path(json.loads((ETC/"node.json").read_bytes())["directory"])/"node.db")]+(
        [("manager",Path(json.loads((ETC/"manager.json").read_bytes())["Database"]))] if manager else []):
        with contextlib.closing(sqlite3.connect(filename.as_uri()+"?mode=ro",uri=True)) as src,contextlib.closing(sqlite3.connect(root/(label+".db"))) as copy:
            src.backup(copy)
            if copy.execute("PRAGMA integrity_check").fetchone()[0]!="ok":raise RuntimeError("数据库回退副本未通过完整性检查")
    atomic(root/"complete",b"verified\n",0o600)


def unit(source,filename,manager=False):
    text=source.read_text()
    text=text.replace("/usr/local/lib/relaygrant/","/usr/local/lib/relaygrant-scoped/").replace("/etc/relaygrant/","/etc/relaygrant/scoped/")
    for old,new in (("StateDirectory=relaygrant-manager","StateDirectory=relaygrant-manager-scoped"),
                    ("StateDirectory=relaygrant-node","StateDirectory=relaygrant-node-scoped"),
                    ("/var/lib/relaygrant-node","/var/lib/relaygrant-node-scoped"),
                    ("/var/lib/relaygrant-manager","/var/lib/relaygrant-manager-scoped")):
        text=text.replace(old,new)
    atomic(UNITS/filename,text.encode(),0o644)


def stage(bundle,root,nodeid,base,registry):
    manager=registry is not None
    if not root.is_dir() and (PRIVATE/"node.json").exists():
        raise RuntimeError("已有另一份候选部署，需要核对版本")
    backup(root,manager)
    PRIVATE.mkdir(mode=0o750,parents=True,exist_ok=True)
    LIB.mkdir(mode=0o755,parents=True,exist_ok=True)
    PRIVATE.chmod(0o750)
    LIB.chmod(0o755)
    old=json.loads((ETC/"node.json").read_bytes())
    slots=old["port_max"]-old["port_min"]+1
    if min(base-old["port_max"],65536-base-slots)<0 or base==old["port_max"]:
        raise RuntimeError("旁路端口范围与现有服务冲突")
    if not (PRIVATE/"node.json").exists():
        for port in range(base,base+slots):
            for kind in [socket.SOCK_DGRAM,socket.SOCK_STREAM]:
                with socket.socket(socket.AF_INET,kind) as probe:probe.bind(("0.0.0.0",port))
        with socket.socket() as probe:probe.bind(("127.0.0.1",PORT_EDGE))
    old.update(node_id=nodeid,download_role="backup" if manager else "primary",directory=str(NODE_STATE),unit=GRANT,token=split_key(old["token"],nodeid),
               edge_port=PORT_EDGE,port_min=base,port_max=base+slots-1)
    if manager:
        cfg=json.loads((ETC/"manager.json").read_bytes())
        with contextlib.closing(sqlite3.connect(Path(cfg["Database"]).as_uri()+"?mode=ro",uri=True)) as olddb:
            if olddb.execute("SELECT COUNT(*) FROM grants").fetchone()[0]:raise RuntimeError("原库出现订阅，须重新核实并行边界")
            floor=olddb.execute("SELECT last_id FROM grant_numbers").fetchone()[0]
        if len(registry)!=len(cfg["Nodes"]):raise ValueError("部署登记与既有节点数不匹配")
        for ep,spec in zip(cfg["Nodes"],registry):
            ep.update(ID=spec["ID"],Name=spec["Name"],Role=spec["Role"],PortBase=base,Token=split_key(ep["Token"],spec["ID"]))
        user=pwd.getpwnam("relaygrant-manager")
        os.chown(PRIVATE,0,user.pw_gid)
        MANAGER_STATE.mkdir(mode=0o700,exist_ok=True)
        os.chown(MANAGER_STATE,user.pw_uid,user.pw_gid)
        filename=MANAGER_STATE/"manager.db"
        cfg.update(Database=str(filename),Listen=f"127.0.0.1:{PORT_MANAGER}",Pepper=split_key(cfg["Pepper"],"manager-session"))
        if not filename.exists():
            with contextlib.closing(sqlite3.connect(filename)) as db,db:
                db.execute("CREATE TABLE grant_numbers(singleton INTEGER PRIMARY KEY CHECK(singleton=1),last_id INTEGER NOT NULL)")
                db.execute("INSERT INTO grant_numbers VALUES(1,?)",(floor,))
            os.chown(filename,user.pw_uid,user.pw_gid);os.chmod(filename,0o600)
        save_json(PRIVATE/"manager.json",cfg,0o640,gid=user.pw_gid)
        atomic(LIB/"manager",(bundle/"manager").read_bytes(),0o755)
        unit(bundle/"relaygrant-manager.service",MANAGER+".service")
        old["public_url"]=cfg["PublicURL"]
        old["manager"]=f"http://127.0.0.1:{PORT_MANAGER}"
    save_json(PRIVATE/"node.json",old)
    atomic(LIB/"agent.py",(bundle/"agent.py").read_bytes(),0o644)
    unit(bundle/"relaygrant-node.service",NODE+".service")
    unit(bundle/"relaygrant-grant@.service",GRANT+"@.service")
    command("systemctl","daemon-reload")
    if manager:
        legacy=json.loads((ETC/"manager.json").read_bytes())["Database"]
        floor=issuance_fence(legacy,True)
        issuance_fence(MANAGER_STATE/"manager.db",False,floor)
        command("systemctl","enable","--now",MANAGER)
    command("systemctl","enable","--now",NODE)
    command("ufw","allow",f"{base}:{base+slots-1}/udp","comment","Relaygrant scoped grants")
    time.sleep(1)
    if not active(NODE) or (manager and not active(MANAGER)):raise RuntimeError("候选服务未正常启动")
    if manager:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT_MANAGER}/workspace.js",timeout=5) as res:
            if res.status!=200:raise RuntimeError("候选资源未就绪")
    print(json.dumps({"staged":True,"manager":manager,"agent":hashlib.sha256((LIB/"agent.py").read_bytes()).hexdigest()}))


def route(root,mode):
    current=ETC/"Caddyfile"
    original=(root/"etc/relaygrant/Caddyfile").read_bytes()
    manager=(root/"etc/relaygrant/manager.json").is_file()
    before=current.read_bytes()
    if mode=="rollback":
        candidate=original
    else:
        text=original.decode()
        if mode=="bridge" and not manager:raise ValueError("同步桥接仅用于管理端")
        marker=" handle /d/* {"
        if text.count(marker)!=1:raise RuntimeError("正式入口规则已经变化")
        bridge=f" handle /node/v2/sync {{\n reverse_proxy 127.0.0.1:{PORT_MANAGER}\n }}\n"
        if manager:text=text.replace(marker,bridge+marker)
        if mode=="cut":
            if manager:
                old=(root/"etc/relaygrant/expired-backup.caddy").read_text()
                snippet=old.replace("127.0.0.1:18451",f"127.0.0.1:{PORT_MANAGER}").replace("127.0.0.1:18452",f"127.0.0.1:{PORT_EDGE}")
                atomic(ETC/"expired-backup-scoped.caddy",snippet.encode(),0o644)
                text=text.replace("/expired-backup.caddy","/expired-backup-scoped.caddy").replace("127.0.0.1:18451",f"127.0.0.1:{PORT_MANAGER}")
                text=text.replace(marker," handle /node/v1/sync {\n reverse_proxy 127.0.0.1:18451\n }\n"+marker)
            else:text=text.replace("127.0.0.1:18452",f"127.0.0.1:{PORT_EDGE}")
        candidate=text.encode()
    known={original}
    for f in root.glob("route-*.caddy"):known.add(f.read_bytes())
    if before not in known:raise RuntimeError("现场路由出现并发变更")
    proposed=root/("route-"+mode+".caddy")
    atomic(proposed,candidate,0o600)
    command("caddy","validate","--adapter","caddyfile","--config",str(proposed))
    fenced=None
    if manager and mode in ("cut","rollback"):
        previous=json.loads((ETC/"manager.json").read_bytes())["Database"]
        scoped=MANAGER_STATE/"manager.db"
        outgoing,incoming=(previous,scoped) if mode=="cut" else (scoped,previous)
        floor=issuance_fence(outgoing,True)
        fenced=outgoing
    try:
        if before!=candidate:
            atomic(current,candidate,0o644)
            command("systemctl","restart",WEB)
            time.sleep(.5)
            if not active(WEB):raise RuntimeError("入口单元不可用")
        if fenced:issuance_fence(incoming,False,floor)
    except BaseException:
        if before!=candidate:
            atomic(current,before,0o644)
            command("systemctl","restart",WEB)
        if fenced and mode=="rollback":issuance_fence(outgoing,False)
        raise
    print(json.dumps({"route":mode,"active":active(WEB),"personal":active("hysteria-server")}))


if __name__=="__main__":
    os.umask(0o077)
    p=argparse.ArgumentParser()
    p.add_argument("mode",choices=("stage","bridge","cut","rollback"))
    p.add_argument("release")
    p.add_argument("--node")
    p.add_argument("--base",type=int)
    p.add_argument("--registry",type=Path)
    a=p.parse_args()
    if not re.fullmatch("[a-f0-9]{12,64}",a.release):raise SystemExit("发布标识无效")
    location=Path("/root")/("relaygrant-scoped-"+a.release)
    with open("/run/relaygrant-scoped-release.lock","a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        if a.mode=="stage":
            if not a.node or not a.base:raise SystemExit("缺少节点或端口范围")
            stage(Path(__file__).parent,location,a.node,a.base,json.loads(a.registry.read_text()) if a.registry else None)
        else:route(location,a.mode)
