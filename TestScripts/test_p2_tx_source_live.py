#!/usr/bin/env python3
"""P2 live check: tx_source and tx_frequency GET frames on 50001 and a headless port.

Read-only: only asks for the current TX source / TX frequency. Run while Thetis
is listening (`Thetis.exe -tcionly -autostart`); with no server it prints SKIP
and exits 0.

  python test_p2_tx_source_live.py
"""
import asyncio
import re
import sys

try:
    import websockets
except ImportError:
    print("SKIP: websockets module missing")
    sys.exit(0)

PORTS = (50001, 50003)
fails = []


def check(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))
    if not ok:
        fails.append(name)


async def probe(port):
    try:
        ws = await websockets.connect(f"ws://127.0.0.1:{port}", max_size=None)
    except Exception as ex:
        print(f"SKIP: no TCI server on {port} ({type(ex).__name__})")
        return
    try:
        try:
            await asyncio.wait_for(ws.recv(), timeout=0.7)
        except Exception:
            pass
        await ws.send("start;")
        await asyncio.sleep(0.8)
        try:
            while True:
                await asyncio.wait_for(ws.recv(), timeout=0.3)
        except asyncio.TimeoutError:
            pass
        await ws.send("tx_source;")
        await ws.send("tx_frequency;")
        await asyncio.sleep(0.8)
        frames = []
        deadline = asyncio.get_event_loop().time() + 1.5
        while asyncio.get_event_loop().time() < deadline:
            try:
                m = await asyncio.wait_for(ws.recv(), timeout=0.35)
                if isinstance(m, str):
                    frames.append(m)
            except asyncio.TimeoutError:
                break
        tss = [m for m in frames if m.startswith("tx_source:")]
        tfs = [m for m in frames if m.startswith("tx_frequency:")]
        tfx = [m for m in frames if m.startswith("tx_frequency_ex:")]
        check(f"{port}: tx_source echo", bool(tss) and re.fullmatch(r"tx_source:[01],[01];", tss[-1]) is not None,
              tss[-1] if tss else "-")
        check(f"{port}: tx_frequency echo", bool(tfs) and re.fullmatch(r"tx_frequency:\d+;", tfs[-1]) is not None,
              tfs[-1] if tfs else "-")
        check(f"{port}: tx_frequency_ex echo",
              bool(tfx) and re.fullmatch(r"tx_frequency_ex:\d+,b?[0-9a-z]+m?,(true|false),(true|false);", tfx[-1]) is not None,
              tfx[-1] if tfx else "-")
    finally:
        await ws.close()


def main():
    asyncio.run(probe(PORTS[0]))
    asyncio.run(probe(PORTS[1]))
    if fails:
        print("FAILED:", fails)
        sys.exit(1)
    print("P2 TX-source live checks passed")


if __name__ == "__main__":
    main()
