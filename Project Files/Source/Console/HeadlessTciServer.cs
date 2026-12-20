//=================================================================
// HeadlessTciServer.cs
//=================================================================
// Multi-Port TCI Server and Manager for Headless Slices (Release F).
// Provides TCI listeners on Ports 50002..50007 for digital apps
// (WSJT-X, JTDX, etc.) mapping to DDCs 2 through 7 (RX3 through RX8).
// Each pair exposes 2 TRX (TRX 0 and TRX 1):
//   - Ports 50002 & 50003: TRX 0 -> RX3 (DDC 2), TRX 1 -> RX4 (DDC 3)
//   - Ports 50004 & 50005: TRX 0 -> RX5 (DDC 4), TRX 1 -> RX6 (DDC 5)
//   - Ports 50006 & 50007: TRX 0 -> RX7 (DDC 6), TRX 1 -> RX8 (DDC 7)
//=================================================================

using System;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Text.RegularExpressions;
using System.Security.Cryptography;
using System.Threading;
using System.Collections.Generic;

namespace Thetis
{
    public sealed class HeadlessTciManager : ITciTxAudioSource
    {
        public static HeadlessTciManager Instance { get; } = new HeadlessTciManager();
        public static long _dbgMgrIqCalls = 0;

        private readonly List<HeadlessTciServer> _servers = new List<HeadlessTciServer>();
        private bool _isRunning = false;
        private readonly object _lock = new object();

        private HeadlessTciManager() { }

        public bool IsRunning => _isRunning;
        public Console Console { get; private set; }

        public TCITxStereoInputMode TXStereoInputMode => TCITxStereoInputMode.Both;

        public bool UsesActiveTCITxAudio()
        {
            if (!_isRunning) return false;
            int activeRx = TxArbiter.Instance.ActiveDigitalRx;
            if (activeRx == -1) return false;

            lock (_lock)
            {
                for (int i = 0; i < _servers.Count; i++)
                {
                    if (_servers[i].BaseRxIndex == activeRx)
                    {
                        return _servers[i].UsesActiveTCITxAudio();
                    }
                }
            }
            return false;
        }

        public bool TryGetTxAudioRequestSettings(out int sampleRate, out int samples, out int bufferingMs)
        {
            sampleRate = 48000;
            samples = 2048;
            bufferingMs = 100;
            if (!_isRunning) return false;

            int activeRx = TxArbiter.Instance.ActiveDigitalRx;
            if (activeRx == -1) return false;

            lock (_lock)
            {
                for (int i = 0; i < _servers.Count; i++)
                {
                    if (_servers[i].BaseRxIndex == activeRx)
                    {
                        return _servers[i].TryGetTxAudioRequestSettings(out sampleRate, out samples, out bufferingMs);
                    }
                }
            }
            return false;
        }

        /// <summary>Branch G probe: forward a TX-chain status line to the transmitting client.</summary>
        public void ReportProbe(string line)
        {
            if (!_isRunning) return;
            int activeRx = TxArbiter.Instance.ActiveDigitalRx;
            if (activeRx == -1) return;
            lock (_lock)
            {
                for (int i = 0; i < _servers.Count; i++)
                    if (_servers[i].BaseRxIndex == activeRx) { _servers[i].ReportProbe(line); return; }
            }
        }

        public void SendTxChrono(int receiver)
        {
            if (!_isRunning) return;
            int activeRx = TxArbiter.Instance.ActiveDigitalRx;
            if (activeRx == -1) return;

            lock (_lock)
            {
                for (int i = 0; i < _servers.Count; i++)
                {
                    if (_servers[i].BaseRxIndex == activeRx)
                    {
                        _servers[i].SendTxChrono(receiver);
                        return;
                    }
                }
            }
        }

        public bool TryDequeueTxAudio(out TCIQueuedTxAudio queuedAudio)
        {
            queuedAudio = null;
            if (!_isRunning) return false;

            int activeRx = TxArbiter.Instance.ActiveDigitalRx;
            if (activeRx == -1) return false;

            lock (_lock)
            {
                for (int i = 0; i < _servers.Count; i++)
                {
                    if (_servers[i].BaseRxIndex == activeRx)
                    {
                        return _servers[i].TryDequeueTxAudio(out queuedAudio);
                    }
                }
            }
            return false;
        }

        // Branch G: any MOX (main console MOX/Tune or headless slice) -> tell the
        // clients so they can mute their monitors (on-site TX overloads the RX).
        private void OnConsoleMoxChanged(int rx, bool oldMox, bool newMox)
        {
            lock (_lock)
            {
                foreach (var s in _servers)
                {
                    try { s.BroadcastText($"mox:0,{newMox.ToString().ToLowerInvariant()};"); }
                    catch { }
                }
            }
        }

        public void StartAll(IPAddress bindAddress, Console console)
        {
            lock (_lock)
            {
                if (_isRunning) StopAll();

                Console = console;
                HeadlessSubRX.Initialize(console);
                TxArbiter.Instance.Initialize(console);
                TxArbiter.Instance.DigitalSlicePreempted += OnSlicePreempted;

                // Branch G: broadcast MOX state to all headless clients so they
                // can mute their monitor while ANY transmitter (main console
                // MOX/Tune, or a headless slice) is on - the on-site signal
                // otherwise plays as distorted self-monitor audio.
                console.MoxChangeHandlers += OnConsoleMoxChanged;

                HeadlessSliceManager.Instance.SliceFrequencyChanged += OnSliceFreqChanged;
                HeadlessSliceManager.Instance.SliceModeChanged += OnSliceModeChanged;
                HeadlessSliceManager.Instance.SliceFilterChanged += OnSliceFilterChanged;

                // Bind ports 50002..50008 matching RX2..RX8 directly (Port = 50000 + RX#)
                // 50002 -> RX2 (DDC 1)
                // 50003 -> RX3 (DDC 2)
                // 50004 -> RX4 (DDC 3)
                // 50005 -> RX5 (DDC 4)
                // 50006 -> RX6 (DDC 5)
                // 50007 -> RX7 (DDC 6)
                // 50008 -> RX8 (DDC 7)
                int[] ports = new int[] { 50002, 50003, 50004, 50005, 50006, 50007, 50008 };
                int[] baseRxs = new int[] { 1, 2, 3, 4, 5, 6, 7 };

                for (int i = 0; i < ports.Length; i++)
                {
                    var s = new HeadlessTciServer(bindAddress, ports[i], baseRxs[i]);
                    _servers.Add(s);
                    s.Start();
                }

                cmaster.HeadlessAudioPublisher = PublishRxAudio;
                // Branch G: wire IQ streaming for RX3-RX8
                cmaster.HeadlessIQPublisher = PublishIQ;
                cmaster.HeadlessIQWantsIQ = IsAnyClientStreamingIQ;
                _isRunning = true;

                var dbg = new System.Threading.Thread(() =>
                {
                    long last_mgr = 0, last_srv = 0;
                    while (true)
                    {
                        System.Threading.Thread.Sleep(5000);
                        long m = System.Threading.Interlocked.Read(ref _dbgMgrIqCalls);
                        long s = System.Threading.Interlocked.Read(ref HeadlessTciServer._dbgSrvIqCalls);
                        TciLog.Log($"[DBG] mgrIQ={m} (+{m - last_mgr}) srvIQ={s} (+{s - last_srv})");
                        last_mgr = m; last_srv = s;
                    }
                });
                dbg.IsBackground = true;
                dbg.Start();
            }
        }

        public void StopAll()
        {
            lock (_lock)
            {
                if (!_isRunning) return;

                cmaster.HeadlessAudioPublisher = null;
                cmaster.HeadlessIQPublisher = null;
                cmaster.HeadlessIQWantsIQ = null;

                foreach (var s in _servers)
                {
                    try { s.Stop(); } catch { }
                }
                _servers.Clear();

                TxArbiter.Instance.DigitalSlicePreempted -= OnSlicePreempted;
                try { Console.MoxChangeHandlers -= OnConsoleMoxChanged; } catch { }
                HeadlessSliceManager.Instance.SliceFrequencyChanged -= OnSliceFreqChanged;
                HeadlessSliceManager.Instance.SliceModeChanged -= OnSliceModeChanged;
                HeadlessSliceManager.Instance.SliceFilterChanged -= OnSliceFilterChanged;

                HeadlessSliceManager.Instance.DeactivateAll();
                TxArbiter.Instance.Shutdown();

                Console = null;
                _isRunning = false;
            }
        }

        public void PublishRxAudio(int rx, int sampleRate, float[] left, float[] right, int nsamples)
        {
            if (!_isRunning) return;

            lock (_lock)
            {
                for (int i = 0; i < _servers.Count; i++)
                {
                    var s = _servers[i];
                    if (rx == s.BaseRxIndex)
                    {
                        s.PublishAudio(0, sampleRate, left, right, nsamples);
                    }
                }
            }
        }

        // Branch G: publish an IQ block from the native DSP pipeline to the headless
        // server that owns 'rx'. Called from cmaster.OnTCIRxIQOutSamples.
        public void PublishIQ(int rx, int sampleRate, float[] interleavedIQ, int complexSamples)
        {
            System.Threading.Interlocked.Increment(ref _dbgMgrIqCalls);
            if (!_isRunning || interleavedIQ == null) return;

            lock (_lock)
            {
                for (int i = 0; i < _servers.Count; i++)
                {
                    var s = _servers[i];
                    if (rx == s.BaseRxIndex)
                    {
                        s.PublishIQ(0, sampleRate, interleavedIQ, complexSamples);
                    }
                }
            }
        }

        // Branch G: does any client on 'rx' want an IQ stream? Used by cmaster as a
        // cheap gate before it copies/forwards IQ samples.
        public bool IsAnyClientStreamingIQ(int rx)
        {
            lock (_lock)
            {
                for (int i = 0; i < _servers.Count; i++)
                {
                    var s = _servers[i];
                    if (rx == s.BaseRxIndex)
                    {
                        if (s.IsTrxStreamingIQ(0)) return true;
                    }
                }
            }
            return false;
        }

        public bool IsAnyClientStreaming(int rx)
        {
            lock (_lock)
            {
                for (int i = 0; i < _servers.Count; i++)
                {
                    var s = _servers[i];
                    if (rx == s.BaseRxIndex)
                    {
                        if (s.IsTrxStreaming(0)) return true;
                    }
                }
            }
            return false;
        }

        private void OnSlicePreempted(int rx)
        {
            if (!_isRunning) return;

            lock (_lock)
            {
                for (int i = 0; i < _servers.Count; i++)
                {
                    var s = _servers[i];
                    if (rx == s.BaseRxIndex)
                    {
                        s.OnSlicePreempted();
                        s.BroadcastTrxState(0, false);
                    }
                }
            }
        }

        private void OnSliceFreqChanged(int rx, double freqMHz)
        {
            if (!_isRunning) return;

            long freqHz = (long)(freqMHz * 1e6);
            lock (_lock)
            {
                for (int i = 0; i < _servers.Count; i++)
                {
                    var s = _servers[i];
                    if (rx == s.BaseRxIndex)
                    {
                        s.BroadcastVfo(0, freqHz);
                    }
                }
            }
        }

        private void OnSliceModeChanged(int rx, DSPMode mode)
        {
            if (!_isRunning) return;

            string modeStr = ModeToString(mode);
            lock (_lock)
            {
                for (int i = 0; i < _servers.Count; i++)
                {
                    var s = _servers[i];
                    if (rx == s.BaseRxIndex)
                    {
                        s.BroadcastMode(0, modeStr);
                    }
                }
            }
        }

        private void OnSliceFilterChanged(int rx, int lowHz, int highHz)
        {
            if (!_isRunning) return;

            lock (_lock)
            {
                for (int i = 0; i < _servers.Count; i++)
                {
                    var s = _servers[i];
                    if (rx == s.BaseRxIndex)
                    {
                        s.BroadcastFilter(0, lowHz, highHz);
                    }
                }
            }
        }

        public static string ModeToString(DSPMode mode)
        {
            switch (mode)
            {
                case DSPMode.DIGU: return "DIGU";
                case DSPMode.DIGL: return "DIGL";
                case DSPMode.USB: return "USB";
                case DSPMode.LSB: return "LSB";
                case DSPMode.CWU: return "CWU";
                case DSPMode.CWL: return "CWL";
                case DSPMode.AM: return "AM";
                case DSPMode.SAM: return "SAM";
                case DSPMode.DSB: return "DSB";
                case DSPMode.DRM: return "DRM";
                case DSPMode.SPEC: return "SPEC";
                case DSPMode.FM: return "FM";
                default: return "USB";
            }
        }

        public static DSPMode ParseDSPMode(string str)
        {
            if (string.IsNullOrWhiteSpace(str)) return DSPMode.DIGU;
            switch (str.Trim().ToUpperInvariant())
            {
                case "DIGU": return DSPMode.DIGU;
                case "DIGL": return DSPMode.DIGL;
                case "USB": return DSPMode.USB;
                case "LSB": return DSPMode.LSB;
                case "CWU": return DSPMode.CWU;
                case "CWL": return DSPMode.CWL;
                case "AM": return DSPMode.AM;
                case "SAM": return DSPMode.SAM;
                case "DSB": return DSPMode.DSB;
                case "DRM": return DSPMode.DRM;
                case "SPEC": return DSPMode.SPEC;
                case "NFM":
                case "FM": return DSPMode.FM;
                default: return DSPMode.DIGU;
            }
        }

        // Branch G: map TCI agc_mode string to WDSP AGCMode
        public static AGCMode AGCModeFromTciString(string s)
        {
            if (string.IsNullOrWhiteSpace(s)) return AGCMode.MED;
            switch (s.Trim().ToLowerInvariant())
            {
                case "off":
                case "fixd":
                case "fixed": return AGCMode.FIXD;
                case "long": return AGCMode.LONG;
                case "slow": return AGCMode.SLOW;
                case "fast": return AGCMode.FAST;
                case "custom": return AGCMode.CUSTOM;
                case "normal":
                case "med":
                case "medium":
                default: return AGCMode.MED;
            }
        }

        public static string AGCModeToTciString(AGCMode mode)
        {
            switch (mode)
            {
                case AGCMode.FIXD: return "off";
                case AGCMode.LONG: return "long";
                case AGCMode.SLOW: return "slow";
                case AGCMode.FAST: return "fast";
                case AGCMode.CUSTOM: return "custom";
                case AGCMode.MED:
                default: return "normal";
            }
        }
    }

    public sealed class HeadlessTciServer
    {
        public static long _dbgSrvIqCalls = 0;
        public int Port { get; }
        public int BaseRxIndex { get; } // 2 for 50002/50003, 4 for 50004/50005, 6 for 50006/50007

        private readonly IPAddress _address;
        private TcpListener _listener;
        private Thread _listenerThread;
        private volatile bool _stopServer = false;
        private readonly List<HeadlessTciClientHandler> _clients = new List<HeadlessTciClientHandler>();
        private readonly object _clientsLock = new object();

        public HeadlessTciServer(IPAddress address, int port, int baseRxIndex)
        {
            _address = address;
            Port = port;
            BaseRxIndex = baseRxIndex;
        }

        public void Start()
        {
            _stopServer = false;
            try
            {
                _listener = new TcpListener(_address, Port);
                _listener.Start();
                _listenerThread = new Thread(ListenLoop)
                {
                    IsBackground = true,
                    Name = "HeadlessTciServer_" + Port
                };
                _listenerThread.Start();
            }
            catch (Exception ex)
            {
                System.Diagnostics.Debug.WriteLine($"[HeadlessTciServer] Failed to start on port {Port}: {ex.Message}");
            }
        }

        public void Stop()
        {
            _stopServer = true;
            try { _listener?.Stop(); } catch { }

            lock (_clientsLock)
            {
                foreach (var client in _clients)
                {
                    client.Close();
                }
                _clients.Clear();
            }
        }

        private void ListenLoop()
        {
            while (!_stopServer)
            {
                try
                {
                    TcpClient client = _listener.AcceptTcpClient();
                    client.NoDelay = true;
                    client.SendBufferSize = 131072;
                    client.ReceiveBufferSize = 65536;
                    var handler = new HeadlessTciClientHandler(this, client);
                    lock (_clientsLock)
                    {
                        _clients.Add(handler);
                    }
                    handler.Start();
                }
                catch
                {
                    if (_stopServer) break;
                }
            }
        }

        public bool IsTrxStreaming(int trx)
        {
            if (trx < 0 || trx > 1) return false;
            lock (_clientsLock)
            {
                for (int i = 0; i < _clients.Count; i++)
                {
                    if (_clients[i].WantsAudio(trx)) return true;
                }
            }
            return false;
        }

        // Branch G: does any connected client want an IQ stream on this TRX?
        public bool IsTrxStreamingIQ(int trx)
        {
            if (trx < 0 || trx > 1) return false;
            lock (_clientsLock)
            {
                for (int i = 0; i < _clients.Count; i++)
                {
                    if (_clients[i].WantsIQ(trx)) return true;
                }
            }
            return false;
        }

        public void RemoveClient(HeadlessTciClientHandler client)
        {
            lock (_clientsLock)
            {
                _clients.Remove(client);
            }

            int rx = BaseRxIndex;
            if (!HeadlessTciManager.Instance.IsAnyClientStreaming(rx))
            {
                HeadlessSliceManager.Instance.DeactivateAudio(rx);
            }
        }

        public void BroadcastText(string text)
        {
            lock (_clientsLock)
            {
                foreach (var c in _clients)
                {
                    c.SendTextFrame(text);
                }
            }
        }

        public void BroadcastVfo(int trx, long freqHz)
        {
            BroadcastText($"vfo:0,0,{freqHz};");
            BroadcastText($"vfo:0,1,{freqHz};");
        }

        public void BroadcastMode(int trx, string modeStr)
        {
            BroadcastText($"modulation:{trx},{modeStr};");
        }

        public void BroadcastFilter(int trx, int lowHz, int highHz)
        {
            BroadcastText($"rx_filter_band:{trx},{lowHz},{highHz};");
        }

        public void BroadcastTrxState(int trx, bool isTx)
        {
            BroadcastText($"trx:{trx},{isTx.ToString().ToLowerInvariant()};");
        }

        public void OnSlicePreempted()
        {
            lock (_clientsLock)
            {
                foreach (var c in _clients)
                {
                    c.OnPreempted();
                }
            }
        }

        public bool UsesActiveTCITxAudio()
        {
            lock (_clientsLock)
            {
                for (int i = 0; i < _clients.Count; i++)
                {
                    if (_clients[i].IsTransmitting) return true;
                }
            }
            return false;
        }

        public bool TryGetTxAudioRequestSettings(out int sampleRate, out int samples, out int bufferingMs)
        {
            sampleRate = 48000;
            samples = 2048;
            bufferingMs = 100;
            lock (_clientsLock)
            {
                for (int i = 0; i < _clients.Count; i++)
                {
                    if (_clients[i].IsTransmitting)
                    {
                        sampleRate = _clients[i].AudioSampleRate;
                        samples = _clients[i].AudioStreamSamples;
                        bufferingMs = _clients[i].TxStreamAudioBufferingMs;
                        return true;
                    }
                }
            }
            return false;
        }

        public void ReportProbe(string line)
        {
            lock (_clientsLock)
            {
                for (int i = 0; i < _clients.Count; i++)
                    if (_clients[i].IsTransmitting) _clients[i].SendTextFrame(line);
            }
        }

        public void SendTxChrono(int receiver)
        {
            lock (_clientsLock)
            {
                for (int i = 0; i < _clients.Count; i++)
                {
                    if (_clients[i].IsTransmitting)
                    {
                        _clients[i].SendTxChrono(receiver);
                    }
                }
            }
        }

        public bool TryDequeueTxAudio(out TCIQueuedTxAudio queuedAudio)
        {
            queuedAudio = null;
            lock (_clientsLock)
            {
                for (int i = 0; i < _clients.Count; i++)
                {
                    if (_clients[i].IsTransmitting && _clients[i].TryDequeueTxAudio(out queuedAudio))
                    {
                        return true;
                    }
                }
            }
            return false;
        }

        public void PublishAudio(int trx, int sampleRate, float[] left, float[] right, int nsamples)
        {
            if (trx < 0 || trx > 1 || left == null || right == null || nsamples <= 0) return;

            lock (_clientsLock)
            {
                for (int i = 0; i < _clients.Count; i++)
                {
                    var c = _clients[i];
                    if (c.WantsAudio(trx))
                    {
                        c.PublishAudio(trx, sampleRate, left, right, nsamples);
                    }
                }
            }
        }

// Branch G: publish an IQ block to all clients on this server that requested IQ.
        public void PublishIQ(int trx, int sampleRate, float[] interleavedIQ, int complexSamples)
                {
            System.Threading.Interlocked.Increment(ref _dbgSrvIqCalls);
            if (trx < 0 || trx > 1 || interleavedIQ == null || complexSamples <= 0) return;
            if (trx < 0 || trx > 1 || interleavedIQ == null || complexSamples <= 0) return;

            lock (_clientsLock)
            {
                for (int i = 0; i < _clients.Count; i++)
                {
                    var c = _clients[i];
                    if (c.WantsIQ(trx))
                    {
                        c.PublishIQ(trx, sampleRate, interleavedIQ, complexSamples);
                    }
                }
            }
        }

        
        internal static byte[] EncodeAudioSamples(float[] samples, TCISampleType sampleType)
        {
            if (samples == null || samples.Length == 0) return Array.Empty<byte>();

            if (sampleType == TCISampleType.FLOAT32)
            {
                byte[] data = new byte[samples.Length * 4];
                Buffer.BlockCopy(samples, 0, data, 0, data.Length);
                return data;
            }

            if (sampleType == TCISampleType.INT16)
            {
                byte[] data = new byte[samples.Length * 2];
                int offset = 0;
                for (int i = 0; i < samples.Length; i++)
                {
                    float clipped = Math.Max(-1.0f, Math.Min(1.0f, samples[i]));
                    short s16 = (short)Math.Round(clipped * 32767.0f);
                    data[offset++] = (byte)(s16 & 0xFF);
                    data[offset++] = (byte)((s16 >> 8) & 0xFF);
                }
                return data;
            }

            if (sampleType == TCISampleType.INT24)
            {
                byte[] data = new byte[samples.Length * 3];
                int offset = 0;
                for (int i = 0; i < samples.Length; i++)
                {
                    float clipped = Math.Max(-1.0f, Math.Min(1.0f, samples[i]));
                    int s24 = (int)Math.Round(clipped * 8388607.0f);
                    data[offset++] = (byte)(s24 & 0xFF);
                    data[offset++] = (byte)((s24 >> 8) & 0xFF);
                    data[offset++] = (byte)((s24 >> 16) & 0xFF);
                }
                return data;
            }

            if (sampleType == TCISampleType.INT32)
            {
                byte[] data = new byte[samples.Length * 4];
                int offset = 0;
                for (int i = 0; i < samples.Length; i++)
                {
                    float clipped = Math.Max(-1.0f, Math.Min(1.0f, samples[i]));
                    int s32 = (int)Math.Round(clipped * 2147483647.0f);
                    data[offset++] = (byte)(s32 & 0xFF);
                    data[offset++] = (byte)((s32 >> 8) & 0xFF);
                    data[offset++] = (byte)((s32 >> 16) & 0xFF);
                    data[offset++] = (byte)((s32 >> 24) & 0xFF);
                }
                return data;
            }

            byte[] fallback = new byte[samples.Length * 4];
            Buffer.BlockCopy(samples, 0, fallback, 0, fallback.Length);
            return fallback;
        }

        internal static byte[] BuildAudioPayload(int trx, int sampleRate, TCISampleType sampleType, int length, int channels, byte[] samplePayload)
        {
            int payloadLen = samplePayload != null ? samplePayload.Length : 0;
            byte[] packet = new byte[64 + payloadLen];

            WriteUInt32(packet, 0, (uint)trx);
            WriteUInt32(packet, 4, (uint)sampleRate);
            WriteUInt32(packet, 8, (uint)sampleType);
            WriteUInt32(packet, 12, 0);
            WriteUInt32(packet, 16, 0);
            WriteUInt32(packet, 20, (uint)length);
            WriteUInt32(packet, 24, 1); // RX_AUDIO_STREAM = 1
            WriteUInt32(packet, 28, (uint)channels);

            if (payloadLen > 0)
            {
                Buffer.BlockCopy(samplePayload, 0, packet, 64, payloadLen);
            }

            return packet;
        }

        // Branch G: build a 64-byte-header IQ_STREAM binary payload (frame type 0).
        public static byte[] BuildIQPayload(int trx, int sampleRate, int complexSamples, byte[] samplePayload)
        {
            int payloadLen = samplePayload != null ? samplePayload.Length : 0;
            byte[] packet = new byte[64 + payloadLen];

            WriteUInt32(packet, 0, (uint)trx);            // receiver
            WriteUInt32(packet, 4, (uint)sampleRate);      // sample rate
            WriteUInt32(packet, 8, (uint)TCISampleType.FLOAT32); // sample type
            WriteUInt32(packet, 12, 0);
            WriteUInt32(packet, 16, 0);
            WriteUInt32(packet, 20, (uint)(complexSamples * 2)); // length (interleaved values)
            WriteUInt32(packet, 24, (uint)TCIStreamType.IQ_STREAM); // frame type 0
            WriteUInt32(packet, 28, 2);                    // channels (I/Q)

            if (payloadLen > 0)
            {
                Buffer.BlockCopy(samplePayload, 0, packet, 64, payloadLen);
            }

            return packet;
        }

        public static void WriteUInt32(byte[] buffer, int offset, uint value)
        {
            buffer[offset] = (byte)(value & 0xFF);
            buffer[offset + 1] = (byte)((value >> 8) & 0xFF);
            buffer[offset + 2] = (byte)((value >> 16) & 0xFF);
            buffer[offset + 3] = (byte)((value >> 24) & 0xFF);
        }

        public static byte[] MakeWebSocketBinaryFrame(byte[] payload)
        {
            int length = payload != null ? payload.Length : 0;
            int headerLen = 2;
            if (length > 125 && length <= 65535) headerLen = 4;
            else if (length > 65535) headerLen = 10;

            byte[] frame = new byte[headerLen + length];
            frame[0] = 0x82; // Binary, FIN set

            if (length <= 125)
            {
                frame[1] = (byte)length;
            }
            else if (length <= 65535)
            {
                frame[1] = 126;
                frame[2] = (byte)((length >> 8) & 0xFF);
                frame[3] = (byte)(length & 0xFF);
            }
            else
            {
                frame[1] = 127;
                for (int i = 0; i < 8; i++)
                {
                    frame[2 + i] = (byte)((length >> (56 - 8 * i)) & 0xFF);
                }
            }

            if (length > 0)
            {
                Buffer.BlockCopy(payload, 0, frame, headerLen, length);
            }

            return frame;
        }

        public static byte[] MakeWebSocketTextFrame(string message)
        {
            byte[] payload = Encoding.UTF8.GetBytes(message);
            int length = payload.Length;
            int headerLen = 2;
            if (length > 125 && length <= 65535) headerLen = 4;
            else if (length > 65535) headerLen = 10;

            byte[] frame = new byte[headerLen + length];
            frame[0] = 0x81; // Text, FIN set

            if (length <= 125)
            {
                frame[1] = (byte)length;
            }
            else if (length <= 65535)
            {
                frame[1] = 126;
                frame[2] = (byte)((length >> 8) & 0xFF);
                frame[3] = (byte)(length & 0xFF);
            }
            else
            {
                frame[1] = 127;
                for (int i = 0; i < 8; i++)
                {
                    frame[2 + i] = (byte)((length >> (56 - 8 * i)) & 0xFF);
                }
            }

            Buffer.BlockCopy(payload, 0, frame, headerLen, length);
            return frame;
        }

        public static byte[] BuildChronoPayload(int receiver, int sampleRate, TCISampleType sampleType, int length, int channels)
        {
            byte[] packet = new byte[64];
            WriteUInt32(packet, 0, (uint)receiver);
            WriteUInt32(packet, 4, (uint)sampleRate);
            WriteUInt32(packet, 8, (uint)sampleType);
            WriteUInt32(packet, 12, 0);
            WriteUInt32(packet, 16, 0);
            WriteUInt32(packet, 20, (uint)length);
            WriteUInt32(packet, 24, (uint)TCIStreamType.TX_CHRONO);
            WriteUInt32(packet, 28, (uint)channels);
            return packet;
        }

        public static int GetBytesPerSample(TCISampleType sampleType)
        {
            switch (sampleType)
            {
                case TCISampleType.INT16: return 2;
                case TCISampleType.INT24: return 3;
                case TCISampleType.INT32:
                case TCISampleType.FLOAT32:
                default:
                    return 4;
            }
        }

        public static float[] DecodeSamples(byte[] payload, int offset, int count, TCISampleType sampleType)
        {
            float[] samples = new float[count];
            for (int i = 0; i < count; i++)
            {
                switch (sampleType)
                {
                    case TCISampleType.INT16:
                        short s16 = BitConverter.ToInt16(payload, offset);
                        samples[i] = s16 / 32768.0f;
                        offset += 2;
                        break;
                    case TCISampleType.INT24:
                        int s24 = (payload[offset] | (payload[offset + 1] << 8) | (payload[offset + 2] << 16));
                        if ((s24 & 0x800000) != 0) s24 |= unchecked((int)0xFF000000);
                        samples[i] = s24 / 8388608.0f;
                        offset += 3;
                        break;
                    case TCISampleType.INT32:
                        samples[i] = BitConverter.ToInt32(payload, offset) / 2147483648.0f;
                        offset += 4;
                        break;
                    case TCISampleType.FLOAT32:
                    default:
                        samples[i] = BitConverter.ToSingle(payload, offset);
                        offset += 4;
                        break;
                }
            }
            return samples;
        }

        public static double[] ConvertStreamSamplesToComplex(float[] samples, int channels)
        {
            if (channels < 1) channels = 1;
            int complexSamples = channels <= 1 ? samples.Length : samples.Length / channels;
            double[] complex = new double[complexSamples * 2];
            if (channels == 1)
            {
                for (int i = 0; i < complexSamples; i++)
                {
                    double val = samples[i];
                    complex[2 * i] = val;
                    complex[2 * i + 1] = val;
                }
            }
            else
            {
                for (int i = 0, j = 0; i < complexSamples; i++, j += channels)
                {
                    complex[2 * i] = samples[j];
                    complex[2 * i + 1] = samples[j + 1];
                }
            }
            return complex;
        }
    }

    public sealed class HeadlessTciClientHandler
    {
        private readonly HeadlessTciServer _server;
        private readonly TcpClient _client;
        private NetworkStream _stream;
        private Thread _thread;
        private Thread _sendThread;
        private volatile bool _stop = false;
        private bool _handshakeDone = false;
        private readonly bool[] _wantsAudio = new bool[2];
        // Branch G: per-client IQ stream request state
        private readonly bool[] _wantsIQ = new bool[2];
        // H2: this client's TCI RX-tag claim on the server's base receiver.
        private bool _rxClaimActive = false;
        // Branch G: IQ rate cap for headless ports (configurable via iq_samplerate cmd).
        // 96000 keeps bandwidth at ~0.77 MB/s per streaming receiver.
        public int IQSampleRate { get; private set; } = 96000;
        // Branch G: S-meter/sensors state
        private bool _rxSensorsEnabled = false;
        private int _rxSensorsIntervalMs = 500;
        private double _sMeterAccumSquared = 0.0;
        private int _sMeterSampleCount = 0;
        private long _lastSensorSendTicks = 0;

        // Dedicated outbound frame queue and background sender thread.
        // Guarantees network TCP writes NEVER block the real-time DSP audio callback thread.
        private readonly Queue<byte[]> _outboundFrames = new Queue<byte[]>();
        // Branch G fix: control frames (pong) bypass the data queue entirely
        private readonly Queue<byte[]> _controlFrames = new Queue<byte[]>();
        private readonly object _outboundLock = new object();
        private readonly AutoResetEvent _outboundEvent = new AutoResetEvent(false);
        private readonly object _sendLock = new object();

        public int AudioStreamSamples { get; private set; } = 2048;
        public int AudioStreamChannels { get; private set; } = 2;
        internal TCISampleType AudioSampleType { get; private set; } = TCISampleType.FLOAT32;
        public int AudioSampleRate { get; private set; } = 48000;
        public long AudioPacketsSent { get; private set; } = 0;

        private volatile bool _isTransmitting = false;
        // Branch G: per-client mute
        private volatile bool _clientMuted = false;
        public bool IsTransmitting => _isTransmitting;
        public int TxStreamAudioBufferingMs { get; private set; } = 100;
        private bool _seenModernTxAudioNegotiation = false;

        private const int MAX_TX_AUDIO_QUEUE_BLOCKS = 32;
        private const int MAX_TX_AUDIO_QUEUE_COMPLEX_SAMPLES = 65536;
        private readonly Queue<TCIQueuedTxAudio> _txAudioQueue = new Queue<TCIQueuedTxAudio>();
        private readonly object _txQueueLock = new object();
        private int _txQueuedComplexSamples = 0;

        // Circular ring buffer for audio accumulation (zero heap allocations & zero array-copy shifts during streaming)
        private const int RING_BUFFER_SIZE = 32768;
        private readonly float[] _ringLeft = new float[RING_BUFFER_SIZE];
        private readonly float[] _ringRight = new float[RING_BUFFER_SIZE];
        private int _audioBufRead = 0;
        private int _audioBufWrite = 0;
        private int _audioBufCount = 0;
        private readonly object _audioLock = new object();

        public HeadlessTciClientHandler(HeadlessTciServer server, TcpClient client)
        {
            _server = server;
            _client = client;
        }

        // P1: the headless TX/filter/station/band commands drive the same console
        // state as the 50001 server. Marshal to the console thread when needed.
        private T HOnUi<T>(Func<Console, T> fn, T fallback = default(T))
        {
            try
            {
                Console c = HeadlessTciManager.Instance.Console;
                if (c == null) return fallback;
                if (c.InvokeRequired) return (T)c.Invoke(fn, c);
                return fn(c);
            }
            catch { return fallback; }
        }

        private void HOnUi(Action<Console> fn)
        {
            try
            {
                Console c = HeadlessTciManager.Instance.Console;
                if (c == null) return;
                if (c.InvokeRequired) c.Invoke(fn, c); else fn(c);
            }
            catch { }
        }

        private static bool HParseOnOff(string[] args, out bool want)
        {
            want = false;
            if (args == null || args.Length < 1) return false;
            string v = args[0].Trim().ToLowerInvariant();
            if (v == "on" || v == "true" || v == "1") { want = true; return true; }
            if (v == "off" || v == "false" || v == "0") { want = false; return true; }
            return false;
        }

        private void HSendStationState()
        {
            int open = 0, known = 0, operate = 0, pa = 0, autotune = 0, heating = 0, cooling = 0, ptt = 0, fault = 0;
            HOnUi(c =>
            {
                AmpLanController a = c.AmpLanControllerInstance;
                if (a != null)
                {
                    open = a.IsOpen ? 1 : 0; known = a.StateKnown ? 1 : 0;
                    operate = a.IsOperate ? 1 : 0; pa = a.PaOn ? 1 : 0;
                    autotune = a.IsAutoTune ? 1 : 0; heating = a.IsHeating ? 1 : 0;
                    cooling = a.IsCooling ? 1 : 0; ptt = a.IsPtt ? 1 : 0;
                    fault = a.FaultFresh ? 1 : 0;
                }
            });
            _server.BroadcastText($"amp_state:{open},{known},{operate},{pa},{autotune},{heating},{cooling},{ptt},{fault};");
            int link = 0, relay = 0, relayActual = 0, pwrcycle = 0, pttin = 0, debounce = 0;
            HOnUi(c =>
            {
                MfjRelayController m = c.MfjRelayInstance;
                link = (m != null && m.LinkOpen) ? 1 : 0;
                relay = c.H1MfjRelayEnabled ? 1 : 0;
                relayActual = (m != null && m.RelayOn) ? 1 : 0;
                pwrcycle = c.H1MfjPwrCycleEnabled ? 1 : 0;
                pttin = c.H1MfjPttInEnabled ? 1 : 0;
                debounce = c.H1MfjPttInDebounceMs;
            });
            _server.BroadcastText($"mfj_state:{link},{relay},{relayActual},{pwrcycle},{pttin},{debounce};");
        }

        private void HSendBand(int rx, string name)
        {
            _server.BroadcastText($"band:{rx},{name};");
        }

        // P2: the transmit frequency this headless slice resolves to (main or its
        // sub VFO, per the per-port TX source), in both 50001 frame shapes.
        private void HSendTxFrequency()
        {
            int rxS = _server.BaseRxIndex;
            var sl = HeadlessSliceManager.Instance.GetSlice(rxS);
            if (sl == null) return;
            bool useSub = TxArbiter.GetRxTxSource(rxS);
            double txMHz = TxArbiter.TxFrequencyFor(rxS, sl.FrequencyMHz);
            long hz = (long)Math.Round(txMHz * 1e6);
            Band band = Band.FIRST;
            try { band = BandStackManager.GetNearestBandForFrequency(txMHz, false, false); } catch { }
            string b = band != Band.FIRST ? BandStackManager.BandToString(band).ToLowerInvariant() : "b0m";
            SendTextFrame($"tx_frequency:{hz};");
            SendTextFrame($"tx_frequency_ex:{hz},{b},{(rxS == 1 ? "true" : "false")},{(useSub ? "true" : "false")};");
        }

        public bool WantsAudio(int trx)
        {
            if (trx < 0 || trx > 1) return false;
            return _wantsAudio[trx];
        }

        // Branch G
        public bool WantsIQ(int trx)
        {
            if (trx < 0 || trx > 1) return false;
            return _wantsIQ[trx];
        }

        public void OnPreempted()
        {
            _isTransmitting = false;
            ClearQueuedTxAudio();
        }

        public void ClearQueuedTxAudio()
        {
            lock (_txQueueLock)
            {
                _txAudioQueue.Clear();
                _txQueuedComplexSamples = 0;
            }
        }

        // Branch G: send rx_sensors frame computed from accumulated audio RMS.
        // Level is reported in dBFS relative to full scale (0 dBFS = clipping),
        // matching the convention where stronger signal = higher (less negative) value.
        private void SendSMeterFrame()
        {
            // H2 fix: report WDSP's per-channel meters like 50001 instead of the
            // RMS of the selected TCI audio mix. The old audio-RMS frame put the
            // SUB level under the main bar when Audio=Sub and gave the sub bar no
            // source at all, so the sub S meter was always flat. Channel 0 = VFO A,
            // channel 1 = the sub VFO. Audio RMS stays as a fallback if WDSP has
            // no reading yet.
            int rxS = _server.BaseRxIndex;
            double audioDbfs = -160.0;
            bool haveAudio = false;
            lock (_audioLock)
            {
                if (_sMeterSampleCount > 0)
                {
                    double meanSq = _sMeterAccumSquared / _sMeterSampleCount;
                    double rmsLevel = Math.Sqrt(meanSq);
                    audioDbfs = 20.0 * Math.Log10(rmsLevel);
                    if (double.IsNaN(audioDbfs) || double.IsInfinity(audioDbfs)) audioDbfs = -160.0;
                    if (audioDbfs < -160.0) audioDbfs = -160.0;
                    if (audioDbfs > 0.0) audioDbfs = 0.0;
                    haveAudio = true;
                }
                _sMeterAccumSquared = 0.0;
                _sMeterSampleCount = 0;
            }

            double mainPk = -400.0;
            double mainAv = -400.0;
            try
            {
                // direct channel (2*rx) - WDSP.CalculateRXMeter's id() only covers rx 0..1
                mainPk = WDSP.GetRXAMeter(2 * rxS, WDSP.rxaMeterType.RXA_S_PK);
                mainAv = WDSP.GetRXAMeter(2 * rxS, WDSP.rxaMeterType.RXA_S_AV);
            }
            catch { }
            if (double.IsNaN(mainPk) || mainPk < -200.0)
            {
                mainPk = haveAudio ? audioDbfs : -400.0;
                mainAv = mainPk;
            }
            if (double.IsNaN(mainAv) || mainAv < -200.0) mainAv = mainPk;

            SendTextFrame(string.Format(System.Globalization.CultureInfo.InvariantCulture,
                "rx_sensors:0,{0:F1};", mainPk));
            SendTextFrame(string.Format(System.Globalization.CultureInfo.InvariantCulture,
                "rx_channel_sensors:0,0,{0:F1};", mainPk));
            SendTextFrame(string.Format(System.Globalization.CultureInfo.InvariantCulture,
                "rx_channel_sensors_ex:0,0,{0:F1},{1:F1},{2:F1};", mainPk, mainAv, mainPk));

            if (HeadlessSubRX.IsEnabled(rxS))
            {
                double subPk = -400.0;
                double subAv = -400.0;
                try
                {
                    subPk = WDSP.GetRXAMeter(2 * rxS + 1, WDSP.rxaMeterType.RXA_S_PK);
                    subAv = WDSP.GetRXAMeter(2 * rxS + 1, WDSP.rxaMeterType.RXA_S_AV);
                }
                catch { }
                if (!double.IsNaN(subPk) && subPk >= -200.0)
                {
                    if (double.IsNaN(subAv) || subAv < -200.0) subAv = subPk;
                    SendTextFrame(string.Format(System.Globalization.CultureInfo.InvariantCulture,
                        "rx_channel_sensors:0,1,{0:F1};", subPk));
                    SendTextFrame(string.Format(System.Globalization.CultureInfo.InvariantCulture,
                        "rx_channel_sensors_ex:0,1,{0:F1},{1:F1},{2:F1};", subPk, subAv, subPk));
                }
            }
        }

        public void SendTxChrono(int receiver)
        {
            if (_stop || !_handshakeDone) return;
            int sampleRate = AudioSampleRate;
            int samples = AudioStreamSamples;
            int channels = AudioStreamChannels;
            TCISampleType sampleType = AudioSampleType;
            int requestLength = _seenModernTxAudioNegotiation ? samples * Math.Max(1, channels) : samples;
            byte[] payload = HeadlessTciServer.BuildChronoPayload(receiver, sampleRate, sampleType, requestLength, channels);
            byte[] wsFrame = HeadlessTciServer.MakeWebSocketBinaryFrame(payload);
            SendRawBytes(wsFrame);
        }

        public bool TryDequeueTxAudio(out TCIQueuedTxAudio queuedAudio)
        {
            lock (_txQueueLock)
            {
                if (_txAudioQueue.Count > 0)
                {
                    queuedAudio = _txAudioQueue.Dequeue();
                    if (queuedAudio != null)
                    {
                        _txQueuedComplexSamples = Math.Max(0, _txQueuedComplexSamples - Math.Max(0, queuedAudio.ComplexSamples));
                    }
                    return true;
                }
            }
            queuedAudio = null;
            return false;
        }

        public void Start()
        {
            _stream = _client.GetStream();
            _thread = new Thread(ClientLoop)
            {
                IsBackground = true,
                Name = $"HeadlessTciClient_{_server.Port}"
            };
            _thread.Start();

            _sendThread = new Thread(SendLoop)
            {
                IsBackground = true,
                Name = $"HeadlessTciSend_{_server.Port}",
                Priority = ThreadPriority.AboveNormal
            };
            _sendThread.Start();
        }

        private void UpdateTciRxClaim()
        {
            bool on = _wantsAudio[0] || _wantsAudio[1] || _wantsIQ[0] || _wantsIQ[1];
            if (on == _rxClaimActive) return;
            _rxClaimActive = on;
            Console host = HeadlessTciManager.Instance.Console;
            if (host != null) host.H1TciRxClaim(_server.BaseRxIndex, on);
        }

        public void Close()
        {
            _stop = true;
            _isTransmitting = false;
            ClearQueuedTxAudio();
            _outboundEvent.Set();
            try { _stream?.Close(); } catch { }
            try { _client?.Close(); } catch { }
            lock (_outboundLock)
            {
                _outboundFrames.Clear();
            }
            lock (_audioLock)
            {
                _audioBufCount = 0;
                _audioBufRead = 0;
                _audioBufWrite = 0;
            }
            // Branch G: stop IQ streaming state on disconnect
            _wantsIQ[0] = false;
            _wantsIQ[1] = false;
            _wantsAudio[0] = false;
            _wantsAudio[1] = false;
            UpdateTciRxClaim();
        }

        private void SendLoop()
        {
            TciLog.Log($"[HeadlessTCI] SendLoop started");
            long dbg_sent = 0;
            try
            {
            while (!_stop && _client.Connected)
            {
                byte[] frame = null;
                lock (_outboundLock)
                {
                    if (_controlFrames.Count > 0)
                    {
                        frame = _controlFrames.Dequeue();   // control first, always
                    }
                    else if (_outboundFrames.Count > 0)
                    {
                        frame = _outboundFrames.Dequeue();
                    }
                }

                if (frame != null)
                {
                    try
                    {
                        lock (_sendLock)
                        {
                            _stream.Write(frame, 0, frame.Length);
                        }
                    }
                    catch
                    {
                        Close();
                        break;
                    }
                }
                else
                {
                    _outboundEvent.WaitOne(100);
                }
            }
            }
            finally
            {
                TciLog.Log($"[HeadlessTCI] SendLoop EXITED sent={dbg_sent}");
            }
        }

        public void PublishAudio(int trx, int sampleRate, float[] left, float[] right, int nsamples)
        {
            if (_stop || !_handshakeDone || trx != 0 || _clientMuted || !_wantsAudio[0] || left == null || nsamples <= 0) return;

            int targetRate = AudioSampleRate > 0 ? AudioSampleRate : 48000;
            int packetSamples = AudioStreamSamples > 0 ? AudioStreamSamples : 2048;
            int channels = AudioStreamChannels == 1 ? 1 : 2;
            TCISampleType sampleType = AudioSampleType;

            lock (_audioLock)
            {
                // Discard excess if ring buffer would overflow to preserve low latency without memory growth
                if (_audioBufCount + nsamples > RING_BUFFER_SIZE)
                {
                    int overflow = (_audioBufCount + nsamples) - RING_BUFFER_SIZE;
                    _audioBufRead = (_audioBufRead + overflow) % RING_BUFFER_SIZE;
                    _audioBufCount -= overflow;
                }

                for (int i = 0; i < nsamples; i++)
                {
                    _ringLeft[_audioBufWrite] = left[i];
                    _ringRight[_audioBufWrite] = (right != null && i < right.Length) ? right[i] : left[i];
                    _audioBufWrite = (_audioBufWrite + 1) % RING_BUFFER_SIZE;
                    _audioBufCount++;
                }

                while (_audioBufCount >= packetSamples)
                {
                    int interleavedCount = packetSamples * channels;
                    float[] interleaved = new float[interleavedCount];

                    if (channels == 1)
                    {
                        for (int i = 0; i < packetSamples; i++)
                        {
                            int idx = (_audioBufRead + i) % RING_BUFFER_SIZE;
                            interleaved[i] = _ringLeft[idx];
                        }
                    }
                    else
                    {
                        for (int i = 0; i < packetSamples; i++)
                        {
                            int idx = (_audioBufRead + i) % RING_BUFFER_SIZE;
                            interleaved[2 * i] = _ringLeft[idx];
                            interleaved[2 * i + 1] = _ringRight[idx];
                        }
                    }

                    _audioBufRead = (_audioBufRead + packetSamples) % RING_BUFFER_SIZE;
                    _audioBufCount -= packetSamples;

                    byte[] encoded = HeadlessTciServer.EncodeAudioSamples(interleaved, sampleType);
                    byte[] payload = HeadlessTciServer.BuildAudioPayload(0, targetRate, sampleType, interleavedCount, channels, encoded);
                    byte[] wsFrame = HeadlessTciServer.MakeWebSocketBinaryFrame(payload);

                    SendRawBytes(wsFrame);
                    AudioPacketsSent++;

                    // Branch G: accumulate RMS for S-meter reporting
                    if (_rxSensorsEnabled)
                    {
                        double sumSq = 0;
                        for (int i = 0; i < packetSamples * 2; i++) { double v = interleaved[i]; sumSq += v * v; }
                        _sMeterAccumSquared += sumSq;
                        _sMeterSampleCount += interleavedCount;
                    }
                }
            }
        }

        // Branch G: publish an IQ block to this client if it has requested IQ streaming.
        // IQ is float32 interleaved I/Q at IQSampleRate. Frames are streamed directly
        // (no rebuffering) - the native pipeline already produces fixed-size blocks.
        public void PublishIQ(int trx, int sampleRate, float[] interleavedIQ, int complexSamples)
        {
            if (_stop || !_handshakeDone || trx != 0 || !_wantsIQ[0] || interleavedIQ == null || complexSamples <= 0) return;

            // Resample if the native rate differs from the negotiated IQ rate
            float[] payloadSamples = interleavedIQ;
            int outRate = sampleRate;
            if (sampleRate != IQSampleRate && IQSampleRate > 0)
            {
                // Simple linear resample of interleaved IQ (pairs)
                int inComplex = complexSamples;
                int outComplex = (int)((long)inComplex * IQSampleRate / sampleRate);
                if (outComplex <= 0) return;
                float[] rs = new float[outComplex * 2];
                double step = (double)inComplex / outComplex;
                for (int i = 0; i < outComplex; i++)
                {
                    double pos = i * step;
                    int idx = (int)pos;
                    if (idx >= inComplex - 1) idx = inComplex - 2;
                    if (idx < 0) idx = 0;
                    double frac = pos - idx;
                    rs[2 * i] = (float)(interleavedIQ[2 * idx] + (interleavedIQ[2 * (idx + 1)] - interleavedIQ[2 * idx]) * frac);
                    rs[2 * i + 1] = (float)(interleavedIQ[2 * idx + 1] + (interleavedIQ[2 * idx + 3] - interleavedIQ[2 * idx + 1]) * frac);
                }
                payloadSamples = rs;
                complexSamples = outComplex;
                outRate = IQSampleRate;
            }

            byte[] encoded = HeadlessTciServer.EncodeAudioSamples(payloadSamples, TCISampleType.FLOAT32);
            byte[] payload = HeadlessTciServer.BuildIQPayload(trx, outRate, complexSamples, encoded);
            byte[] wsFrame = HeadlessTciServer.MakeWebSocketBinaryFrame(payload);
            SendRawBytes(wsFrame);
        }

        public void SendRawBytes(byte[] bytes)
        {
            if (_stop || !_handshakeDone || bytes == null || bytes.Length == 0) return;
            lock (_outboundLock)
            {
                // Cap queue at 32 frames (~1.3s of audio) to prevent memory growth if client network lags
                if (_outboundFrames.Count >= 32)
                {
                    _outboundFrames.Dequeue(); // Drop oldest frame to maintain low real-time latency
                }
                _outboundFrames.Enqueue(bytes);
            }
            _outboundEvent.Set();
        }

        // Branch G fix: control frames (pong) must never be queued behind or dropped
        // by the audio/IQ flood. They use a separate queue drained first by SendLoop.
        private void SendControlFrameDirect(byte[] bytes)
        {
            if (_stop || bytes == null || bytes.Length == 0) return;
            lock (_outboundLock)
            {
                _controlFrames.Enqueue(bytes);
            }
            _outboundEvent.Set();
        }

        public void SendTextFrame(string message)
        {
            if (_stop || !_handshakeDone || string.IsNullOrEmpty(message)) return;
            byte[] frame = HeadlessTciServer.MakeWebSocketTextFrame(message);
            // Branch H1 fix: text (state/echo/probe) must NEVER be dropped by the
            // audio/IQ flood - route through the priority control queue. The old
            // path put text in the same 32-frame queue as binary frames, where
            // streaming traffic pushed it out - clients silently lost state
            // echoes (e.g. sub_mode), breaking the GUI state machine.
            SendControlFrameDirect(frame);
        }

        private void ClientLoop()
        {
            byte[] buffer = new byte[8192];
            var streamBuffer = new List<byte>();

            try
            {
                while (!_stop && _client.Connected)
                {
                    int bytesRead = _stream.Read(buffer, 0, buffer.Length);
                    if (bytesRead <= 0) { TciLog.Log($"[HeadlessTCI] Read returned {bytesRead} - closing"); break; }

                    if (!_handshakeDone)
                    {
                        string request = Encoding.UTF8.GetString(buffer, 0, bytesRead);
                        if (request.Contains("Sec-WebSocket-Key"))
                        {
                            PerformHandshake(request);
                            _handshakeDone = true;
                            SendInitialBanner();
                        }
                    }
                    else
                    {
                        for (int i = 0; i < bytesRead; i++) streamBuffer.Add(buffer[i]);
                        ProcessWebSocketFrames(streamBuffer);
                    }

                    // Branch G: periodic S-meter reporting
                    if (_rxSensorsEnabled && _wantsAudio[0])
                    {
                        long now = DateTime.UtcNow.Ticks;
                        if (_lastSensorSendTicks == 0 || (now - _lastSensorSendTicks) >= _rxSensorsIntervalMs * TimeSpan.TicksPerMillisecond)
                        {
                            _lastSensorSendTicks = now;
                            SendSMeterFrame();
                        }
                    }
                }
            }
            catch (Exception ex)
            {
                TciLog.Log($"[HeadlessTCI] ClientLoop EXCEPTION: {ex.GetType().Name}: {ex.Message}");
            }
            finally
            {
                TciLog.Log($"[HeadlessTCI] ClientLoop EXITED");
                // Release any active TX if this client was transmitting
                int rx = _server.BaseRxIndex;
                if (TxArbiter.Instance.ActiveDigitalRx == rx)
                {
                    TxArbiter.Instance.ReleaseDigitalTx(rx);
                }

                _server.RemoveClient(this);
                // Branch G fix: release IQ-only slice activation if no IQ clients remain
                if (!_server.IsTrxStreamingIQ(0))
                {
                    HeadlessSliceManager.Instance.DeactivateIQ(_server.BaseRxIndex);
                }
            }
        }

        private void PerformHandshake(string request)
        {
            string key = Regex.Match(request, "Sec-WebSocket-Key: (.*)").Groups[1].Value.Trim();
            string fullKey = key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";
            byte[] hash = SHA1.Create().ComputeHash(Encoding.UTF8.GetBytes(fullKey));
            string acceptKey = Convert.ToBase64String(hash);

            byte[] response = Encoding.UTF8.GetBytes(
                "HTTP/1.1 101 Switching Protocols\r\n" +
                "Connection: Upgrade\r\n" +
                "Upgrade: websocket\r\n" +
                "Sec-WebSocket-Accept: " + acceptKey + "\r\n\r\n");

            lock (_sendLock)
            {
                _stream.Write(response, 0, response.Length);
            }
        }

        private void SendInitialBanner()
        {
            // Send discrete WebSocket text frames for each parameter, exactly matching TCIServer.cs
            SendTextFrame("protocol:ExpertSDR3,2.0;");
            SendTextFrame("device:SunSDR2PRO;");
            SendTextFrame("receive_only:false;");
            SendTextFrame("trx_count:1;");
            SendTextFrame("channels_count:1;");
            SendTextFrame("vfo_limits:0,61440000;");
            SendTextFrame("if_limits:-24000,24000;");
            SendTextFrame("modulations_list:AM,SAM,DSB,LSB,USB,CWL,CWU,FM,DIGL,DIGU,DRM,SPEC;");
            SendTextFrame($"iq_samplerate:{IQSampleRate};");
            SendTextFrame("audio_samplerate:48000;");
            SendTextFrame("audio_stream_sample_type:float32;");
            SendTextFrame("audio_stream_channels:2;");
            SendTextFrame("audio_stream_samples:2048;");
            SendTextFrame("tx_stream_audio_buffering:100;");

            int rx = _server.BaseRxIndex;
            var slice = HeadlessSliceManager.Instance.GetSlice(rx);
            long freqHz = slice != null ? (long)(slice.FrequencyMHz * 1e6) : 14074000;
            string modeStr = slice != null ? HeadlessTciManager.ModeToString(slice.Mode) : "DIGU";
            int low = slice != null ? slice.FilterLow : 300;
            int high = slice != null ? slice.FilterHigh : 3000;

            SendTextFrame($"vfo:0,0,{freqHz};");
            SendTextFrame($"vfo:0,1,{freqHz};");
            SendTextFrame("if:0,0,0;");
            SendTextFrame("if:0,1,0;");
            SendTextFrame($"modulation:0,{modeStr};");
            SendTextFrame($"rx_filter_band:0,{low},{high};");
            SendTextFrame("rx_channel_enable:0,0,true;");
            SendTextFrame("rx_channel_enable:0,1,false;");
            SendTextFrame("rx_enable:0,true;");
            SendTextFrame("tx_enable:0,true;");
            SendTextFrame("split_enable:0,false;");
            SendTextFrame("rit_enable:0,false;");
            SendTextFrame("xit_enable:0,false;");
            SendTextFrame("lock:0,false;");
            SendTextFrame("sql_enable:0,false;");
            SendTextFrame("trx:0,false;");
            SendTextFrame("drive:0,100;");
            SendTextFrame("tune_drive:0,100;");

            SendTextFrame("mute:false;");
            SendTextFrame("start;");
            SendTextFrame("ready;");
        }

        private void ProcessWebSocketFrames(List<byte> bytes)
        {
            while (bytes.Count >= 2)
            {
                bool fin = (bytes[0] & 0x80) != 0;
                int opcode = bytes[0] & 0x0F;
                bool masked = (bytes[1] & 0x80) != 0;
                int payloadLen = bytes[1] & 0x7F;
                int headerLen = 2;

                if (payloadLen == 126)
                {
                    if (bytes.Count < 4) return;
                    payloadLen = (bytes[2] << 8) | bytes[3];
                    headerLen = 4;
                }
                else if (payloadLen == 127)
                {
                    if (bytes.Count < 10) return;
                    payloadLen = (int)BitConverter.ToInt64(new byte[] { bytes[9], bytes[8], bytes[7], bytes[6], bytes[5], bytes[4], bytes[3], bytes[2] }, 0);
                    headerLen = 10;
                }

                if (masked) headerLen += 4;
                if (bytes.Count < headerLen + payloadLen) return; // need more data

                byte[] payload = new byte[payloadLen];
                if (masked)
                {
                    int maskOffset = headerLen - 4;
                    byte[] maskKey = new byte[] { bytes[maskOffset], bytes[maskOffset + 1], bytes[maskOffset + 2], bytes[maskOffset + 3] };
                    for (int i = 0; i < payloadLen; i++)
                    {
                        payload[i] = (byte)(bytes[headerLen + i] ^ maskKey[i % 4]);
                    }
                }
                else
                {
                    for (int i = 0; i < payloadLen; i++)
                    {
                        payload[i] = bytes[headerLen + i];
                    }
                }

                bytes.RemoveRange(0, headerLen + payloadLen);

                // Handle Frame by Opcode
                if (opcode == 0x01) // Text
                {
                    string text = Encoding.UTF8.GetString(payload);
                    HandleClientTextCommands(text);
                }
                else if (opcode == 0x02) // Binary
                {
                    HandleClientBinaryFrame(payload);
                }
                else if (opcode == 0x08) // Close
                {
                    Close();
                    return;
                }
                else if (opcode == 0x09) // Ping
                {
                    // Branch G fix: pong must bypass the data queue (see note below)
                    System.Diagnostics.Debug.WriteLine("[HeadlessTCI] PING from client");
                    TciLog.Log("[HeadlessTCI] PING from client");
                    byte[] pong = new byte[] { 0x8A, 0x00 };
                    SendControlFrameDirect(pong);
                }
            }
        }

        private void HandleClientBinaryFrame(byte[] payload)
        {
            if (payload == null || payload.Length < 64) return;

            int receiver = BitConverter.ToInt32(payload, 0);
            int sampleRate = BitConverter.ToInt32(payload, 4);
            TCISampleType sampleType = (TCISampleType)BitConverter.ToUInt32(payload, 8);
            int length = BitConverter.ToInt32(payload, 20);
            TCIStreamType streamType = (TCIStreamType)BitConverter.ToUInt32(payload, 24);
            int headerChannels = BitConverter.ToInt32(payload, 28);

            if (streamType != TCIStreamType.TX_AUDIO_STREAM || length <= 0) return;

            int bytesPerSample = HeadlessTciServer.GetBytesPerSample(sampleType);
            int dataOffset = 64;
            int actualDataBytes = payload.Length - dataOffset;
            if (actualDataBytes < bytesPerSample) return;

            int actualValueCount = actualDataBytes / bytesPerSample;
            int channels;
            int decodedValueCount;
            bool modernHeader = (headerChannels == 1 || headerChannels == 2);

            if (modernHeader)
            {
                channels = headerChannels;
                decodedValueCount = Math.Min(length, actualValueCount);
                if (channels > 1) decodedValueCount -= decodedValueCount % channels;
            }
            else
            {
                if (actualValueCount >= length * 2) channels = 2;
                else channels = 1;
                decodedValueCount = Math.Min(length, actualValueCount);
                if (channels > 1) decodedValueCount -= decodedValueCount % channels;
            }

            if (decodedValueCount <= 0) return;

            float[] decoded = HeadlessTciServer.DecodeSamples(payload, dataOffset, decodedValueCount, sampleType);
            for (int i = 0; i < decoded.Length; i++)
            {
                float sample = decoded[i];
                if (float.IsNaN(sample) || float.IsInfinity(sample)) decoded[i] = 0.0f;
                else if (sample > 4.0f) decoded[i] = 4.0f;
                else if (sample < -4.0f) decoded[i] = -4.0f;
            }

            int complexSamples = channels <= 1 ? decoded.Length : decoded.Length / channels;

            TCIQueuedTxAudio queuedAudio = new TCIQueuedTxAudio()
            {
                Receiver = receiver,
                SampleRate = sampleRate,
                SampleType = sampleType,
                Channels = channels,
                ComplexSamples = complexSamples,
                Samples = HeadlessTciServer.ConvertStreamSamplesToComplex(decoded, channels)
            };

            lock (_txQueueLock)
            {
                while (_txAudioQueue.Count >= MAX_TX_AUDIO_QUEUE_BLOCKS ||
                       (_txQueuedComplexSamples + queuedAudio.ComplexSamples) > MAX_TX_AUDIO_QUEUE_COMPLEX_SAMPLES)
                {
                    if (_txAudioQueue.Count == 0) break;
                    TCIQueuedTxAudio dropped = _txAudioQueue.Dequeue();
                    if (dropped != null)
                        _txQueuedComplexSamples = Math.Max(0, _txQueuedComplexSamples - Math.Max(0, dropped.ComplexSamples));
                }

                _txAudioQueue.Enqueue(queuedAudio);
                _txQueuedComplexSamples += Math.Max(0, queuedAudio.ComplexSamples);
            }
        }

        private void HandleClientTextCommands(string fullText)
        {
            try
            {
                HandleClientTextCommandsInner(fullText);
            }
            catch (Exception ex)
            {
                // Branch H1: one bad command must never kill the client loop
                TciLog.Log($"[HeadlessTCI] command exception: {ex.GetType().Name}: {ex.Message}");
            }
        }

        private void HandleClientTextCommandsInner(string fullText)
        {
            if (string.IsNullOrWhiteSpace(fullText)) return;
            string[] commands = fullText.Split(new char[] { ';' }, StringSplitOptions.RemoveEmptyEntries);

            foreach (var rawCmd in commands)
            {
                string cmd = rawCmd.Trim();
                if (string.IsNullOrEmpty(cmd)) continue;

                string[] parts = cmd.Split(new char[] { ':' }, 2);
                string name = parts[0].ToLowerInvariant().Trim();
                string[] args = parts.Length > 1 ? parts[1].Split(',') : Array.Empty<string>();

                switch (name)
                {
                    case "audio_start":
                        _wantsAudio[0] = true;
                        _wantsAudio[1] = true;
                        UpdateTciRxClaim();
                        HeadlessSliceManager.Instance.ActivateAudio(_server.BaseRxIndex);
                        SendTextFrame("audio_start:0;");
                        break;

                    case "audio_stop":
                        _wantsAudio[0] = false;
                        _wantsAudio[1] = false;
                        UpdateTciRxClaim();
                        lock (_audioLock)
                        {
                            _audioBufCount = 0;
                            _audioBufRead = 0;
                            _audioBufWrite = 0;
                        }
                        SendTextFrame("audio_stop:0;");
                        if (!HeadlessTciManager.Instance.IsAnyClientStreaming(_server.BaseRxIndex))
                        {
                            HeadlessSliceManager.Instance.DeactivateAudio(_server.BaseRxIndex);
                        }
                        break;

                    case "vfo":
                        // Branch H1: vfo:1,0,<hz> = VFO B (subrx) tuning
                        if (args.Length >= 3 && args[0] == "1")
                        {
                            if (double.TryParse(args[2], System.Globalization.NumberStyles.Any, System.Globalization.CultureInfo.InvariantCulture, out double subFreqHz))
                            {
                                int rxS = _server.BaseRxIndex;
                                if (HeadlessSubRX.IsEnabled(rxS))
                                {
                                    HeadlessSubRX.SetFreq(rxS, (long)subFreqHz);
                                    _server.BroadcastText($"vfo:1,0,{subFreqHz:0};");
                                }
                                else SendTextFrame("subrx:0,false;");
                            }
                            break;
                        }
                        if (args.Length >= 3)
                        {
                            if (double.TryParse(args[2], System.Globalization.NumberStyles.Any, System.Globalization.CultureInfo.InvariantCulture, out double freqHz))
                            {
                                int rx = _server.BaseRxIndex;
                                double newFreqMHz = freqHz / 1e6;
                                double effCenter = HeadlessSliceManager.Instance.SetVFOA(rx, newFreqMHz);
                                if (TxArbiter.Instance.ActiveDigitalRx == rx)
                                {
                                    TxArbiter.Instance.UpdateDigitalTxFrequency(rx, newFreqMHz);
                                }
                                _server.BroadcastText($"vfo:0,0,{freqHz:0};");
                                long centerHz = (long)(effCenter * 1e6);
                                _server.BroadcastText($"dds:0,{centerHz:0};");
                            }
                        }
                        else if (args.Length >= 2)
                        {
                            int rx = _server.BaseRxIndex;
                            var slice = HeadlessSliceManager.Instance.GetSlice(rx);
                            long freqHz = slice != null ? (long)(slice.FrequencyMHz * 1e6) : 14074000;
                            SendTextFrame($"vfo:0,{args[1]},{freqHz};");
                        }
                        break;

                    case "if":
                        if (args.Length >= 2)
                        {
                            SendTextFrame($"if:0,{args[1]},0;");
                        }
                        break;

                    // Branch G: DDS (panadapter center) - sets the slice center frequency.
                    // CW Skimmer uses this to learn what frequency range the IQ stream covers.
                    case "dds":
                        // Branch H1: dds sets the hardware centre; VFO A keeps its
                        // absolute frequency (TCIServer 50001 semantics).
                        if (args.Length >= 2 && double.TryParse(args[1], System.Globalization.NumberStyles.Any, System.Globalization.CultureInfo.InvariantCulture, out double ddsHz))
                        {
                            int rxDDS = _server.BaseRxIndex;
                            double ddsMHz = ddsHz / 1e6;
                            double oldCenter = HeadlessSliceManager.Instance.GetDisplayCenterMHz(rxDDS);
                            HeadlessSliceManager.Instance.SetDDCCenter(rxDDS, ddsMHz);
                            _server.BroadcastText($"dds:0,{ddsHz:0};");
                        }
                        else if (args.Length >= 1)
                        {
                            int rxDDS = _server.BaseRxIndex;
                            var sliceDDS = HeadlessSliceManager.Instance.GetSlice(rxDDS);
                            long ddsHzQ = sliceDDS != null ? (long)(sliceDDS.FrequencyMHz * 1e6) : 14074000;
                            SendTextFrame($"dds:0,{ddsHzQ:0};");
                        }
                        break;

                    case "modulation":
                        if (args.Length >= 2)
                        {
                            int rx = _server.BaseRxIndex;
                            DSPMode mode = HeadlessTciManager.ParseDSPMode(args[1]);
                            HeadlessSliceManager.Instance.SetMode(rx, mode);
                            // P1: DSB/DRM/SPEC now reach the headless slice. DRM's
                            // Thetis filter is the DDS-shifted 7000..17000 window; SPEC
                            // disables the filter (full span). Other modes use the
                            // rx_filter_band the client sends.
                            if (mode == DSPMode.DRM)
                            {
                                HeadlessSliceManager.Instance.SetFilter(rx, 7000, 17000);
                            }
                            else if (mode == DSPMode.SPEC)
                            {
                                var slSpec = HeadlessSliceManager.Instance.GetSlice(rx);
                                int specRate = slSpec != null && slSpec.SampleRateHz > 0 ? slSpec.SampleRateHz : 48000;
                                HeadlessSliceManager.Instance.SetFilter(rx, -specRate / 2, specRate / 2);
                            }
                            HeadlessSubRX.MirrorFromMain(rx);           // H1: a following sub takes the mode
                            if (HeadlessSubRX.GetFollow(rx)) BroadcastSubState(rx);   // H1: a client has to see the follower move
                            _server.BroadcastText($"modulation:0,{HeadlessTciManager.ModeToString(mode)};");
                        }
                        else if (args.Length == 1)
                        {
                            int rx = _server.BaseRxIndex;
                            var slice = HeadlessSliceManager.Instance.GetSlice(rx);
                            string modeStr = slice != null ? HeadlessTciManager.ModeToString(slice.Mode) : "DIGU";
                            SendTextFrame($"modulation:0,{modeStr};");
                        }
                        break;

                    case "rx_filter_band":
                        if (args.Length >= 3)
                        {
                            if (int.TryParse(args[1], out int low) && int.TryParse(args[2], out int high))
                            {
                                int rx = _server.BaseRxIndex;
                                HeadlessSliceManager.Instance.SetFilter(rx, low, high);
                                HeadlessSubRX.MirrorFromMain(rx);           // H1: ... and the passband
                                if (HeadlessSubRX.GetFollow(rx)) BroadcastSubState(rx);   // H1: a client has to see the follower move
                                _server.BroadcastText($"rx_filter_band:0,{low},{high};");
                            }
                        }
                        else if (args.Length == 1)
                        {
                            int rx = _server.BaseRxIndex;
                            var slice = HeadlessSliceManager.Instance.GetSlice(rx);
                            int low = slice != null ? slice.FilterLow : 300;
                            int high = slice != null ? slice.FilterHigh : 3000;
                            SendTextFrame($"rx_filter_band:0,{low},{high};");
                        }
                        break;

                    case "ctun":
                        {
                            // Branch H1: client display model for VFO A
                            if (args.Length >= 2 && bool.TryParse(args[1], out bool ct))
                            {
                                HeadlessSliceManager.Instance.SetCtunMode(_server.BaseRxIndex, ct);
                                TciLog.Log($"[HeadlessTCI] rx{_server.BaseRxIndex} ctun={ct}");
                                SendTextFrame($"ctun:0,{ct.ToString().ToLowerInvariant()};");
                            }
                        }
                        break;

                    case "subrx":
                        {
                            // Branch H1: enable/disable the sub-receiver (VFO B) on this port's DDC
                            if (args.Length >= 2 && bool.TryParse(args[1], out bool subOn))
                            {
                                bool ok = HeadlessSubRX.SetEnabled(_server.BaseRxIndex, subOn);
                                try { HeadlessTciManager.Instance.Console?.H1TciRxClaimsRefresh(); } catch { }
                                _server.BroadcastText($"subrx:0,{HeadlessSubRX.IsEnabled(_server.BaseRxIndex).ToString().ToLowerInvariant()};");
                                if (!ok) SendTextFrame("subrx:0,false;");
                            }
                            else
                            {
                                SendTextFrame($"subrx:0,{HeadlessSubRX.IsEnabled(_server.BaseRxIndex).ToString().ToLowerInvariant()};");
                            }
                        }
                        break;

                    case "sub_mode":
                        {
                            // Branch H1 (improvement over Thetis): independent subrx modulation.
                            // Echo only on change - prevents any client echo feedback loop.
                            if (args.Length >= 2)
                            {
                                DSPMode subMode = HeadlessTciManager.ParseDSPMode(args[1]);
                                var st = HeadlessSubRX.Get(_server.BaseRxIndex);
                                if (st.Mode != subMode)
                                {
                                    HeadlessSubRX.ApplyMode(_server.BaseRxIndex, subMode);
                                    _server.BroadcastText($"sub_mode:0,{HeadlessTciManager.ModeToString(subMode)};");
                                }
                                else
                                {
                                    SendTextFrame($"sub_mode:0,{HeadlessTciManager.ModeToString(subMode)};");
                                }
                            }
                        }
                        break;

case "sub_follow":
                        {
                            // H1: the client's "=RXn" - the port-local equivalent of the console's
                            // follow pill: the sub takes this receiver's mode/filter/AGC/etc. and
                            // keeps its own frequency.
                            int frx = _server.BaseRxIndex;
                            if (args.Length >= 2)
                            {
                                string fv = args[1].Trim().ToLowerInvariant();
                                bool fon = fv == "1" || fv == "true" || fv == "on";
                                HeadlessSubRX.SetFollow(frx, fon);
                                SendTextFrame($"sub_follow:0,{(fon ? 1 : 0)};");
                            }
                            else
                            {
                                SendTextFrame($"sub_follow:0,{(HeadlessSubRX.GetFollow(frx) ? 1 : 0)};");
                            }
                        }
                        break;

                    
                    case "sub_agc_mode":
                        {
                            int rxS = _server.BaseRxIndex;
                            var agcSt = HeadlessSubRX.Get(rxS);
                            if (args.Length >= 2)
                            {
                                AGCMode want = HeadlessTciManager.AGCModeFromTciString(args[1]);
                                string tok = HeadlessTciManager.AGCModeToTciString(want);
                                if (agcSt.AgcMode != want)
                                {
                                    agcSt.AgcMode = want;
                                    try { HeadlessSubRX.ApplyAgc(rxS, want, agcSt.AgcGainDb); } catch { }
                                    _server.BroadcastText($"sub_agc_mode:0,{tok};");
                                }
                                else
                                {
                                    SendTextFrame($"sub_agc_mode:0,{tok};");
                                }
                            }
                            else if (args.Length == 1)
                            {
                                SendTextFrame($"sub_agc_mode:0,{HeadlessTciManager.AGCModeToTciString(agcSt.AgcMode)};");
                            }
                        }
                        break;
                    case "sub_agc_gain":
                        {
                            int rxS = _server.BaseRxIndex;
                            var agcSt = HeadlessSubRX.Get(rxS);
                            if (args.Length >= 2 && int.TryParse(args[1], out int hSubAgcGain))
                            {
                                hSubAgcGain = Math.Max(-20, Math.Min(120, hSubAgcGain));
                                agcSt.AgcGainDb = hSubAgcGain;
                                try
                                {
                                    // same rule as 50001: fixed gain in FIXD, AGC top otherwise
                                    if (agcSt.AgcMode == AGCMode.FIXD)
                                        HeadlessSubRX.ApplyAgc(rxS, agcSt.AgcMode, hSubAgcGain);
                                    else
                                        HeadlessSubRX.SetAgcTop(rxS, hSubAgcGain);
                                }
                                catch { }
                                _server.BroadcastText($"sub_agc_gain:0,{hSubAgcGain};");
                            }
                            else if (args.Length == 1)
                            {
                                SendTextFrame($"sub_agc_gain:0,{(int)Math.Round(agcSt.AgcGainDb)};");
                            }
                        }
                        break;
                    case "sub_filter":
                        {
                            if (args.Length >= 3 && int.TryParse(args[1], out int sLow) && int.TryParse(args[2], out int sHigh))
                            {
                                HeadlessSubRX.ApplyFilter(_server.BaseRxIndex, sLow, sHigh);
                                _server.BroadcastText($"sub_filter:0,{sLow},{sHigh};");
                            }
                        }
                        break;

                    case "sub_balance":
                        {
                            // 0.0 = sub left / 0.5 = centred / 1.0 = sub right (main opposite)
                            if (args.Length >= 2 && double.TryParse(args[1], System.Globalization.NumberStyles.Float, System.Globalization.CultureInfo.InvariantCulture, out double bal))
                            {
                                HeadlessSubRX.ApplyBalance(_server.BaseRxIndex, bal);
                                _server.BroadcastText("sub_balance:0," + bal.ToString("0.00", System.Globalization.CultureInfo.InvariantCulture) + ";");
                            }
                        }
                        break;

                    case "sub_nr":
                        {
                            if (args.Length >= 2 && bool.TryParse(args[1], out bool nrOn))
                            {
                                HeadlessSubRX.SetNr(_server.BaseRxIndex, nrOn);
                                _server.BroadcastText($"sub_nr:0,{nrOn.ToString().ToLowerInvariant()};");
                            }
                        }
                        break;
                    case "sub_nr_enable_ex":
                        {
                            if (args.Length >= 3 && bool.TryParse(args[1], out bool nrOn)
                                && int.TryParse(args[2], out int nrMode))
                            {
                                int target = nrOn ? Math.Max(1, Math.Min(4, nrMode)) : 0;
                                HeadlessSubRX.SetNrMode(_server.BaseRxIndex, target);
                                string on = (target > 0).ToString().ToLowerInvariant();
                                _server.BroadcastText($"sub_nr:0,{on};");
                                _server.BroadcastText($"sub_nr_enable_ex:0,{on},{target};");
                            }
                        }
                        break;

                    case "sub_anf":
                        {
                            if (args.Length >= 2 && bool.TryParse(args[1], out bool anfOn))
                            {
                                HeadlessSubRX.SetAnf(_server.BaseRxIndex, anfOn);
                                _server.BroadcastText($"sub_anf:0,{anfOn.ToString().ToLowerInvariant()};");
                            }
                        }
                        break;

                    case "sub_snb":
                        {
                            if (args.Length >= 2 && bool.TryParse(args[1], out bool snbOn))
                            {
                                HeadlessSubRX.SetSnb(_server.BaseRxIndex, snbOn);
                                _server.BroadcastText($"sub_snb:0,{snbOn.ToString().ToLowerInvariant()};");
                            }
                        }
                        break;

                    case "sub_bin":
                        {
                            if (args.Length >= 2 && bool.TryParse(args[1], out bool binOn))
                            {
                                HeadlessSubRX.SetBin(_server.BaseRxIndex, binOn);
                                _server.BroadcastText($"sub_bin:0,{binOn.ToString().ToLowerInvariant()};");
                            }
                        }
                        break;

                    // H1 (user 2026-11-28): the headless receiver's own noise
                    // controls - same command names as the full TCI server.
                    case "rx_nr_enable":
                        {
                            if (args.Length >= 2 && bool.TryParse(args[1], out bool nzOn))
                            {
                                HeadlessSliceManager.Instance.SetSliceNr(_server.BaseRxIndex, nzOn ? 1 : 0);
                                _server.BroadcastText($"rx_nr_enable:{args[0]},{nzOn.ToString().ToLowerInvariant()};");
                            }
                        }
                        break;
                    case "rx_nr_enable_ex":
                        {
                            // P1: NR1..NR4 on the main slice channel (the same
                            // mode numbers the sub channel already supports).
                            if (args.Length >= 3 && bool.TryParse(args[1], out bool nzExOn)
                                && int.TryParse(args[2], out int nzExMode))
                            {
                                int target = nzExOn ? Math.Max(1, Math.Min(4, nzExMode)) : 0;
                                HeadlessSliceManager.Instance.SetSliceNr(_server.BaseRxIndex, target);
                                string on = (target > 0).ToString().ToLowerInvariant();
                                _server.BroadcastText($"rx_nr_enable:0,{on};");
                                _server.BroadcastText($"rx_nr_enable_ex:0,{on},{target};");
                            }
                        }
                        break;
                    case "rx_anf_enable":
                        {
                            if (args.Length >= 2 && bool.TryParse(args[1], out bool nzOn))
                            {
                                HeadlessSliceManager.Instance.SetSliceAnf(_server.BaseRxIndex, nzOn);
                                _server.BroadcastText($"rx_anf_enable:{args[0]},{nzOn.ToString().ToLowerInvariant()};");
                            }
                        }
                        break;
                    case "rx_nb_enable":
                        {
                            if (args.Length >= 2 && bool.TryParse(args[1], out bool nzOn))
                            {
                                HeadlessSliceManager.Instance.SetSliceNb(_server.BaseRxIndex, nzOn);
                                _server.BroadcastText($"rx_nb_enable:{args[0]},{nzOn.ToString().ToLowerInvariant()};");
                            }
                        }
                        break;
                    case "rx_bin_enable":
                        {
                            if (args.Length >= 2 && bool.TryParse(args[1], out bool nzOn))
                            {
                                HeadlessSliceManager.Instance.SetSliceBin(_server.BaseRxIndex, nzOn);
                                _server.BroadcastText($"rx_bin_enable:{args[0]},{nzOn.ToString().ToLowerInvariant()};");
                            }
                        }
                        break;

                    case "nb":
                        {
                            // wideband noise blanker: DDC-wide (serves main + sub)
                            if (args.Length >= 2 && bool.TryParse(args[1], out bool nbOn))
                            {
                                HeadlessSubRX.SetNb(_server.BaseRxIndex, nbOn);
                                _server.BroadcastText($"nb:0,{nbOn.ToString().ToLowerInvariant()};");
                            }
                        }
                        break;

                    case "subrx_state":
                        {
                            int rxS = _server.BaseRxIndex;
                            var st = HeadlessSubRX.Get(rxS);
                            SendTextFrame(string.Format(System.Globalization.CultureInfo.InvariantCulture,
                                "subrx_state:0,{0},{1},{2},{3},{4},{5},{6};",
                                HeadlessSubRX.IsEnabled(rxS).ToString().ToLowerInvariant(),
                                st.FreqHz, HeadlessTciManager.ModeToString(st.Mode),
                                st.FilterLow, st.FilterHigh,
                                st.Balance.ToString("0.00", System.Globalization.CultureInfo.InvariantCulture),
                                st.Nr.ToString().ToLowerInvariant()));
                        }
                        break;

                    case "trx":
                        if (args.Length >= 2)
                        {
                            bool wantsTx = bool.TryParse(args[1], out bool b) && b;
                            int rx = _server.BaseRxIndex;

                            if (wantsTx)
                            {
                                var slice = HeadlessSliceManager.Instance.GetSlice(rx);
                                double freq = slice != null ? slice.FrequencyMHz : 14.074;
                                // P2: a TX source on the sub VFO transmits in the sub's mode.
                                DSPMode mode = slice != null
                                    ? (TxArbiter.GetRxTxSource(rx) && HeadlessSubRX.IsEnabled(rx)
                                        ? HeadlessSubRX.Get(rx).Mode : slice.Mode)
                                    : DSPMode.DIGU;

                                bool granted = TxArbiter.Instance.RequestDigitalTx(rx, freq, mode);
                                _isTransmitting = granted;
                                if (granted)
                                {
                                    ClearQueuedTxAudio();
                                    cmaster.SignalTciTxStream();
                                    // Freeze the RX AGC for the whole TX: with
                                    // normal AGC the huge TX signal drives the
                                    // gain into deep reduction and after TX it
                                    // ramps back over seconds (slow audio fade-in).
                                    // FIXED gain during TX keeps the gain state
                                    // untouched - the level is instantly normal
                                    // when TX ends. (App mutes RX audio during TX.)
                                    var sliceF = HeadlessSliceManager.Instance.GetSlice(rx);
                                    if (sliceF != null && sliceF.IsActive
                                        && sliceF.AgcMode != AGCMode.FIXD)
                                    {
                                        // The IC-7100 transmits from the same site:
                                        // its signal blasts the Red Pitaya front end
                                        // and with AGC gain held high the received
                                        // audio distorts (ADC overload). Drop the
                                        // gain hard during TX to keep the receiver
                                        // clean; restored at TX end.
                                        WDSP.SetRXAAGCMode(sliceF.ChannelId, AGCMode.FIXD);
                                        WDSP.SetRXAAGCFixed(sliceF.ChannelId, -20.0);
                                    }
                                }
                                _server.BroadcastTrxState(0, granted);
                            }
                            else
                            {
                                _isTransmitting = false;
                                ClearQueuedTxAudio();
                                TxArbiter.Instance.ReleaseDigitalTx(rx);
                                _server.BroadcastTrxState(0, false);

                                // TX end: restore the AGC frozen at TX start
                                // (see trx-true branch). Nothing was frozen when
                                // the user runs manual fixed-gain mode.
                                var sliceR = HeadlessSliceManager.Instance.GetSlice(rx);
                                if (sliceR != null && sliceR.IsActive
                                    && sliceR.AgcMode != AGCMode.FIXD)
                                {
                                    WDSP.SetRXAAGCMode(sliceR.ChannelId, sliceR.AgcMode);
                                }
                            }
                        }
                        else if (args.Length == 1)
                        {
                            int rx = _server.BaseRxIndex;
                            bool isTx = TxArbiter.Instance.ActiveDigitalRx == rx;
                            SendTextFrame($"trx:0,{isTx.ToString().ToLowerInvariant()};");
                        }
                        break;

                    case "tune":
                        if (args.Length >= 2)
                        {
                            bool wantsTune = bool.TryParse(args[1], out bool b) && b;
                            int rx = _server.BaseRxIndex;

                            if (wantsTune)
                            {
                                var slice = HeadlessSliceManager.Instance.GetSlice(rx);
                                double freq = slice != null ? slice.FrequencyMHz : 14.074;
                                // P2: a TX source on the sub VFO transmits in the sub's mode.
                                DSPMode mode = slice != null
                                    ? (TxArbiter.GetRxTxSource(rx) && HeadlessSubRX.IsEnabled(rx)
                                        ? HeadlessSubRX.Get(rx).Mode : slice.Mode)
                                    : DSPMode.DIGU;

                                bool granted = TxArbiter.Instance.RequestDigitalTx(rx, freq, mode);
                                _isTransmitting = granted;
                                if (granted)
                                {
                                    ClearQueuedTxAudio();
                                    cmaster.SignalTciTxStream();
                                }
                                SendTextFrame($"tune:0,{granted.ToString().ToLowerInvariant()};");
                                _server.BroadcastTrxState(0, granted);
                            }
                            else
                            {
                                _isTransmitting = false;
                                ClearQueuedTxAudio();
                                TxArbiter.Instance.ReleaseDigitalTx(rx);
                                SendTextFrame("tune:0,false;");
                                _server.BroadcastTrxState(0, false);
                            }
                        }
                        else if (args.Length == 1)
                        {
                            int rx = _server.BaseRxIndex;
                            bool isTx = TxArbiter.Instance.ActiveDigitalRx == rx;
                            SendTextFrame($"tune:0,{isTx.ToString().ToLowerInvariant()};");
                        }
                        break;

                    case "rx_channel_enable":
                        if (args.Length >= 2 && int.TryParse(args[1], out int ceChan))
                        {
                            bool en = ceChan == 0;
                            if (args.Length >= 3 && bool.TryParse(args[2], out bool b)) en = b;
                            SendTextFrame($"rx_channel_enable:0,{ceChan},{en.ToString().ToLowerInvariant()};");
                        }
                        break;

                    case "rx_enable":
                        if (args.Length > 0 && int.TryParse(args[0], out int reTrx))
                        {
                            bool en = true;
                            if (args.Length >= 2 && bool.TryParse(args[1], out bool b)) en = b;
                            SendTextFrame($"rx_enable:{reTrx},{en.ToString().ToLowerInvariant()};");
                        }
                        break;

                    case "tx_enable":
                        if (args.Length > 0 && int.TryParse(args[0], out int teTrx))
                        {
                            bool en = true;
                            if (args.Length >= 2 && bool.TryParse(args[1], out bool b)) en = b;
                            SendTextFrame($"tx_enable:{teTrx},{en.ToString().ToLowerInvariant()};");
                        }
                        break;

                    case "split_enable":
                        // Branch H1: real split - digital TX steers the IC-7100 to VFO B (subrx)
                        if (args.Length > 0 && int.TryParse(args[0], out int seTrx))
                        {
                            if (args.Length >= 2 && bool.TryParse(args[1], out bool en))
                            {
                                if (en && !HeadlessSubRX.IsEnabled(_server.BaseRxIndex))
                                {
                                    // split needs the subrx running; enable it implicitly
                                    HeadlessSubRX.SetEnabled(_server.BaseRxIndex, true);
                                    _server.BroadcastText("subrx:0,true;");
                                }
                                TxArbiter.SplitEnabled = en;
                                // P2: keep a per-port source so tx_source overrides are
                                // not clobbered by the legacy global split flag, and a
                                // split_enable still steers THIS port's transmit VFO.
                                TxArbiter.SetRxTxSource(_server.BaseRxIndex, en);
                            }
                            _server.BroadcastText($"split_enable:{seTrx},{TxArbiter.SplitEnabled.ToString().ToLowerInvariant()};");
                        }
                        break;

                    case "rit_enable":
                        if (args.Length > 0 && int.TryParse(args[0], out int ritTrx))
                        {
                            bool en = args.Length >= 2 && bool.TryParse(args[1], out bool b) && b;
                            SendTextFrame($"rit_enable:{ritTrx},{en.ToString().ToLowerInvariant()};");
                        }
                        break;

                    case "xit_enable":
                        if (args.Length > 0 && int.TryParse(args[0], out int xitTrx))
                        {
                            bool en = args.Length >= 2 && bool.TryParse(args[1], out bool b) && b;
                            SendTextFrame($"xit_enable:{xitTrx},{en.ToString().ToLowerInvariant()};");
                        }
                        break;

                    case "rit_offset":
                        if (args.Length > 0 && int.TryParse(args[0], out int roTrx))
                        {
                            int off = args.Length >= 2 && int.TryParse(args[1], out int o) ? o : 0;
                            SendTextFrame($"rit_offset:{roTrx},{off};");
                        }
                        break;

                    case "xit_offset":
                        if (args.Length > 0 && int.TryParse(args[0], out int xoTrx))
                        {
                            int off = args.Length >= 2 && int.TryParse(args[1], out int o) ? o : 0;
                            SendTextFrame($"xit_offset:{xoTrx},{off};");
                        }
                        break;

                    case "lock":
                        if (args.Length > 0 && int.TryParse(args[0], out int lkTrx))
                        {
                            bool lk = args.Length >= 2 && bool.TryParse(args[1], out bool b) && b;
                            SendTextFrame($"lock:{lkTrx},{lk.ToString().ToLowerInvariant()};");
                        }
                        break;

                    case "sql_enable":
                        if (args.Length > 0 && int.TryParse(args[0], out int sqlTrx))
                        {
                            bool sq = args.Length >= 2 && bool.TryParse(args[1], out bool b) && b;
                            SendTextFrame($"sql_enable:{sqlTrx},{sq.ToString().ToLowerInvariant()};");
                        }
                        break;

                    case "sql_level":
                        if (args.Length > 0 && int.TryParse(args[0], out int sqlLvlTrx))
                        {
                            int lvl = args.Length >= 2 && int.TryParse(args[1], out int l) ? l : -140;
                            SendTextFrame($"sql_level:{sqlLvlTrx},{lvl};");
                        }
                        break;

                    case "drive":
                        if (args.Length > 0 && int.TryParse(args[0], out int drvTrx))
                        {
                            int drv = args.Length >= 2 && int.TryParse(args[1], out int d) ? d : 100;
                            SendTextFrame($"drive:{drvTrx},{drv};");
                        }
                        break;

                    case "tune_drive":
                        if (args.Length > 0 && int.TryParse(args[0], out int tdrvTrx))
                        {
                            int tdrv = args.Length >= 2 && int.TryParse(args[1], out int d) ? d : 100;
                            SendTextFrame($"tune_drive:{tdrvTrx},{tdrv};");
                        }
                        break;

                    // Branch G: functional AGC control (Tier 2)
                    // agc_mode: off/long/slow/normal(fast alias)/custom -> WDSP AGC mode
                    case "agc_mode":
                        if (args.Length >= 2)
                        {
                            var sliceAgc = HeadlessSliceManager.Instance.GetSlice(_server.BaseRxIndex);
                            if (sliceAgc != null && sliceAgc.IsActive)
                            {
                                AGCMode agcMode = HeadlessTciManager.AGCModeFromTciString(args[1]);
                                WDSP.SetRXAAGCMode(sliceAgc.ChannelId, agcMode);
                                sliceAgc.AgcMode = agcMode;   // remember for TX-tail restore
                            }
                            _server.BroadcastText($"agc_mode:0,{args[1].Trim().ToLowerInvariant()};");
                        }
                        else if (args.Length == 1)
                        {
                            SendTextFrame("agc_mode:0,normal;");
                        }
                        break;

                    // agc_auto_ex:0,false -> AGC fixed gain mode (manual)
                    case "agc_auto_ex":
                        if (args.Length >= 2 && bool.TryParse(args[1], out bool agcAuto))
                        {
                            var sliceAuto = HeadlessSliceManager.Instance.GetSlice(_server.BaseRxIndex);
                            if (sliceAuto != null && sliceAuto.IsActive)
                            {
                                // auto=true -> normal AGC; auto=false -> fixed gain (hang not used)
                                WDSP.SetRXAAGCMode(sliceAuto.ChannelId, agcAuto ? AGCMode.MED : AGCMode.FIXD);
                                sliceAuto.AgcMode = agcAuto ? AGCMode.MED : AGCMode.FIXD;
                            }
                            _server.BroadcastText($"agc_auto_ex:0,{agcAuto.ToString().ToLowerInvariant()};");
                        }
                        else if (args.Length == 1)
                        {
                            SendTextFrame("agc_auto_ex:0,true;");
                        }
                        break;

                    // agc_gain:0,N -> manual AGC fixed gain when AGC is off (-20..+120 dB)
                    case "agc_gain":
                        if (args.Length >= 2 && int.TryParse(args[1], out int agcGainDb))
                        {
                            agcGainDb = Math.Max(-20, Math.Min(120, agcGainDb));
                            var sliceGain = HeadlessSliceManager.Instance.GetSlice(_server.BaseRxIndex);
                            if (sliceGain != null && sliceGain.IsActive)
                            {
                                WDSP.SetRXAAGCFixed(sliceGain.ChannelId, agcGainDb);
                            }
                            _server.BroadcastText($"agc_gain:0,{agcGainDb};");
                        }
                        else if (args.Length == 1)
                        {
                            SendTextFrame("agc_gain:0,0;");
                        }
                        break;

                    // Branch G: functional mute (Tier 2) - silences this client's audio stream
                    case "mute":
                        if (args.Length > 0 && bool.TryParse(args[0], out bool mreq))
                        {
                            _clientMuted = mreq;
                            SendTextFrame($"mute:{_clientMuted.ToString().ToLowerInvariant()};");
                        }
                        else
                        {
                            SendTextFrame("mute:false;");
                        }
                        break;

                    case "volume":
                        SendTextFrame("volume:0;");
                        break;

                    case "rx_volume":
                        if (args.Length >= 3 && int.TryParse(args[0], out int setVolTrx) && int.TryParse(args[1], out int setVolChan) && double.TryParse(args[2], System.Globalization.NumberStyles.Any, System.Globalization.CultureInfo.InvariantCulture, out double volDb))
                        {
                            int rx = _server.BaseRxIndex + setVolTrx;
                            double gainFactor = Math.Pow(10.0, volDb / 20.0) * 0.05;
                            HeadlessSliceManager.Instance.SetSliceGain(rx, gainFactor);
                            SendTextFrame($"rx_volume:{setVolTrx},{setVolChan},{volDb:0.00};");
                        }
                        else if (args.Length >= 2 && int.TryParse(args[0], out int volTrx) && int.TryParse(args[1], out int volChan))
                        {
                            SendTextFrame($"rx_volume:{volTrx},{volChan},0.00;");
                        }
                        break;

                    case "cw_macros_speed":
                        SendTextFrame("cw_macros_speed:30;");
                        break;

                    case "cw_macros_delay":
                        SendTextFrame("cw_macros_delay:50;");
                        break;

                    case "cw_keyer_speed":
                        SendTextFrame("cw_keyer_speed:30;");
                        break;

                    // Branch G: IQ stream control (CW Skimmer, panadapter clients)
                    case "iq_start":
                        if (args.Length > 0 && int.TryParse(args[0], out int iqTrxStart))
                        {
                            if (iqTrxStart >= 0 && iqTrxStart <= 1)
                            {
                                _wantsIQ[iqTrxStart] = true;
                                UpdateTciRxClaim();
                                // Branch G fix: ensure the slice/DDC is running even when
                                // no audio client is connected (CW Skimmer case)
                                HeadlessSliceManager.Instance.ActivateIQ(_server.BaseRxIndex);
                            }
                            SendTextFrame($"iq_start:{iqTrxStart};");
                        }
                        break;

                    case "iq_stop":
                        if (args.Length > 0 && int.TryParse(args[0], out int iqTrxStop))
                        {
                            if (iqTrxStop >= 0 && iqTrxStop <= 1) _wantsIQ[iqTrxStop] = false;
                            UpdateTciRxClaim();
                            SendTextFrame($"iq_stop:{iqTrxStop};");
                            if (!_server.IsTrxStreamingIQ(0))
                            {
                                HeadlessSliceManager.Instance.DeactivateIQ(_server.BaseRxIndex);
                            }
                        }
                        break;

                    case "iq_samplerate":
                        // Branch G: functional IQ rate for headless ports.
                        // Clamped to 48k-384k; default 96k keeps per-receiver bandwidth ~0.77 MB/s.
                        if (args.Length > 0 && int.TryParse(args[0], out int isrReq))
                        {
                            int isr = Math.Max(48000, Math.Min(384000, isrReq));
                            // snap to supported rates
                            if (isr <= 48000) IQSampleRate = 48000;
                            else if (isr <= 96000) IQSampleRate = 96000;
                            else if (isr <= 192000) IQSampleRate = 192000;
                            else IQSampleRate = 384000;
                        }
                        SendTextFrame($"iq_samplerate:{IQSampleRate};");
                        break;

                    case "audio_samplerate":
                        if (args.Length > 0 && int.TryParse(args[0], out int asr)) AudioSampleRate = asr;
                        SendTextFrame($"audio_samplerate:{AudioSampleRate};");
                        break;


                    case "audio_stream_sample_type":
                        if (args.Length > 0)
                        {
                            switch (args[0].Trim().ToLowerInvariant())
                            {
                                case "int16": AudioSampleType = TCISampleType.INT16; break;
                                case "int24": AudioSampleType = TCISampleType.INT24; break;
                                case "int32": AudioSampleType = TCISampleType.INT32; break;
                                case "float32":
                                default: AudioSampleType = TCISampleType.FLOAT32; break;
                            }
                        }
                        SendTextFrame($"audio_stream_sample_type:{AudioSampleType.ToString().ToLowerInvariant()};");
                        break;

                    case "audio_stream_channels":
                        _seenModernTxAudioNegotiation = true;
                        if (args.Length > 0 && int.TryParse(args[0], out int asc) && (asc == 1 || asc == 2))
                        {
                            AudioStreamChannels = asc;
                        }
                        SendTextFrame($"audio_stream_channels:{AudioStreamChannels};");
                        break;

                    case "audio_stream_samples":
                        _seenModernTxAudioNegotiation = true;
                        if (args.Length > 0 && int.TryParse(args[0], out int asamp) && asamp >= 100 && asamp <= 2048)
                        {
                            AudioStreamSamples = asamp;
                        }
                        SendTextFrame($"audio_stream_samples:{AudioStreamSamples};");
                        break;

                    case "tx_stream_audio_buffering":
                        if (args.Length > 0 && int.TryParse(args[0], out int bufMs))
                        {
                            TxStreamAudioBufferingMs = Math.Max(20, Math.Min(500, bufMs));
                        }
                        SendTextFrame($"tx_stream_audio_buffering:{TxStreamAudioBufferingMs};");
                        break;

                    // Branch G: S-meter enable - reports rx_sensors/rx_channel_sensors
                    // computed from streaming audio RMS. Interval 100-2000ms, default 500ms.
                    case "rx_sensors_enable":
                        if (args.Length > 0 && bool.TryParse(args[0], out bool sen))
                        {
                            _rxSensorsEnabled = sen;
                            if (args.Length > 1 && int.TryParse(args[1], out int senInt))
                                _rxSensorsIntervalMs = Math.Max(100, Math.Min(2000, senInt));
                            if (!_rxSensorsEnabled)
                            {
                                _sMeterAccumSquared = 0;
                                _sMeterSampleCount = 0;
                            }
                            SendTextFrame($"rx_sensors_enable:{_rxSensorsEnabled.ToString().ToLowerInvariant()},{_rxSensorsIntervalMs};");
                        }
                        break;

                    // ---- P1: normal-window parity handlers for the headless ports ----
                    case "mic_gain":
                        {
                            int rxMic = _server.BaseRxIndex;
                            int minDb = HOnUi(c => c.MicGainMin, -40);
                            if (args.Length >= 2 && int.TryParse(args[1], out int micDb))
                            {
                                bool wantMic = micDb > minDb;
                                if (!wantMic) micDb = minDb;
                                HOnUi(c =>
                                {
                                    c.CATMIC = micDb;
                                    if (c.MicMute != wantMic) c.MicMute = wantMic;
                                });
                                int outDb = HOnUi(c => c.CATMIC, micDb);
                                bool outOn = HOnUi(c => c.MicMute, wantMic);
                                _server.BroadcastText($"mic_gain:0,{outDb},{(outOn ? "true" : "false")};");
                            }
                            else if (args.Length == 1)
                            {
                                int outDb = HOnUi(c => c.CATMIC, 0);
                                bool outOn = HOnUi(c => c.MicMute, false);
                                SendTextFrame($"mic_gain:0,{outDb},{(outOn ? "true" : "false")};");
                            }
                        }
                        break;

                    case "tx_comp":
                        {
                            int minC = HOnUi(c => c.CPDRMin, 0);
                            int maxC = HOnUi(c => c.CPDRMax, 20);
                            if (args.Length >= 2 && int.TryParse(args[1], out int compLevel))
                            {
                                compLevel = Math.Max(minC, Math.Min(maxC, compLevel));
                                HOnUi(c =>
                                {
                                    c.CPDR = compLevel > 0;
                                    if (compLevel > 0) c.CPDRLevel = compLevel;
                                });
                                int outLvl = HOnUi(c => c.CPDRLevel, compLevel);
                                bool outOn = HOnUi(c => c.CPDR, compLevel > 0);
                                _server.BroadcastText($"tx_comp:0,{outLvl},{(outOn ? "true" : "false")};");
                            }
                            else if (args.Length == 1)
                            {
                                int outLvl = HOnUi(c => c.CPDRLevel, 0);
                                bool outOn = HOnUi(c => c.CPDR, false);
                                SendTextFrame($"tx_comp:0,{outLvl},{(outOn ? "true" : "false")};");
                            }
                        }
                        break;

                    case "tx_dexp":
                        {
                            if (args.Length >= 2 && int.TryParse(args[1], out int dThresh))
                            {
                                dThresh = Math.Max(-160, Math.Min(0, dThresh));
                                bool on = dThresh > -160;
                                if (args.Length > 2 && bool.TryParse(args[2], out bool onGiven)) on = onGiven;
                                HOnUi(c =>
                                {
                                    c.ApplyVoxGateThreshold(dThresh);
                                    c.NoiseGateEnabled = on;
                                });
                                try { cmaster.SetDEXPRun(0, on); } catch { }
                                int outT = HOnUi(c => c.VoxGateThresholdDb, dThresh);
                                bool outOn = HOnUi(c => c.NoiseGateEnabled, on);
                                _server.BroadcastText($"tx_dexp:0,{outT},{(outOn ? "true" : "false")};");
                            }
                            else if (args.Length == 1)
                            {
                                int outT = HOnUi(c => c.VoxGateThresholdDb, -40);
                                bool outOn = HOnUi(c => c.NoiseGateEnabled, false);
                                SendTextFrame($"tx_dexp:0,{outT},{(outOn ? "true" : "false")};");
                            }
                        }
                        break;

                    case "vox":
                        {
                            if (args.Length >= 2 && int.TryParse(args[1], out int voxSens))
                            {
                                voxSens = Math.Max(-160, Math.Min(0, voxSens));
                                bool voxOn = voxSens > -80;
                                HOnUi(c =>
                                {
                                    c.ApplyVoxGateThreshold(voxSens);
                                    c.VOXEnable = voxOn;
                                });
                                try { Audio.VOXEnabled = voxOn; } catch { }
                                int outT = HOnUi(c => c.VoxGateThresholdDb, voxSens);
                                bool outOn = HOnUi(c => c.VOXEnable, voxOn);
                                _server.BroadcastText($"vox:0,{outT},{(outOn ? "true" : "false")};");
                            }
                            else if (args.Length == 1)
                            {
                                int outT = HOnUi(c => c.VoxGateThresholdDb, -40);
                                bool outOn = HOnUi(c => c.VOXEnable, false);
                                SendTextFrame($"vox:0,{outT},{(outOn ? "true" : "false")};");
                            }
                        }
                        break;

                    case "tx_filter_band_ex":
                        {
                            if (args.Length == 2 && int.TryParse(args[0], out int tfLo) && int.TryParse(args[1], out int tfHi))
                            {
                                tfLo = Math.Max(0, tfLo);
                                tfHi = Math.Max(0, tfHi);
                                if (tfLo > tfHi) { int tmp = tfLo; tfLo = tfHi; tfHi = tmp; }
                                tfHi = Math.Max(tfHi, tfLo + 100);
                                HOnUi(c => { c.TXFilterLow = tfLo; c.TXFilterHigh = tfHi; });
                                int outLo = Math.Abs(HOnUi(c => c.TXFilterLow, tfLo));
                                int outHi = Math.Abs(HOnUi(c => c.TXFilterHigh, tfHi));
                                if (outLo > outHi) { int tmp = outLo; outLo = outHi; outHi = tmp; }
                                outHi = Math.Max(outHi, outLo + 100);
                                _server.BroadcastText($"tx_filter_band_ex:{outLo},{outHi};");
                            }
                            else if (args.Length == 0)
                            {
                                int outLo = Math.Abs(HOnUi(c => c.TXFilterLow, 100));
                                int outHi = Math.Abs(HOnUi(c => c.TXFilterHigh, 3000));
                                if (outLo > outHi) { int tmp = outLo; outLo = outHi; outHi = tmp; }
                                outHi = Math.Max(outHi, outLo + 100);
                                SendTextFrame($"tx_filter_band_ex:{outLo},{outHi};");
                            }
                        }
                        break;

                    case "amp_state":
                    case "mfj_state":
                        HSendStationState();
                        break;

                    case "amp_mode":
                        {
                            bool want;
                            if (HParseOnOff(args, out want) == false)
                            {
                                string v = args.Length >= 1 ? args[0].Trim().ToLowerInvariant() : "";
                                want = v == "operate";
                            }
                            HOnUi(c =>
                            {
                                AmpLanController a = c.AmpLanControllerInstance;
                                if (a != null && a.IsOpen)
                                {
                                    if (want && !a.IsOperate) a.RequestOperate();
                                    else if (!want && a.IsOperate) a.RequestStandby();
                                }
                            });
                            HSendStationState();
                        }
                        break;

                    case "amp_pa":
                        {
                            bool want;
                            if (HParseOnOff(args, out want))
                            {
                                HOnUi(c =>
                                {
                                    AmpLanController a = c.AmpLanControllerInstance;
                                    if (a != null && a.IsOpen)
                                    {
                                        if (want && !a.PaOn) a.RequestPaOn();
                                        else if (!want && a.PaOn) a.RequestPaOff();
                                    }
                                });
                            }
                            HSendStationState();
                        }
                        break;

                    case "amp_autotune":
                        {
                            bool want;
                            if (HParseOnOff(args, out want))
                            {
                                HOnUi(c =>
                                {
                                    AmpLanController a = c.AmpLanControllerInstance;
                                    if (a != null && a.IsOpen)
                                    {
                                        if (want && !a.IsAutoTune) a.RequestAutoTune();
                                        else if (!want && a.IsAutoTune) a.RequestAutoTuneStop();
                                    }
                                });
                            }
                            HSendStationState();
                        }
                        break;

                    case "mfj_relay":
                        {
                            bool want;
                            if (HParseOnOff(args, out want))
                            {
                                HOnUi(c => { if (c.H1MfjRelayEnabled != want) c.H1MfjRelayEnabled = want; });
                            }
                            HSendStationState();
                        }
                        break;

                    case "tx_source":
                        {
                            int rxS = _server.BaseRxIndex;
                            if (args.Length >= 2 && int.TryParse(args[0], out int fam)
                                && int.TryParse(args[1], out int sub) && (sub == 0 || sub == 1))
                            {
                                // a headless port has only its own main and sub VFO; the
                                // 50001 B-family bits are not available here.
                                if (fam == 0) TxArbiter.SetRxTxSource(rxS, sub == 1);
                            }
                            bool useSub = TxArbiter.GetRxTxSource(rxS);
                            SendTextFrame($"tx_source:0,{(useSub ? 1 : 0)};");
                            HSendTxFrequency();
                        }
                        break;
                    case "tx_frequency":
                        HSendTxFrequency();
                        break;
                    case "band":
                        {
                            int rxBand = _server.BaseRxIndex;
                            if (args.Length >= 2)
                            {
                                Band found = Band.LAST;
                                foreach (Band b in Enum.GetValues(typeof(Band)))
                                {
                                    try
                                    {
                                        if (string.Equals(BandStackManager.BandToString(b), args[1].Trim(), StringComparison.OrdinalIgnoreCase))
                                        { found = b; break; }
                                    }
                                    catch { }
                                }
                                if (found != Band.LAST)
                                {
                                    HOnUi(c => c.H1TciApplyBand(rxBand, found));
                                    var slB = HeadlessSliceManager.Instance.GetSlice(rxBand);
                                    if (slB != null)
                                    {
                                        Band curB = Band.LAST;
                                        try { curB = BandStackManager.GetNearestBandForFrequency(slB.FrequencyMHz, false, false); } catch { }
                                        if (curB != Band.LAST)
                                            _server.BroadcastText($"band:0,{BandStackManager.BandToString(curB)};");
                                    }
                                }
                            }
                            else if (args.Length == 1 || args.Length == 0)
                            {
                                var slB = HeadlessSliceManager.Instance.GetSlice(rxBand);
                                if (slB != null)
                                {
                                    Band curB = Band.LAST;
                                    try { curB = BandStackManager.GetNearestBandForFrequency(slB.FrequencyMHz, false, false); } catch { }
                                    if (curB != Band.LAST)
                                        SendTextFrame($"band:0,{BandStackManager.BandToString(curB)};");
                                }
                            }
                        }
                        break;

                    case "start":
                        var cStart = HeadlessTciManager.Instance.Console;
                        if (cStart != null && !cStart.PowerOn)
                        {
                            try { cStart.PowerOn = true; } catch { }
                        }
                        SendTextFrame("start;");
                        break;

                    case "stop":
                        var cStop = HeadlessTciManager.Instance.Console;
                        if (cStop != null && cStop.PowerOn)
                        {
                            try { cStop.PowerOn = false; } catch { }
                        }
                        SendTextFrame("stop;");
                        break;

                    case "ready":
                        SendTextFrame("ready;");
                        break;
                }
            }
        }
        // H1: after the follower has taken the port receiver's set, a connected client
        // has to see the sub move - the same frames a client's own change would produce.
        private void BroadcastSubState(int rx)
        {
            try
            {
                var s = HeadlessSubRX.Get(rx);
                _server.BroadcastText($"sub_mode:0,{HeadlessTciManager.ModeToString(s.Mode)};");
                _server.BroadcastText($"sub_filter:0,{s.FilterLow},{s.FilterHigh};");
            }
            catch { }
        }


    }
}
