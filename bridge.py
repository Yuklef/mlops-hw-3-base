import asyncio, json, hmac, secrets
import httpx

async def windows():
    import os
    from pathlib import Path
    secret = next(x.split("=",1)[1] for x in Path(".env").read_text().splitlines() if x.startswith("INTERNAL="))
    async with httpx.AsyncClient(timeout=120) as client:
        while True:
            try:
                r,w=await asyncio.open_connection("127.0.0.1",18313)
                nonce=await asyncio.wait_for(r.readexactly(32),5)
                w.write(hmac.digest(secret.encode(),nonce,"sha256"))
                req=json.loads(await r.readline())
                assert req["path"] in ("chat","tags")
                async with client.stream("POST" if req["body"] else "GET","http://127.0.0.1:11434/api/"+req["path"],json=req["body"]) as resp:
                    w.write(f"{resp.status_code}\n".encode())
                    async for line in resp.aiter_lines():
                        w.write((line+"\n").encode())
                        await w.drain()
                w.close()
            except Exception:
                await asyncio.sleep(1)

if __name__=="__main__":
    async def pool():
        await asyncio.gather(*(windows() for _ in range(12)))
    asyncio.run(pool())
else:
    import os
    from fastapi import FastAPI,Request
    from fastapi.responses import StreamingResponse
    pending=asyncio.Queue()
    async def accept(r,w):
        nonce=secrets.token_bytes(32)
        w.write(nonce)
        if hmac.compare_digest(await asyncio.wait_for(r.readexactly(32),5),hmac.digest(os.environ["INTERNAL"].encode(),nonce,"sha256")):
            await pending.put((r,w))
        else:
            w.close()
    app=FastAPI()
    @app.on_event("startup")
    async def start():
        app.state.server=await asyncio.start_server(accept,"0.0.0.0",8313)
    @app.api_route("/api/{path}",methods=["GET","POST"])
    async def forward(path:str,request:Request):
        async with asyncio.timeout(65):
            while True:
                r,w=await asyncio.wait_for(pending.get(),3)
                if not r.at_eof(): break
            w.write((json.dumps(dict(path=path,body=await request.json() if request.method=="POST" else None))+"\n").encode())
            status=int(await r.readline())
        async def stream():
            try:
                async for line in r: yield line
            finally: w.close()
        return StreamingResponse(stream(),status_code=status)
