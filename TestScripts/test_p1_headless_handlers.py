#!/usr/bin/env python3
"""P1 live check: the headless TCI server (50002-50008) answers the normal-mode
commands MiniTCI now sends (sub AGC, TX DSP, TX filter, station blocks, band,
mode) with the documented frame formats.

Read-only: only GET/query commands are sent. Run it while Thetis is listening
(e.g. `Thetis.exe -tcionly -autostart`); with no server it prints SKIP and exits 0.

  python test_p1_headless_handlers.py
"""
import asyncio
import re
import sys

PORT = 50003
try:
    import websockets
except ImportError:
    print("SKIP: websockets module missing")
    sys.exit(0)

fails = []


def check(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))
    if not ok:
        fails.append(name)


async def run():
    try:
        ws = await websockets.connect(f"ws://127.0.0.1:{PORT}", max_size=None)
    except Exception as ex:
        print(f"SKIP: no TCI server on {PORT} ({type(ex).__name__})")
        return
    try:
        try:
            await asyncio.wait_for(ws.recv(), timeout=0.7)
        except Exception:
            pass
        await ws.send("start;")
        await asyncio.sleep(0.8)
        # drain the banner
        try:
            while True:
                await asyncio.wait_for(ws.recv(), timeout=0.3)
        except asyncio.TimeoutError:
            pass
        queries = ["band:0;", "modulation:0;", "sub_agc_mode:0;", "sub_agc_gain:0;",
                   "mic_gain:0;", "tx_comp:0;", "tx_dexp:0;", "vox:0;",
                   "tx_filter_band_ex;", "amp_state;", "mfj_state;"]
        for q in queries:
            await ws.send(q)
            await asyncio.sleep(0.18)
        frames = []
        deadline = asyncio.get_event_loop().time() + 2.0
        while asyncio.get_event_loop().time() < deadline:
            try:
                m = await asyncio.wait_for(ws.recv(), timeout=0.4)
                if isinstance(m, str):
                    frames.append(m)
            except asyncio.TimeoutError:
                break
        by_key = {}
        for m in frames:
            if ":" in m:
                k, v = m.split(":", 1)
                by_key.setdefault(k, v.rstrip(";"))
        check("band echo", re.fullmatch(r"0,[0-9]+[KkMm]", by_key.get("band", "")) is not None,
              by_key.get("band", "-"))
        check("modulation echo", by_key.get("modulation", "").startswith("0,"),
              by_key.get("modulation", "-"))
        check("sub_agc_mode echo", by_key.get("sub_agc_mode", "").startswith("0,"),
              by_key.get("sub_agc_mode", "-"))
        check("sub_agc_gain echo", re.fullmatch(r"0,-?\d+", by_key.get("sub_agc_gain", "")) is not None,
              by_key.get("sub_agc_gain", "-"))
        check("mic_gain echo", re.fullmatch(r"0,-?\d+,(true|false)", by_key.get("mic_gain", "")) is not None,
              by_key.get("mic_gain", "-"))
        check("tx_comp echo", re.fullmatch(r"0,-?\d+,(true|false)", by_key.get("tx_comp", "")) is not None,
              by_key.get("tx_comp", "-"))
        check("tx_dexp echo", re.fullmatch(r"0,-?\d+,(true|false)", by_key.get("tx_dexp", "")) is not None,
              by_key.get("tx_dexp", "-"))
        check("vox echo", re.fullmatch(r"0,-?\d+,(true|false)", by_key.get("vox", "")) is not None,
              by_key.get("vox", "-"))
        check("tx_filter_band_ex echo", re.fullmatch(r"\d+,\d+", by_key.get("tx_filter_band_ex", "")) is not None,
              by_key.get("tx_filter_band_ex", "-"))
        check("amp_state echo", len(by_key.get("amp_state", "").split(",")) == 9,
              by_key.get("amp_state", "-"))
        check("mfj_state echo", len(by_key.get("mfj_state", "").split(",")) == 6,
              by_key.get("mfj_state", "-"))
    finally:
        await ws.close()


def main():
    asyncio.run(run())
    if fails:
        print("FAILED:", fails)
        sys.exit(1)
    print("P1 headless handler checks passed")


if __name__ == "__main__":
    main()
