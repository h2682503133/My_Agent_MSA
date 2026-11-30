using System;
using System.IO;
using System.Net.Http;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;

namespace MyAgentAdminPanel.Services;

public sealed partial class VrchatChannelClient
{
    /// <summary>把一张 VRChat 画面推给 vrchat-service（image-view 无参时读最新一帧）。</summary>
    public async Task<(bool Ok, string Error)> PushShotAsync(byte[] bytes, CancellationToken ct = default,
                                                             string contentType = "image/png")
    {
        if (bytes == null || bytes.Length == 0) return (false, "empty_image");
        using var content = new ByteArrayContent(bytes);
        content.Headers.ContentType = new System.Net.Http.Headers.MediaTypeHeaderValue(contentType);
        try
        {
            using var resp = await _http.PostAsync(Base + "/shot", content, ct).ConfigureAwait(false);
            var json = await resp.Content.ReadAsStringAsync(ct).ConfigureAwait(false);
            using var doc = JsonDocument.Parse(json);
            var ok = doc.RootElement.TryGetProperty("ok", out var okEl) && okEl.GetBoolean();
            return (ok, ok ? "" : json);
        }
        catch (Exception ex)
        {
            return (false, ex.Message);
        }
    }
}

public sealed partial class VrchatChannelClient
{
    /// <summary>确认渠道侧能取到画面（返回字节数、类型、帧龄）。</summary>
    public async Task<(bool Ok, long Bytes, string CType, double Age, string Error)> CheckShotAsync(
        CancellationToken ct = default)
    {
        try
        {
            using var resp = await _http.GetAsync(Base + "/shot/check", ct).ConfigureAwait(false);
            var json = await resp.Content.ReadAsStringAsync(ct).ConfigureAwait(false);
            using var doc = JsonDocument.Parse(json);
            var r = doc.RootElement;
            var ok = r.TryGetProperty("ok", out var o) && o.GetBoolean();
            var bytes = r.TryGetProperty("bytes", out var b) ? b.GetInt64() : 0;
            var ctype = r.TryGetProperty("ctype", out var c) ? c.GetString() ?? "" : "";
            var age = r.TryGetProperty("age", out var a) ? a.GetDouble() : 0;
            return (ok, bytes, ctype, age, ok ? "" : "empty_shot");
        }
        catch (Exception ex)
        {
            return (false, 0, "", 0, ex.Message);
        }
    }
}

/// <summary>周期性把 VRChat 画面推给解析服务（默认 1 fps），供“看一眼”工具取用。</summary>
public sealed class ShotPublisher : IDisposable
{
    private readonly VrchatScreenService _screen;
    private readonly VrchatChannelClient _client;
    private CancellationTokenSource? _cts;

    public TimeSpan Interval { get; set; } = TimeSpan.FromSeconds(1);

    /// <summary>推送前缩到的最大宽度（像素）。</summary>
    public int MaxWidth { get; set; } = 1280;

    /// <summary>JPEG 质量（1–100）。</summary>
    public long JpegQuality { get; set; } = 82;

    /// <summary>只在 VRChat 是前台窗口时推（省带宽；默认开）。</summary>
    public bool OnlyWhenForeground { get; set; } = true;

    /// <summary>额外门控（例如“只在聊天监听期间推”），返回 false 就跳过这一帧。</summary>
    public Func<bool>? ShouldPush { get; set; }
    public int? VrchatProcessId { get; set; }
    public DateTime LastPushUtc { get; private set; } = DateTime.MinValue;
    public string LastError { get; private set; } = "";

    public ShotPublisher(VrchatScreenService screen, VrchatChannelClient client)
    {
        _screen = screen;
        _client = client;
    }

    public void Start()
    {
        if (_cts != null) return;
        _cts = new CancellationTokenSource();
        _ = LoopAsync(_cts.Token);
    }

    public void Stop()
    {
        _cts?.Cancel();
        _cts?.Dispose();
        _cts = null;
    }

    private async Task LoopAsync(CancellationToken ct)
    {
        while (!ct.IsCancellationRequested)
        {
            try
            {
                if (OnlyWhenForeground && !_screen.IsForegroundVrchat(VrchatProcessId))
                {
                    await Task.Delay(Interval, ct).ConfigureAwait(false);
                    continue;
                }
                if (ShouldPush != null && !ShouldPush())
                {
                    await Task.Delay(Interval, ct).ConfigureAwait(false);
                    continue;
                }
                using var bmp = _screen.CaptureWindow(VrchatProcessId);
                if (bmp != null)
                {
                    // 压缩后再推：原尺寸 PNG 2~4MB，模型侧会嫌大
                    var jpeg = VrchatScreenService.EncodeForPush(bmp, MaxWidth, JpegQuality);
                    var (ok, err) = await _client.PushShotAsync(jpeg, ct, "image/jpeg").ConfigureAwait(false);
                    if (ok) LastPushUtc = DateTime.UtcNow;
                    else LastError = err;
                }
                else
                {
                    LastError = _screen.LastError;
                }
            }
            catch (OperationCanceledException)
            {
                return;
            }
            catch (Exception ex)
            {
                LastError = ex.Message;
            }
            try { await Task.Delay(Interval, ct).ConfigureAwait(false); }
            catch (OperationCanceledException) { return; }
        }
    }

    public void Dispose() => Stop();
}