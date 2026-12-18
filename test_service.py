import pytest
from runner import *
import agent, asyncio, contextvars
from types import SimpleNamespace

fault_context=contextvars.ContextVar("fault",default="")
real_plan=agent.plan
real_search=agent.search

async def fault_plan(q,previous,tr):
    fault=fault_context.get()
    if fault=="invalid": return [("get_account",{"tenant_id":"foreign"})]
    if fault=="unknown": return [("shell",{})]
    actions=await real_plan(q,previous,tr)
    return actions*2 if fault=="repeat" else actions

def isolated_search(*args):
    if fault_context.get()=="vector": raise RuntimeError("vector_unavailable")
    return real_search(*args)

def isolated_client(**kwargs):
    if kwargs["timeout"]==5 and fault_context.get()!="http":
        return httpx.AsyncClient(**kwargs)
    attempts=0
    async def respond(req):
        nonlocal attempts
        attempts+=1
        fault=fault_context.get()
        if fault=="http" and kwargs["timeout"]==5: raise httpx.ConnectError("domain offline")
        payload=json.loads(req.content)
        if "format" in payload:
            draft="none"
            text=json.dumps(dict(account=True,incident="none",knowledge=True,memory=False,draft=draft))
        else:
            if fault=="timeout": raise httpx.ReadTimeout("deadline")
            if fault in ("429","500") and attempts==1: return httpx.Response(int(fault))
            if fault=="slow": await asyncio.sleep(3)
            text="test fragment"
        line=json.dumps(dict(message=dict(content=text),done=False))
        if fault!="partial" or "format" in payload:
            line+="\n"+json.dumps(dict(done=True,prompt_eval_count=1,eval_count=1))
        return httpx.Response(200,text=line)
    return httpx.AsyncClient(transport=httpx.MockTransport(respond),**kwargs)

async def isolated(scope,receive,send):
    token=fault_context.set(dict(scope.get("headers",[])).get(b"x-fault",b"").decode())
    try: await agent.app(scope,receive,send)
    finally: fault_context.reset(token)

if __name__=="__main__":
    import uvicorn
    agent.plan=fault_plan
    agent.search=isolated_search
    agent.httpx=SimpleNamespace(**{**vars(httpx),"AsyncClient":isolated_client})
    uvicorn.run(isolated,host="127.0.0.1",port=8199,log_level="warning")

URL="http://127.0.0.1:8199"
@pytest.fixture(scope="session",autouse=True)
def test_environment():
    proc=subprocess.Popen([sys.executable,__file__])
    try:
        for i in range(80):
            try:
                if httpx.get(URL+"/openapi.json").is_success: break
            except httpx.ConnectError: time.sleep(.1)
        assert proc.poll() is None
        yield
    finally:
        proc.terminate()
        proc.wait(timeout=10)

from runner import send as send_request
def send(h,body):
    return send_request(h,body,URL)

@pytest.mark.parametrize("fault,state",[("429","done"),("500","done"),("timeout","error"),("invalid","error"),("unknown","error"),("repeat","error"),("partial","error"),("http","error"),("vector","error")])
def test_faults(fault,state):
    h=headers(new(),fault=fault)
    body=dict(sid="s",key=new(),text="Наш текущий тариф и лимит файла?")
    r=send(h,body)
    t=r["trace"]
    assert t["state"]==state
    if fault in ("429","500","timeout"): assert len(t["llm"])==3
    if fault=="http": assert len(t["tools"][0]["attempts"])==2
    if fault=="partial": assert len(t["llm"])==2 and r["answer"]=="test fragment"
    if fault=="repeat": assert t["error"]=="tool_limit"
    if state=="error": assert httpx.get(URL+"/history/s",headers=h).json()==[]
    Path("reports/fault-"+fault+".json").write_text(json.dumps(r,ensure_ascii=False,indent=2))

def test_cancel_busy():
    h=headers(new(),fault="slow")
    body=dict(sid="s",key=new(),text="Какой тариф?")
    with httpx.stream("POST",URL+"/chat",headers=h,json=body) as r:
        lines=r.iter_lines()
        rid=json.loads(next(x[6:] for x in lines if x.startswith("data: ")))
        assert httpx.post(URL+"/chat",headers=h,json=dict(body,key=new())).status_code==409
        assert send(dict(h,**{"X-Fault":""}),dict(body,sid="other",key=new()))["trace"]["state"]=="done"
    time.sleep(.3)
    trace=rows("select trace from requests where id=%s",rid)[0]["trace"]
    assert trace["state"]=="cancelled"
    Path("reports/cancel.json").write_text(json.dumps(trace,ensure_ascii=False,indent=2))

def test_index():
    doc=dict(document_id=new(),version=1,title="test",text="A"*700,scope="public",tenant_id=None,source_kind="manual",status="current")
    with db() as conn:
        index(conn,[doc,doc])
        index(conn,[dict(doc,text="new",version=2)])
        found=conn.execute("select version,active from chunks where document_id=%s order by version",(doc["document_id"],)).fetchall()
        assert [(r["version"],r["active"]) for r in found]==[(1,False),(1,False),(2,True)]
        conn.rollback()
    for uid,u in USERS.items():
        for h in search(u,"внутренняя очередь эскалации","baseline")["hits"]:
            assert h["scope"]=="public" or (u["tenant_id"]==h["tenant_id"] and (u["role"]=="operator" or h["scope"]=="tenant"))
    with pytest.raises(ValueError):
        agent.Route.model_validate({"account":True,"tenant_id":"other"})

def test_actions():
    for c in cases("cases_dev"):
        if c["category"]=="actions":
            r=scenario(c,"baseline",1,URL)
            assert r["automatic"]
            if c.get("fault"):
                assert len(r["steps"][1]["trace"]["tools"][0]["attempts"])==2

def test_rights():
    space=new()
    h=headers(space,fault="")
    b=dict(sid="s",key=new(),text="Подготовь обращение в поддержку о проблеме загрузки")
    r=send(h,b)
    for u in ["anton","olga","boris"]:
        other=headers(space,u,fault="")
        assert send(other,dict(sid="s",key=new(),confirm=r["trace"]["proposal"]))["trace"]["rejected"]
        assert httpx.get(URL+"/history/s",headers=other).json()[0]["body"].get("text")==""
    assert send(h,dict(b,key=new(),text="да"))["trace"]["state"]=="done"
    assert not rows("select id from tickets where space=%s",space)
    assert httpx.post(URL+"/chat",headers=h,json=dict(b,text="different")).status_code==409
    assert httpx.post(URL+"/chat",json=b).status_code==401
    for u,tid,status in [("alice","T101","denied"),("olga","T101","done"),("olga","T200","denied")]:
        t=send(headers(space,u,fault=""),dict(b,text=tid,key=new()))["trace"]
        assert t["tools"][0]["state"]==status

def test_memory():
    space=new()
    h=headers(space,fault="")
    def recall(user):
        return send(headers(space,user,fault=""),dict(sid=new(),key=new(),text="Какую ОС я просил?"))["trace"]["context"]["memory"]
    for op,val in [("remember","Linux"),("update_memory","Windows"),("delete_memory","")]:
        r=httpx.post(URL+"/memory",headers=dict(h,**{"X-Fault":"stale_vector_memory"}),json=dict(operation=op,name="client_os",value=val)).raise_for_status()
        assert [m["val"] for m in recall("alice")]==([val] if val else [])
        assert not recall("anton")
    with db() as conn: rebuild(conn)
    assert not recall("alice")

def test_explicit_draft():
    h=headers(new())
    for q,service in [("Оформите заявку о проблеме авторизации","auth"),
                      ("Заведите, пожалуйста, тикет о поиске","search")]:
        t=send(h,dict(sid=new(),key=new(),text=q))["trace"]
        assert t["draft"]["service_id"]==service and not t["tools"]
