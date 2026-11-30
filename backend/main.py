import os, sqlite3, uuid
from contextlib import closing
from pathlib import Path
import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

app = FastAPI(title="Home Cash Backend")
DB = Path(os.environ.get("HOME_CASH_DB", str(Path(__file__).with_name("cash.sqlite3"))))
DENOMS = [10000,5000,2000,1000,500,100,25,10,5,1]

def connect():
    c = sqlite3.connect(DB, timeout=15)
    c.row_factory = sqlite3.Row
    return c

with closing(connect()) as c, c:
    c.execute("CREATE TABLE IF NOT EXISTS inventory (denom INTEGER PRIMARY KEY, quantity INTEGER NOT NULL CHECK(quantity>=0))")
    c.executemany("INSERT OR IGNORE INTO inventory VALUES (?,0)", [(d,) for d in DENOMS])
    c.execute("CREATE TABLE IF NOT EXISTS outbox (id TEXT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending')")

async def ynab(path):
    token = os.environ.get("YNAB_TOKEN")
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
async def accounts():
    budget = os.environ.get("YNAB_BUDGET_ID")
    if not budget:
        raise HTTPException(503,"Budget not configured")
    data = await ynab("budgets/"+budget+"/accounts")
    return [{"id":a["id"],"name":a["name"],"type":a["type"],"balance_milliunits":a["balance"]} for a in data["accounts"] if not a["closed"] and not a["deleted"]]

@app.get("/api/ynab/categories")
async def categories():
    budget = os.environ.get("YNAB_BUDGET_ID")
    if not budget:
        raise HTTPException(503,"Budget not configured")
    data = await ynab("budgets/"+budget+"/categories")
    return [{"name":g["name"],"categories":[{"id":a["id"],"name":a["name"]} for a in g["categories"] if not a["hidden"] and not a["deleted"]]} for g in data["category_groups"] if not g["hidden"] and not g["deleted"]]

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
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1","localhost"])
drawer_lock = threading.Lock()
drawer_state = {"phase":"idle"}
from concurrent.futures import ThreadPoolExecutor
hardware_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="drawer")
hardware_stop = threading.Event()

@app.on_event("shutdown")
def stop_hardware():
    hardware_stop.set()
    hardware_worker.shutdown(wait=True)


def hardware_cycle():
    d = None
    try:
        import hid
        d = hid.device()
        d.open(0x07c5,0x0500)
        def status():
            d.send_feature_report([0,0,0])
            a=d.read(64,500)
            return a[0] if a and a[0] in (1,2) else None
        n=0
        deadline=time.monotonic()+5
        while not hardware_stop.is_set() and time.monotonic()<deadline:
            n=n+1 if status()==2 else 0
            if n>=3: break
            time.sleep(.2)
        else: raise RuntimeError("Drawer not confirmed closed")
        d.send_feature_report([0,1,1])
        seen=False
        missing=0
        n=0
        deadline=time.monotonic()+600
        while not hardware_stop.is_set() and time.monotonic()<deadline:
            s=status()
            missing=missing+1 if s is None else 0
            if missing>=5: raise RuntimeError('Drawer status unavailable; check USB connection')
            if s==1:
                seen=True
                n=0
                drawer_state["phase"]="open"
            elif s==2 and seen:
                n+=1
                if n>=3:
                    drawer_state["phase"]="complete"
                    return
            else: n=0
            time.sleep(.2)
        raise RuntimeError("Drawer cycle timed out")
    except Exception as e:
        drawer_state.update(phase="error",error=str(e))
    finally:
        try:
            if d is not None: d.close()
        finally: drawer_lock.release()

from fastapi import Request
@app.post("/api/drawer/test")
def drawer_test(request: Request):
    if request.headers.get("origin") not in ("http://127.0.0.1:8000","http://localhost:8000") or request.headers.get("x-home-cash")!="test":
        raise HTTPException(403,"Local test page required")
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
    with closing(connect()) as c:
        row = c.execute("SELECT revision,payload FROM demo_state WHERE id=1").fetchone()
        return {"revision":row["revision"],"state":json.loads(row["payload"])} if row else {"revision":0,"state":None}

@app.put("/api/demo-state")
def put_demo_state(request: Request, body: dict):
    if request.headers.get("origin") not in ("http://127.0.0.1:8000","http://localhost:8000") or request.headers.get("x-home-cash")!="test":
        raise HTTPException(403,"Local test only")
    state=body.get("state")
    rev=body.get("revision")
    key=body.get("write_id")
    if not isinstance(state,dict) or type(rev) is not int or not isinstance(key,str) or len(key)>100:
        raise HTTPException(422,"Invalid state")
    counts=state.get("counts")
    if not isinstance(counts,list) or len(counts)!=10 or any(type(n) is not int or n<0 or n>100000000 for n in counts) or not isinstance(state.get("logs"),list) or not isinstance(state.get("settings"),dict):
        raise HTTPException(422,"Invalid inventory")
    with closing(connect()) as c, c:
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
def verify_closed():
    if not drawer_lock.acquire(blocking=False):
        return {"closed":False,"reason":"Drawer cycle still active. Close drawer and retry."}
    return hardware_worker.submit(verify_closed_worker).result()

def verify_closed_worker():
    d=None
    try:
        import hid
        d=hid.device()
        d.open(0x07c5,0x0500)
        n=0
        deadline=time.monotonic()+4
        while not hardware_stop.is_set() and time.monotonic()<deadline:
            d.send_feature_report([0,0,0])
            a=d.read(64,500)
            n=n+1 if a and a[0]==2 else 0
            if n>=3: return {"closed":True}
            time.sleep(.2)
        return {"closed":False,"reason":"Drawer closure not verified. Close drawer and retry."}
    except Exception:
        return {"closed":False,"reason":"Drawer unavailable. Check USB connection and retry."}
    finally:
        try:
            if d is not None: d.close()
        finally: drawer_lock.release()
