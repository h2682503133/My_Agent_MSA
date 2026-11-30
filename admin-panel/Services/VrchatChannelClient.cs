using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Threading;
using System.Threading.Tasks;

namespace MyAgentAdminPanel.Services;

/// <summary>VRChat 渠道设置（可在 admin-panel 里改，落盘到 config/vrc/admin.json）。</summary>
public sealed class VrchatSettings
{
    /// <summary>解析服务（容器）地址。</summary>
    public string ParseBase { get; set; } = "http://127.0.0.1:5301";


    /// <summary>OSC 目标（本机 VRChat）。</summary>
    public string OscHost { get; set; } = "127.0.0.1";
    public int OscPort { get; set; } = 9000;

    /// <summary>会话模式：shared = 与 QQ 私聊共用上下文（qq_&lt;user_id&gt;）；independent = 独立会话。</summary>
    public string SessionMode { get; set; } = "independent";

    /// <summary>共用 QQ 会话时填你的 QQ 号；独立会话时作为本地用户标识。</summary>
    public string UserId { get; set; } = "owner";

    /// <summary>指定智能体（留空用 orchestrator 默认）。</summary>
    public string AgentId { get; set; } = "";

    /// <summary>覆盖 session_id（留空按 SessionMode 自动生成）。</summary>
    public string SessionIdOverride { get; set; } = "";

    /// <summary>AI 那只 VRChat 的进程号（截图/聊天捕获用）。</summary>
    public int VrchatProcessId { get; set; }

    /// <summary>你自己那只 VRChat 的进程号（仅记录/展示，不参与捕获）。</summary>
    public int UserProcessId { get; set; }

    /// <summary>聊天回复轮询间隔（毫秒）。</summary>
    public int ReplyPollMs { get; set; } = 1000;

    /// <summary>是否把 VRChat 画面定期推给解析服务（供 image-view 无参“看一眼”）。</summary>
    public bool EnableShotPush { get; set; } = true;

    /// <summary>只在 VRChat 前台时推。</summary>
    public bool ShotOnlyWhenForeground { get; set; } = true;

    /// <summary>推送帧率。</summary>
    public int ShotPushFps { get; set; } = 1;

    /// <summary>每条发往 AI 的消息都自动附带一张当前画面（data URL）。</summary>
    public bool AttachShotAlways { get; set; } = true;

    /// <summary>附图缩到的最大宽度 / JPEG 质量。</summary>
    public int ShotMaxWidth { get; set; } = 1280;
    public long ShotJpegQuality { get; set; } = 82;

    public static string DefaultPath()
    {
        var root = FindRepoRoot();
        return Path.Combine(root, "config", "vrc", "admin.json");
    }

    public static string FindRepoRoot()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null)
        {
            if (Directory.Exists(Path.Combine(dir.FullName, "config")) &&
                Directory.Exists(Path.Combine(dir.FullName, "services")))
                return dir.FullName;
            dir = dir.Parent;
        }
        return AppContext.BaseDirectory;
    }

    public static VrchatSettings Load(string? path = null)
    {
        path ??= DefaultPath();
        try
        {
            if (File.Exists(path))
            {
                var json = File.ReadAllText(path);
                var loaded = JsonSerializer.Deserialize<VrchatSettings>(json, Options);
                if (loaded != null) return loaded;
            }
        }
        catch
        {
            // 配置坏了就用默认值，不阻塞启动
        }
        return new VrchatSettings();
    }

    public void Save(string? path = null)
    {
        path ??= DefaultPath();
        Directory.CreateDirectory(Path.GetDirectoryName(path)!);
        File.WriteAllText(path, JsonSerializer.Serialize(this, Options));
    }

    /// <summary>算出生效的 session_id（与 vrchat-service 的规则一致）。</summary>
    public string EffectiveSessionId()
    {
        if (!string.IsNullOrWhiteSpace(SessionIdOverride)) return SessionIdOverride.Trim();
        var uid = string.IsNullOrWhiteSpace(UserId) ? "owner" : UserId.Trim();
        return string.Equals(SessionMode, "shared", StringComparison.OrdinalIgnoreCase)
            ? $"qq_{uid}"
            : $"vrchat_{uid}";
    }

    private static readonly JsonSerializerOptions Options = new()
    {
        WriteIndented = true,
        PropertyNamingPolicy = JsonNamingPolicy.CamelCase,
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull,
    };
}

/// <summary>来自 orchestrator 的一条回复。</summary>
public sealed record VrcReply(long Seq, string Text, IReadOnlyList<string> Images, double At);

/// <summary>VRChat 渠道客户端：提交消息 / 拉取回复（都走 vrchat-service 的 HTTP 接口）。</summary>
public sealed partial class VrchatChannelClient : IDisposable
{
    private readonly HttpClient _http = new() { Timeout = TimeSpan.FromSeconds(10) };
    private VrchatSettings _settings;
    // 游标由服务端维护（取走即消费），客户端不再自己记，避免重启重放
    /// <summary>最近一次请求失败的原因（成功时清空），供页面提示。</summary>
    public string LastError { get; private set; } = "";


    public VrchatChannelClient(VrchatSettings settings) => _settings = settings;

    public void UpdateSettings(VrchatSettings settings) => _settings = settings;

    private string Base => _settings.ParseBase.TrimEnd('/');

    /// <summary>提交一条用户消息给 orchestrator。</summary>
    public async Task<(bool Ok, string Error)> SubmitAsync(string text, IReadOnlyList<string>? images = null,
                                                           CancellationToken ct = default)
    {
        // 模型只能访问 data URL / http URL；本地文件路径一律先转成压缩后的 data URL
        var normalized = new List<string>();
        foreach (var item in images ?? Array.Empty<string>())
        {
            var raw = (item ?? "").Trim();
            if (raw.Length == 0) continue;
            if (raw.StartsWith("data:", StringComparison.OrdinalIgnoreCase) ||
                raw.StartsWith("http://", StringComparison.OrdinalIgnoreCase) ||
                raw.StartsWith("https://", StringComparison.OrdinalIgnoreCase))
            {
                normalized.Add(raw);
                continue;
            }
            try
            {
                if (!File.Exists(raw)) continue;
                using var bmp = new System.Drawing.Bitmap(raw);
                var jpeg = VrchatScreenService.EncodeForPush(bmp, _settings.ShotMaxWidth, _settings.ShotJpegQuality);
                normalized.Add($"data:image/jpeg;base64,{Convert.ToBase64String(jpeg)}");
            }
            catch
            {
                // 读不了就跳过（不要因为一张图让整条消息发不出去）
            }
        }

        var body = JsonSerializer.Serialize(new
        {
            text,
            images = normalized,
            session_mode = _settings.SessionMode,
            user_id = _settings.UserId,
            agent_id = _settings.AgentId,
            session_id = _settings.EffectiveSessionId(),
        });
        using var content = new StringContent(body, System.Text.Encoding.UTF8, "application/json");
        try
        {
            using var resp = await _http.PostAsync(Base + "/submit", content, ct).ConfigureAwait(false);
            var json = await resp.Content.ReadAsStringAsync(ct).ConfigureAwait(false);
            using var doc = JsonDocument.Parse(json);
            var ok = doc.RootElement.TryGetProperty("ok", out var okEl) && okEl.GetBoolean();
            var err = doc.RootElement.TryGetProperty("error", out var errEl) ? errEl.GetString() ?? "" : "";
            return (ok, ok ? "" : (err.Length > 0 ? err : $"http_{(int)resp.StatusCode}"));
        }
        catch (Exception ex)
        {
            return (false, ex.Message);
        }
    }

    /// <summary>拉取新回复（增量）。</summary>
    public async Task<IReadOnlyList<VrcReply>> PollRepliesAsync(CancellationToken ct = default)
    {
        try
        {
            using var resp = await _http.GetAsync($"{Base}/replies", ct).ConfigureAwait(false);
            var json = await resp.Content.ReadAsStringAsync(ct).ConfigureAwait(false);
            using var doc = JsonDocument.Parse(json);
            if (!doc.RootElement.TryGetProperty("replies", out var arr) || arr.ValueKind != JsonValueKind.Array)
                return Array.Empty<VrcReply>();

            var list = new List<VrcReply>();
            foreach (var item in arr.EnumerateArray())
            {
                var seq = item.TryGetProperty("seq", out var s) ? s.GetInt64() : 0;
                var text = item.TryGetProperty("text", out var t) ? t.GetString() ?? "" : "";
                var at = item.TryGetProperty("at", out var a) ? a.GetDouble() : 0;
                var images = new List<string>();
                if (item.TryGetProperty("images", out var imgs) && imgs.ValueKind == JsonValueKind.Array)
                    images.AddRange(imgs.EnumerateArray().Select(x => x.GetString() ?? "").Where(x => x.Length > 0));
                list.Add(new VrcReply(seq, text, images, at));
            }
            LastError = "";
            return list;
        }
        catch (Exception ex)
        {
            LastError = ex.Message;
            return Array.Empty<VrcReply>();
        }
    }

    public void ResetCursor() { /* 游标在服务端，无需重置 */ }

    public void Dispose() => _http.Dispose();
}
