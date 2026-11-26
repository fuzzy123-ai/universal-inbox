"""Loopback-only synthetic owner-web browser fixture; never used in production."""
import json, socket, sys
from pathlib import Path
from threading import Thread
import uvicorn
from fastapi.testclient import TestClient
from universal_inbox.app import create_app
from universal_inbox.intranet import MobileTunnel
from universal_inbox.store import Store

root=Path(sys.argv[1])
class SyntheticAccess:
    def principal(self, headers):
        return b"synthetic-principal" if (b"cf-access-jwt-assertion",b"synthetic") in headers else None

with Store(root/"data") as store:
    app=create_app(store,42000,"synthetic-owner",android_web_app=True,
                   mobile_tunnel=MobileTunnel("inbox.example.com"), cloudflare_access=SyntheticAccess(),
                   cloudflare_desktop_owner=True)
    with TestClient(app.mobile_socket,base_url="http://inbox.example.com") as rendered:
        for endpoint,name in [("/","root"),("/desktop/","desktop"),("/android/","mobile")]:
            response=rendered.get(endpoint,headers={"CF-Access-Jwt-Assertion":"synthetic"},follow_redirects=False)
            assert response.status_code==200
            (root/("rendered-"+name+".html")).write_bytes(response.content)
    sock=socket.socket();sock.bind(("127.0.0.1",0));sock.listen()
    origin="http://127.0.0.1:"+str(sock.getsockname()[1])
    async def fixture(scope, receive, send):
        if scope["type"]=="http":
            headers=[]
            for key,value in scope["headers"]:
                if key==b"host":value=b"inbox.example.com"
                elif key==b"origin" and value==origin.encode():value=b"https://inbox.example.com"
                headers.append((key,value))
            headers.append((b"cf-access-jwt-assertion",b"synthetic"))
            scope={**scope,"headers":headers}
        await app.mobile_socket(scope,receive,send)
    (root/"fixture.json").write_text(json.dumps({"url":origin}),encoding="utf-8")
    server=uvicorn.Server(uvicorn.Config(fixture,log_level="critical",access_log=False,lifespan="off"))
    def parent_closed():
        sys.stdin.buffer.read()
        server.should_exit=True
    Thread(target=parent_closed,daemon=True).start()
    server.run(sockets=[sock])
