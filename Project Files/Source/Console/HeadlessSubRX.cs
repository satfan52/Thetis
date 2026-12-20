using System;
using System.Collections.Generic;

namespace Thetis
{
    /// <summary>
    /// Branch H1: sub-receiver (VFO B) control for headless ports.
    ///
    /// Each headless DDC (RX2..RX8 on ports 50002..50008) runs two WDSP DSP
    /// channels (cmSubRCVR = 2): id(rx,0) = main (VFO A), id(rx,1) = sub
    /// (VFO B). Both demodulate the same DDC IQ stream - no extra DDC.
    ///
    /// Frequency model: the headless DDC is tuned so its centre equals the
    /// main slice frequency (HeadlessSliceManager.SetFrequency ->
    /// NetworkIO.VFOfreq). Main RXOsc stays 0; the sub channel is placed with
    /// RXOsc = -(subHz - mainHz), matching Thetis's own subrx convention
    /// (SetRXAShiftFreq receives -RXOsc, so the effective shift is +offset).
    ///
    /// Audio selection without native changes: each DSP channel has a panel
    /// pan (SetRXAPanelPan: 0 = left only, 1 = right only). pipe.c sums the
    /// two channels into the TCI audio L/R pair, so main hard-left and sub
    /// hard-right lets the client pick main / sub / both by ears, with a
    /// balance control in between.
    /// </summary>
    public static class HeadlessSubRX
    {
        public class State
        {
            public bool Enabled;
            public long FreqHz;
            public DSPMode Mode = DSPMode.USB;
            public int FilterLow = 150;
            public int FilterHigh = 2800;
            // H1 (audio fix 2026-11-21): default to the equal mix. The selection law scales
            // the MAIN panel gain to zero at 1.0, so enabling a console SUB pill while the
            // window's RX tag was on silenced the main receiver; 0.5 keeps both channels.
            public double Balance = 0.5;          // sub pan position 0..1 (main gets 1 - balance)
            public bool Nr, Anf, Snb, Nb;
            public int NrMode;                    // 0 off, 1..4 = NR1..NR4
            public bool Bin;                      // binaural panel
            public double Gain = 1.0;             // sub audio panel gain
            public AGCMode AgcMode = AGCMode.MED;
            // H2 fix 2026-12-20: this is the AGC TOP in auto modes (and the fixed gain
            // in FIXD). It must match the top SetEnabled applies and the value the
            // client GETs: when P1 began honouring sub_agc_gain, the old 20 dB state
            // overwrote the 90 dB enable top and made the sub channel nearly silent.
            public double AgcGainDb = 90.0;
            public bool Follow;                   // H1: takes the port receiver's set (frequency aside)
        }

        private static readonly Dictionary<int, State> _states = new Dictionary<int, State>();
        private static readonly object _lock = new object();
        private static Console _console;

        public static void Initialize(Console console) { _console = console; }

        private static int Ch(int rx, int sub) { return 2 * rx + sub; }

        public static State Get(int rx)
        {
            lock (_lock)
            {
                if (!_states.TryGetValue(rx, out var s)) { s = new State(); _states[rx] = s; }
                return s;
            }
        }

        // NOTE: radio.GetDSPRX only covers threads 0..1 (console RX1/RX2).
        // Headless channels (thread = rx index 1..7) are driven via WDSP calls
        // directly, exactly like HeadlessSliceManager does for the main channel.

        private static double MainHz(int rx)
        {
            // B's shift is relative to the DDC centre (hardware centre frequency),
            // which under CTUN may differ from VFO A.
            return HeadlessSliceManager.Instance.GetDisplayCenterMHz(rx) * 1e6;
        }

        /// <summary>Enable/disable the subrx DSP channel. Initialises it from stored state.</summary>
        /// <summary>Same idea as the console sub default: start 5 kHz away from the
        /// main receiver, with enough extra separation for the two passbands not to
        /// overlap, and fall back to the other side near the DDC edge.</summary>
        private static long H1DefaultSubFreq(int rx, HeadlessSlice main, State s)
        {
            if (main == null) return 0;
            double mainHz = main.FrequencyMHz * 1e6;
            int rate = HeadlessSliceManager.Instance.GetSliceRateHz(rx);
            double edge = rate > 0 ? rate / 2.0 : 96000.0;
            double sepAbove = Math.Max(5000.0, (main.FilterHigh - s.FilterLow) + 100.0);
            double sepBelow = Math.Max(5000.0, (s.FilterHigh - main.FilterLow) + 100.0);
            double upper = edge - s.FilterHigh - 2.0;
            double lower = -edge - s.FilterLow + 2.0;
            if (sepAbove <= upper) return (long)Math.Round(mainHz + sepAbove);
            if (sepBelow <= -lower) return (long)Math.Round(mainHz - sepBelow);
            // Neither side has room at the preferred separation; take the larger
            // available side so the windows are still visually distinct.
            if (upper > 2.0) return (long)Math.Round(mainHz + Math.Min(sepAbove, upper));
            if (lower < -2.0) return (long)Math.Round(mainHz + Math.Max(-sepBelow, lower));
            return (long)Math.Round(mainHz);
        }

        public static bool SetEnabled(int rx, bool on)
        {
            var s = Get(rx);
            try
            {
                if (!cmaster.IsRadioCreated) return false;
                if (on)
                {
                    // start the sub with the MAIN slice's current filter so both
                    // VFOs sound identical until the user changes B explicitly
                    var mainSlice = HeadlessSliceManager.Instance.GetSlice(rx);
                    if (mainSlice != null)
                    {
                        s.FilterLow = mainSlice.FilterLow;
                        s.FilterHigh = mainSlice.FilterHigh;
                        NormalizeFilterForMode(s);
                        // H1: a sub with no stored position (or one that still sits
                        // exactly on the main frequency) starts 5 kHz away, like
                        // SubRX1/2, so the two windows are visually distinct.
                        double mainHz = mainSlice.FrequencyMHz * 1e6;
                        if (s.FreqHz <= 0 || Math.Abs((double)s.FreqHz - mainHz) < 1.0)
                            s.FreqHz = H1DefaultSubFreq(rx, mainSlice, s);
                        // H1 (user 2026-11-21): the console sub follows the cell's mode like
                        // Thetis's own sub receiver. Without this a sub enabled on a DIGL cell
                        // kept the default USB state, so its TX profile (TX tag on the sub
                        // window) came out as the phone profile instead of the cell's one.
                        s.Mode = mainSlice.Mode;
                    }
                    // full channel init (same pattern as HeadlessSliceManager.ActivateAudio)
                    WDSP.SetRXAMode(Ch(rx, 1), s.Mode);
                    WDSP.SetRXABandpassFreqs(Ch(rx, 1), s.FilterLow, s.FilterHigh);
                    WDSP.RXANBPSetFreqs(Ch(rx, 1), s.FilterLow, s.FilterHigh);
                    WDSP.SetRXASNBAOutputBandwidth(Ch(rx, 1), s.FilterLow, s.FilterHigh);
                    WDSP.SetRXAAGCMode(Ch(rx, 1), s.AgcMode);
                    ApplyAgcPreset(Ch(rx, 1), s.AgcMode);
                    WDSP.SetRXAAGCTop(Ch(rx, 1), s.AgcGainDb);
                    WDSP.SetRXAAGCFixed(Ch(rx, 1), s.AgcGainDb);
                    WDSP.SetRXAPanelGain1(Ch(rx, 1), 0.5);
                    ApplyBalance(rx, s.Balance);
                    // H1 (bug fix 2026-11-12): a sub remembered from another band (or never
                    // set) opened its window outside the cell - the SUB button looked dead.
                    // Normalise the position to this DDC before the channel comes up.
                    ClampToCell(rx);
                    // a zero profile is the default: every NR engine off
                    SetNrMode(rx, s.NrMode);
                    if (s.Anf) WDSP.SetRXAANFRun(Ch(rx, 1), true);
                    if (s.Snb) WDSP.SetRXASNBARun(Ch(rx, 1), true);
                    if (s.Bin) WDSP.SetRXAPanelBinaural(Ch(rx, 1), true);
                    WDSP.SetRXAPanelGain1(Ch(rx, 1), 0.5 * 2.0 * s.Gain);
                }
                WDSP.SetChannelState(Ch(rx, 1), on ? 1 : 0, on ? 0 : 1);
                if (on)
                {
                    WDSP.SetRXAAGCMode(Ch(rx, 1), s.AgcMode);
                    ApplyAgcPreset(Ch(rx, 1), s.AgcMode);
                    WDSP.SetRXAAGCTop(Ch(rx, 1), s.AgcGainDb);
                }
                s.Enabled = on;
                // H1 (audio fix 2026-11-21): switching the sub off must give the main channel its
                // own panel gain back - the balance law had scaled it to zero while the sub was
                // in use, and nothing else re-applied it (the console's RX tag then had no audio).
                if (!on) RestoreMainGain(rx);
                if (on)
                {
                    // H1 (user 2026-11-22): the CW APF follows the TX tag - re-apply this sub's
                    // stored APF state now that its channel runs.
                    try { H1ApfBus.ChannelActivated?.Invoke(rx, 1); } catch { }
                }
                TciLog.Log($"[SubRX] rx{rx} enabled={on} ok");
                return true;
            }
            catch (Exception ex)
            {
                TciLog.Log($"[SubRX] rx{rx} enable FAILED: {ex.GetType().Name}: {ex.Message}");
                return false;
            }
        }

        public static bool IsEnabled(int rx) { return Get(rx).Enabled; }

        /// <summary>H1 (audio fix 2026-11-21): put the main channel back on its own panel gain.
        /// The sub/main balance law scales the main gain by cos(balance*pi/2), which is zero at
        /// balance 1.0 (sub only). The console gates the two windows independently, so leaving a
        /// zero main gain behind muted a receiver whose own RX tag was on. Called when the sub is
        /// switched off and when the console opens/re-mixes a cell.</summary>
        public static void RestoreMainGain(int rx)
        {
            if (rx < 2) return;              // RX1/RX2 gains belong to the console gates
            var s = Get(rx);
            if (!cmaster.IsRadioCreated) return;
            var main = HeadlessSliceManager.Instance.GetSlice(rx);
            double gain = main != null ? main.AudioGain : 0.5;
            WDSP.SetRXAPanelPan(Ch(rx, 0), 0.5);
            WDSP.SetRXAPanelGain1(Ch(rx, 0), gain);
            WDSP.SetRXAPanelPan(Ch(rx, 1), 0.5);
            WDSP.SetRXAPanelGain1(Ch(rx, 1), gain);
            s.Balance = 0.5;                      // neutral mix again while the sub is off
        }

        /// <summary>H1 (audio fix 2026-11-21): the console's SUB pill enables the sub for the
        /// operator's own window mix, so it uses the equal-mix balance unless a TCI audio client
        /// owns the slice and has chosen its own selection.</summary>
        public static bool SetEnabledFromConsole(int rx, bool on)
        {
            if (on)
            {
                var slice = HeadlessSliceManager.Instance.GetSlice(rx);
                bool tciOwnsAudio = slice != null && slice.HasConsumer(SliceConsumer.TciAudio);
                if (!tciOwnsAudio) Get(rx).Balance = 0.5;
            }
            return SetEnabled(rx, on);
        }

        // H1: the "=RXn" follower for a headless port. Ticked, the sub takes the port
        // receiver's whole set - mode, passband and AGC - on every change, and never the
        // frequency: that is the one thing a follower keeps for itself. Same semantics as
        // the console's own =RX1/=RX2 pills.
        public static bool GetFollow(int rx) { return Get(rx).Follow; }

        public static void SetFollow(int rx, bool on)
        {
            Get(rx).Follow = on;
            if (on) MirrorFromMain(rx);
            TciLog.Log($"[SubRX] rx{rx} follow={on}");
        }

        public static void MirrorFromMain(int rx)
        {
            var s = Get(rx);
            if (!s.Follow) return;
            var main = HeadlessSliceManager.Instance.GetSlice(rx);
            if (main == null) return;
            if (s.Mode != main.Mode) ApplyMode(rx, main.Mode);
            if (main.FilterHigh > main.FilterLow &&
                (s.FilterLow != main.FilterLow || s.FilterHigh != main.FilterHigh))
                ApplyFilter(rx, main.FilterLow, main.FilterHigh);
            if (s.AgcMode != main.AgcMode) ApplyAgc(rx, main.AgcMode, s.AgcGainDb);
        }

        /// <summary>VFO B absolute frequency (Hz). Main slice frequency is the DDC centre.</summary>
        public static void SetFreq(int rx, long hz)
        {
            Get(rx).FreqHz = hz;
            SetFreqInternal(rx, hz);
        }

        private static bool UpperSideband(DSPMode m)
        {
            switch (m)
            {
                case DSPMode.LSB:
                case DSPMode.DIGL:
                case DSPMode.CWL:
                    return false;
                default:
                    return true;   // USB/DIGU/CWU/AM/SAM/FM...
            }
        }

        private static void NormalizeFilterForMode(State s)
        {
            bool lsb = s.Mode == DSPMode.LSB || s.Mode == DSPMode.DIGL || s.Mode == DSPMode.CWL;
            bool usb = s.Mode == DSPMode.USB || s.Mode == DSPMode.DIGU || s.Mode == DSPMode.CWU;
            int lo = s.FilterLow, hi = s.FilterHigh;
            if (lsb && lo >= 0 && hi > 0)
            {
                s.FilterLow = -hi; s.FilterHigh = -lo;
            }
            else if (usb && hi <= 0 && lo < 0)
            {
                s.FilterLow = -hi; s.FilterHigh = -lo;
            }
        }

        // H2 A3/A5: a TX-only sub VFO window (the sub receiver is off) uses the CELL's own
        // current-mode filter, exactly like a SPLIT transmit on RX1/RX2. The clamp must use
        // that filter, not the dormant sub's stored one.
        public static void SetTxFreq(int rx, long hz, int filterLow, int filterHigh)
        {
            SetFreqInternal(rx, hz, filterLow, filterHigh, true);
        }

        private static void SetFreqInternal(int rx, long hz)
        {
            SetFreqInternal(rx, hz, 0, 0, false);
        }

        private static void SetFreqInternal(int rx, long hz, int filterLow, int filterHigh, bool overrideFilter)
        {
            if (hz <= 0 || !cmaster.IsRadioCreated) return;
            var st = Get(rx);
            if (!overrideFilter) NormalizeFilterForMode(st);
            int fLow = overrideFilter ? filterLow : st.FilterLow;
            int fHigh = overrideFilter ? filterHigh : st.FilterHigh;
            double main = MainHz(rx);                  // DDC centre (Hz)
            double offset = hz - main;                 // signed offset from DDC centre
            // H1: the passband edge is the real DDC rate's Nyquist - Thetis can run
            // 48k..384k, so a fixed 48 kHz clamp was wrong everywhere but 96k DDCs.
            int ddcRate = HeadlessSliceManager.Instance.GetSliceRateHz(rx);
            double edge = ddcRate / 2.0;
            // H2 (fix 2026-11-26): in the full-window view the six spare DDCs are drawn in a
            // cell whose span is narrower than the DDC's Nyquist - the analyser clips 4 percent
            // of each side of the sample rate. The console's own SubRX1/2 clamp holds its
            // windows to that drawn line (0.92 * rate / 2), and the same line must hold here:
            // clamping only to the hardware edge let the carrier reach the visible cell edge
            // and pushed the filter window (USB above the carrier, LSB below) entirely out of
            // the cell, where the renderer clips it away and the window disappears.
            double spanLow, spanHigh;
            bool haveVisibleSpan = VisibleCellSpan(rx, ddcRate, out spanLow, out spanHigh);
            double clampLow = haveVisibleSpan ? spanLow : -edge;
            double clampHigh = haveVisibleSpan ? spanHigh : edge;
            // Filter-aware passband edges: the carrier may reach the edge only where its
            // passband does not extend past it (USB sits above the carrier, LSB below,
            // AM/SAM/NFM symmetric), exactly the SubPositionUsable rule of SubRX1/2.
            double upper = clampHigh - (double)fHigh - H2SubEdgeGuardHz;
            double lower = clampLow - (double)fLow + H2SubEdgeGuardHz;
            double raw = offset;
            if (upper < lower)
            {
                // A deeply zoomed cell can be narrower than the sub's own passband. Neither edge
                // is reachable then; centre the window in the visible span instead of letting a
                // one-sided clamp pick an arbitrary side.
                offset = (clampLow + clampHigh) * 0.5 - (fLow + fHigh) * 0.5;
            }
            else
            {
                if (offset > upper) offset = upper;
                if (offset < lower) offset = lower;
            }
            if (Math.Abs(raw - offset) > 0.5)
                TciLog.Log($"[SubFreq] rx{rx} req={hz} main={main:0} filt={fLow}/{fHigh} off={raw:0} -> {offset:0} (span={clampLow:0}..{clampHigh:0} up={upper:0} lo={lower:0})");
            // Thetis convention (txtVFOBFreq handler): RXOsc_sub = -(fB - fA) and
            // RadioDSPRX applies SetRXAShiftFreq(-RXOsc) => effective shift = +(fB - fA).
            // We drive SetRXAShiftFreq directly, so pass the offset itself.
            // H1 (bug fix 2026-11-12): keep the stored frequency equal to the position that
            // was actually applied - the cell publishes sub.FreqHz - centre as the window
            // offset, and an unclamped stale value drew that window outside the cell.
            long effective = (long)Math.Round(main + offset);
            if (st.FreqHz != effective) st.FreqHz = effective;
            WDSP.SetRXAShiftFreq(Ch(rx, 1), offset);
            WDSP.RXANBPSetShiftFrequency(Ch(rx, 1), offset);
        }

        // H2 (fix 2026-11-26): the console's own sub-receiver tuning guard - the carrier may sit
        // within 2 Hz of the filter-aware passband edge (SubPositionUsable in console.cs).
        private const double H2SubEdgeGuardHz = 2.0;

        /// <summary>
        /// H2 (fix 2026-11-26): the drawn span of a spare DDC's full-window cell, as signed Hz
        /// offsets about the DDC centre. The analyser publishes it from what it actually draws
        /// (H1RowDisplayLow/High are offsets, never absolute frequencies). False means there is
        /// no trustworthy span - view closed, analyser not configured yet, or a stale span left
        /// over from a different sample rate - and the caller keeps the hardware-edge rule.
        /// </summary>
        private static bool VisibleCellSpan(int rx, int ddcRate, out double low, out double high)
        {
            low = 0.0; high = 0.0;
            if (!Display.H1EightRows || rx < 2 || rx > 7) return false;
            if (!Display.H1RowSpanValid[rx]) return false;
            double lo = Display.H1RowDisplayLow[rx];
            double hi = Display.H1RowDisplayHigh[rx];
            if (hi <= lo) return false;
            double rate = ddcRate > 0 ? ddcRate : 192000.0;
            if (hi - lo > rate * 1.1) return false;      // stale span from a wider sample rate
            if (lo < -rate || hi > rate) return false;
            low = lo; high = hi;
            return true;
        }

        /// <summary>
        /// H2 (fix 2026-11-26): re-apply the stored sub frequency through the clamp. Used when
        /// the cell's drawn span appears or changes (view entry, cell zoom/pan, sample-rate
        /// change) so a sub left outside the new span is pulled back inside the panafall.
        /// </summary>
        public static void ReclampToCell(int rx)
        {
            var s = Get(rx);
            if (!s.Enabled || s.FreqHz <= 0) return;
            SetFreqInternal(rx, s.FreqHz);
        }

        public static long GetFreq(int rx) { return Get(rx).FreqHz; }

        /// <summary>H1 (bug fix 2026-11-12): keep the sub inside its cell. A frequency
        /// remembered from another band, or a main retune that moved the DDC, otherwise
        /// leaves the sub window outside the cell - the SUB button looks dead. A value
        /// more than a DDC span away snaps onto the main slice's frequency; an edge value
        /// is clamped and written back, so the state and the drawn window agree.</summary>
        public static void ClampToCell(int rx)
        {
            var s = Get(rx);
            var main = HeadlessSliceManager.Instance.GetSlice(rx);
            if (main == null) return;
            double centre = MainHz(rx);
            int rate = HeadlessSliceManager.Instance.GetSliceRateHz(rx);
            double edge = rate > 0 ? rate / 2.0 : 96000.0;
            long mainHz = (long)Math.Round(main.FrequencyMHz * 1e6);
            if (s.FreqHz <= 0 || Math.Abs((double)s.FreqHz - centre) > edge - 2000.0)
                s.FreqHz = mainHz;
            SetFreqInternal(rx, s.FreqHz);
        }

        public static void ApplyMode(int rx, DSPMode mode)
        {
            var st = Get(rx); st.Mode = mode;
            if (!cmaster.IsRadioCreated)
            {
                TciLog.Log($"[SubRX] rx{rx} ApplyMode {mode} SKIPPED - radio not created");
                return;
            }
            int ch = Ch(rx, 1);
            // Replicate Thetis's SetRX1Mode sequence for a mode change:
            // DSP channel OFF -> SetRXAMode -> filter re-apply -> channel ON.
            // (Thetis powers the channels down around every mode change; without
            // the off/on cycle the demodulator does not reliably switch sideband.)
            int prevState = WDSP.SetChannelState(ch, 0, 1);
            WDSP.SetDSPSamplerate(ch, 48000);          // Thetis always does this in SetRX1Mode
            WDSP.SetRXAMode(ch, mode);
            WDSP.SetRXABandpassFreqs(ch, st.FilterLow, st.FilterHigh);
            WDSP.RXANBPSetFreqs(ch, st.FilterLow, st.FilterHigh);
            WDSP.SetRXASNBAOutputBandwidth(ch, st.FilterLow, st.FilterHigh);
            if (st.Enabled || prevState == 1)
                WDSP.SetChannelState(ch, 1, 0);
            TciLog.Log($"[SubRX] rx{rx} ApplyMode {mode} ch={ch} filt={st.FilterLow}-{st.FilterHigh}");
        }

        public static void ApplyFilter(int rx, int low, int high)
        {
            var s = Get(rx); s.FilterLow = low; s.FilterHigh = high;
            if (!cmaster.IsRadioCreated) return;
            WDSP.SetRXABandpassFreqs(Ch(rx, 1), low, high);
            WDSP.RXANBPSetFreqs(Ch(rx, 1), low, high);
            WDSP.SetRXASNBAOutputBandwidth(Ch(rx, 1), low, high);
        }

        /// <summary>
        /// Branch H1: main/sub level control via per-channel panel GAIN, not pan.
        /// The WDSP pan law (sin) attenuates near its extremes and treats the
        /// mono demod audio asymmetrically (L=I, R=sin*Q), which made VFO B sound
        /// different from VFO A. Balance now scales the two channels' gains
        /// around unity (constant loudness), both channels panned centre.
        /// balance 0 = main only, 0.5 = equal, 1 = sub only.
        /// </summary>
        public static void ApplyBalance(int rx, double balance)
        {
            var s = Get(rx);
            s.Balance = Math.Max(0.0, Math.Min(1.0, balance));
            if (!cmaster.IsRadioCreated) return;
            double gMain = Math.Cos(s.Balance * Math.PI / 2.0);   // 1 .. 0
            double gSub  = Math.Sin(s.Balance * Math.PI / 2.0);   // 0 .. 1
            WDSP.SetRXAPanelPan(Ch(rx, 0), 0.5);
            WDSP.SetRXAPanelPan(Ch(rx, 1), 0.5);
            WDSP.SetRXAPanelGain1(Ch(rx, 0), 0.5 * 2.0 * gMain);  // slice gain 0.5 baseline
            WDSP.SetRXAPanelGain1(Ch(rx, 1), 0.5 * 2.0 * gSub);
        }

        public static void SetAgcTop(int rx, double db)
        {
            Get(rx).AgcGainDb = db;
            try { WDSP.SetRXAAGCTop(Ch(rx, 1), db); } catch { }
        }

        private static void ApplyAgcPreset(int ch, AGCMode mode)
        {
            int hang = 0, decay = 250;
            switch (mode)
            {
                case AGCMode.LONG: hang = 2000; decay = 2000; break;
                case AGCMode.SLOW: hang = 1000; decay = 500; break;
                case AGCMode.MED:  hang = 0;    decay = 250; break;
                case AGCMode.FAST: hang = 0;    decay = 50;  break;
            }
            try
            {
                WDSP.SetRXAAGCHang(ch, hang);
                WDSP.SetRXAAGCDecay(ch, decay);
                WDSP.SetRXAAGCSlope(ch, 0);
                WDSP.SetRXAAGCAttack(ch, 2);
            }
            catch { }
        }

        public static void SetAgcConfig(int rx, AGCMode mode, double fixedDb,
            int hang, int decay, int slope, int attack, int hangThreshold)
        {
            var s = Get(rx);
            s.AgcMode = mode; s.AgcGainDb = fixedDb;
            int ch = Ch(rx, 1);
            try
            {
                WDSP.SetRXAAGCMode(ch, mode);
                WDSP.SetRXAAGCHang(ch, hang);
                WDSP.SetRXAAGCDecay(ch, decay);
                WDSP.SetRXAAGCSlope(ch, slope);
                WDSP.SetRXAAGCAttack(ch, attack);
                WDSP.SetRXAAGCHangThreshold(ch, hangThreshold);
                if (mode == AGCMode.FIXD) WDSP.SetRXAAGCFixed(ch, fixedDb);
                else WDSP.SetRXAAGCTop(ch, fixedDb);
            }
            catch { }
        }

        public static void ApplyAgc(int rx, AGCMode mode, double fixedDb)
        {
            var s = Get(rx); s.AgcMode = mode; s.AgcGainDb = fixedDb;
            WDSP.SetRXAAGCMode(Ch(rx, 1), mode);
            ApplyAgcPreset(Ch(rx, 1), mode);
            WDSP.SetRXAAGCFixed(Ch(rx, 1), fixedDb);
        }

        /// <summary>Wideband NB acts on the shared DDC stream (before the main/sub split) - one setting serves both.</summary>
        public static void SetNb(int rx, bool on)
        {
            Get(rx).Nb = on;
            cmaster.SetRCVRANBRun(0, rx, on);          // NB is DDC-wide (before main/sub split)
        }

        public static void SetNr(int rx, bool on) { SetNrMode(rx, on ? (Get(rx).NrMode > 0 ? Get(rx).NrMode : 1) : 0); }

        /// <summary>SUB CTRL NR: the console's four NR engines, applied to the sub channel.</summary>
        private static void ApplyEmnrDefaults(int ch)
        {
            try
            {
                WDSP.SetRXAEMNRPosition(ch, 1);
                WDSP.SetRXAEMNRgainMethod(ch, 2);
                WDSP.SetRXAEMNRnpeMethod(ch, 0);
                WDSP.SetRXAEMNRaeRun(ch, 1);
                WDSP.SetRXAEMNRpost2Run(ch, 0);
                WDSP.SetRXAEMNRpost2Nlevel(ch, 15.0);
                WDSP.SetRXAEMNRpost2Factor(ch, 15.0);
                WDSP.SetRXAEMNRpost2Rate(ch, 5.0);
                WDSP.SetRXAEMNRpost2Taper(ch, 12);
            }
            catch { }
        }

        public static void SetNrMode(int rx, int mode)
        {
            var s = Get(rx);
            if (mode < 0) mode = 0; if (mode > 4) mode = 4;
            s.NrMode = mode; s.Nr = mode > 0;
            int ch = Ch(rx, 1);
            try
            {
                if (mode == 2) ApplyEmnrDefaults(ch);
                WDSP.SetRXAANRRun(ch, mode == 1 ? 1 : 0);
                WDSP.SetRXAEMNRRun(ch, mode == 2 ? 1 : 0);
                WDSP.SetRXARNNRRun(ch, mode == 3 ? 1 : 0);
                WDSP.SetRXASBNRRun(ch, mode == 4 ? 1 : 0);
                if (mode != 2)
                {
                    WDSP.SetRXAEMNRaeRun(ch, 0);
                    WDSP.SetRXAEMNRpost2Run(ch, 0);
                }
            }
            catch { }
        }

        public static void SetBin(int rx, bool on)
        {
            Get(rx).Bin = on;
            try { WDSP.SetRXAPanelBinaural(Ch(rx, 1), on); } catch { }
        }

        /// <summary>SUB CTRL AF: sub panel gain only, main untouched.</summary>
        public static void SetGain(int rx, double gain)
        {
            if (gain < 0.0) gain = 0.0; if (gain > 2.0) gain = 2.0;
            Get(rx).Gain = gain;
            try { WDSP.SetRXAPanelGain1(Ch(rx, 1), 0.5 * 2.0 * gain); } catch { }
        }
        public static void SetAnf(int rx, bool on) { Get(rx).Anf = on; WDSP.SetRXAANFRun(Ch(rx, 1), on); }
        public static void SetSnb(int rx, bool on) { Get(rx).Snb = on; WDSP.SetRXASNBARun(Ch(rx, 1), on); }
    }
}
