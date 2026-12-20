#!/usr/bin/env python3
"""P1 regression (live): headless sub-receiver audio level and per-channel S meters.

Run against a spare headless port while Thetis is running (default 50008 = RX8).
It temporarily tunes that port to 7.184153 LSB (a known signal on the station's
40 m antenna), enables the sub channel and checks:
  * the fresh sub AGC gain is 90 dB (the 2026-12-20 fix: the old 20 dB state
    overwrote the 90 dB enable top, so the sub audio was effectively silent);
  * sub-only audio at balance 1.0 is not silent;
  * the server sends per-channel WDSP meters for BOTH channels
    (rx_channel_sensors:0,1 and rx_channel_sensors_ex:0,1), not just the old
    audio-RMS frame on channel 0 that left the sub S meter flat.
The original main and sub state is restored in a finally block.

  python test_p1_headless_sub.py [port]
"""
import asyncio
import re
import struct
import sys
import time

try:
    import numpy as np
    import websockets
except ImportError as e:
    print(f"SKIP: missing module ({e})")
    sys.exit(0)

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 50008
fails = []


def check(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))
    if not ok:
        fails.append(name)


async def main():
    try:
        ws = await websockets.connect(f"ws://127.0.0.1:{PORT}", max_size=None)
    except Exception as ex:
        print(f"SKIP: no TCI server on {PORT} ({type(ex).__name__})")
        return
    banner = []
    try:
        while True:
            banner.append(await asyncio.wait_for(ws.recv(), timeout=0.5))
    except asyncio.TimeoutError:
        pass
    bw = [m for m in banner if isinstance(m, str)]

    def bget(prefix):
        for m in bw:
            if m.startswith(prefix):
                return m.rstrip(";")
        return None

    orig_vfo = bget("vfo:0,0,")
    orig_mod = bget("modulation:0,")
    orig_filt = bget("rx_filter_band:0,")
    orig_sub = bget("subrx_state:")
    print(f"port {PORT}: original {orig_vfo} / {orig_mod} / {orig_filt} / {orig_sub}")
    orig_sub_on = False
    orig_sub_freq = None
    orig_sub_mode = None
    orig_sub_filt = None
    if orig_sub:
        p = orig_sub.split(",")
        if len(p) >= 7:
            orig_sub_on = p[1].lower() == "true"
            orig_sub_freq = int(p[2])
            orig_sub_mode = p[3]
            orig_sub_filt = (int(p[4]), int(p[5]))

    async def send(cmd, wait=0.22):
        await ws.send(cmd)
        await asyncio.sleep(wait)

    async def drain(secs=0.4):
        out = []
        t0 = time.time()
        while time.time() - t0 < secs:
            try:
                m = await asyncio.wait_for(ws.recv(), timeout=0.08)
            except asyncio.TimeoutError:
                continue
            if isinstance(m, str):
                out.append(m)
        return out

    try:
        await send("start;", 0.5)
        await drain(0.3)
        # known signal, same settings as the user's RX5
        for c in ("vfo:0,0,7184153;", "modulation:0,LSB;", "rx_filter_band:0,-3000,-100;",
                  "agc_mode:0,normal;", "agc_gain:0,107;",
                  "subrx:0,true;", "vfo:1,0,7184153;", "sub_mode:0,LSB;",
                  "sub_filter:0,-3000,-100;", "sub_agc_mode:0,normal;"):
            await send(c)
        await drain(0.4)
        await send("sub_agc_gain:0;", 0.35)
        echo = await drain(0.5)
        gain_frames = [x for x in echo if x.startswith("sub_agc_gain:")]
        m = re.match(r"sub_agc_gain:0,(-?\d+);", gain_frames[-1]) if gain_frames else None
        check("fresh sub AGC gain defaults to 90", bool(m) and int(m.group(1)) == 90,
              gain_frames[-1] if gain_frames else "-")

        await send("audio_start:0;")
        await send("rx_sensors_enable:true,250;")
        await send("sub_balance:0,1.00;", 0.4)
        await send("subrx_state:0;", 0.3)
        t0 = time.time()
        rms = []
        texts = []
        while time.time() - t0 < 2.6:
            await ws.send("ping;")
            end = time.time() + 0.22
            while time.time() < end:
                try:
                    frame = await asyncio.wait_for(ws.recv(), timeout=max(0.02, end - time.time()))
                except asyncio.TimeoutError:
                    break
                if isinstance(frame, str):
                    texts.append(frame)
                elif len(frame) >= 64 and struct.unpack("<I", frame[24:28])[0] == 1:
                    length = struct.unpack("<i", frame[20:24])[0]
                    d = np.frombuffer(frame[64:], dtype="<f4")
                    k = min(length, len(d))
                    k -= k % 2
                    a = d[:k].reshape(-1, 2)
                    rms.append(float(np.sqrt(np.mean(a[:, 0].astype(np.float64) ** 2))))
        avg = float(np.mean(rms)) if rms else 0.0
        check("sub-only audio is present at AGC top 90", len(rms) > 10 and avg > 0.01,
              f"frames={len(rms)} rms_avg={avg:.4f}")
        ch1 = [t for t in texts if t.startswith("rx_channel_sensors:0,1,")]
        ch0 = [t for t in texts if t.startswith("rx_channel_sensors:0,0,")]
        ex1 = [t for t in texts if t.startswith("rx_channel_sensors_ex:0,1,")]
        check("main channel meter frames", bool(ch0), ch0[-1] if ch0 else "-")
        check("sub channel meter frames", bool(ch1), ch1[-1] if ch1 else "-")
        check("sub channel meter is a real reading",
              bool(ch1) and float(ch1[-1].split(";")[0].split(",")[2]) > -200.0,
              ch1[-1] if ch1 else "-")
        check("sub channel _ex meter frames", bool(ex1), ex1[-1] if ex1 else "-")
        check("subrx_state reports enabled + balance 1.00",
              any(x.startswith("subrx_state:0,true,") and ",1.00," in x for x in texts), "")
    finally:
        try:
            await send("audio_stop:0;")
            await send("rx_sensors_enable:false;")
            if orig_vfo:
                await send(orig_vfo + ";")
            if orig_mod:
                await send(orig_mod + ";")
            if orig_filt:
                await send(orig_filt + ";")
            if orig_sub_on:
                await send("subrx:0,true;")
                await send(f"vfo:1,0,{orig_sub_freq};")
                if orig_sub_mode:
                    await send(f"sub_mode:0,{orig_sub_mode};")
                if orig_sub_filt:
                    await send(f"sub_filter:0,{orig_sub_filt[0]},{orig_sub_filt[1]};")
                await send("sub_agc_mode:0,normal;")
                await send("sub_agc_gain:0,90;")
                await send("sub_balance:0,0.50;")
            else:
                await send("subrx:0,false;")
                await send("sub_balance:0,0.50;")
                await send("sub_agc_gain:0,90;")
            await asyncio.sleep(0.4)
        finally:
            await ws.close()


def run():
    asyncio.run(main())
    if fails:
        print("FAILED:", fails)
        sys.exit(1)
    print("P1 headless sub audio + meter checks passed")


if __name__ == "__main__":
    run()
