import os, sqlite3, uuid
from contextlib import closing
from pathlib import Path
import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

app = FastAPI(title="Home Cash Backend")
DB = Path(os.environ.get("HOME_CASH_DB", str(Path(__file__).with_name("cash.sqlite3"))))
SOFTWARE_TEST = os.environ.get("HOME_CASH_SOFTWARE_TEST") == "1"
MAPPING_DB = DB
if SOFTWARE_TEST:
    DB = DB.with_name(DB.stem + "-software.sqlite3")
DENOMS = [10000,5000,2000,1000,500,100,25,10,5,1]

def connect(path=None):
    c = sqlite3.connect(path or DB, timeout=15)
    c.row_factory = sqlite3.Row
    return c

with closing(connect()) as c, c:
    c.execute("CREATE TABLE IF NOT EXISTS inventory (denom INTEGER PRIMARY KEY, quantity INTEGER NOT NULL CHECK(quantity>=0))")
    c.executemany("INSERT OR IGNORE INTO inventory VALUES (?,0)", [(d,) for d in DENOMS])
    c.execute("CREATE TABLE IF NOT EXISTS outbox (id TEXT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending')")

async def ynab(path):
    token = os.environ.get("YNAB_TOKEN")
    if not token:
        try: token = (Path.home()/".home-cash-ynab-token").read_text().strip()
        except OSError: pass
    if not token:
        raise HTTPException(503, "YNAB token not configured")
    async with httpx.AsyncClient(timeout=20) as client:
        try:
            r = await client.get("https://api.ynab.com/v1/" + path, headers={"Authorization": "Bearer " + token})
        except httpx.RequestError:
            raise HTTPException(503, "YNAB unavailable")
    if r.status_code != 200:
        raise HTTPException(502, "YNAB returned status " + str(r.status_code))
    return r.json()["data"]

@app.get("/api/health")
def health():
    return {"status":"ok","drawer":"simulation","ynab_configured":bool(os.environ.get("YNAB_TOKEN"))}

@app.get("/api/ynab/budgets")
async def budgets():
    data = await ynab("budgets")
    return [{"id":b["id"],"name":b["name"]} for b in data["budgets"]]

@app.get("/api/ynab/accounts")
async def accounts(budget: uuid.UUID = None):
    budget = str(budget) if budget else os.environ.get("YNAB_BUDGET_ID")
    if not budget:
        raise HTTPException(503,"Budget not configured")
    data = await ynab("budgets/"+budget+"/accounts")
    return [{"id":a["id"],"name":a["name"],"type":a["type"],"balance_milliunits":a["balance"]} for a in data["accounts"] if not a["closed"] and not a["deleted"]]

@app.get("/api/ynab/categories")
async def categories(budget: uuid.UUID = None):
    budget = str(budget) if budget else os.environ.get("YNAB_BUDGET_ID")
    if not budget:
        raise HTTPException(503,"Budget not configured")
    data = await ynab("budgets/"+budget+"/categories")
    return [{"name":g["name"],"categories":[{"id":a["id"],"name":a["name"],"balance_milliunits":a["balance"]} for a in g["categories"] if not a["hidden"] and not a["deleted"]]} for g in data["category_groups"] if not g["hidden"] and not g["deleted"]]

@app.get("/api/inventory")
def inventory():
    with closing(connect()) as c:
        rows = c.execute("SELECT * FROM inventory ORDER BY denom DESC").fetchall()
    return {"balance_cents":sum(r["denom"]*r["quantity"] for r in rows),"counts":[dict(r) for r in rows]}

@app.get("/api/reconciliation")
async def reconciliation():
    budget = os.environ.get("YNAB_BUDGET_ID")
    account = os.environ.get("YNAB_CASH_ACCOUNT_ID")
    if not budget or not account:
        raise HTTPException(503,"Budget and cash account not configured")
    data = await ynab("budgets/"+budget+"/accounts/"+account)
    balance = inventory()["balance_cents"]
    ynab_balance = data["account"]["balance"]
    return {"drawer_cents":balance,"ynab_milliunits":ynab_balance,"difference_milliunits":balance*10-ynab_balance}

# Local hardware test page. No financial writes.
from fastapi.responses import HTMLResponse
from fastapi.middleware.trustedhost import TrustedHostMiddleware
import threading, time, uuid
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
ALLOWED_ORIGINS = ("http://127.0.0.1:8000", "http://localhost:8000")
if os.environ.get("HOME_CASH_LOCAL_HTTPS") == "1":
    ALLOWED_HOSTS.append("homecash.local")
    ALLOWED_ORIGINS += ("https://homecash.local",)
REMOTE_HOST = os.environ.get("HOME_CASH_REMOTE_HOST","")
REMOTE_ORIGIN = "https://"+REMOTE_HOST if REMOTE_HOST else ""
if REMOTE_HOST and SOFTWARE_TEST:
    ALLOWED_HOSTS.append(REMOTE_HOST)
    ALLOWED_ORIGINS += (REMOTE_ORIGIN,)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS)
from starlette.responses import PlainTextResponse
@app.middleware("http")
async def remote_test_guard(request, call_next):
    if REMOTE_HOST and request.headers.get("host","").split(":")[0].lower()==REMOTE_HOST.lower():
        if not SOFTWARE_TEST or os.environ.get("HOME_CASH_HARDWARE_TRANSACTIONS")=="1":
            return PlainTextResponse("Remote testing unavailable while physical mode is enabled",status_code=403)
        path=request.url.path
        allowed_get={"/","/api/test-mode","/api/demo-state","/api/ynab/posting-status","/api/ynab/mapping","/api/ynab/budgets","/api/ynab/accounts","/api/ynab/categories","/api/ynab/payees"}
        allowed_write={("POST","/api/session"),("POST","/api/session/release"),("PUT","/api/demo-state"),("PUT","/api/ynab/mapping"),("POST","/api/ynab/post-withdrawal"),("POST","/api/pin/verify")}
        if request.method in ("GET","HEAD"):
            if path not in allowed_get and not path.startswith("/api/ynab/verify-posting/"):
                return PlainTextResponse("Remote endpoint disabled",status_code=403)
        elif (request.method,path) not in allowed_write or request.headers.get("origin")!=REMOTE_ORIGIN:
            return PlainTextResponse("Remote endpoint disabled",status_code=403)
    return await call_next(request)

drawer_lock = threading.Lock()
drawer_state = {"phase":"idle"}
from concurrent.futures import ThreadPoolExecutor
hardware_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="drawer")
hardware_stop = threading.Event()

@app.on_event("shutdown")
def stop_hardware():
    hardware_stop.set()
    with process_guard:
        if active_process is not None and active_process.poll() is None:
            active_process.terminate()
    hardware_worker.shutdown(wait=True)


import subprocess, sys, json
process_guard=threading.Lock()
active_process=None

def run_hardware(mode):
    global active_process
    result={"phase":"error","error":"Hardware process exited without confirmation"}
    with process_guard:
        if hardware_stop.is_set(): return result
        p=subprocess.Popen([sys.executable,str(Path(__file__).with_name("hardware_worker.py")),mode],stdout=subprocess.PIPE,text=True)
        active_process=p
    try:
        for line in p.stdout:
            try: event=json.loads(line)
            except ValueError: continue
            result=event
            if mode=="cycle" and event.get("phase")=="open":
                drawer_state.update(event)
        code=p.wait()
        if code!=0:
            return {"phase":"error","error":"Hardware process exited abnormally; verify drawer and recover"}
        return result
    finally:
        with process_guard:
            active_process=None
        p.stdout.close()

def hardware_cycle():
    try:
        drawer_state.update(run_hardware("cycle"))
    except Exception as e:
        drawer_state.update(phase="error",error=str(e))
    finally:
        drawer_lock.release()

from fastapi import Request
# Ownership is scoped to the running server; pending transactions survive restart.
owner_guard=threading.RLock()
owner_id=None
owner_until=0
def claim_owner(request):
    global owner_id, owner_until
    client=request.headers.get("x-home-cash-client","")
    if not client or len(client)>100:
        raise HTTPException(403,"Client identity required")
    now=time.monotonic()
    if owner_id!=client and (now<owner_until or drawer_lock.locked()):
        raise HTTPException(409,"Cash drawer in use")
    owner_id=client
    owner_until=now+20

@app.post("/api/session")
def session_claim(request: Request):
    if request.headers.get("origin") not in ALLOWED_ORIGINS or request.headers.get("x-home-cash")!="test":
        raise HTTPException(403,"Local test only")
    with owner_guard:
        claim_owner(request)
    return {"owned":True}

@app.post("/api/session/release")
def session_release(request: Request):
    global owner_id, owner_until
    if request.headers.get("origin") not in ALLOWED_ORIGINS or request.headers.get("x-home-cash")!="test":
        raise HTTPException(403,"Local test only")
    with owner_guard:
        if owner_id==request.headers.get("x-home-cash-client") and not drawer_lock.locked():
            owner_id=None
            owner_until=0
    return {"released":True}

@app.post("/api/drawer/test")
def drawer_test(request: Request):
    if SOFTWARE_TEST: raise HTTPException(403,"Hardware disabled in software test mode")
    if os.environ.get("HOME_CASH_LOCAL_HTTPS") == "1": raise HTTPException(403,"Physical drawer authorization not yet enabled")
    if request.headers.get("origin") not in ALLOWED_ORIGINS or request.headers.get("x-home-cash")!="test":
        raise HTTPException(403,"Local test page required")
    with owner_guard:
        claim_owner(request)
        if not drawer_lock.acquire(blocking=False):
            raise HTTPException(409,"Drawer busy")
    drawer_state.clear()
    drawer_state.update(phase="opening", cycle_id=uuid.uuid4().hex)
    hardware_worker.submit(hardware_cycle)
    return dict(drawer_state)

@app.get("/api/drawer/test")
def drawer_test_status():
    return dict(drawer_state)

@app.get("/hardware-test",response_class=HTMLResponse)
def hardware_page():
    return """<!doctype html><html><meta name="viewport" content="width=device-width, initial-scale=1"><title>Home Cash Hardware Test</title><body style="font:20px system-ui;max-width:480px;margin:60px auto;padding:20px"><h1>Home Cash</h1><p>Physical drawer test — no cash or YNAB transactions.</p><button id="b" style="background:#168544;color:white;padding:20px;border:0;border-radius:12px;width:100%;font:inherit">Open Cash Drawer</button><h2 id="s">Ready</h2><script>
const b=document.getElementById('b'),s=document.getElementById('s');
b.onclick=async()=>{b.disabled=true;try{const r=await fetch('/api/drawer/test',{method:'POST',headers:{'X-Home-Cash':'test'}});if(!r.ok)throw Error(await r.text());while(true){const q=await fetch('/api/drawer/test',{cache:'no-store'});if(!q.ok)throw Error('Status unavailable');const v=await q.json();s.textContent=({opening:'Opening drawer...',open:'Drawer open — close when ready',complete:'Drawer closed — test complete',error:v.error})[v.phase]||v.phase;if(v.phase==='complete'||v.phase==='error')break;await new Promise(r=>setTimeout(r,300));}}catch(e){s.textContent=e.message}finally{b.disabled=false}};
</script></body></html>"""

from fastapi.responses import FileResponse
@app.get("/")
def local_demo():
    return FileResponse(Path(__file__).resolve().parent.parent / "index.html", headers={"Cache-Control":"no-store"})

# Demo storage only; separate from future live inventory and YNAB.
import json
with closing(connect()) as c, c:
    c.execute("CREATE TABLE IF NOT EXISTS demo_state (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, payload TEXT NOT NULL)")
    c.execute("CREATE TABLE IF NOT EXISTS demo_writes (id TEXT PRIMARY KEY, revision INTEGER NOT NULL)")
@app.get("/api/demo-state")
def get_demo_state():
    import re
    html = (Path(__file__).resolve().parent.parent / "index.html").read_text(encoding="utf-8")
    match = re.search(r"HOME CASH · Build ([0-9.]+) —", html)
    build = match.group(1) if match else None
    with closing(connect()) as c:
        row = c.execute("SELECT revision,payload FROM demo_state WHERE id=1").fetchone()
        return {"revision":row["revision"],"state":json.loads(row["payload"]),"build":build} if row else {"revision":0,"state":None,"build":build}

@app.put("/api/demo-state")
def put_demo_state(request: Request, body: dict):
    if request.headers.get("origin") not in ALLOWED_ORIGINS or request.headers.get("x-home-cash")!="test":
        raise HTTPException(403,"Local test only")
    state=body.get("state")
    rev=body.get("revision")
    key=body.get("write_id")
    if not isinstance(state,dict) or type(rev) is not int or not isinstance(key,str) or len(key)>100:
        raise HTTPException(422,"Invalid state")
    counts=state.get("counts")
    if not isinstance(counts,list) or len(counts)!=10 or any(type(n) is not int or n<0 or n>100000000 for n in counts) or not isinstance(state.get("logs"),list) or not isinstance(state.get("settings"),dict):
        raise HTTPException(422,"Invalid inventory")
    with owner_guard, closing(connect()) as c, c:
        claim_owner(request)
        c.execute("BEGIN IMMEDIATE")
        prior=c.execute("SELECT revision FROM demo_writes WHERE id=?",(key,)).fetchone()
        row=c.execute("SELECT revision FROM demo_state WHERE id=1").fetchone()
        current=row["revision"] if row else 0
        if prior:
            if prior["revision"]!=current: raise HTTPException(409,"State changed")
            return {"revision":current}
        if rev!=current: raise HTTPException(409,"State changed; reload")
        c.execute("INSERT INTO demo_state VALUES (1,?,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,payload=excluded.payload",(current+1,json.dumps(state)))
        c.execute("INSERT INTO demo_writes VALUES (?,?)",(key,current+1))
        return {"revision":current+1}

@app.get("/api/drawer/verify-closed")
def verify_closed(request: Request):
    if SOFTWARE_TEST: return {"closed":True,"reason":"Simulated closure"}
    with owner_guard:
        claim_owner(request)
        if not drawer_lock.acquire(blocking=False):
            return {"closed":False,"reason":"Drawer cycle still active. Close drawer and retry."}
    return hardware_worker.submit(verify_closed_worker).result()

def verify_closed_worker():
    try:
        v=run_hardware("verify")
        return {"closed":v.get("phase")=="complete","reason":v.get("error","Drawer closure not verified")}
    except Exception:
        return {"closed":False,"reason":"Drawer unavailable. Check USB connection and retry."}
    finally:
        drawer_lock.release()

with closing(connect(MAPPING_DB)) as c,c:
    c.execute("CREATE TABLE IF NOT EXISTS ynab_mapping (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)")

@app.get("/api/ynab/mapping")
def get_ynab_mapping():
    with closing(connect(MAPPING_DB)) as c:
        row=c.execute("SELECT payload FROM ynab_mapping WHERE id=1").fetchone()
        return json.loads(row["payload"]) if row else {}

@app.put("/api/ynab/mapping")
def put_ynab_mapping(request: Request, body: dict):
    if request.headers.get("origin") not in ALLOWED_ORIGINS or request.headers.get("x-home-cash")!="test":
        raise HTTPException(403,"Local test only")
    if set(body)-{"budget","account0","account1","account2","child0","child1","funding0","funding1","payee0","payee1","enabled0","enabled1","reimbursement"}:
        raise HTTPException(422,"Invalid mapping")
    try:
        for k,v in body.items():
            if k.startswith("enabled"):
                if v not in ("0","1"): raise ValueError("Invalid enabled flag")
            elif v: uuid.UUID(v)
    except (ValueError,TypeError,AttributeError):
        raise HTTPException(422,"Invalid mapping ID")
    if any(not isinstance(v,str) for v in body.values()):
        raise HTTPException(422,"Invalid mapping")
    ids=[body[k] for k in ("account0","account1","account2") if body.get(k)]
    if len(ids)!=len(set(ids)):
        raise HTTPException(422,"Select distinct accounts")
    with owner_guard, closing(connect(MAPPING_DB)) as c,c:
        pending=c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='demo_state'").fetchone()
        if drawer_lock.locked() or (pending and any(json.loads(row["payload"]).get("pending") for row in c.execute("SELECT payload FROM demo_state"))):
            raise HTTPException(409,"Cash drawer in use")
        c.execute("INSERT INTO ynab_mapping VALUES (1,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",(json.dumps(body),))
    return body

@app.get("/api/test-mode")
def test_mode():
    return {"software":SOFTWARE_TEST,"hardware":SOFTWARE_TEST and os.environ.get("HOME_CASH_HARDWARE_TRANSACTIONS")=="1","fun":SOFTWARE_TEST and os.environ.get("HOME_CASH_FUN_DRAWER")=="1"}

@app.get("/api/ynab/payees")
async def payees(budget: uuid.UUID):
    data = await ynab("budgets/"+str(budget)+"/payees")
    return [{"id":p["id"],"name":p["name"]} for p in data["payees"] if not p["deleted"] and not p.get("transfer_account_id")]


# Explicit, simulation-only YNAB writes; durable immutable request per import ID.
@app.get("/api/ynab/posting-status")
def posting_status():
    with closing(connect()) as c:
        return {r["id"]:json.loads(r["payload"]).get("result",{}) for r in c.execute("SELECT * FROM outbox WHERE status='ynab-posted'")}

@app.post("/api/ynab/post-withdrawal")
async def post_withdrawal(request: Request, body: dict):
    if not SOFTWARE_TEST or request.headers.get("origin") not in ALLOWED_ORIGINS or request.headers.get("x-home-cash")!="test":
        raise HTTPException(403,"Software test only")
    try: key=str(uuid.UUID(body["id"]))
    except (KeyError,ValueError,TypeError): raise HTTPException(422,"Invalid transaction ID")
    with closing(connect()) as c:
        row=c.execute("SELECT payload FROM demo_state WHERE id=1").fetchone()
        state=json.loads(row["payload"]) if row else {}
        q=next((x for x in state.get("ynabQueue",[]) if x.get("id")==key),None)
        prior=c.execute("SELECT * FROM outbox WHERE id=?",(key,)).fetchone()
    if prior and prior["status"]=="ynab-posted": return json.loads(prior["payload"])["result"]
    if not q or state.get("pending"): raise HTTPException(409,"Saved transaction required; close drawer first")
    m=get_ynab_mapping()
    budget=q.get("budget")
    account=q.get("account_id")
    target=q.get("transferAccountId")
    amount=q.get("amount")
    wallet_kind=q.get("kind")=="wallet"
    if q.get("kind")=="child-bank":
        child=q.get("child")
        if type(child) is not int or child not in (0,1) or m.get("enabled"+str(child), "1" if child==0 else "0")!="1" or not budget or budget!=m.get("budget") or not account or account!=m.get("funding"+str(child)) or type(amount) is not int or amount>=0 or amount%10 or target or q.get("reason") or not q.get("category_id") or q.get("category_id")!=m.get("child"+str(child)) or q.get("payee_id")!= (m.get("payee"+str(child)) or None):
            raise HTTPException(422,"Child bank mapping requires review")
    elif q.get("kind")=="child-cash":
        child=q.get("child")
        if type(child) is not int or child not in (0,1) or not budget or budget!=m.get("budget") or not account or account!=m.get("account0") or type(amount) is not int or not amount or amount%10 or target or q.get("reason") or not q.get("category_id") or q.get("category_id")!=m.get("child"+str(child)):
            raise HTTPException(422,"Child cash mapping requires review")
    elif q.get("kind")=="held-repayment":
        child=q.get("child")
        p=next((p for p in state.get("purchases",[]) if p.get("child")==child and any(r.get("id")==key and r.get("method")=="held" and not r.get("reversal") and r.get("cents")==q.get("cents") for r in p.get("repayments",[]))),None)
        if type(child) is not int or child not in (0,1) or not p or not budget or budget!=m.get("budget") or not account or account!=m.get("account0") or amount!=0 or target or q.get("reason") or type(q.get("cents")) is not int or q["cents"]<=0 or not m.get("reimbursement") or not m.get("child"+str(child)) or m["reimbursement"] in (m.get("child0"),m.get("child1")) or q.get("category_id")!=m["reimbursement"] or q.get("sourceCategory")!=m["child"+str(child)]:
            raise HTTPException(422,"Held repayment mapping requires review")
    elif q.get("kind")=="child-purchase":
        child=q.get("child")
        p=next((p for p in state.get("purchases",[]) if p.get("id")==key),None)
        if type(child) is not int or child not in (0,1) or not p or p.get("child")!=child or p.get("wallet") not in (0,1) or account!=m.get("account"+str(p["wallet"]+1)) or not account or not budget or budget!=m.get("budget") or type(amount) is not int or amount>=0 or amount!=-p["cents"]*10 or target or q.get("reason") or not q.get("category_id") or q["category_id"]!=m.get("reimbursement") or q["category_id"] in (m.get("child0"),m.get("child1")):
            raise HTTPException(422,"Purchase mapping requires review")
    elif wallet_kind:
        wallets=(m.get("account1"),m.get("account2"))
        action=q.get("walletAction")
        if not budget or budget!=m.get("budget") or not account or account not in wallets or type(amount) is not int or not amount or amount%10 or q.get("category_id") or q.get("reason") or action not in ("received","spending","transfer") or (action=="received")!=(amount>0) or (action=="transfer")!=bool(target) or (target and (target not in wallets or target==account)):
            raise HTTPException(422,"Wallet mapping requires review")
    else:
        if target and type(amount) is int and amount>0 and q.get("kind")!="deposit": account,target,amount=target,account,-amount
        if not budget or budget!=m.get("budget") or account!=m.get("account0") or type(amount) is not int or amount==0 or amount%10 or q.get("category_id") or (amount<0 and target and target not in (m.get("account1"),m.get("account2"))) or (amount>0 and (q.get("kind")!="deposit" or q.get("reason") or q.get("depositType") not in ("received","replenish") or bool(target)!=(q.get("depositType")=="replenish"))):
            raise HTTPException(422,"Withdrawal mapping requires review")
        if not target and q.get("reason") not in ("","Withdrawal category or transfer account requires selection"):
            raise HTTPException(422,"Withdrawal requires review")
    # Fail closed: only the explicitly named, unique test budget may receive writes.
    budgets_data=await ynab("budgets")
    test_budgets=[b["id"] for b in budgets_data["budgets"] if b["name"].strip().casefold()=="home cash - test"]
    if test_budgets!=[budget]:
        raise HTTPException(403,"Posting blocked: select the unique Home Cash - TEST budget")
    from datetime import datetime
    tx={"account_id":account,"amount":amount,"date":datetime.fromisoformat(q["date"].replace("Z","+00:00")).astimezone().date().isoformat(),"memo":str(q.get("memo","HOME CASH TEST"))[:200],"cleared":"uncleared","approved":False,"import_id":"HC:"+uuid.UUID(key).hex}
    if q.get("kind") in ("child-cash","child-bank","child-purchase"): tx["category_id"]=q["category_id"]
    if q.get("kind")=="held-repayment":
        tx["subtransactions"]=[{"amount":-q["cents"]*10,"category_id":q["sourceCategory"]},{"amount":q["cents"]*10,"category_id":q["category_id"]}]
    if q.get("kind")=="child-bank":
        if q.get("payee_id"): tx["payee_id"]=q["payee_id"]
        else: tx["payee_name"]=("Kallen Bank","Kendall Bank")[q["child"]]
    if not tx["memo"].startswith("HOME CASH TEST"): raise HTTPException(422,"Test memo required")
    if target:
        accounts_data=await ynab("budgets/"+budget+"/accounts")
        a=next((a for a in accounts_data["accounts"] if a["id"]==target and not a["closed"] and not a["deleted"]),None)
        if not a or (amount>0 and (a["type"]!="checking" or target==account)) or not a.get("transfer_payee_id"): raise HTTPException(422,"Transfer payee unavailable")
        tx["payee_id"]=a["transfer_payee_id"]
    payload={"budget":budget,"transaction":tx}
    with closing(connect()) as c,c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("INSERT OR IGNORE INTO outbox VALUES (?,?,?)",(key,json.dumps(payload),"ynab-pending"))
        old=c.execute("SELECT * FROM outbox WHERE id=?",(key,)).fetchone()
        saved=json.loads(old["payload"])
        if old["status"]=="ynab-posted": return saved["result"]
        if saved!=payload: raise HTTPException(409,"Posting details changed; review original request")
    token=os.environ.get("YNAB_TOKEN")
    if not token:
        try: token=(Path.home()/".home-cash-ynab-token").read_text().strip()
        except OSError: pass
    if not token: raise HTTPException(503,"YNAB token not configured")
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response=await client.post("https://api.ynab.com/v1/budgets/"+budget+"/transactions",headers={"Authorization":"Bearer "+token},json={"transaction":tx})
        if response.status_code not in (200,201,409): raise HTTPException(502,"YNAB returned status "+str(response.status_code))
        if response.status_code==409:
            data=await ynab("budgets/"+budget+"/accounts/"+account+"/transactions?since_date="+tx["date"])
            found=next((t for t in data["transactions"] if t.get("import_id")==tx["import_id"] and not t.get("deleted")),None)
        else: found=response.json()["data"].get("transaction")
        if not found or not found.get("id") or found.get("amount")!=amount or found.get("account_id")!=account: raise HTTPException(502,"Posting not verified; retry safely")
    except httpx.RequestError: raise HTTPException(503,"YNAB unavailable; retry safely")
    if q.get("kind")=="held-repayment":
        expected=sorted((x["category_id"],x["amount"]) for x in tx["subtransactions"])
        actual=sorted((x.get("category_id") or "",x["amount"]) for x in found.get("subtransactions",[]) if not x.get("deleted"))
        if actual!=expected: raise HTTPException(502,"Split categories not verified; review before retry")
    result={"status":"Posted","transaction_id":found["id"]}
    payload["result"]=result
    with closing(connect()) as c,c:
        c.execute("UPDATE outbox SET payload=?,status='ynab-posted' WHERE id=?",(json.dumps(payload),key))
    return result


@app.get("/api/ynab/verify-posting/{key}")
async def verify_posting(key: str):
    if not SOFTWARE_TEST: raise HTTPException(403,"Software test only")
    with closing(connect()) as c:
        row=c.execute("SELECT payload FROM outbox WHERE id=? AND status='ynab-posted'",(key,)).fetchone()
    if not row: raise HTTPException(404,"No saved posting")
    p=json.loads(row["payload"])
    budget=p["budget"]
    tid=p["result"]["transaction_id"]
    budgets_data=await ynab("budgets")
    name=next((b["name"] for b in budgets_data["budgets"] if b["id"]==budget),budget)
    original=p["transaction"]
    try:
        data=await ynab("budgets/"+budget+"/transactions/"+tid)
        t=data["transaction"]
    except HTTPException as e:
        if e.detail!="YNAB returned status 404": raise
        data=await ynab("budgets/"+budget+"/accounts/"+original["account_id"]+"/transactions?since_date="+original["date"])
        matches=[t for t in data["transactions"] if t.get("import_id")==original.get("import_id")]
        if len(matches)!=1:
            return {"budget":name,"account":original["account_id"],"amount":original["amount"],"date":original["date"],"memo":original.get("memo"),"verification":"Not found by transaction ID or import ID" if not matches else "Multiple import matches; review required","id":tid}
        t=matches[0]
    return {"budget":next((b["name"] for b in budgets_data["budgets"] if b["id"]==budget),budget),"account":t.get("account_name"),"amount":t.get("amount"),"date":t.get("date"),"memo":t.get("memo"),"deleted":t.get("deleted"),"approved":t.get("approved"),"id":tid}

# Passkey enrollment: HTTPS only, administrator-issued single-use code.
import secrets, hmac
from webauthn import generate_registration_options, verify_registration_response, options_to_json
from webauthn.helpers.structs import AuthenticatorSelectionCriteria, UserVerificationRequirement, ResidentKeyRequirement
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
ENROLL_FILE = Path.home() / ".home-cash-enrollment"
RP_ID = "homecash.local"
RP_ORIGIN = "https://homecash.local"
enroll_lock = threading.Lock()
enroll_pending = {}
with closing(connect()) as c,c:
    c.execute("CREATE TABLE IF NOT EXISTS passkeys (id TEXT PRIMARY KEY, public_key TEXT NOT NULL, sign_count INTEGER NOT NULL, label TEXT NOT NULL)")

def enrollment_check(request, code):
    if os.environ.get("HOME_CASH_LOCAL_HTTPS") != "1" or request.headers.get("origin") != RP_ORIGIN:
        raise HTTPException(403,"Local HTTPS required")
    try:
        if time.time() - ENROLL_FILE.stat().st_mtime > 600: raise OSError()
        expected = ENROLL_FILE.read_text().strip()
    except OSError:
        raise HTTPException(403,"Enrollment is closed")
    if not isinstance(code,str) or not expected or not hmac.compare_digest(code,expected):
        raise HTTPException(403,"Invalid enrollment code")

@app.post("/api/passkeys/register/options")
def passkey_options(request: Request, body: dict):
    with enroll_lock:
        enrollment_check(request,body.get("code"))
        label=body.get("label")
        if not isinstance(label,str) or not label.strip() or len(label)>80:
            raise HTTPException(422,"Enter a device label")
        options=generate_registration_options(rp_id=RP_ID,rp_name="Home Cash",user_id=secrets.token_bytes(32),user_name=label,user_display_name=label,authenticator_selection=AuthenticatorSelectionCriteria(resident_key=ResidentKeyRequirement.REQUIRED,user_verification=UserVerificationRequirement.REQUIRED))
        key=secrets.token_urlsafe(32)
        enroll_pending.clear()
        enroll_pending[key]=(options.challenge,label,time.monotonic()+120)
        return {"key":key,"options":json.loads(options_to_json(options))}

@app.post("/api/passkeys/register/finish")
def passkey_finish(request: Request, body: dict):
    with enroll_lock:
        enrollment_check(request,body.get("code"))
        pending=enroll_pending.pop(body.get("key",""),None)
        if not pending or time.monotonic()>pending[2]:
            raise HTTPException(400,"Enrollment expired; try again")
        try:
            v=verify_registration_response(credential=body["credential"],expected_challenge=pending[0],expected_rp_id=RP_ID,expected_origin=RP_ORIGIN,require_user_verification=True)
        except Exception:
            raise HTTPException(400,"Passkey verification failed")
        with closing(connect()) as c,c:
            c.execute("INSERT INTO passkeys VALUES (?,?,?,?)",(bytes_to_base64url(v.credential_id),bytes_to_base64url(v.credential_public_key),v.sign_count,pending[1]))
        ENROLL_FILE.unlink(missing_ok=True)
        return {"registered":True}

@app.get("/passkeys",response_class=HTMLResponse)
def passkey_page():
    return """<!doctype html><html><meta name="viewport" content="width=device-width,initial-scale=1"><title>Home Cash Passkeys</title><body style="font:18px system-ui;max-width:440px;margin:40px auto;padding:20px"><h1>Register a passkey</h1><p>Use an enrollment code from the Raspberry Pi administrator.</p><form id="f"><label>Device or person name<input id="label" required style="display:block;width:100%;font:inherit;margin:8px 0 20px"></label><label>Enrollment code<input id="code" type="password" required style="display:block;width:100%;font:inherit;margin:8px 0 20px"></label><button style="background:#16803d;color:white;border:0;padding:16px;width:100%;border-radius:12px;font:inherit">Register passkey</button></form><p id="status"></p><a href="/">Home Cash</a><script>
const dec=s=>Uint8Array.from(atob(s.replace(/-/g,'+').replace(/_/g,'/')+'='.repeat((4-s.length%4)%4)),c=>c.charCodeAt(0));
const enc=b=>btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\\+/g,'-').replace(/\\//g,'_').replace(/=+$/,'');
async function post(path,body){const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});const j=await r.json();if(!r.ok)throw Error(j.detail||'Request failed');return j}
document.getElementById('f').onsubmit=async e=>{e.preventDefault();const f=e.currentTarget,b=f.querySelector('button'),s=document.getElementById('status'),code=document.getElementById('code').value;b.disabled=true;try{const j=await post('/api/passkeys/register/options',{code,label:document.getElementById('label').value});const o=j.options;o.challenge=dec(o.challenge);o.user.id=dec(o.user.id);const c=await navigator.credentials.create({publicKey:o});await post('/api/passkeys/register/finish',{code,key:j.key,credential:{id:c.id,rawId:enc(c.rawId),type:c.type,response:{clientDataJSON:enc(c.response.clientDataJSON),attestationObject:enc(c.response.attestationObject)},clientExtensionResults:c.getClientExtensionResults()}});s.textContent='Passkey registered successfully.';f.reset()}catch(e){s.textContent=e.message}finally{b.disabled=false}};
</script></body></html>"""

# Authentication diagnostic only: no drawer or financial permissions granted.
from webauthn import generate_authentication_options, verify_authentication_response
from webauthn.helpers.structs import PublicKeyCredentialDescriptor
auth_pending = {}
auth_guard = threading.Lock()

def auth_origin(request):
    if os.environ.get("HOME_CASH_LOCAL_HTTPS") != "1" or request.headers.get("origin") != RP_ORIGIN:
        raise HTTPException(403,"Local HTTPS required")

@app.post("/api/passkeys/test/options")
def auth_test_options(request: Request):
    auth_origin(request)
    with auth_guard, closing(connect()) as c:
        now=time.monotonic()
        for k in list(auth_pending):
            if auth_pending[k][1]<now: auth_pending.pop(k)
        if len(auth_pending)>=64: raise HTTPException(429,"Try again shortly")
        rows=c.execute("SELECT id FROM passkeys").fetchall()
        if not rows: raise HTTPException(403,"No registered passkeys")
        o=generate_authentication_options(rp_id=RP_ID,allow_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(r["id"])) for r in rows],user_verification=UserVerificationRequirement.REQUIRED)
        key=secrets.token_urlsafe(32)
        auth_pending[key]=(o.challenge,now+120)
        return {"key":key,"options":json.loads(options_to_json(o))}

@app.post("/api/passkeys/test/finish")
def auth_test_finish(request: Request, body: dict):
    auth_origin(request)
    with auth_guard, closing(connect()) as c,c:
        pending=auth_pending.pop(body.get("key",""),None)
        if not pending or pending[1]<time.monotonic(): raise HTTPException(400,"Challenge expired; try again")
        try:
            credential=body["credential"]
            row=c.execute("SELECT * FROM passkeys WHERE id=?",(credential["id"],)).fetchone()
            if not row: raise ValueError("Unknown credential")
            v=verify_authentication_response(credential=credential,expected_challenge=pending[0],expected_rp_id=RP_ID,expected_origin=RP_ORIGIN,credential_public_key=base64url_to_bytes(row["public_key"]),credential_current_sign_count=row["sign_count"],require_user_verification=True)
        except Exception:
            raise HTTPException(403,"Passkey verification failed")
        c.execute("UPDATE passkeys SET sign_count=? WHERE id=?",(v.new_sign_count,row["id"]))
        return {"verified":True,"label":row["label"]}

@app.get("/passkeys/test",response_class=HTMLResponse)
def auth_test_page():
    return """<!doctype html><html><meta name="viewport" content="width=device-width,initial-scale=1"><title>Home Cash Authorization Test</title><body style="font:18px system-ui;max-width:440px;margin:40px auto;padding:20px"><h1>Test authorization</h1><p>No cash drawer or financial transactions will occur.</p><button id="b" style="background:#16803d;color:white;border:0;padding:18px;width:100%;border-radius:12px;font:inherit">Authorize with passkey</button><p id="s" role="status"></p><a href="/">Home Cash</a><script>
const dec=s=>Uint8Array.from(atob(s.replace(/-/g,'+').replace(/_/g,'/')+'='.repeat((4-s.length%4)%4)),c=>c.charCodeAt(0));
const enc=b=>btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\\+/g,'-').replace(/\\//g,'_').replace(/=+$/,'');
async function post(path,body){const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});const j=await r.json();if(!r.ok)throw Error(j.detail||'Request failed');return j}
const b=document.getElementById('b'),s=document.getElementById('s');
b.onclick=async()=>{b.disabled=true;s.textContent='Waiting for authorization...';try{const j=await post('/api/passkeys/test/options',{}),o=j.options;o.challenge=dec(o.challenge);o.allowCredentials=o.allowCredentials.map(x=>({...x,id:dec(x.id)}));const c=await navigator.credentials.get({publicKey:o});const v=await post('/api/passkeys/test/finish',{key:j.key,credential:{id:c.id,rawId:enc(c.rawId),type:c.type,response:{clientDataJSON:enc(c.response.clientDataJSON),authenticatorData:enc(c.response.authenticatorData),signature:enc(c.response.signature),userHandle:c.response.userHandle?enc(c.response.userHandle):null},clientExtensionResults:c.getClientExtensionResults()}});s.textContent='Authorization successful: '+v.label}catch(e){s.textContent=e.message}finally{b.disabled=false}};
</script></body></html>"""

# Shared PIN guard; persistent lockout and isolated hardware diagnostic.
import hashlib, math
PIN_FILE = Path.home() / ".home-cash-pin"
PIN_STATE = Path.home() / ".home-cash-pin-state.sqlite3"
pin_guard = threading.Lock()
with closing(connect(PIN_STATE)) as c,c:
    c.execute("CREATE TABLE IF NOT EXISTS pin_state (id INTEGER PRIMARY KEY, failures INTEGER, locked_until REAL)")
    c.execute("INSERT OR IGNORE INTO pin_state VALUES (1,0,0)")
PIN_STATE.chmod(0o600)

def check_pin(request, body):
    if not (SOFTWARE_TEST and REMOTE_ORIGIN and request.headers.get('origin')==REMOTE_ORIGIN and request.headers.get('host')==REMOTE_HOST and request.url.path=='/api/pin/verify' and os.environ.get('HOME_CASH_HARDWARE_TRANSACTIONS')!='1'):
        auth_origin(request)
    with pin_guard, closing(connect(PIN_STATE)) as c:
        row=c.execute("SELECT failures,locked_until FROM pin_state WHERE id=1").fetchone()
        now=time.time()
        if now<row["locked_until"]:
            raise HTTPException(429,"Locked. Try again in "+str(math.ceil(row["locked_until"]-now))+" seconds.")
        try:
            salt, expected = PIN_FILE.read_text().strip().split(":")
            salt=bytes.fromhex(salt)
            expected=bytes.fromhex(expected)
            if len(salt)!=16 or len(expected)!=32: raise ValueError()
        except (OSError,ValueError):
            raise HTTPException(503,"PIN not configured")
        pin=body.get("pin")
        if not isinstance(pin,str) or len(pin)!=4 or not pin.isascii() or not pin.isdigit():
            raise HTTPException(422,"Enter four digits")
        actual=hashlib.scrypt(pin.encode(),salt=salt,n=16384,r=8,p=1,dklen=32)
        if not hmac.compare_digest(actual,expected):
            failures=row["failures"]+1
            locked=now+300 if failures>=5 else 0
            with c:
                c.execute("UPDATE pin_state SET failures=?,locked_until=? WHERE id=1",(0 if locked else failures,locked))
            raise HTTPException(429 if locked else 403,"Locked. Try again in 300 seconds." if locked else "Incorrect PIN")
        with c:
            c.execute("UPDATE pin_state SET failures=0,locked_until=0 WHERE id=1")

@app.post("/api/pin/verify")
def verify_pin(request: Request, body: dict):
    if not SOFTWARE_TEST: raise HTTPException(403,"PIN preview is software test only")
    check_pin(request,body)
    return {"verified":True}

@app.post("/api/drawer/diagnostic")
def drawer_diagnostic(request: Request, body: dict):
    if not SOFTWARE_TEST or os.environ.get("HOME_CASH_HARDWARE_DIAGNOSTIC")!="1" or os.environ.get("HOME_CASH_HARDWARE_TRANSACTIONS")=="1":
        raise HTTPException(403,"Hardware diagnostic disabled")
    # PIN-free diagnostic is only available directly on the Pi, not via Caddy.
    if not request.client or request.client.host not in ("127.0.0.1","::1") or request.headers.get("host")!="127.0.0.1:8000" or request.headers.get("x-forwarded-for") or request.headers.get("origin") or request.headers.get("x-home-cash-diagnostic")!="local":
        raise HTTPException(403,"Run diagnostic from Pi terminal")
    with owner_guard:
        claim_owner(request)
        if not drawer_lock.acquire(blocking=False):
            raise HTTPException(409,"Drawer busy")
    drawer_state.clear()
    drawer_state.update(phase="opening",cycle_id=uuid.uuid4().hex)
    try:
        hardware_worker.submit(hardware_cycle)
    except Exception:
        drawer_lock.release()
        raise
    return dict(drawer_state)

@app.get("/drawer-diagnostic",response_class=HTMLResponse)
def drawer_diagnostic_page():
    return """<!doctype html><html><meta name="viewport" content="width=device-width,initial-scale=1"><title>Drawer diagnostic</title><body style="font:18px system-ui;max-width:420px;margin:40px auto;padding:20px"><h1>Physical drawer test</h1><p>Empty drawer only. No balance or YNAB changes.</p><input id="pin" type="password" inputmode="numeric" maxlength="4" autocomplete="off" placeholder="Enter PIN" style="font:inherit;padding:14px;width:90%"><button id="b" style="display:block;background:#16803d;color:white;border:0;border-radius:12px;padding:18px;width:100%;font:inherit;margin-top:16px">Open drawer</button><p id="s" role="status"></p><script>
const b=document.getElementById('b'),s=document.getElementById('s'),p=document.getElementById('pin'),client=crypto.randomUUID();
b.onclick=async()=>{b.disabled=true;try{const pin=p.value;p.value='';const r=await fetch('/api/drawer/diagnostic',{method:'POST',headers:{'Content-Type':'application/json','X-Home-Cash-Client':client},body:JSON.stringify({pin})});const j=await r.json();if(!r.ok)throw Error(j.detail);for(let i=0;i<2100;i++){const q=await fetch('/api/drawer/test',{cache:'no-store'}),v=await q.json();if(v.cycle_id!==j.cycle_id)throw Error('Cycle changed');s.textContent=({opening:'Opening...',open:'Drawer open — close it now',complete:'Drawer closed — test passed',error:v.error})[v.phase]||v.phase;if(['complete','error'].includes(v.phase))return;await new Promise(r=>setTimeout(r,300))}throw Error('Timed out')}catch(e){s.textContent=e.message}finally{b.disabled=false}};
</script></body></html>"""

drawer_grants={}
@app.post("/api/pin/drawer-grant")
def drawer_grant(request: Request, body: dict):
    if not SOFTWARE_TEST or os.environ.get("HOME_CASH_HARDWARE_TRANSACTIONS")!="1":
        raise HTTPException(403,"Hardware transactions disabled")
    check_pin(request,body)
    with owner_guard:
        claim_owner(request)
        now=time.monotonic()
        for k in list(drawer_grants):
            if drawer_grants[k][1]<now: drawer_grants.pop(k)
        key=secrets.token_urlsafe(32)
        drawer_grants[key]=(owner_id,now+20)
        return {"verified":True,"grant":key}

@app.post("/api/drawer/transaction")
def drawer_transaction(request: Request, body: dict):
    auth_origin(request)
    if not SOFTWARE_TEST or os.environ.get("HOME_CASH_HARDWARE_TRANSACTIONS")!="1":
        raise HTTPException(403,"Hardware transactions disabled")
    with owner_guard:
        claim_owner(request)
        grant=drawer_grants.pop(body.get("grant",""),None)
        if not grant or grant[0]!=owner_id or grant[1]<time.monotonic():
            raise HTTPException(403,"Fresh PIN authorization required")
        with closing(connect()) as c:
            row=c.execute("SELECT payload FROM demo_state WHERE id=1").fetchone()
            pending=json.loads(row["payload"]).get("pending") if row else None
        if not pending or pending.get("id")!=body.get("pending_id"):
            raise HTTPException(409,"Saved pending transaction required")
        if not drawer_lock.acquire(blocking=False):
            raise HTTPException(409,"Drawer busy")
    drawer_state.clear()
    drawer_state.update(phase="opening",cycle_id=uuid.uuid4().hex)
    try:
        hardware_worker.submit(hardware_cycle)
    except Exception:
        drawer_lock.release()
        raise
    return dict(drawer_state)

@app.post("/api/drawer/fun")
def fun_drawer(request: Request):
    auth_origin(request)
    if not SOFTWARE_TEST or os.environ.get("HOME_CASH_HARDWARE_TRANSACTIONS")!="1" or os.environ.get("HOME_CASH_FUN_DRAWER")!="1":
        raise HTTPException(403,"Fun drawer disabled")
    with owner_guard:
        claim_owner(request)
        with closing(connect()) as c:
            row=c.execute("SELECT payload FROM demo_state WHERE id=1").fetchone()
            if row and json.loads(row["payload"]).get("pending"):
                raise HTTPException(409,"Resolve pending transaction first")
        if not drawer_lock.acquire(blocking=False):
            raise HTTPException(409,"Drawer busy")
    drawer_state.clear()
    drawer_state.update(phase="opening",cycle_id=uuid.uuid4().hex)
    try:
        hardware_worker.submit(hardware_cycle)
    except Exception:
        drawer_lock.release()
        raise
    return dict(drawer_state)
