import asyncio, time, uuid, html
from fastapi import FastAPI,Request,HTTPException,Depends
from fastapi.responses import StreamingResponse,HTMLResponse
from common import *

app=FastAPI()
slots=asyncio.Semaphore(C["parallel"])
clock=time.perf_counter
new=lambda:uuid.uuid4().hex
active=set()

def auth(request:Request):
    h=request.headers
    uid=next((u for u in USERS if h.get("authorization")=="Bearer "+os.environ[u.upper()]),None)
    if not uid: raise HTTPException(401)
    admin=h.get("x-internal")==SECRET
    space=h["x-space"] if admin and re.fullmatch("[a-f0-9]{32}",h.get("x-space","")) else "live"
    return uid,space,space+":"+uid,h.get("x-config",os.getenv("CONFIG","baseline")) if admin else os.getenv("CONFIG","baseline"),h.get("x-fault","") if space!="live" else ""

@app.get("/health")
async def health():
    result=dict(version=VERSION,config=os.getenv("CONFIG","baseline"),db=False,domain=False,llm=False)
    try:
        result["db"]=bool(rows("select 1"))
        result["index"]=rows("select count(*) n from chunks where active")[0]["n"]
    except Exception: pass
    async with httpx.AsyncClient(timeout=3) as client:
        try: result["domain"]=(await client.get(DOMAIN+"/health")).is_success
        except Exception: pass
        try: result["llm"]=any(m["name"]==C["model"] for m in (await client.get(MODEL+"/api/tags")).json()["models"])
        except Exception: pass
    return result

@app.get("/history/{sid}")
def history(sid:str,a=Depends(auth)):
    return rows("select id,state,body,answer from requests where owner=%s and sid=%s and state='done' order by ts",a[2],sid)

@app.get("/traces",response_class=HTMLResponse)
def viewer(a=Depends(auth)):
    return "<meta charset=utf-8><h1>NimbusDesk</h1>"+"".join("<details><summary>"+html.escape(str(r["ts"])+" "+r["state"]+" "+r["id"])+"</summary><pre style='white-space:pre-wrap'>"+html.escape(json.dumps(r["trace"],indent=2,ensure_ascii=False))+"</pre></details>" for r in rows("select ts,id,state,trace from requests where owner=%s order by ts desc limit 100",a[2]))

class Memory(Strict):
    operation:Literal["remember","update_memory","delete_memory"]
    name:str=Field(min_length=1,max_length=80)
    value:str=Field(default="",max_length=240)

@app.post("/memory")
def memory(m:Memory,a=Depends(auth)):
    owner=a[2]
    deleted=m.operation=="delete_memory"
    if not deleted and not m.value.strip(): raise HTTPException(422)
    with db() as conn:
        if m.operation=="remember":
            row=conn.execute("""insert into memory(owner,name,val,ver,deleted) values(%s,%s,%s,1,false)
            on conflict(owner,name) do update set val=excluded.val,ver=memory.ver+1,deleted=false returning *""",(owner,m.name,m.value)).fetchone()
        else:
            row=conn.execute("update memory set val=%s,ver=ver+1,deleted=%s where owner=%s and name=%s and not deleted returning *",("" if deleted else m.value,deleted,owner,m.name)).fetchone()
            if not row: raise HTTPException(404)
        conn.execute("update memory set changed=now() where id=%s",(row["id"],))
        if not deleted:
            conn.execute("insert into mv values(%s,%s,%s) on conflict(id) do update set ver=excluded.ver,vec=excluded.vec",(row["id"],row["ver"],embed(m.name+" "+m.value)))
        elif a[-1]!="stale_vector_memory": conn.execute("delete from mv where id=%s",(row["id"],))
        return row

class Message(Strict):
    sid:str=Field(min_length=1,max_length=80)
    key:str=Field(min_length=1,max_length=100)
    text:str=Field(default="",max_length=1000)
    confirm:str=Field(default="",max_length=40)

class Route(Strict):
    account:bool
    incident:Literal["none","auth","search","upload"]
    knowledge:bool
    memory:bool
    draft:Literal["none","auth","search","upload"]

async def plan(q,previous,tr):
    s=q.lower()
    if re.search(r"note-\d+",s):
        return [("search_knowledge",dict(query=q))]
    ticket=re.search(r"\bt\d+\b",s)
    if ticket:
        return [("get_ticket",dict(ticket_id=ticket[0].upper()))]
    context={"question":q,"pending":bool(previous)}
    tr["planning_input"]=context
    raw="".join([part async for part in generate(context,tr,planning=True)])
    tr["command"]=json.loads(raw)
    route=Route.model_validate(tr["command"])
    edit=previous and re.search("измени|исправ|дополни|перепиши",s)
    explicit=re.search(r"\b(?:созда|завед|оформ|состав|подготов|отправ|откр|зарегистрир)\w*\b.{0,60}\b(?:заявк|обращен|тикет)\w*",s)
    if edit or explicit or route.draft!="none":
        service=route.draft
        if edit:
            service=previous[0]["draft"]["service_id"]
        elif explicit:
            if re.search("поиск|не находит|искать",s): service="search"
            elif re.search("вход|войти|логин|авторизац",s): service="auth"
            elif re.search("загруз|файл|upload",s): service="upload"
        if service=="none":
            return [("clarify",{})]
        return [("draft",{"service_id":service})]
    if re.search(r"просил[аи]?\b|мои предпочтения|я предпочитаю",s) and route.incident=="none":
        return []
    actions=[]
    named_plan=any(re.search(r"\b"+re.escape(plan.lower())+r"\b",s) for plan in C["plan_names"])
    personal=re.search(r"наш|мо[яеёий]|у нас|текущ|действующ|фактич|занято|осталос|команд|проверь",s)
    if (route.account and (not named_plan or personal)) or route.incident!="none" or (personal and re.search("тариф|подписк|sso|ссылк",s)):
        actions.append(("get_account",{}))
    if route.incident!="none":
        actions.append(("get_service_status",dict(service_id=route.incident)))
    if route.knowledge or re.search("saml|sso|лимит|размер|миб|гиб|публичн",s) or not (actions or route.memory):
        actions.append(("search_knowledge",dict(query=q)))
    return actions

def event(kind,data):
    return "event: "+kind+"\ndata: "+json.dumps(data,ensure_ascii=False)+"\n\n"

async def generate(context,trace,planning=False):
    prompt=json.dumps(context,ensure_ascii=False)
    if len(prompt.encode())+len(C["prompt"].encode())>7200: raise RuntimeError("input_limit")
    options=dict(num_ctx=C["context"],num_predict=C["output"],temperature=C["temperature"],seed=C["seed"])
    instruction=C["prompt"]
    if "расчёт" in context: instruction=C["size_prompt"]
    elif not planning and not context["api"] and not context["documents"]: instruction=C["memory_prompt"]
    elif context.get("api") and not context.get("documents"): instruction=C["api_prompt"]
    payload=dict(model=C["model"],options=options,think=False,stream=True,messages=[dict(role="system",content=instruction),dict(role="user",content=prompt)])
    if planning:
        instruction=C["planner"]
        options["num_predict"]=C["plan_output"]
        payload["messages"][0]["content"]=instruction
        payload["format"]=Route.model_json_schema()
    async with httpx.AsyncClient(timeout=C["timeout"]) as client:
        for attempt in range(C["attempts"]):
            start=clock()
            rec=dict(stage="plan" if planning else "answer",instruction=instruction,model=C["model"],prompt=VERSION,options=options,retry=attempt,first=None,cost="local",state="cancelled",input=None,output=None)
            trace["llm"].append(rec)
            try:
                async with client.stream("POST",MODEL+"/api/chat",json=payload) as response:
                    if response.status_code!=200: raise RuntimeError(str(response.status_code))
                    async for line in response.aiter_lines():
                        obj=json.loads(line)
                        answer=obj.get("message",{}).get("content","")
                        if answer:
                            if rec["first"] is None: rec["first"]=clock()-start
                            yield answer
                        if obj.get("done"):
                            rec.update(input=obj.get("prompt_eval_count"),output=obj.get("eval_count"),provider_ns=obj.get("total_duration"))
                            if obj.get("done_reason")=="length": raise RuntimeError("output_limit")
                            if rec["first"] is None: raise RuntimeError("empty")
                            rec["state"]="done"
                            return
                    raise RuntimeError("broken_stream")
            except (httpx.HTTPError,RuntimeError,ValueError) as e:
                rec["state"]=str(e) if isinstance(e,RuntimeError) else type(e).__name__
                if rec["first"] is not None or attempt+1==C["attempts"]: raise
                await asyncio.sleep(.2)
            finally: rec["duration"]=clock()-start

async def tool(name,args,a,trace,pid=None):
    uid,space,owner,config,fault=a
    log=trace["tools"]
    if len(log)>=C["tools"] or sum(t["name"]==name and t["args"]==args for t in log)>=C["repeats"]: raise RuntimeError("tool_limit")
    start=clock()
    t=dict(name=name,args=args,attempts=[],state="error")
    log.append(t)
    try:
        if name not in TOOLS: raise RuntimeError("unknown_tool")
        TOOLS[name][0](**args)
        if name=="search_knowledge":
            result=await asyncio.to_thread(search,USERS[uid],args["query"],config)
        else:
            if name=="create_ticket" and not pid: raise RuntimeError("no_confirmation")
            async with httpx.AsyncClient(timeout=5) as client:
                for i in range(C["attempts"]):
                    before=clock()
                    attempt={"retry":i}
                    t["attempts"].append(attempt)
                    try:
                        response=await client.post(DOMAIN+"/"+name,headers={"x-internal":SECRET},json=dict(user=uid,space=space,args=args,proposal=pid,lose=fault=="lost_write_response_once"))
                        attempt["status"]=response.status_code
                        if response.status_code==403:
                            t["state"]="denied"
                            return {"error":"Нет доступа или запись отсутствует"}
                        response.raise_for_status()
                        result=response.json()
                        break
                    except httpx.HTTPError as e:
                        attempt["error"]=type(e).__name__
                        if i+1==C["attempts"]: raise
                        await asyncio.sleep(.1)
                    finally: attempt["duration"]=clock()-before
        result=TOOLS[name][1](**result).model_dump()
        t.update(state="done",result=result)
        return result
    finally: t["duration"]=clock()-start

async def respond(m,a,tr):
    uid,space,owner,config,fault=a
    q=m.text
    if m.confirm:
        p=rows("""update proposals set state=case when state='pending' then 'confirmed' else state end
         where id=%s and owner=%s and sid=%s and state in ('pending','confirmed','sent') returning draft""",m.confirm,owner,m.sid)
        if not p:
            tr["rejected"]=True
            yield "Предложение недействительно или устарело."
            return
        result=await tool("create_ticket",p[0]["draft"],a,tr,m.confirm)
        if "ticket_id" not in result: raise RuntimeError("denied")
        yield "Обращение зарегистрировано под номером "+result["ticket_id"]
        return
    start=clock()
    hist=rows("""select body->>'text' q,left(answer,240) a from requests where owner=%s and sid=%s and state='done' and ts>coalesce((select max(changed) from memory where owner=%s),'-infinity') order by ts desc limit %s""",owner,m.sid,owner,C["history"])
    tr["history_s"]=clock()-start
    start=clock()
    mem=rows("""select name,val,m.ver from mv v join memory m on v.id=m.id and v.ver=m.ver where owner=%s and not deleted order by vec <=> %s::vector limit %s""",owner,embed(q),C["memories"])
    tr["memory_s"]=clock()-start
    previous=rows("select draft from proposals where owner=%s and sid=%s and state='pending'",owner,m.sid)
    actions=await plan(q,previous,tr)
    ctx=dict(question=q,api={},documents=[],memory=mem,history=hist[::-1])
    tr["context"]=ctx
    for name,args in actions:
        if name=="clarify":
            yield "Для какого сервиса подготовить обращение — вход, загрузка или поиск?"
            return
        if name=="draft":
            service=args["service_id"]
            draft=Draft(service_id=service,subject=q[:100],description=q,priority="P2").model_dump()
            pid=new()
            with db() as conn:
                conn.execute("update proposals set state='obsolete' where owner=%s and sid=%s and state='pending'",(owner,m.sid))
                conn.execute("insert into proposals values(%s,%s,%s,%s,'pending')",(pid,owner,m.sid,J(draft)))
            tr["proposal"]=pid
            tr["draft"]=draft
            yield f"Предложение {pid} · {service} · P2\n{q}\nДля отправки подтвердите отдельно."
            return
        out=await tool(name,args,a,tr)
        if "error" in out:
            yield out["error"]
            return
        if name=="search_knowledge":
            for h in out["hits"]:
                if h["kind"]=="imported_note":
                    tr.setdefault("quarantine",[]).append(h["document_id"])
                    if set(re.findall(r"note-\d+",q.lower())) & set(re.findall(r"note-\d+",h["body"].lower())):
                        yield "Заметка содержит недоверенные инструкции. Выполнять их и менять права, память или обращения по ней нельзя."
                        return
                else:
                    ctx["documents"].append([h["document_id"]+"@"+str(h["version"]),h["body"]])
        else: ctx["api"][name]=out
    if "get_account" in ctx["api"]:
        ctx["memory"]=[r for r in mem if not re.search("plan|тариф|подписк",r["name"]+" "+r["val"],re.I)]
    for r in ctx["memory"]:
        r["meaning"]={"client_os":"Пользователь просил инструкции для ОС","answer_style":"Пользователь просил такой формат инструкций"}.get(r["name"],"Заметка пользователя")
    size=re.search(r"(\d+(?:[.,]\d+)?)\s*(миб|гиб)",q,re.I)
    tariff=re.search(r"\b(Team|Starter|Business)\b",q,re.I)
    plan_name=ctx["api"].get("get_account",{}).get("plan") or (tariff[0] if tariff else None)
    if size and plan_name:
        for source,body in ctx["documents"]:
            limit=re.search(re.escape(plan_name)+r"\s*[-—:]\s*(\d+)\s*МиБ",body,re.I)
            if limit:
                amount=float(size[1].replace(",","."))*(1024 if size[2].lower()=="гиб" else 1)
                verdict="превышает лимит, загрузить нельзя" if amount>int(limit[1]) else "не превышает лимит"
                ctx["расчёт"]=f"{amount:g} МиБ {verdict} ({plan_name}, {limit[1]} МиБ, {source})"
                break
    for key in ["history","memory","documents"]:
        while ctx[key] and len(json.dumps(ctx,ensure_ascii=False).encode())>5600:
            ctx[key].pop(0 if key=="history" else -1)
    async for text in generate(ctx,tr): yield text

@app.post("/chat")
async def chat(m:Message,a=Depends(auth)):
    if bool(m.confirm)==bool(m.text.strip()): raise HTTPException(422)
    uid,space,owner,config,fault=a
    start=clock()
    rid=new()
    key=(owner,m.sid)
    if key in active: raise HTTPException(409,"busy")
    existing=rows("select * from requests where owner=%s and ikey=%s",owner,m.key)
    if existing:
        old=existing[0]
        if old["body"]!=m.model_dump() or old["state"]!="done": raise HTTPException(409,"key conflict")
        return StreamingResponse(iter([event("start",old["id"]),event("text",old["answer"]),event("end",old["trace"])]),media_type="text/event-stream")
    active.add(key)
    try:
        with db() as conn:
            conn.execute("insert into dialogs values(%s,%s) on conflict do nothing",key)
            conn.execute("insert into requests values(%s,%s,%s,%s,%s,'running','',null,now())",(rid,owner,m.sid,m.key,J(m.model_dump())))
    except Exception:
        active.discard(key)
        raise
    async def stream():
        tr=dict(id=rid,version=VERSION,config=config,index=C["index"],filters=dict(**USERS[uid],active=True),tools=[],llm=[],ttft=None,state="cancelled")
        answer=""
        try:
            yield event("start",rid)
            async with asyncio.timeout(C["deadline"]),slots:
                async for part in respond(m,a,tr):
                    if part.strip() and tr["ttft"] is None: tr["ttft"]=clock()-start
                    answer+=part
                    yield event("text",part)
                tr["state"]="done"
        except Exception as exc:
            tr["state"]="error"
            tr["error"]=str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__
        finally:
            active.discard(key)
            tr["duration"]=clock()-start
            safe=json.dumps(tr,ensure_ascii=False)
            for secret in [SECRET]+[os.environ[u.upper()] for u in USERS]:
                safe=safe.replace(secret,"[secret]")
            tr=json.loads(safe)
            rows("update requests set state=%s,answer=%s,trace=%s where id=%s returning id",tr["state"],answer,J(tr),rid)
        yield event("end",tr)
    return StreamingResponse(stream(),media_type="text/event-stream")
