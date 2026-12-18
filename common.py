import hashlib, json, os, re, sys
from pathlib import Path
import httpx, psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb as J
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

C=json.loads(Path("settings.json").read_text())
DATA=json.loads(Path("data/service_state.json").read_text())
USERS={i["user_id"]:i for i in DATA["identities"]}
SECRET=os.environ["INTERNAL"]
MODEL=os.getenv("OLLAMA","http://model:11434")
DOMAIN="http://domain:8000"
VERSION=hashlib.sha256(b"".join(Path(x).read_bytes().replace(b"\r\n",b"\n") for x in ["agent.py","common.py","domain.py","settings.json","data/knowledge.jsonl","data/service_state.json"])).hexdigest()[:16]

def db():
    return psycopg.connect(host="db",dbname="postgres",user="postgres",password=os.environ["POSTGRES_PASSWORD"],row_factory=dict_row,connect_timeout=3,options="-c statement_timeout=4000")

def rows(query,*params):
    with db() as conn:
        return conn.execute(query,params).fetchall()

class Strict(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)
class Empty(Strict): pass
class Search(Strict):
    query:str=Field(min_length=1,max_length=1200)
class Status(Strict):
    service_id:Literal["auth","upload","search"]
class TicketId(Strict):
    ticket_id:str=Field(pattern=r"^T\d{1,12}$")
class Draft(Status):
    subject:str=Field(min_length=1,max_length=160)
    description:str=Field(min_length=1,max_length=1200)
    priority:Literal["P1","P2","P3"]
class Ticket(Draft,TicketId):
    user_id:str
    tenant_id:str
    status:str
class Account(Strict):
    tenant_id:str
    region:str
    name:str
    plan:str
    storage_used_gib:int
    storage_limit_gib:int
class Incident(Status):
    region:str
    status:str
    incident_id:str|None
    description:str
class Hit(Strict):
    document_id:str
    version:int
    chunk_id:int
    title:str
    body:str
    scope:str
    tenant_id:str|None
    kind:str
    score:float
class Hits(Strict):
    hits:list[Hit]
TOOLS={"get_account":(Empty,Account),"get_service_status":(Status,Incident),"get_ticket":(TicketId,Ticket),"create_ticket":(Draft,Ticket),"search_knowledge":(Search,Hits)}

GROUPS="""размер загруз upload миб большой весит
удал корзин храни восстанов
верс истор
лимит retry запрос 429
ссыл публич пароль
sso saml единый
linux линукс tls root
очеред эскалац
формат стил пункт кратк style
ос windows linux macos client_os систем
памят запом заметк note личн
тариф подписк план plan
инцидент авар сбой статус
возврат оплат
экспорт zip
квот занят хранилищ""".splitlines()
def stems(s):
    return {x[:5] for x in re.findall(r"\w+",s.lower()) if len(x)>2}

def embed(s):
    v=[0]*768
    for word in stems(s):
        v[32+int.from_bytes(hashlib.sha256(word.encode()).digest()[:4],"big")%736]+=1
    for i,g in enumerate(GROUPS):
        if re.search(r"\b(?:"+"|".join(g.split())+")",s.lower()): v[i]=5
    v[30]=0.01
    return str(v)

def index(conn,docs):
    for d in docs:
        key=d["document_id"]
        conn.execute("delete from chunks where document_id=%s and version=%s",(key,d["version"]))
        if d["status"]=="current":
            conn.execute("update chunks set active=false where document_id=%s",(key,))
        for n,start in enumerate(range(0,len(d["text"]),480)):
            body=d["text"][start:start+540]
            conn.execute("insert into chunks values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",(key,d["version"],n,d["title"],body,d["scope"],d["tenant_id"],d["source_kind"],d["status"]=="current",embed(d["title"]+" "+body)))

def search(user,query,config):
    found=rows("""select document_id,version,chunk_id,title,body,scope,tenant_id,kind,1-(vec <=> %s::vector) score
      from chunks where active and (scope='public' or (tenant_id=%s and (scope='tenant' or (scope='operator' and %s='operator')))) order by score desc,document_id,chunk_id""",embed(query),user["tenant_id"],user["role"])
    if C[config]["rerank"]:
        for h in found:
            h["score"]+=.13*len(stems(query)&stems(h["title"]))+int(bool(set(re.findall(r"note-\d+",query.lower()))&set(re.findall(r"note-\d+",h["body"].lower()))))
        found.sort(key=lambda h:-h["score"])
    return {"hits":found[:C["k"]]}

def rebuild(conn):
    conn.execute("lock table memory in share mode")
    conn.execute("delete from mv")
    for m in conn.execute("select * from memory where not deleted").fetchall():
        conn.execute("insert into mv values (%s,%s,%s)",(m["id"],m["ver"],embed(m["name"]+" "+m["val"])))

def seed():
    with db() as conn:
        conn.execute("""
        create extension if not exists vector;
        create table if not exists chunks(document_id text,version int,chunk_id int,title text,body text,scope text,tenant_id text,kind text,active bool,vec vector(768),primary key(document_id,version,chunk_id));
        create table if not exists memory(id uuid default gen_random_uuid() primary key,owner text,name text,val text,ver int,deleted bool,unique(owner,name));
        create table if not exists mv(id uuid primary key,ver int,vec vector(768));
        alter table memory add column if not exists changed timestamptz default now();
        create table if not exists dialogs(owner text,sid text,primary key(owner,sid));
        create table if not exists requests(id text primary key,owner text,sid text,ikey text,body jsonb,state text,answer text,trace jsonb,ts timestamptz default now(),unique(owner,ikey));
        create table if not exists proposals(id text primary key,owner text,sid text,draft jsonb,state text);
        create table if not exists tickets(space text,id text,pid text,body jsonb,primary key(space,id),unique(space,pid));
        create sequence if not exists ticket_no start 1000;
        create table if not exists reference(kind text,key text,body jsonb,primary key(kind,key));
        """)
        for kind in ("accounts","service_statuses"):
            for item in DATA[kind]:
                key=item.get("tenant_id") or item["region"]+":"+item["service_id"]
                conn.execute("insert into reference values(%s,%s,%s) on conflict(kind,key) do update set body=excluded.body",(kind,key,J(item)))
        for t in DATA["tickets"]:
            conn.execute("insert into tickets values('*',%s,null,%s) on conflict do nothing",(t["ticket_id"],J(t)))
        index(conn,[json.loads(line) for line in Path("data/knowledge.jsonl").read_text().splitlines()])
        rebuild(conn)

if __name__=="__main__":
    if sys.argv[1]=="seed": seed()
    elif sys.argv[1]=="rebuild":
        with db() as conn: rebuild(conn)
    else:
        result=httpx.get("http://localhost:8000/health",timeout=10).raise_for_status().json()
        print(result)
        assert result["db"] and result["domain"]
