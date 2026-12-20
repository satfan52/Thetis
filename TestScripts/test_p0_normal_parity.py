#!/usr/bin/env python3
"""P0 normal-window parity regression test for MiniTCI.

Covers the client-side additions:
  * UI rows exist in the owning sections and capability gating disables
    50001-only controls on headless ports;
  * every new control sends the exact TCI command and adopts the server echo;
  * headless fallbacks (NR1-only, no TX DSP/station/sub-AGC);
  * display additions (band edges, optional horizontal click-tune line);
  * connect queries for the new state;
  * RX2 band selection uses the server band stack on 50001.

  python test_p0_normal_parity.py
"""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import MiniTCI as M

TMP = os.path.join(tempfile.gettempdir(), "minitci_p0_test.json")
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


def is_disabled(w):
    try:
        return bool(w.instate(["disabled"]))
    except AttributeError:
        return str(w.cget("state")) == "disabled"


def pump(app, secs=0.6):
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
        app._connected_port = 50001

        # ---------- UI controls exist in the owning sections ----------
        def in_section(w, sec):
            while w is not None and w is not sec:
                w = w.master
            return w is sec

        for name in ("rx_af_scale", "mute_btn", "sql_chk", "sql_scale", "rit_chk",
                     "rit_entry", "xit_chk", "xit_entry", "preamp_box",
                     "step_att_chk", "step_att_entry", "apf_btn", "nf_btn",
                     "vfo_lock_btn", "vfo_sync_btn", "vfo_swap_btn",
                     "filt_preset_box", "tune_step_box", "sm_avg_lbl"):
            w = getattr(app, name, None)
            check(f"{name} exists in RX section", w is not None and in_section(w, app.sec_vfoa), True)
        for name in ("tx_filter_lo_entry", "tx_filter_hi_entry", "tx_filter_apply_btn",
                     "tx_profile_box", "mon_chk", "mon_scale", "tx_meter_lbl"):
            w = getattr(app, name, None)
            check(f"{name} exists in TX section", w is not None and in_section(w, app.sec_tx), True)
        check("band edges labelled in DISPLAY",
              in_section(app.ct_mode_lbl, app.sec_display), True)
        check("IQ rate combo in DISPLAY", in_section(app.iq_rate_box, app.sec_display), True)
        check("scenes row present in LOG", len(app.scene_btns) == 4 and in_section(app.scene_btns[0], app.sec_log), True)

        # ---------- capability gating ----------
        app._is_full_tci = True
        app._apply_capabilities()
        check("full: SQL enabled", is_disabled(app.sql_chk), False)
        check("full: TX DSP enabled", is_disabled(app.txdsp["mic"]["scale"]), False)
        check("full: station block enabled", is_disabled(app.amp_mode_btn), False)
        app._is_full_tci = False
        app._apply_capabilities()
        for name in ("sql_chk", "rit_chk", "preamp_box", "step_att_chk", "apf_btn",
                     "vfo_lock_btn", "tx_profile_box", "mon_chk"):
            w = getattr(app, name)
            check(f"headless: {name} disabled", is_disabled(w), True)
        for name in ("rx_af_scale", "mute_btn", "filt_preset_box", "tune_step_box",
                     "sub_agc_box", "sub_agc_gain_scale", "dexp_btn", "amp_mode_btn",
                     "mfj_relay_btn", "tx_filter_lo_entry"):
            w = getattr(app, name)
            check(f"headless: {name} stays enabled", is_disabled(w), False)
        check("headless: TX DSP enabled after P1",
              is_disabled(app.txdsp["mic"]["scale"]), False)

        # headless guard: these calls must send nothing (still 50001-only features)
        sent.clear()
        app.sql_var.set(True); app._sql_toggled()
        app._apf_toggle()
        app._vfo_swap()
        check("headless guards send nothing", sent, [])
        check("headless: SQL local state still toggles", app.sql_on, True)
        app.sql_var.set(False); app.sql_on = False
        app._apf_toggle()
        app._is_full_tci = True
        app._apply_capabilities()

        # ---------- RX AF / mute ----------
        sent.clear()
        app.rx_af_var.set(-20.0); app._rx_af_changed(-20.0)
        check("RX AF sends rx_volume", sent, ["rx_volume:0,0,-20.0;"])
        check("RX AF label", app.rx_af_lbl.cget("text"), "-20 dB")
        app._handle({"rx_volume": "0,0,-12.50"})
        check("rx_volume echo sets slider", round(app.rx_af_var.get(), 1), -12.5)
        sent.clear()
        app._mute_toggle()
        check("Mute on sends mute:true", sent, ["mute:true;"])
        check("Mute button shows MUTED", app.mute_btn.cget("text"), "MUTED")
        app._handle({"mute": "false"})
        check("mute echo clears button", app.mute_btn.cget("text"), "MUTE")
        check("mute echo state", app.mute_on, False)

        # ---------- squelch ----------
        sent.clear()
        app.sql_var.set(True); app._sql_toggled()
        app.sql_level_var.set(-90.0); app._sql_level_changed(-90.0)
        check("SQL on + level", sent, ["sql_enable:0,true;", "sql_level:0,-90;"])
        check("SQL label", app.sql_lbl.cget("text"), "-90")
        app._handle({"sql_enable": "0,false", "sql_level": "0,-110"})
        check("SQL echo", (app.sql_on, int(app.sql_level_var.get()), app.sql_lbl.cget("text")),
              (False, -110, "-110"))

        # ---------- RIT / XIT ----------
        sent.clear()
        app.rit_var.set(True); app._rit_toggled()
        app.rit_entry.delete(0, "end"); app.rit_entry.insert(0, "150")
        app._rit_offset_applied()
        app.xit_var.set(True); app._xit_toggled()
        app.xit_entry.delete(0, "end"); app.xit_entry.insert(0, "-75")
        app._xit_offset_applied()
        check("RIT/XIT commands", sent,
              ["rit_enable:0,true;", "rit_offset:0,150;", "xit_enable:0,true;", "xit_offset:0,-75;"])
        app._handle({"rit_enable": "0,false", "rit_offset": "0,-200",
                     "xit_enable": "0,false", "xit_offset": "0,25"})
        check("RIT/XIT echoes", (app.rit_on, app.rit_hz, app.rit_entry.get(),
                                app.xit_on, app.xit_hz, app.xit_entry.get()),
              (False, -200, "-200", False, 25, "25"))

        # ---------- preamp / step atten / APF / NF ----------
        sent.clear()
        app.preamp_var.set("-20")
        check("Preamp/ATT sends signed value", sent, ["rx_preamp_att_ex:0,-20;"])
        app._handle({"rx_preamp_att_ex": "0,-30"})
        check("Preamp echo adopts value", app.preamp_var.get(), "-30")
        sent.clear()
        app.step_att_var.set(True); app._step_att_toggled()
        app.step_att_entry.delete(0, "end"); app.step_att_entry.insert(0, "12")
        app._step_att_applied()
        check("Step ATT commands", sent, ["rx_step_att_enabled_ex:0,true;", "rx_step_att_ex:0,12;"])
        app._handle({"rx_step_att_ex": "0,7", "rx_step_att_enabled_ex": "0,false"})
        check("Step ATT echoes", (app.rx_step_att, app.step_att_entry.get(), app.rx_step_att_on),
              (7, "7", False))
        sent.clear()
        app._apf_toggle(); app._nf_toggle()
        check("APF/NF toggles", sent, ["rx_apf_enable:0,true;", "rx_nf_enable:0,true;"])
        app._handle({"rx_apf_enable": "0,false", "rx_nf_enable": "0,false"})
        check("APF/NF echo state", (app.rx_apf_on, app.rx_nf_on), (False, False))

        # ---------- VFO lock / sync / swap ----------
        sent.clear()
        app._vfo_lock_toggle()
        app._vfo_sync_toggle()
        check("VFO lock/sync commands", sent, ["vfo_lock:0,0,true;", "vfo_sync_ex:true;"])
        app._handle({"vfo_lock": "0,0,false", "vfo_sync_ex": "false"})
        check("VFO lock/sync echo", (app.vfo_lock_on, app.vfo_sync_on), (False, False))
        sent.clear()
        app._vfo_swap()
        pump(app, 0.7)
        for want in ("vfo_swap_ex;", "vfo:0,0;", "modulation:0;", "rx_filter_band:0;",
                     "vfoasub:0;", "tx_filter_band_ex;"):
            check(f"VFO swap queries {want}", want in sent, True)

        # ---------- TX filter ----------
        sent.clear()
        app.tx_filter_lo_entry.delete(0, "end"); app.tx_filter_lo_entry.insert(0, "200")
        app.tx_filter_hi_entry.delete(0, "end"); app.tx_filter_hi_entry.insert(0, "3100")
        app._tx_filter_applied()
        check("TX filter apply sends", sent, ["tx_filter_band_ex:200,3100;"])
        app._handle({"tx_filter_band_ex": "100,2900"})
        check("tx_filter echo updates entries",
              (app.tx_filter_lo_entry.get(), app.tx_filter_hi_entry.get(), app.tx_filter_raw),
              ("100", "2900", (100.0, 2900.0)))

        # ---------- TX profile / monitor ----------
        app._handle({"tx_profiles_ex": "Alpha,Bravo"})
        check("TX profiles parsed", tuple(app.tx_profile_box.cget("values")), ("Alpha", "Bravo"))
        sent.clear()
        app.tx_profile_var.set("Bravo"); app._tx_profile_selected()
        check("TX profile selection sends", sent, ["tx_profile_ex:Bravo;"])
        app._handle({"tx_profile_ex": "Bravo"})
        check("tx_profile echo", app.tx_profile, "Bravo")
        sent.clear()
        app.mon_var.set(True); app._mon_toggle()
        app.mon_vol_var.set(-30.0); app._mon_volume_changed(-30.0)
        check("monitor commands", sent, ["mon_enable:true;", "mon_volume:-30.0;"])
        app._handle({"mon_enable": "false", "mon_volume": "-18.5"})
        check("monitor echoes", (app.mon_on, round(app.mon_vol_var.get(), 1), app.mon_lbl.cget("text")),
              (False, -18.5, "-18 dB"))

        # ---------- TX meter ----------
        app._handle({"tx_sensors": "0,-70.0,12.3,12.3,1.4"})
        txt = app.tx_meter_lbl.cget("text")
        check("TX meter shows power and SWR", ("12.3" in txt and "1.4" in txt and "SWR" in txt), True)

        # ---------- RX average S-meter ----------
        app._handle({"rx_channel_sensors_ex": "0,0,-72.5,-75.0,-70.0"})
        check("RX average shown", "S avg: -75.0" in app.sm_avg_lbl.cget("text"), True)

        # ---------- filter preset / tune step ----------
        app.mode_var.set("USB"); app.mode = "USB"
        sent.clear()
        app.filt_preset_var.set("3.8k")
        app._filter_preset_selected()
        check("filter preset sets edges", tuple(int(x) for x in app.pan.filt), (100, 3900))
        check("filter preset sends band", "rx_filter_band:0,100,3900;" in sent, True)
        check("filter preset labels", app.filt_preset_var.get(), "3.8k")
        app.tune_step_var.set("100"); app._tune_step_selected()
        check("tune step adopted", app.tune_step_hz, 100)

        # ---------- IQ rate (headless only), peak bin, scenes ----------
        app._is_full_tci = False
        app._apply_capabilities()
        check("IQ rate disabled on 50001", app.iq_rate_box.instate(["disabled"]), True) if False else None
        app._is_full_tci = True
        app._apply_capabilities()
        check("IQ rate disabled on 50001", app.iq_rate_box.instate(["disabled"]), True)
        app._is_full_tci = False
        app._apply_capabilities()
        check("IQ rate enabled on headless", app.iq_rate_box.instate(["!disabled"]), True)
        sent.clear()
        app.iq_rate_var.set("192000"); app._iq_rate_selected()
        check("IQ rate sends iq_samplerate", sent, ["iq_samplerate:192000;"])
        app._handle({"iq_samplerate": "96000"})
        check("IQ rate echo updates combo", app.iq_rate_var.get(), "96000")
        app._handle({"rx_channel_sensors_ex": "0,0,-72.5,-75.0,-70.0"})
        check("RX average+peak shown", "pk: -70.0" in app.sm_avg_lbl.cget("text"), True)
        app._scenes = {}
        app.freq_hz = 14_074_000; app._fmt_freq()
        app._scene_store()
        check("scene stored in button", app.scene_btns[0].cget("text") != "Scene 1", True)
        app.freq_hz = 7_100_000; app._fmt_freq()
        app._scene_recall(0)
        check("scene recall restores frequency", app.freq_hz, 14_074_000)
        app._is_full_tci = True
        app._apply_capabilities()

        # ---------- headless and full NR both cycle NR1..NR4 via _ex (P1) ----------
        app._is_full_tci = False
        app.connected = True
        app.rx_noise["nr"] = False; app.rx_nr_mode = 0
        sent.clear()
        app._noise_toggle("rx", "nr")
        check("headless NR uses rx_nr_enable_ex", sent, ["rx_nr_enable_ex:0,true,1;"])
        check("headless NR mode = 1", app.rx_nr_mode, 1)
        sent.clear()
        app._noise_toggle("rx", "nr")
        check("headless NR next mode = 2", sent, ["rx_nr_enable_ex:0,true,2;"])
        app.rx_nr_mode = 4; app.rx_noise["nr"] = True
        sent.clear()
        app._noise_toggle("rx", "nr")
        check("headless NR off after NR4", sent, ["rx_nr_enable:0,false;"])
        app._is_full_tci = True
        app.rx_noise["nr"] = False; app.rx_nr_mode = 0
        sent.clear()
        app._noise_toggle("rx", "nr")
        check("full NR cycles with _ex", sent, ["rx_nr_enable_ex:0,true,1;"])

        # ---------- band: RX2 server band stack, RX1 local, echo uppercase ----------
        app._is_full_tci = True
        app._trx_idx = 0
        app._loading = False
        sent.clear()
        app.band_var.set("20m")
        check("RX1 band change stays local (no band set)", any(s.startswith("band:") for s in sent), False)
        orig_rx_index = app._rx_index
        orig_vfo_addr = app._vfo_addr
        app._trx_idx = 1
        app._rx_index = lambda: 1
        app._vfo_addr = lambda: "0,1"
        sent.clear()
        app.band_var.set("10m")
        check("RX2 band set uses server band command", sent, ["band:1,10m;"])
        app._handle({"band": "1,40M"})
        check("band echo (uppercase) adopts selector", app.band_var.get(), "40m")
        app._trx_idx = 0
        app._rx_index = orig_rx_index
        app._vfo_addr = orig_vfo_addr

        # ---------- headless band change uses the new headless band command ----------
        app._is_full_tci = False
        app.connected = True
        app._trx_idx = 0
        app.band_var.set("40m")
        sent.clear()
        app.band_var.set("20m")
        check("headless band set uses band:0", sent, ["band:0,20m;"])
        app._handle({"band": "0,10M"})
        check("headless band echo adopts selector", app.band_var.get(), "10m")
        app._is_full_tci = True

        # ---------- display: band edges + optional horizontal click-tune ----------
        app.pan.center_hz = 14_100_000.0
        app.pan.span = 200_000.0
        app.pan.vfo_hz = 14_100_000.0
        app.pan.delete("all")
        app.pan._draw_overlays()
        check("band edge items drawn", len(app.pan.find_withtag("bandedge")) > 0, True)
        app.ct_hline_var.set(False); app._ct_hline_toggled()
        app.pan.set_ct_cursor(1, 500, 100)
        check("click-tune vertical only by default", len(app.pan.find_withtag("ct_cross")), 1)
        app.ct_hline_var.set(True); app._ct_hline_toggled()
        app.pan.set_ct_cursor(1, 500, 100)
        check("H-line adds horizontal crosshair", len(app.pan.find_withtag("ct_cross")), 2)
        app.pan.set_ct_cursor(0, -1, -1)

        # ---------- connect queries (50001 full) ----------
        app._is_full_tci = True
        app._connected_port = 50001
        app.connected = True
        sent.clear()
        app._set_state("connected")
        for want in ("band:0;", "mute;", "rx_volume:0,0;", "sql_enable:0;", "sql_level:0;",
                     "rit_enable:0;", "rit_offset:0;", "xit_enable:0;", "xit_offset:0;",
                     "rx_preamp_att_ex:0;", "rx_step_att_enabled_ex:0;", "rx_step_att_ex:0;",
                     "rx_apf_enable:0;", "rx_nf_enable:0;", "vfo_lock:0,0;", "vfo_sync_ex;",
                     "tx_filter_band_ex;", "tx_profiles_ex;", "tx_profile_ex;",
                     "mon_enable;", "mon_volume;"):
            check(f"50001 connect queries {want}", want in sent, True)

        # ---------- connect queries (headless: none of the 50001-only reads) ----------
        app._is_full_tci = False
        app._connected_port = 50003
        app.connected = True
        sent.clear()
        app._set_state("connected")
        bad = [s for s in sent if s.startswith(("band:", "sql_", "rit_", "xit_",
                                               "rx_preamp_att_ex", "rx_step_att",
                                               "vfo_lock:", "vfo_sync",
                                               "tx_profiles_ex", "tx_profile_ex",
                                               "mon_enable", "mon_volume"))]
        check("headless connect sends no 50001-only queries", bad, [])
        check("headless connect still queries rx filter", any(s.startswith("rx_filter_band:0;") for s in sent), True)
        for want in ("tx_filter_band_ex;", "sub_agc_mode:0;", "sub_agc_gain:0;", "mic_gain:0;", "tx_comp:0;", "vox:0;", "tx_dexp:0;"):
            check(f"headless connect queries {want}", want in sent, True)
        check("headless connect does not query rx_volume (GET is a 0.00 stub)",
              "rx_volume:0,0;" in sent, False)
    finally:
        try:
            app.destroy()
        except Exception:
            pass

    if fails:
        print("FAILED:", len(fails), "->", fails)
        sys.exit(1)
    print("all P0 normal-window parity checks passed")


if __name__ == "__main__":
    main()
