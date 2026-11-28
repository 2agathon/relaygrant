"""在节点的私有目录独立保存经过配对验证的证书，供无额外权限的实例读取。"""
import hashlib
import json
import os
from pathlib import Path
import ssl
import tempfile


def refresh(config_path):
    config = json.loads(config_path.read_text())
    root = config_path.parent / "tls"
    root.mkdir(mode=0o700, exist_ok=True)
    cert = Path(config["cert"]).read_bytes()
    key = Path(config["key"]).read_bytes()
    version = "cert-" + hashlib.sha256(cert + key).hexdigest()
    current = root / "current"
    if current.is_symlink() and os.readlink(current) == version:
        return
    with tempfile.TemporaryDirectory(dir=root) as scratch:
        staging = Path(scratch)
        (staging / "cert.pem").write_bytes(cert)
        (staging / "key.pem").write_bytes(key)
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(staging / "cert.pem", staging / "key.pem")
        bundle = root / version
        if not bundle.exists():
            bundle.mkdir(mode=0o700)
        for name in ("cert.pem", "key.pem"):
            os.replace(staging / name, bundle / name)
        link = staging / "next"
        link.symlink_to(version)
        os.replace(link, current)


if __name__ == "__main__":
    os.umask(0o077)
    refresh(Path("/etc/relaygrant/tls-source.json"))
