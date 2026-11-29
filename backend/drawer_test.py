"""Physical APG test only. No inventory or YNAB changes."""
import time
import hid

def main():
    d = hid.device()
    d.open(0x07c5, 0x0500)
    try:
        def status():
            d.send_feature_report([0, 0, 0])
            report = d.read(64, 500)
            return report[0] if report and report[0] in (1, 2) else None

        print("Checking initial drawer status...", flush=True)
        consecutive = 0
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            consecutive = consecutive + 1 if status() == 2 else 0
            if consecutive >= 3:
                break
            time.sleep(0.2)
        else:
            raise RuntimeError("Drawer not confirmed closed. Close it and retry.")
        input("Ensure drawer is unlocked and clear. Press Enter to open: ")
        d.send_feature_report([0, 1, 1])
        seen_open = False
        consecutive = 0
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            state = status()
            if state == 1:
                if not seen_open:
                    print("Drawer OPEN. Close it when ready.", flush=True)
                seen_open = True
                consecutive = 0
            elif state == 2 and seen_open:
                consecutive += 1
                if consecutive >= 3:
                    print("Drawer CLOSED. Test transaction complete (nothing saved).")
                    return
            else:
                consecutive = 0
            time.sleep(0.2)
        print("Timed out. No transaction saved.")
    finally:
        d.close()

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nTest cancelled. Nothing saved.")
