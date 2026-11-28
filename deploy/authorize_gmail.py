"""在账号持有人本机运行；两个文件路径都应位于仓库以外的私有目录。"""
import argparse
import base64
import hashlib
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import secrets
import sys
import time
from urllib import error, parse, request
import webbrowser

SCOPE = "https://www.googleapis.com/auth/gmail.send"


def authorize(client_file, output, email):
    if output.exists():
        raise ValueError("目标文件已存在")
    client = json.loads(client_file.read_bytes())["installed"]
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    result = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # 请求路径可能携带授权码。

        def do_GET(self):
            uri = parse.urlsplit(self.path)
            q = parse.parse_qs(uri.query)
            valid = (uri.path == "/" and self.headers.get("Host") == authority
                     and q.get("state") == [state] and not result)
            if valid:
                result.update(q)
            self.send_response(200 if valid else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(("授权响应已接收，可以关闭此页。" if valid else "授权响应无效。").encode())

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        authority = "127.0.0.1:" + str(server.server_port)
        redirect = "http://" + authority + "/"
        params = dict(client_id=client["client_id"], redirect_uri=redirect, response_type="code",
                      scope=SCOPE, state=state, access_type="offline", prompt="consent",
                      code_challenge=challenge, code_challenge_method="S256", login_hint=email)
        link = "https://accounts.google.com/o/oauth2/v2/auth?" + parse.urlencode(params)
        if not webbrowser.open(link):
            raise ValueError("无法打开授权页面")
        deadline = time.monotonic() + 900
        server.timeout = 1
        while not result and time.monotonic() < deadline:
            server.handle_request()
    if len(result.get("code", [])) != 1 or "error" in result:
        raise ValueError("授权未完成")
    form = dict(client_id=client["client_id"], client_secret=client["client_secret"],
                code=result["code"][0], grant_type="authorization_code",
                code_verifier=verifier, redirect_uri=redirect)
    class NoRedirect(request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None
    opener = request.build_opener(NoRedirect)
    with opener.open("https://oauth2.googleapis.com/token", parse.urlencode(form).encode(), timeout=15) as res:
        grant = json.loads(res.read(32768))
    if grant.get("scope") != SCOPE or not grant.get("refresh_token"):
        raise ValueError("未取得仅允许发信的离线授权")
    value = {k: client[k] for k in ("client_id", "client_secret")}
    value.update(scope=SCOPE, refresh_token=grant["refresh_token"])
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(value, out)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        output.unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("email")
    args = parser.parse_args()
    try:
        authorize(args.client, args.output, args.email)
    except (OSError, KeyError, ValueError, error.URLError):
        sys.exit("未取得可部署的发信授权，请核对账号、权限和私有文件。")
    print("已取得仅发信权限的授权。")
