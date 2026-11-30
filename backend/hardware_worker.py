import json, sys, time
def emit(**data):
    print(json.dumps(data),flush=True)
def run():
    d=None
    try:
        import hid
        d=hid.device()
        d.open(0x07c5,0x0500)
        def status():
            d.send_feature_report([0,0,0])
            a=d.read(64,500)
            return a[0] if a and a[0] in (1,2) else None
        n=0
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            n=n+1 if status()==2 else 0
            if n>=3: break
            time.sleep(.2)
        else: raise RuntimeError("Drawer not confirmed closed")
        if sys.argv[1]=="verify":
            emit(phase="complete")
            return
        d.send_feature_report([0,1,1])
        seen=False
        missing=n=0
        deadline=time.monotonic()+600
        while time.monotonic()<deadline:
            s=status()
            missing=missing+1 if s is None else 0
            if missing>=5: raise RuntimeError("Drawer status unavailable")
            if s==1:
                if not seen: emit(phase="open")
                seen=True
                n=0
            elif s==2 and seen:
                n+=1
                if n>=3:
                    emit(phase="complete")
                    return
            else: n=0
            time.sleep(.2)
        raise RuntimeError("Drawer cycle timed out")
    except Exception as e:
        emit(phase="error",error=str(e))
    finally:
        if d is not None: d.close()
if __name__=="__main__":
    run()
