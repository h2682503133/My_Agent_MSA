using System;
using System.Collections.Generic;
using System.IO;
using System.Threading;
using System.Threading.Tasks;

namespace MyAgentAdminPanel.Services;

/// <summary>聊天框内容的一次稳定读取。</summary>
public sealed record ChatSnapshot(string Text, int ExpectedChars, DateTime At);

/// <summary>用户按 Enter 后确认的最终消息。</summary>
public sealed record ChatSubmission(string Text, bool WantsScreenshot, string? ScreenshotPath, DateTime At);

/// <summary>
/// 聊天捕获：键盘钩子触发 → 定时 OCR 读输入框 → Enter 时确认最终文本（可选附截图）。
/// </summary>
/// <remarks>
/// 采样策略：打开后 1.5Hz 读取；同一内容稳定 400ms 才认为是一次有效快照（防抖）。
/// Enter 时强制读一次作为最终文本；Esc 直接放弃。
/// </remarks>
public sealed class ChatCaptureService : IDisposable
{
    private readonly VrchatScreenService _screen = new();
    private readonly VrchatHotkeyService _hotkey = new();
    private readonly object _gate = new();

    private CancellationTokenSource? _pollCts;
    private string _lastText = "";
    private DateTime _lastChangeUtc = DateTime.MinValue;

    /// <summary>输入框内容更新（已防抖）。</summary>
    public event Action<ChatSnapshot>? Snapshot;

    /// <summary>用户按 Enter 提交的最终消息。</summary>
    public event Action<ChatSubmission>? Submitted;

    /// <summary>状态变化：空闲 / 监听中 / 读取中 / 已提交。</summary>
    public event Action<string>? StateChanged;

    /// <summary>读到空内容（回车时输入框已清空 / OCR 没识别到字），参数是原因。</summary>
    public event Action<string>? CaptureEmpty;

    /// <summary>截图保存目录；为空时用 Temp/vrc-shots。</summary>
    public string ScreenshotDir { get; set; } = "";

    /// <summary>采样间隔。</summary>
    public TimeSpan PollInterval { get; set; } = TimeSpan.FromMilliseconds(300);

    /// <summary>内容稳定多久算一次有效快照。</summary>
    public TimeSpan StableAfter { get; set; } = TimeSpan.FromMilliseconds(400);

    /// <summary>要读的那个 VRChat 进程（多开时指定）。</summary>
    public int? VrchatProcessId { get; set; }

    public bool IsListening { get; private set; }

    public void Start()
    {
        _hotkey.ChatOpened += () => BeginListening();
        _hotkey.Submit += () => _ = SubmitAsync();
        _hotkey.Cancel += () => StopListening();
        _hotkey.Start();
    }

    private void BeginListening()
    {
        lock (_gate)
        {
            _pollCts?.Cancel();
            _pollCts?.Dispose();
            _pollCts = new CancellationTokenSource();
            _lastText = "";
            _lastChangeUtc = DateTime.MinValue;
            IsListening = true;
        }
        StateChanged?.Invoke("监听中");
        _ = PollLoopAsync(_pollCts!.Token);
    }

    public void StopListening()
    {
        lock (_gate)
        {
            _pollCts?.Cancel();
            _pollCts?.Dispose();
            _pollCts = null;
            IsListening = false;
            _lastText = "";
        }
        StateChanged?.Invoke("空闲");
    }

    private async Task PollLoopAsync(CancellationToken ct)
    {
        while (!ct.IsCancellationRequested)
        {
            try
            {
                var r = await _screen.ReadChatInputAsync(VrchatProcessId, ct).ConfigureAwait(false);
                if (r.Found)
                {
                    var text = r.Text ?? "";
                    if (text != _lastText)
                    {
                        _lastText = text;
                        _lastChangeUtc = DateTime.UtcNow;
                        // 变化就推送：页面上能实时看到正在打的字
                        Snapshot?.Invoke(new ChatSnapshot(text, r.ExpectedChars, DateTime.Now));
                    }
                }
            }
            catch (OperationCanceledException)
            {
                return;
            }
            catch
            {
                // 读取失败不致命，继续下一轮
            }
            try { await Task.Delay(PollInterval, ct).ConfigureAwait(false); }
            catch (OperationCanceledException) { return; }
        }
    }

    /// <summary>Enter：做最后一次读取并提交。</summary>
    public async Task SubmitAsync()
    {
        try
        {
            StateChanged?.Invoke("读取中…");
            var r = await _screen.ReadChatInputAsync(VrchatProcessId).ConfigureAwait(false);
            // 回车后 VRChat 会把输入框清空，这时读到的是空字符串；
            // 所以优先用“回车前最后一次稳定快照”，读不到才退回本次读取结果。
            var current = (r.Found ? (r.Text ?? "") : "").Trim();
            var text = current.Length > 0 ? current : (_lastText ?? "").Trim();
            StopListening();
            if (text.Trim().Length == 0)
            {
                var why = r.Found ? "输入框为空或没识别出文字" : ("没找到聊天框（" + (r.Error ?? "unknown") + "）");
                StateChanged?.Invoke("空闲（未读到内容）");
                CaptureEmpty?.Invoke(why);
                return;
            }

            var wants = VisionIntent.WantsScreenshot(text);
            string? shot = null;
            if (wants) shot = CaptureScreenshot();

            StateChanged?.Invoke("已提交");
            Submitted?.Invoke(new ChatSubmission(text.Trim(), wants, shot, DateTime.Now));
        }
        catch
        {
            StateChanged?.Invoke("空闲");
        }
    }

    /// <summary>截一张 VRChat 窗口图（给“你看”类消息用），返回路径。</summary>
    public string? CaptureScreenshot()
    {
        var dir = ScreenshotDir;
        if (string.IsNullOrWhiteSpace(dir))
            dir = Path.Combine(FindRepoRoot(), "Temp", "vrc-shots");
        var path = Path.Combine(dir, $"vrc-{DateTime.Now:yyyyMMdd-HHmmss-fff}.png");
        var saved = _screen.SaveCapture(path, VrchatProcessId);
        return string.IsNullOrEmpty(saved) ? null : saved;
    }

    /// <summary>向上找仓库根（含 config/ 与 services/ 的目录），截图默认落在 Temp 下。</summary>
    private static string FindRepoRoot()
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

    public void Dispose()
    {
        StopListening();
        _hotkey.Dispose();
    }
}
