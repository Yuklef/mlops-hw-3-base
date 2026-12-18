import subprocess,sys,time,uuid,json
def run(*args):
    return subprocess.check_output(args,text=True,encoding="utf8")
session=uuid.uuid4().hex
ids=[]
for version in ["baseline","candidate","baseline"]:
    start=time.perf_counter()
    subprocess.run(["make","switch","CONFIG="+version],check=True,stdout=sys.stderr)
    code="""
from runner import *
for i in range(50):
    try:
        if httpx.get(URL+"/health").json()["config"]==sys.argv[1]: break
    except httpx.HTTPError: pass
    time.sleep(.2)
h={"Authorization":"Bearer "+os.environ["ALICE"]}
sid=sys.argv[2]
res=send(h,dict(sid=sid,key=new(),text="Какой у нас текущий тариф?"))
print(json.dumps(dict(config=res["trace"]["config"],trace=res["trace"]["id"],history=[x["id"] for x in httpx.get(URL+"/history/"+sid,headers=h).json()])))
"""
    item=json.loads(run("docker","compose","exec","-T","app","python","-c",code,version,session))
    ids.append(item["trace"])
    assert item["config"]==version and item["history"]==ids
    print(json.dumps(dict(item,session=session,elapsed=time.perf_counter()-start)),flush=True)
