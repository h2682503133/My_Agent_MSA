using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Net.Sockets;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;

namespace MyAgentAdminPanel.Services;

/// <summary>OSC 编码（VRChat 只用字符串 / int / float / bool）。</summary>
internal static class OscCodec
{
    public static byte[] Encode(string address, params object[] args)
    {
        using var ms = new MemoryStream();
        WritePadded(ms, Encoding.UTF8.GetBytes(address));
        var tags = new StringBuilder(",");
        using var payload = new MemoryStream();
        foreach (var a in args)
        {
            switch (a)
            {
                case bool b:
                    tags.Append(b ? 'T' : 'F');
                    break;
                case int i:
                    tags.Append('i');
                    payload.Write(BigEndian(i), 0, 4);
                    break;
                case float f:
                    tags.Append('f');
                    payload.Write(BigEndian(BitConverter.SingleToInt32Bits(f)), 0, 4);
                    break;
                case double d:
                    tags.Append('f');
                    payload.Write(BigEndian(BitConverter.SingleToInt32Bits((float)d)), 0, 4);
                    break;
                case string s:
                    tags.Append('s');
                    WritePadded(payload, Encoding.UTF8.GetBytes(s));
                    break;
                default:
                    throw new ArgumentException("unsupported osc type: " + a?.GetType());
            }
        }
        WritePadded(ms, Encoding.ASCII.GetBytes(tags.ToString()));
        payload.Position = 0;
        payload.CopyTo(ms);
        return ms.ToArray();
    }

    private static byte[] BigEndian(int v) => new[]
    {
        (byte)(v >> 24), (byte)(v >> 16), (byte)(v >> 8), (byte)v,
    };

    private static void WritePadded(Stream s, byte[] bytes)
    {
        s.Write(bytes, 0, bytes.Length);
        var pad = 4 - bytes.Length % 4;
        for (var i = 0; i < pad; i++) s.WriteByte(0);
    }
}

/// <summary>解析服务返回的动作。</summary>
public sealed record VrcAction(string Name, JsonElement Args);

/// <summary>VRChat 渠道的 Windows 侧：调用容器里的解析服务，把动作落地成 OSC。</summary>
public sealed partial class VrchatOscService : IDisposable
{
    // 解析服务（容器）与 VRChat OSC 端口
    private readonly string _parseBase;
    private readonly IPEndPoint _oscTarget;
    private readonly UdpClient _udp = new();
    private readonly HttpClient _http = new() { Timeout = TimeSpan.FromSeconds(8) };

    private readonly object _gate = new();
    private readonly Dictionary<string, CancellationTokenSource> _axisTimers = new();
    private readonly Dictionary<string, float> _axisValues = new();

    private int? _lastPoseId;
    private bool _lastPoseIsChair;
    private float _radial = 0.5f;

    public float EmoteHoldSeconds { get; set; } = 1.5f;
    public float LookVerticalSeconds { get; set; } = 0.06f;
    public float LookHorizontalSeconds { get; set; } = 0.8f;
    public float SpeedMetersPerSecond { get; set; } = 2.0f;
    public float TurnDegreesPerSecond { get; set; } = 216f;   // 实测 AngularY ≈ 216°/s
    public int ChatboxMaxChars { get; set; } = 140;
    /// <summary>超长消息切成多段时，段间隔（秒）。</summary>
    public double ChunkGapSeconds { get; set; } = 5.0;

    public string LastError { get; private set; } = "";

    public VrchatOscService(string parseBase = "http://127.0.0.1:5301",
                            string oscHost = "127.0.0.1", int oscPort = 9000)
    {
        _parseBase = parseBase.TrimEnd('/');
        _oscTarget = new IPEndPoint(IPAddress.Parse(oscHost), oscPort);
    }

    /// <summary>直接发一条 OSC（不经过解析服务）。</summary>
    public void Send(string address, params object[] args)
    {
        var bytes = OscCodec.Encode(address, args);
        try { _udp.Send(bytes, bytes.Length, _oscTarget); }
        catch (Exception ex) { LastError = ex.Message; }
    }

    /// <summary>说话（chatbox）。</summary>
    public Task SayAsync(string text, bool immediate = true, bool notify = false)
    {
        var t = (text ?? "").Replace("\\n", " ").Trim();
        if (t.Length > ChatboxMaxChars) t = t[..ChatboxMaxChars];
        Send("/chatbox/input", t, immediate, notify);
        return Task.CompletedTask;
    }

    /// <summary>发一段话；超过 ChatboxMaxChars 就切成多段，段间停 ChunkGapSeconds。</summary>
    public async Task SayLongAsync(string text, CancellationToken ct = default)
    {
        var clean = (text ?? "").Replace("\n", " ").Trim();
        if (clean.Length == 0) return;
        var limit = Math.Max(20, ChatboxMaxChars);
        var chunks = SplitChunks(clean, limit);
        for (var i = 0; i < chunks.Count; i++)
        {
            await SayAsync(chunks[i]).ConfigureAwait(false);
            if (i < chunks.Count - 1)
                await Task.Delay(TimeSpan.FromSeconds(ChunkGapSeconds), ct).ConfigureAwait(false);
        }
    }

    /// <summary>优先在标点/空格处切分，避免把词劈断。</summary>
    private static List<string> SplitChunks(string text, int limit)
    {
        var chunks = new List<string>();
        var rest = text;
        while (rest.Length > limit)
        {
            var cut = limit;
            var window = rest.Substring(0, limit);
            var best = window.LastIndexOfAny(new[] { '。', '，', '！', '？', '；', '、', '.', ',', '!', '?', ';', ' ' });
            if (best >= limit / 2) cut = best + 1;
            chunks.Add(rest.Substring(0, cut).Trim());
            rest = rest.Substring(cut).TrimStart();
        }
        if (rest.Length > 0) chunks.Add(rest);
        return chunks;
    }

    /// <summary>调解析服务。</summary>
    public async Task<(string Text, List<VrcAction> Actions, string Error)> ParseAsync(
        string replyText, string avatarId = "", CancellationToken ct = default)
    {
        var body = JsonSerializer.Serialize(new { text = replyText, avatar_id = avatarId });
        using var content = new StringContent(body, Encoding.UTF8, "application/json");
        using var resp = await _http.PostAsync(_parseBase + "/parse", content, ct).ConfigureAwait(false);
        var json = await resp.Content.ReadAsStringAsync(ct).ConfigureAwait(false);
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        var text = root.TryGetProperty("text", out var tEl) ? tEl.GetString() ?? "" : "";
        var error = root.TryGetProperty("error", out var eEl) ? eEl.GetString() ?? "" : "";
        var list = new List<VrcAction>();
        if (root.TryGetProperty("actions", out var acts) && acts.ValueKind == JsonValueKind.Array)
        {
            foreach (var a in acts.EnumerateArray())
            {
                var name = a.TryGetProperty("name", out var nEl) ? nEl.GetString() ?? "" : "";
                var args = a.TryGetProperty("args", out var argEl) ? argEl.Clone() : default;
                if (name.Length > 0) list.Add(new VrcAction(name, args));
            }
        }
        return (text, list, error);
    }

    /// <summary>端到端：解析 → 说话 → 执行动作。</summary>
    public async Task<string> ReplyAsync(string replyText, string avatarId = "",
                                         CancellationToken ct = default)
    {
        var (text, actions, error) = await ParseAsync(replyText, avatarId, ct).ConfigureAwait(false);
        if (text.Length > 0) await SayAsync(text).ConfigureAwait(false);
        if (error.Length > 0) return error;
        foreach (var a in actions)
        {
            ct.ThrowIfCancellationRequested();
            Execute(a);
        }
        return "";
    }

    /// <summary>同步执行一个动作（内部用定时器维护“按住”语义）。</summary>
    public void Execute(VrcAction action)
    {
        var args = action.Args;
        try
        {
            switch (action.Name)
            {
                case "move":
                {
                    var dir = ReadString(args, "direction", "forward");
                    var secs = ReadFloat(args, "seconds", 1f);
                    var (axis, value) = dir switch
                    {
                        "back" => ("Vertical", -1f),
                        "left" => ("Horizontal", -1f),
                        "right" => ("Horizontal", 1f),
                        _ => ("Vertical", 1f),
                    };
                    HoldAxis(axis, value, secs);
                    break;
                }
                case "turn":
                {
                    var deg = ReadFloat(args, "degrees", 90f);
                    var axis = "LookHorizontal";
                    HoldAxis(axis, deg >= 0 ? 1f : -1f, Math.Abs(deg) / TurnDegreesPerSecond);
                    break;
                }
                case "jump":
                    Send("/input/Jump", true);
                    Task.Delay(120).ContinueWith(_ => Send("/input/Jump", false));
                    break;
                case "look":
                {
                    var dir = ReadString(args, "direction", "");
                    var secs = ReadFloat(args, "seconds", 0f);
                    if (dir is "up" or "down" or "left" or "right")
                    {
                        var axis = dir is "up" or "down" ? "LookVertical" : "LookHorizontal";
                        var value = dir is "up" or "right" ? 1f : -1f;
                        if (secs <= 0) secs = axis == "LookVertical" ? LookVerticalSeconds : LookHorizontalSeconds;
                        HoldAxis(axis, value, secs);
                    }
                    break;
                }
                case "pose":
                    ApplyPose(ReadInt(args, "id", 0), ReadOptionalFloat(args, "radial"));
                    break;
                case "stand":
                    ApplyPose(ReadInt(args, "id", 255), null);
                    break;
                case "pose_adjust":
                {
                    var target = args.ValueKind == JsonValueKind.Object && args.TryGetProperty("absolute", out var absEl)
                        ? (float)absEl.GetDouble()
                        : _radial + ReadFloat(args, "delta", 0.1f);
                    _radial = Math.Clamp(target, 0f, 1f);
                    Send("/avatar/parameters/Go/PoseRadial", _radial);
                    break;
                }
                case "emote":
                {
                    var idx = ReadInt(args, "index", 1);
                    if (idx == 0)
                    {
                        RepeatSend("/avatar/parameters/Go/VRCEmote", 0, 6);
                        break;
                    }
                    var sent = _lastPoseIsChair ? idx + 8 : idx;
                    RepeatSend("/avatar/parameters/Go/VRCEmote", sent, 6);
                    var token = new CancellationTokenSource();
                    Task.Delay(TimeSpan.FromSeconds(EmoteHoldSeconds), token.Token)
                        .ContinueWith(t =>
                        {
                            if (!t.IsCanceled) RepeatSend("/avatar/parameters/Go/VRCEmote", 0, 3);
                        }, TaskScheduler.Default);
                    break;
                }
                case "stop":
                    StopAllAxes();
                    break;
            }
        }
        catch (Exception ex)
        {
            LastError = $"action {action.Name} failed: {ex.Message}";
        }
    }

    private void ApplyPose(int id, float? radial)
    {
        if (id <= 0) return;
        for (var i = 0; i < 8; i++) Send("/avatar/parameters/Go/VRCEmote", id);
        _lastPoseId = id;
        _lastPoseIsChair = _chairIds.Contains(id);
        if (radial.HasValue)
        {
            _radial = Math.Clamp(radial.Value, 0f, 1f);
            for (var i = 0; i < 8; i++) Send("/avatar/parameters/Go/PoseRadial", _radial);
        }
    }

    private static readonly HashSet<int> _chairIds = new() { 227, 249, 251, 252, 253 };

    /// <summary>重复发同一个值（VRChat 偶尔丢包，姿态/表情都要多打几发）。</summary>
    private void RepeatSend(string address, int value, int times)
    {
        for (var i = 0; i < times; i++)
        {
            Send(address, value);
            Thread.Sleep(50);
        }
    }

    /// <summary>按住某个轴 duration 秒，然后归零（到期自动释放）。</summary>
    private void HoldAxis(string axis, float value, float duration)
    {
        duration = Math.Clamp(duration, 0.02f, 5f);
        lock (_gate)
        {
            if (_axisTimers.TryGetValue(axis, out var old))
            {
                old.Cancel();
                old.Dispose();
            }
            var cts = new CancellationTokenSource();
            _axisTimers[axis] = cts;
            _axisValues[axis] = value;
        }

        Send("/input/" + axis, value);

        Task.Run(async () =>
        {
            var deadline = DateTime.UtcNow.AddSeconds(duration);
            while (DateTime.UtcNow < deadline)
            {
                await Task.Delay(50).ConfigureAwait(false);
                Send("/input/" + axis, value);
            }
            lock (_gate)
            {
                if (_axisValues.TryGetValue(axis, out var current) && Math.Abs(current - value) < 0.001f)
                {
                    _axisValues[axis] = 0f;
                    Send("/input/" + axis, 0f);
                }
            }
        });
    }

    public void StopAllAxes()
    {
        lock (_gate)
        {
            foreach (var axis in _axisValues.Keys.ToList())
            {
                _axisValues[axis] = 0f;
                Send("/input/" + axis, 0f);
            }
        }
    }

    private static string ReadString(JsonElement args, string name, string fallback)
        => args.ValueKind == JsonValueKind.Object && args.TryGetProperty(name, out var el) && el.ValueKind == JsonValueKind.String
            ? el.GetString() ?? fallback
            : fallback;

    private static float ReadFloat(JsonElement args, string name, float fallback)
        => args.ValueKind == JsonValueKind.Object && args.TryGetProperty(name, out var el) && el.ValueKind == JsonValueKind.Number
            ? (float)el.GetDouble()
            : fallback;

    private static float? ReadOptionalFloat(JsonElement args, string name)
        => args.ValueKind == JsonValueKind.Object && args.TryGetProperty(name, out var el) && el.ValueKind == JsonValueKind.Number
            ? (float)el.GetDouble()
            : null;

    private static int ReadInt(JsonElement args, string name, int fallback)
        => args.ValueKind == JsonValueKind.Object && args.TryGetProperty(name, out var el) && el.ValueKind == JsonValueKind.Number
            ? (int)el.GetDouble()
            : fallback;

    public void Dispose()
    {
        StopAllAxes();
        _udp.Dispose();
        _http.Dispose();
    }
}
