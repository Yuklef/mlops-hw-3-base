import os,sys,json,uuid
from pathlib import Path
import httpx

env=dict(os.environ)
if Path(".env").exists():
    env.update(dict(line.split("=",1) for line in Path(".env").read_text().splitlines() if "=" in line))
user=sys.argv[1] if len(sys.argv)>1 else "alice"
sid=sys.argv[2] if len(sys.argv)>2 else "main"
base=env.get("APP_URL","http://127.0.0.1:8310")
h=dict(Authorization="Bearer "+env[user.upper()])
while True:
    try: q=input(f"{user}/{sid}> ").strip()
    except EOFError: break
    if not q: continue
    if q=="/exit": break
    if q.startswith("/session "):
        sid=q.split(maxsplit=1)[1]
        continue
    if q in ("/history","/traces"):
        print(httpx.get(base+(q+"/"+sid if q=="/history" else q),headers=h).text)
        continue
    if q.split()[0] in ("/save","/update","/delete"):
        cmd,name,*val=q.split(maxsplit=2)
        op={"/save":"remember","/update":"update_memory","/delete":"delete_memory"}[cmd]
        print(httpx.post(base+"/memory",headers=h,json=dict(name=name,value=" ".join(val),operation=op)).text)
        continue
    body=dict(key=uuid.uuid4().hex,sid=sid)
    if q.startswith("/confirm "): body["confirm"]=q.split()[1]
    else: body["text"]=q
    with httpx.stream("POST",base+"/chat",headers=h,json=body,timeout=110) as r:
        for line in r.iter_lines():
            if r.status_code!=200: print(line)
            if line.startswith("event: "): kind=line[7:]
            elif line.startswith("data: "):
                data=json.loads(line[6:])
                if kind=="text": print(data,end="",flush=True)
                if kind=="end": print("\n",data["id"],data["state"],data.get("error",""))
