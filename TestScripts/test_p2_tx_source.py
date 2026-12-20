#!/usr/bin/env python3
"""P2 regression test: MiniTCI TX VFO selector + TX frequency / TX window.

Covers the client half of the P2 TX-source work:
  * the TX VFO combo (50001: four normal-view TX ticks; headless: main/sub only),
  * tx_source commands and echo (family/sub), split state sync,
  * tx_frequency / tx_frequency_ex adoption, TX readout and cross-band marker,
  * the panadapter TX window using the real TX frequency and the TX-side mode's
    filter defaults, and the connect queries.

  python test_p2_tx_source.py
"""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import MiniTCI as M

TMP = os.path.join(tempfile.gettempdir(), "minitci_p2_test.json")
M.MiniTCI.SETTINGS_PATH = TMP
try:
    os.remove(TMP)
except OSError:
    pass

fails = []


def check(name, got, want):
    ok = got == want
    print(f"{'PASS' if ok else 'FAIL'}  {name}: got {got!r} want {want!r}")
    if not ok:
        fails.append(name)


def pump(app, secs=0.45):
    t0 = time.time()
    while time.time() - t0 < secs:
        app.update()
        time.sleep(0.01)


def main():
    app = M.MiniTCI()
    try:
        app.withdraw()
        app._loading = True
        sent = []
        app.send = lambda c: sent.append(c)
        app.connected = True
        app._is_full_tci = True
        app._trx_idx = 0
        app._connected_port = 50001
        app.freq_hz = 14_074_000
        app.sub_hz = 14_076_000
        app.pan.center_hz = 14_074_000.0
        app.pan.vfo_hz = 14_074_000.0

        # ---------- H2: RX tags in the MiniTCI tuning windows ----------
        app.pan.sub_hz = 14_076_000.0
        app.pan.sub_filt = (150, 2800)
        app.connected = True
        app._connected_port = 50001
        app._trx_idx = 0
        app.sub_enabled = False
        app._refresh_rx_headings()
        check("RX badge on main RX row when connected", app.rx_tag_lbl.cget("text"), "RX")
        check("SubRX badge hidden when SUB off", app.sub_rx_tag_lbl.cget("text"), "")
        app.sub_enabled = True
        app._sub_refresh_ui()
        check("SubRX badge shown when SUB on", app.sub_rx_tag_lbl.cget("text"), "RX")
        check("RX passband tags: main + sub when SUB on",
              [t[2] for t in app._rx_window_tags()], ["RX", "RX"])
        app.sub_enabled = False
        app._sub_refresh_ui()
        check("RX passband tags: main only when SUB off",
              [t[2] for t in app._rx_window_tags()], ["RX"])
        check("TX is not labelled in MiniTCI", hasattr(app, "tx_tag_lbl"), False)

        # ---------- UI ----------
        check("TX VFO combo exists", hasattr(app, "tx_source_box"), True)
        check("TX frequency readout exists", hasattr(app, "tx_freq_lbl"), True)
        app._update_tx_source_choices()
        check("50001 offers four TX ticks",
              tuple(app.tx_source_box.cget("values")),
              ("VFO A", "SubVFO A", "VFO B", "SubVFO B"))
        check("TX VFO combo defaults to VFO A", app.tx_source_var.get(), "VFO A")

        # ---------- select each tick on 50001 ----------
        for idx, want in ((1, "tx_source:0,1;"), (2, "tx_source:1,0;"), (3, "tx_source:1,1;"), (0, "tx_source:0,0;")):
            app.tx_source_box.current(idx)
            sent.clear()
            app._tx_source_selected()
            check(f"tick {app.tx_source_box.get()} sends", sent[0], want)
            pump(app, 0.25)
            check("tick change queries tx state", ("tx_source;" in sent and "tx_frequency;" in sent), True)

        # ---------- echo: SubVFO B ----------
        app._handle({"tx_source": "1,1"})
        check("sub-VFO B echo selects the combo", app.tx_source_var.get(), "SubVFO B")
        check("sub-VFO B echo state", (app.tx_source_family, app.tx_source_sub), (1, True))
        check("tx_source echo does not drive SPLIT", app.split, False)
        app._handle({"split_enable": "0,true"})
        check("split_enable:0,true lights SPLIT", app.split, True)
        app._handle({"split_enable": "1,false"})
        check("split_enable for RX2 ignored on TRX0", app.split, True)
        check("sub TX with split_enable lit", app.split, True)
        app._handle({"tx_frequency_ex": "7055000,b40m,true,true"})
        check("tx_frequency_ex sets readout", app.tx_freq_lbl.cget("text"), "TX 7.055000")
        check("tx_frequency_ex sets band", app.tx_band, "40m")
        app.freq_hz = 14_074_000      # RX is on 20m, TX on 40m -> cross-band
        app._update_tx_freq_label()
        check("cross-band marker shown", app.tx_xb_lbl.cget("text"), "\u2260")
        app.freq_hz = 7_070_000
        app._update_tx_freq_label()
        check("no cross-band marker on same band", app.tx_xb_lbl.cget("text"), "")
        # TX window at the echoed TX frequency
        tw = app._tx_window()
        check("TX window centred on echoed TX frequency", tw[0], 7_055_000)
        # TX on sub uses the sub mode's TX filter edges
        app.mode = "USB"; app.sub_mode = "LSB"
        edges_sub = app._tx_filter_edges()
        app.sub_mode = "USB"
        edges_main = app._tx_filter_edges()
        check("TX edges follow sub mode when TX on sub", edges_sub[0] == edges_main[0], False)

        # ---------- tx_source echo back to VFO A and tx_frequency base frame ----------
        app._handle({"split_enable": "0,false"})
        app._handle({"tx_source": "0,0", "tx_frequency": "7074000"})
        check("VFO A echo", (app.tx_source_var.get(), app.tx_source_sub, app.split), ("VFO A", False, False))
        check("tx_frequency sets readout", app.tx_freq_lbl.cget("text"), "TX 7.074000")
        app._update_tx_freq_label()
        check("local band derived when no ex band", app._band_for_freq(app.tx_freq_hz), "40m")

        # ---------- headless: main/sub only ----------
        app._is_full_tci = False
        app._trx_idx = 0
        app._trx_idx = 0
        app._update_tx_source_choices()
        check("headless offers main/sub only",
              tuple(app.tx_source_box.cget("values")), ("This RX (main)", "This RX (sub)"))
        app.tx_source_box.current(1)
        sent.clear()
        app._tx_source_selected()
        check("headless sub TX sends tx_source:0,1", sent[0], "tx_source:0,1;")
        app._handle({"tx_source": "0,1", "tx_frequency_ex": "7076000,b40m,false,true"})
        check("headless echo selects sub choice", app.tx_source_var.get(), "This RX (sub)")
        check("headless sub echo state", (app.tx_source_family, app.tx_source_sub), (0, True))
        check("headless TX readout", app.tx_freq_lbl.cget("text"), "TX 7.076000")
        # sub TX window follows sub_hz when only local knowledge exists
        app.sub_hz = 7_076_000
        app.tx_freq_hz = None
        app._update_tx_freq_local()
        check("local TX derive on sub", app.tx_freq_hz, 7_076_000)
        tw = app._tx_window()
        check("TX window derives from sub_hz", tw[0], 7_076_000)

        # ---------- SUB state sync is channel-addressed (RX1 vs RX2 frame) ----------
        app._is_full_tci = True
        app._trx_idx = 0
        app.sub_enabled = False
        app._handle({"rx_channel_enable": "0,1,true"})
        check("RX1 sub on echo", app.sub_enabled, True)
        app._handle({"rx_channel_enable": "1,1,false"})
        check("RX2 sub echo ignored on TRX0", app.sub_enabled, True)
        app._handle({"rx_channel_enable": "0,1,false"})
        check("RX1 sub off echo", app.sub_enabled, False)
        sent.clear()
        app._poll_console_state()
        check("TRX0 sync polls RX1 sub", "rx_channel_enable:0,1;" in sent, True)
        check("TRX0 sync polls split", "split_enable:0;" in sent, True)
        check("TRX0 sync polls tx source/frequency", ("tx_source;" in sent and "tx_frequency;" in sent), True)
        app._trx_idx = 1
        sent.clear()
        app._poll_console_state()
        check("TRX1 sync polls RX2 sub", "rx_channel_enable:1,1;" in sent, True)
        check("TRX1 sync polls split", "split_enable:1;" in sent, True)
        app.sub_enabled = False
        app.split = False
        app._handle({"rx_channel_enable": "0,1,true"})
        check("RX1 sub echo ignored on TRX1", app.sub_enabled, False)
        app._handle({"rx_channel_enable": "1,1,true"})
        check("RX2 sub on echo on TRX1", app.sub_enabled, True)
        app._handle({"split_enable": "0,true"})
        check("RX1 split echo ignored on TRX1", app.split, False)
        app._handle({"split_enable": "1,true"})
        check("RX2 split echo on TRX1", app.split, True)
        app.sub_enabled = False
        app.split = False
        app._trx_idx = 0

        # ---------- SPLIT on SubVFOA (RX2 off): server echo beats the legacy vfoasub GET ----------
        app._is_full_tci = True
        app._trx_idx = 0
        app.freq_hz = 7_169_163
        app.sub_hz = 7_148_453          # vfoasub:0 returns VFOBFreq while RX2 is off
        app._handle({"tx_frequency_ex": "7128335,b40m,false,false"})
        app._handle({"tx_source": "0,1"})
        app._handle({"split_enable": "0,true"})
        for _ in range(4):
            app._update_tx_freq_local()
        check("SPLIT SubVFOA TX window uses server echo, not vfoasub", app.tx_freq_hz, 7_128_335)
        check("SPLIT SubVFOA window stable", app._tx_window()[0], 7_128_335)
        check("SPLIT state comes from split_enable", app.split, True)
        app._handle({"split_enable": "0,false"})
        check("SPLIT off from split_enable", app.split, False)

        # ---------- 50001 cross-receiver TX ticks: TRX0 with RX2 SubVFOB ----------
        app._is_full_tci = True
        app._trx_idx = 0
        app.freq_hz = 7_155_022
        app.sub_hz = 7_128_111
        app._handle({"tx_frequency_ex": "7179522,b40m,true,false"})
        app._handle({"tx_source": "1,1"})
        for _ in range(3):
            app._update_tx_freq_local()
        check("TRX0 SubVFOB keeps server TX freq (no jump to RX1 sub)", app.tx_freq_hz, 7_179_522)
        check("TRX0 SubVFOB window uses server TX freq", app._tx_window()[0], 7_179_522)
        app._handle({"tx_frequency_ex": "7148453,b40m,true,true"})
        app._handle({"tx_source": "1,0"})
        app._update_tx_freq_local()
        check("TRX0 VFO B uses server echo, not RX1 VFO A", app.tx_freq_hz, 7_148_453)
        app._handle({"tx_frequency_ex": "7128111,b40m,true,false"})
        app._handle({"tx_source": "0,1"})
        app._update_tx_freq_local()
        check("TRX0 SubVFOA derives local RX1 sub", app.tx_freq_hz, 7_128_111)
        # TRX1: family 1 belongs to this receiver, so local VFO B / sub are right
        app._trx_idx = 1
        app.freq_hz = 7_148_453
        app.sub_hz = 7_179_522
        app._handle({"tx_frequency_ex": "7179522,b40m,true,true"})
        app._handle({"tx_source": "1,1"})
        app._update_tx_freq_local()
        check("TRX1 SubVFOB derives local RX2 sub", app.tx_freq_hz, 7_179_522)
        app._trx_idx = 0
        app.freq_hz = 7_155_022
        app.sub_hz = 7_128_111

        # ---------- connect query burst ----------
        app._is_full_tci = True
        app.connected = True
        app._connected_port = 50001
        sent.clear()
        app._set_state("connected")
        check("50001 connect queries tx_source", "tx_source;" in sent, True)
        check("50001 connect queries tx_frequency", "tx_frequency;" in sent, True)
        app._is_full_tci = False
        app._connected_port = 50003
        sent.clear()
        app._set_state("connected")
        check("headless connect queries tx_source", "tx_source;" in sent, True)
        check("headless connect queries tx_frequency", "tx_frequency;" in sent, True)
    finally:
        try:
            app.destroy()
        except Exception:
            pass

    if fails:
        print("FAILED:", len(fails), "->", fails)
        sys.exit(1)
    print("all P2 TX-source checks passed")


if __name__ == "__main__":
    main()
