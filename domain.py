from common import *
from fastapi import FastAPI,Header,HTTPException
from fastapi.responses import StreamingResponse

app=FastAPI()
@app.get("/health")
def health():
    return rows("select 1")

@app.post("/{name}")
def execute(name:str,payload:dict,x_internal:str=Header()):
    if x_internal!=SECRET: raise HTTPException(403)
    user=USERS[payload["user"]]
    tenant=user["tenant_id"]
    space=payload["space"]
    if name not in TOOLS or name=="search_knowledge": raise HTTPException(400)
    try: args=TOOLS[name][0](**payload["args"])
    except ValueError: raise HTTPException(422)
    account=rows("select body from reference where kind='accounts' and key=%s",tenant)[0]["body"]
    if name=="get_account": result=account
    elif name=="get_service_status":
        result=rows("select body from reference where kind='service_statuses' and key=%s",account["region"]+":"+args.service_id)[0]["body"]
    elif name=="get_ticket":
        match=rows("""select body from tickets where space in ('*',%s) and id=%s and body->>'tenant_id'=%s and (body->>'user_id'=%s or %s='operator')""",space,args.ticket_id,tenant,user["user_id"],user["role"])
        if not match: raise HTTPException(403)
        result=match[0]["body"]
    else:
        pid=payload["proposal"]
        with db() as conn:
            p=conn.execute("select * from proposals where id=%s and owner=%s and state in ('confirmed','sent') for update",(pid,space+":"+user["user_id"])).fetchone()
            if not p or p["draft"]!=args.model_dump(): raise HTTPException(403)
            tid="T"+str(conn.execute("select nextval('ticket_no') n").fetchone()["n"])
            body=dict(**p["draft"],ticket_id=tid,user_id=user["user_id"],tenant_id=tenant,status="open")
            result=conn.execute("insert into tickets values(%s,%s,%s,%s) on conflict(space,pid) do update set pid=excluded.pid returning body",(space,tid,pid,J(body))).fetchone()["body"]
            conn.execute("update proposals set state='sent' where id=%s",(pid,))
        if payload.get("lose") and result==body:
            async def cut():
                yield b"{"
            return StreamingResponse(cut(),headers={"Content-Length":"2000"})
    return TOOLS[name][1](**result)
