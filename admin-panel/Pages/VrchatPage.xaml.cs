using System;
using System.Collections.Generic;
using System.Linq;
using System.Net.Http;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Threading;
using MyAgentAdminPanel.Services;

namespace MyAgentAdminPanel.Pages;

/// <summary>VRChat 渠道页：配置、启停、手动说话/动作、聊天捕获、日志。</summary>
public partial class VrchatPage : Page
{
    private readonly VrchatSettings _settings;
    private VrchatOscService? _osc;
    private VrchatChannelClient? _channel;
    private ChatCaptureService? _capture;
    private ShotPublisher? _shots;
    private DispatcherTimer? _replyTimer;
    private DispatcherTimer? _healthTimer;
    private bool _serviceOnline;
    private string _lastPollError = "";
    private string _captureState = "空闲";
    private bool _running;

    public VrchatPage()
    {
        InitializeComponent();
        _settings = VrchatSettings.Load();
        LoadSettingsToUi();
        Log("页面初始化完成，配置来自 " + VrchatSettings.DefaultPath());
        // 注意：离开页面**不停服务**（否则切页就断）；只在程序退出时由窗口关闭处理
        Loaded += (_, _) => { _ = ProbeServiceAsync(); };
        IsVisibleChanged += (_, _) => { if (IsVisible) _ = ProbeServiceAsync(); };
    }

    // ── 配置 ↔ UI ──────────────────────────────────────────────
    private void LoadSettingsToUi()
    {
        TxtParseBase.Text = _settings.ParseBase;
        TxtOscPort.Text = _settings.OscPort.ToString();
        TxtUserId.Text = _settings.UserId;
        TxtAgentId.Text = _settings.AgentId;
        TxtSessionId.Text = _settings.SessionIdOverride;
        CmbPid.Text = _settings.VrchatProcessId.ToString();
        ChkShotPush.IsChecked = _settings.EnableShotPush;
        ChkFrontOnly.IsChecked = _settings.ShotOnlyWhenForeground;
        foreach (var item in CmbSessionMode.Items.OfType<ComboBoxItem>())
            item.IsSelected = string.Equals(item.Tag as string, _settings.SessionMode, StringComparison.OrdinalIgnoreCase);
        UpdateStatus();
    }

    private void SaveUiToSettings()
    {
        _settings.ParseBase = TxtParseBase.Text.Trim();
        if (int.TryParse(TxtOscPort.Text.Trim(), out var port)) _settings.OscPort = port;
        _settings.UserId = TxtUserId.Text.Trim();
        _settings.AgentId = TxtAgentId.Text.Trim();
        _settings.SessionIdOverride = TxtSessionId.Text.Trim();
        _settings.VrchatProcessId = ParsePid(CmbPid.Text);
        _settings.SessionMode = (CmbSessionMode.SelectedItem as ComboBoxItem)?.Tag as string ?? "independent";
        _settings.EnableShotPush = ChkShotPush.IsChecked == true;
        _settings.ShotOnlyWhenForeground = ChkFrontOnly.IsChecked == true;
        _channel?.UpdateSettings(_settings);
        UpdateStatus();
    }

    private void UpdateStatus()
    {
        TxtStatusSession.Text = "会话：" + _settings.EffectiveSessionId();
        TxtStatusOsc.Text = $"OSC：{_settings.OscHost}:{_settings.OscPort}";
        TxtStatusShot.Text = _settings.EnableShotPush
            ? $"画面推送：开（仅前台={_settings.ShotOnlyWhenForeground}）"
            : "画面推送：关";
        TxtStatusChat.Text = "聊天捕获：" + (_capture?.IsListening == true ? "监听中" : "空闲");
    }

    // ── 按钮 ──────────────────────────────────────────────────
    /// <summary>从 "43064 · 1920×1009" 或纯数字里取 pid；取不到按 0（自动）。</summary>
    private static int ParsePid(string? text)
    {
        var raw = (text ?? "").Trim();
        if (raw.Length == 0) return 0;
        var head = raw.Split(' ', '·', '\t')[0].Trim();
        return int.TryParse(head, out var pid) ? pid : 0;
    }

    private void BtnScanPid_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            var windows = VrchatScreenService.ListVrchatWindows();
            var current = ParsePid(CmbPid.Text);
            CmbPid.Items.Clear();
            CmbPid.Items.Add("0 · 自动");
            var oscPid2 = VrchatScreenService.FindOscOwnerPid(_settings.OscPort);
            foreach (var w in windows)
                CmbPid.Items.Add($"{w.ProcessId} · {w.Width}×{w.Height}" + (w.ProcessId == oscPid2 ? " ← AI(OSC)" : " ← 你的"));
            var other = windows.FirstOrDefault(w => w.ProcessId != oscPid2);
            if (other != null)
            {
                _settings.UserProcessId = other.ProcessId;
                Log($"已记录：AI 实例 pid={oscPid2}，你的实例 pid={other.ProcessId}");
            }
            if (windows.Count == 0)
            {
                CmbPid.Text = "0";
                Log("没有找到 VRChat 窗口（游戏没开？）");
                return;
            }
            // 保持原来的选择；没有就选面积最大的那个
            var keep = windows.FirstOrDefault(w => w.ProcessId == current);
            CmbPid.Text = keep?.ToString() ?? windows[0].ToString();
            Log($"找到 {windows.Count} 个 VRChat 窗口：" +
                string.Join("，", windows.Select(w => $"{w.ProcessId}({w.Width}×{w.Height})")));
        }
        catch (Exception ex)
        {
            Log("扫描失败：" + ex.Message);
        }
    }

    private void BtnSave_Click(object sender, RoutedEventArgs e)
    {
        SaveUiToSettings();
        try { _settings.Save(); Log("配置已保存"); }
        catch (Exception ex) { Log("保存失败：" + ex.Message); }
    }

    private void BtnStart_Click(object sender, RoutedEventArgs e)
    {
        if (_running) return;
        SaveUiToSettings();
        try
        {
            _osc = new VrchatOscService(_settings.ParseBase, _settings.OscHost, _settings.OscPort);
            _channel = new VrchatChannelClient(_settings);
            _capture = new ChatCaptureService { VrchatProcessId = _settings.UserProcessId };
            _capture.StateChanged += state => Dispatcher.Invoke(() =>
            {
                _captureState = state;
                TxtStatusChat.Text = "聊天捕获：" + state;
            });
            _capture.Snapshot += s => Dispatcher.Invoke(() =>
            {
                TxtLastInput.Text = "输入框：" + s.Text;
                TxtStatusChat.Text = "聊天捕获：监听中";
            });
            _capture.Submitted += s => Dispatcher.Invoke(() => _ = OnSubmittedAsync(s));
            _capture.CaptureEmpty += why => Dispatcher.Invoke(() =>
            {
                Log("聊天捕获：读取为空 —— " + why);
                TxtLastInput.Text = "（未读到内容）";
            });
            if (ChkHotkey.IsChecked == true) _capture.Start();

            if (_settings.EnableShotPush)
            {
                _shots = new ShotPublisher(new VrchatScreenService(), _channel)
                {
                    Interval = TimeSpan.FromSeconds(1.0 / Math.Max(1, _settings.ShotPushFps)),
                    OnlyWhenForeground = _settings.ShotOnlyWhenForeground,
                    VrchatProcessId = _settings.VrchatProcessId,
                };
                _shots.Start();
            }

            _replyTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(Math.Max(200, _settings.ReplyPollMs)) };
            _replyTimer.Tick += async (_, _) => await PollRepliesAsync();
            _replyTimer.Start();

            _healthTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(5) };
            _healthTimer.Tick += async (_, _) => await ProbeServiceAsync();
            _healthTimer.Start();

            // 自动分配两只实例：AI = OSC 持有者；你的 = 另一只
            if (VrchatScreenService.DetectInstances(out var aiPid, out var userPid, _settings.OscPort))
            {
                _settings.VrchatProcessId = aiPid;
                _settings.UserProcessId = userPid;
                try { _settings.Save(); } catch { }
                Log($"自动识别：AI 实例 pid={aiPid}（截图/视觉）；你的实例 pid={(userPid > 0 ? userPid.ToString() : "未找到")}（聊天捕获）");
            }
            else
            {
                Log("自动识别失败：没找到带窗口的 VRChat，聊天捕获与截图都会失败");
            }

            _running = true;
            BtnStart.IsEnabled = false;
            BtnStop.IsEnabled = true;
            Log("已启动（热键捕获 / 画面推送 / 回复轮询）");
            UpdateStatus();
            _ = ProbeServiceAsync();
        }
        catch (Exception ex)
        {
            Log("启动失败：" + ex.Message);
        }
    }

    private void BtnStop_Click(object sender, RoutedEventArgs e) => StopAll();

    private void StopAll()
    {
        _running = false;
        BtnStart.IsEnabled = true;
        BtnStop.IsEnabled = false;
        _replyTimer?.Stop();
        _replyTimer = null;
        _healthTimer?.Stop();
        _healthTimer = null;
        _shots?.Dispose();
        _shots = null;
        _capture?.Dispose();
        _capture = null;
        _osc?.StopAllAxes();
        _osc?.Dispose();
        _osc = null;
        _channel?.Dispose();
        _channel = null;
        Log("已停止");
        UpdateStatus();
    }

    private void BtnStopAxes_Click(object sender, RoutedEventArgs e)
    {
        _osc?.StopAllAxes();
        Log("已释放所有移动轴");
    }

    private async void BtnShot_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            var screen = new VrchatScreenService();
            var path = screen.SaveCapture(System.IO.Path.Combine(
                VrchatSettings.FindRepoRoot(), "Temp", "vrc-shots", $"manual-{DateTime.Now:HHmmss}.png"),
                _settings.VrchatProcessId);
            if (string.IsNullOrEmpty(path)) { Log("截图失败：" + screen.LastError); return; }
            if (_channel != null)
            {
                // 压缩后再推（原尺寸 PNG 会被模型侧嫌大）
                using var bmp = new System.Drawing.Bitmap(path);
                var jpeg = VrchatScreenService.EncodeForPush(bmp, 1280, 82);
                var (ok, err) = await _channel.PushShotAsync(jpeg, contentType: "image/jpeg");
                Log(ok ? $"已推送一帧画面（{jpeg.Length / 1024} KB）" : "推送失败：" + err);
            }
            else Log("截图已保存：" + path + "（未启动，未推送）");
        }
        catch (Exception ex)
        {
            Log("截图异常：" + ex.Message);
        }
    }

    private async void BtnPlayLocal_Click(object sender, RoutedEventArgs e)
    {
        var text = TxtSay.Text?.Trim() ?? "";
        if (text.Length == 0) return;
        if (_osc == null) { Log("请先启动"); return; }
        Log("本地播放：" + text);
        var err = await _osc.ReplySequencedAsync(text, avatarId: "");
        if (err.Length > 0) Log("播放错误：" + err);
    }

    private async void BtnSubmit_Click(object sender, RoutedEventArgs e)
    {
        var text = TxtSay.Text?.Trim() ?? "";
        if (text.Length == 0) return;
        if (_channel == null) { Log("请先启动"); return; }
        Log("提交给 AI：" + text);
        var images = new List<string>();
        if (_settings.AttachShotAlways)
        {
            var dataUrl = await PrepareShotForSendAsync();
            if (!string.IsNullOrEmpty(dataUrl)) images.Add(dataUrl!);
        }
        var (ok, err) = await _channel.SubmitAsync(text, images);
        Log(ok ? "已提交" : "提交失败：" + err);
    }

    // ── 聊天捕获 → 提交 ────────────────────────────────────────
    private async Task OnSubmittedAsync(ChatSubmission s)
    {
        TxtLastInput.Text = "提交：" + s.Text;
        Log($"收到聊天输入：{s.Text}" + (s.WantsScreenshot ? "（附截图）" : ""));
        if (_channel == null) return;
        var images = new List<string>();
        var wantShot = s.WantsScreenshot || _settings.AttachShotAlways;
        if (wantShot)
        {
            var dataUrl = await PrepareShotForSendAsync();
            if (!string.IsNullOrEmpty(dataUrl)) images.Add(dataUrl!);
        }
        var (ok, err) = await _channel.SubmitAsync(s.Text, images);
        Log(ok ? "已提交给 AI" : "提交失败：" + err);
    }

    // ── 回复轮询 → 播到 VRChat ─────────────────────────────────
    private async Task PollRepliesAsync()
    {
        if (_channel == null || _osc == null) return;
        var replies = await _channel.PollRepliesAsync();
        var pollErr = _channel.LastError;
        if (pollErr != _lastPollError)
        {
            _lastPollError = pollErr;
            if (pollErr.Length > 0) Log("拉取回复失败：" + pollErr);
        }
        foreach (var r in replies)
        {
            Log($"AI 回复：{r.Text}");
            var playErr = await _osc.ReplySequencedAsync(r.Text, avatarId: "");
            if (playErr.Length > 0) Log("播放错误：" + playErr);
        }
    }

    private async Task ProbeServiceAsync()
    {
        try
        {
            using var http = new HttpClient { Timeout = TimeSpan.FromSeconds(4) };
            var resp = await http.GetAsync(_settings.ParseBase.TrimEnd('/') + "/health");
            var online = resp.IsSuccessStatusCode;
            TxtStatusService.Text = online ? "解析服务：在线" : $"解析服务：异常 {(int)resp.StatusCode}";
            if (online != _serviceOnline)
            {
                _serviceOnline = online;
                Log(online ? "解析服务已连接" : $"解析服务异常：HTTP {(int)resp.StatusCode}");
            }
        }
        catch (Exception ex)
        {
            TxtStatusService.Text = "解析服务：离线（" + ex.Message + "）";
            if (_serviceOnline)
            {
                _serviceOnline = false;
                Log("解析服务断开：" + ex.Message);
            }
        }
    }

    /// <summary>截图 → 推给渠道 → 确认容器侧可取回 → 返回 data URL。</summary>
    private async Task<string?> PrepareShotForSendAsync()
    {
        try
        {
            var screen = new VrchatScreenService();
            using var bmp = screen.CaptureWindow(_settings.VrchatProcessId);
            if (bmp == null) { Log("截图失败：" + screen.LastError); return null; }
            Log($"截图来源：{screen.LastCaptureSource}（{(screen.LastCaptureSource == "screen" ? "屏幕抓取，可能被遮挡" : "PrintWindow，安全")}）");
            var jpeg = VrchatScreenService.EncodeForPush(bmp, _settings.ShotMaxWidth, _settings.ShotJpegQuality);

            if (_channel != null)
            {
                var (pushOk, pushErr) = await _channel.PushShotAsync(jpeg, contentType: "image/jpeg");
                if (!pushOk) Log("画面推送失败：" + pushErr);

                var (ok, bytes, ctype, age, err) = await _channel.CheckShotAsync();
                if (!ok)
                {
                    // 重推一次再确认
                    await _channel.PushShotAsync(jpeg, contentType: "image/jpeg");
                    (ok, bytes, ctype, age, err) = await _channel.CheckShotAsync();
                }
                if (ok) Log($"画面已就绪：{bytes / 1024} KB / {ctype} / {age:F1}s（容器侧可访问）");
                else Log("画面在容器侧不可访问：" + err);
            }

            return $"data:image/jpeg;base64,{Convert.ToBase64String(jpeg)}";
        }
        catch (Exception ex)
        {
            Log("准备截图异常：" + ex.Message);
            return null;
        }
    }

    /// <summary>截一张当前画面并转成 data URL（orchestrator 的 images 只认这种）。</summary>
    private string? CaptureShotDataUrl()
    {
        try
        {
            var screen = new VrchatScreenService();
            using var bmp = screen.CaptureWindow(_settings.VrchatProcessId);
            if (bmp == null) return null;
            var jpeg = VrchatScreenService.EncodeForPush(bmp, _settings.ShotMaxWidth, _settings.ShotJpegQuality);
            return $"data:image/jpeg;base64,{Convert.ToBase64String(jpeg)}";
        }
        catch (Exception ex)
        {
            Log("截图失败：" + ex.Message);
            return null;
        }
    }

    private void Log(string message)
    {
        LstLog.Items.Add($"[{DateTime.Now:HH:mm:ss}] {message}");
        if (LstLog.Items.Count > 500) LstLog.Items.RemoveAt(0);
        LstLog.ScrollIntoView(LstLog.Items[LstLog.Items.Count - 1]);
    }
}
