using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.IO;
using System.Linq;
using System.Text.RegularExpressions;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.WindowsRuntime;
using System.Threading;
using System.Threading.Tasks;
using Windows.Graphics.Imaging;
using Windows.Media.Ocr;
using Windows.Storage.Streams;

namespace MyAgentAdminPanel.Services;

/// <summary>OCR 识别到的一行（坐标已换算回窗口客户区像素）。</summary>
public sealed record OcrLine(string Text, Rectangle Bounds);

/// <summary>聊天输入框读取结果。</summary>
public sealed record ChatInputResult(bool Found, string Text, IReadOnlyList<OcrLine> Lines, string Error, int ExpectedChars = -1)
{
    public static ChatInputResult Fail(string error, IReadOnlyList<OcrLine>? lines = null)
        => new(false, "", lines ?? Array.Empty<OcrLine>(), error, -1);
}

/// <summary>VRChat 屏幕读取：抓窗口 → 放大 → Windows 自带 OCR（离线）。</summary>
/// <remarks>
/// OSC 拿不到聊天内容，VRChat 日志里也没有，只能看屏幕。
/// 自动定位聊天框：找标题「聊天内容 / Chat」与计数器「N / 144」，两者之间就是输入区。
/// </remarks>
public sealed class VrchatScreenService
{
    public string LanguageTag { get; set; } = "zh-Hans-CN";

    /// <summary>识别前的放大倍数（小字号必须放大，实测 2 倍可用）。</summary>
    public int Scale { get; set; } = 2;

    /// <summary>输入框最多多少字（VRChat 默认 144）。</summary>
    public int MaxChars { get; set; } = 144;

    public DateTime LastReadUtc { get; private set; } = DateTime.MinValue;
    public string LastCapturePath { get; private set; } = "";
    public string LastError { get; private set; } = "";

    /// <summary>最近一次抓图来源：printwindow / screen（排查用）。</summary>
    public string LastCaptureSource { get; private set; } = "";

    private static readonly Regex Counter = new(@"(\d+)\s*[/,，|｜]\s*(\d+)", RegexOptions.Compiled);
    // 标题：中文「聊天内容」或独立的 "Chat"（避免把左上角 "VRChat" 当标题）
    private static readonly Regex HeaderRe = new(@"聊天内容|(^|\s)Chat(\s|$)", RegexOptions.Compiled | RegexOptions.IgnoreCase);

    private static bool IsChatHeader(OcrLine line)
    {
        var t = Beautify(line.Text ?? "");
        return HeaderRe.IsMatch(t);
    }

    /// <summary>一个 VRChat 窗口（多开时用来选 pid）。</summary>
    public sealed record VrchatWindow(int ProcessId, int Width, int Height, string Title)
    {
        public override string ToString() => $"{ProcessId} · {Width}×{Height}";
    }

    /// <summary>
    /// 找出持有 OSC 端口（默认 9000）的 VRChat 进程 —— 那才是「AI 那只实例」。
    /// 多开时用户那只不会开 OSC。
    /// </summary>
    public static int FindOscOwnerPid(int port = 9000)
    {
        int size = 0;
        NativeMethods.GetExtendedUdpTable(IntPtr.Zero, ref size, false, 2 /*AF_INET*/, 1 /*OWNER_PID*/, 0);
        if (size <= 0) return 0;
        var buf = System.Runtime.InteropServices.Marshal.AllocHGlobal(size);
        try
        {
            if (NativeMethods.GetExtendedUdpTable(buf, ref size, false, 2, 1, 0) != 0) return 0;
            var count = System.Runtime.InteropServices.Marshal.ReadInt32(buf);
            var rowSize = System.Runtime.InteropServices.Marshal.SizeOf<NativeMethods.MIB_UDPROW_OWNER_PID>();
            var basePtr = IntPtr.Add(buf, 4);
            for (var i = 0; i < count; i++)
            {
                var row = System.Runtime.InteropServices.Marshal.PtrToStructure<NativeMethods.MIB_UDPROW_OWNER_PID>(
                    IntPtr.Add(basePtr, i * rowSize));
                var localPort = (ushort)(((row.dwLocalPort & 0xFF) << 8) | ((row.dwLocalPort >> 8) & 0xFF));
                if (localPort == port && row.dwOwningPid != 0)
                    return (int)row.dwOwningPid;
            }
        }
        finally
        {
            System.Runtime.InteropServices.Marshal.FreeHGlobal(buf);
        }
        return 0;
    }

    /// <summary>
    /// 自动识别两只实例：
    ///   aiPid   = 持有 OSC 端口（9000）的那只 → 截图/视觉
    ///   userPid = 另一只（没开 OSC）           → 聊天捕获
    /// </summary>
    public static bool DetectInstances(out int aiPid, out int userPid, int oscPort = 9000)
    {
        var ai = FindOscOwnerPid(oscPort);
        var windows = ListVrchatWindows();
        if (ai <= 0 && windows.Count > 0) ai = windows[0].ProcessId;

        var user = 0;
        foreach (var w in windows)
        {
            if (w.ProcessId == ai) continue;
            user = w.ProcessId;
            break;
        }

        aiPid = ai;
        userPid = user;
        return aiPid > 0;
    }

    /// <summary>列出所有带窗口的 VRChat 进程（多开时选 pid 用）。</summary>
    public static IReadOnlyList<VrchatWindow> ListVrchatWindows()
    {
        var list = new List<VrchatWindow>();
        foreach (var p in Process.GetProcessesByName("VRChat"))
        {
            var hwnd = p.MainWindowHandle;
            if (hwnd == IntPtr.Zero) continue;
            NativeMethods.GetClientRect(hwnd, out var rc);
            list.Add(new VrchatWindow(p.Id, rc.Right - rc.Left, rc.Bottom - rc.Top, p.MainWindowTitle ?? ""));
        }
        list.Sort((a, b) => b.Width * b.Height - a.Width * a.Height);
        return list;
    }

    public static Process? FindVrchat(int? processId = null)
    {
        var list = Process.GetProcessesByName("VRChat").Where(p => p.MainWindowHandle != IntPtr.Zero).ToList();
        if (list.Count == 0) return null;
        if (processId.HasValue && processId.Value > 0)
        {
            // 指定了 pid 就只认它：找不到就失败，绝不偷偷换成另一个窗口
            return list.FirstOrDefault(p => p.Id == processId.Value);
        }
        return list.OrderByDescending(p => p.MainWindowHandle.ToInt64()).First();
    }

    /// <summary>VRChat 是否在前台（推送画面时用来省带宽）。</summary>
    public bool IsForegroundVrchat(int? processId = null)
    {
        var hwnd = NativeMethods.GetForegroundWindow();
        if (hwnd == IntPtr.Zero) return false;
        NativeMethods.GetWindowThreadProcessId(hwnd, out var pid);
        if (pid == 0) return false;
        try
        {
            using var p = System.Diagnostics.Process.GetProcessById((int)pid);
            if (!string.Equals(p.ProcessName, "VRChat", StringComparison.OrdinalIgnoreCase)) return false;
            if (!processId.HasValue || processId.Value <= 0) return true;
            return (int)pid == processId.Value;
        }
        catch
        {
            return false;
        }
    }

    /// <summary>抓窗口客户区（PrintWindow 对遮挡的情况也能拿到内容）。</summary>
    public Bitmap? CaptureWindow(int? processId = null)
    {
        try
        {
            var proc = FindVrchat(processId);
            if (proc == null)
            {
                LastError = (processId.HasValue && processId.Value > 0)
                    ? $"pid_not_found: {processId}（该进程不是 VRChat 或没有窗口）"
                    : "no_vrchat_process";
                return null;
            }
            var hwnd = proc.MainWindowHandle;
            if (!NativeMethods.GetClientRect(hwnd, out var rc)) { LastError = "get_client_rect_failed"; return null; }
            int w = rc.Right - rc.Left, h = rc.Bottom - rc.Top;
            if (w <= 0 || h <= 0) { LastError = "empty_client_rect"; return null; }

            var bmp = new Bitmap(w, h, PixelFormat.Format32bppArgb);
            using (var g = Graphics.FromImage(bmp))
            {
                var hdc = g.GetHdc();
                var ok = NativeMethods.PrintWindow(hwnd, hdc, NativeMethods.PW_RENDERFULLCONTENT);
                g.ReleaseHdc(hdc);
                // PrintWindow 对 D3D 窗口偶尔返回全黑。
                // 注意：绝不能在窗口被遮挡时退回屏幕抓取 —— 那样会截到别的程序（比如面板自己）。
                if (!ok || IsMostlyBlack(bmp))
                {
                    // 再试一次 PrintWindow
                    using (var g3 = Graphics.FromImage(bmp))
                    {
                        var hdc3 = g3.GetHdc();
                        NativeMethods.PrintWindow(hwnd, hdc3, NativeMethods.PW_RENDERFULLCONTENT);
                        g3.ReleaseHdc(hdc3);
                    }
                    if (IsMostlyBlack(bmp))
                    {
                        if (!IsForegroundVrchat(processId))
                        {
                            // 不是前台 → 不许屏幕抓取，直接失败，避免把别的窗口当成游戏画面
                            LastError = "window_occluded_or_black（VRChat 不在前台，拒绝屏幕抓取）";
                            bmp.Dispose();
                            return null;
                        }
                        var origin = new NativeMethods.POINT();
                        NativeMethods.ClientToScreen(hwnd, ref origin);
                        using var g2 = Graphics.FromImage(bmp);
                        g2.CopyFromScreen(origin.X, origin.Y, 0, 0, bmp.Size, CopyPixelOperation.SourceCopy);
                        LastCaptureSource = "screen";
                    }
                    else
                    {
                        LastCaptureSource = "printwindow";
                    }
                }
                else
                {
                    LastCaptureSource = "printwindow";
                }
            }
            LastError = "";
            return bmp;
        }
        catch (Exception ex)
        {
            LastError = ex.Message;
            return null;
        }
    }

    /// <summary>采样判断是否近乎全黑（PrintWindow 失败时的典型表现）。</summary>
    private static bool IsMostlyBlack(Bitmap bmp)
    {
        long sum = 0;
        var count = 0;
        var stepX = Math.Max(1, bmp.Width / 40);
        var stepY = Math.Max(1, bmp.Height / 40);
        for (var y = 0; y < bmp.Height; y += stepY)
        {
            for (var x = 0; x < bmp.Width; x += stepX)
            {
                var c = bmp.GetPixel(x, y);
                sum += (c.R + c.G + c.B) / 3;
                count++;
            }
        }
        return count > 0 && sum / count < 6;
    }

    /// <summary>把截图压缩成 JPEG（缩放到 maxWidth，质量 quality），给“看一眼”用。</summary>
    public static byte[] EncodeForPush(Bitmap src, int maxWidth = 1280, long quality = 82)
    {
        using var ms = new MemoryStream();
        var scale = src.Width > maxWidth ? (double)maxWidth / src.Width : 1.0;
        var w = Math.Max(1, (int)Math.Round(src.Width * scale));
        var h = Math.Max(1, (int)Math.Round(src.Height * scale));
        using var resized = new Bitmap(w, h, PixelFormat.Format24bppRgb);
        using (var g = Graphics.FromImage(resized))
        {
            g.InterpolationMode = InterpolationMode.HighQualityBicubic;
            g.PixelOffsetMode = PixelOffsetMode.HighQuality;
            g.DrawImage(src, 0, 0, w, h);
        }
        var codec = ImageCodecInfo.GetImageEncoders().First(c => c.FormatID == ImageFormat.Jpeg.Guid);
        using var ep = new EncoderParameters(1);
        ep.Param[0] = new EncoderParameter(System.Drawing.Imaging.Encoder.Quality, quality);
        resized.Save(ms, codec, ep);
        return ms.ToArray();
    }

    /// <summary>保存当前窗口截图（排查/标定用），返回路径。</summary>
    public string SaveCapture(string path, int? processId = null)
    {
        using var bmp = CaptureWindow(processId);
        if (bmp == null) return "";
        var full = Path.GetFullPath(path);
        Directory.CreateDirectory(Path.GetDirectoryName(full)!);
        bmp.Save(full, ImageFormat.Png);
        LastCapturePath = full;
        return full;
    }

    /// <summary>整窗 OCR，返回带坐标的行。</summary>
    public async Task<IReadOnlyList<OcrLine>> ReadLinesAsync(int? processId = null, CancellationToken ct = default)
    {
        using var bmp = CaptureWindow(processId);
        if (bmp == null) return Array.Empty<OcrLine>();
        return await OcrLinesAsync(bmp, ct).ConfigureAwait(false);
    }

    /// <summary>按屏幕上的窗口区域抓（窗口可见/前台时用，所见即所得）。</summary>
    public Bitmap? CaptureWindowFromScreen(int? processId = null)
    {
        try
        {
            var proc = FindVrchat(processId);
            if (proc == null) { LastError = "pid_not_found"; return null; }
            var hwnd = proc.MainWindowHandle;
            if (!NativeMethods.GetClientRect(hwnd, out var rc)) { LastError = "get_client_rect_failed"; return null; }
            var origin = new NativeMethods.POINT();
            NativeMethods.ClientToScreen(hwnd, ref origin);
            int w = rc.Right - rc.Left, h = rc.Bottom - rc.Top;
            if (w <= 0 || h <= 0) { LastError = "empty_client_rect"; return null; }
            var bmp = new Bitmap(w, h, PixelFormat.Format32bppArgb);
            using (var g = Graphics.FromImage(bmp))
                g.CopyFromScreen(origin.X, origin.Y, 0, 0, bmp.Size, CopyPixelOperation.SourceCopy);
            LastCaptureSource = "screen";
            LastError = "";
            return bmp;
        }
        catch (Exception ex)
        {
            LastError = ex.Message;
            return null;
        }
    }

    /// <summary>读聊天输入框里正在打的字（自动定位，不需要固定坐标）。</summary>
    /// <summary>聊天读取时优先用屏幕抓取（前台时所见即所得）。</summary>
    public bool PreferScreenForChat { get; set; } = false;

    public async Task<ChatInputResult> ReadChatInputAsync(int? processId = null, CancellationToken ct = default)
    {
        using var full = (PreferScreenForChat && IsForegroundVrchat(processId))
            ? CaptureWindowFromScreen(processId)
            : CaptureWindow(processId);
        if (full == null) return ChatInputResult.Fail(LastError);

        // 聊天框永远贴着窗口底部：只截底部 45% 去识别，快且没有游戏画面的干扰文字
        var top = (int)(full.Height * 0.55);
        var h = full.Height - top;
        using var bmp = new Bitmap(full.Width, h, PixelFormat.Format32bppArgb);
        using (var g = Graphics.FromImage(bmp))
            g.DrawImage(full, new Rectangle(0, 0, bmp.Width, bmp.Height),
                        new Rectangle(0, top, full.Width, h), GraphicsUnit.Pixel);

        var lines = await OcrLinesAsync(bmp, ct).ConfigureAwait(false);
        LastReadUtc = DateTime.UtcNow;
        if (lines.Count == 0) return ChatInputResult.Fail(LastError.Length > 0 ? LastError : "no_text_found");

        var header = lines.FirstOrDefault(IsChatHeader);
        if (header == null) return ChatInputResult.Fail("chat_box_closed", lines);

        var below = lines.Where(l => l.Bounds.Top >= header.Bounds.Bottom).ToList();
        var counter = below.FirstOrDefault(l => Counter.IsMatch(l.Text));
        var bottom = counter?.Bounds.Top ?? bmp.Height;

        var band = Rectangle.FromLTRB(
            0,
            Math.Max(0, header.Bounds.Bottom + 2),
            (int)(bmp.Width * 0.8),
            Math.Min(bmp.Height, bottom - 2));

        if (band.Height < 20)
            return ChatInputResult.Fail("input_area_clipped（对话框被窗口裁切，请最大化窗口或调小 UI 缩放）", lines);

        var expected = counter != null ? ParseCounter(counter.Text) : -1;
        using var sub = new Bitmap(band.Width, band.Height, PixelFormat.Format32bppArgb);
        using (var g = Graphics.FromImage(sub))
            g.DrawImage(bmp, new Rectangle(0, 0, sub.Width, sub.Height), band, GraphicsUnit.Pixel);

        var drafts = new List<string>();
        foreach (var lang in new[] { LanguageTag, "en-US" }.Distinct(StringComparer.OrdinalIgnoreCase))
        {
            var prev = LanguageTag;
            LanguageTag = lang;
            try { drafts.Add(Beautify(await OcrPlainTextAsync(sub, 3, ct).ConfigureAwait(false))); }
            finally { LanguageTag = prev; }
        }
        var text = PickBest(drafts, expected);
        if (text.Contains("聊天内容") || text.Contains("Chat")) text = "";
        if (text.Length > MaxChars) text = text[..MaxChars];
        return new ChatInputResult(true, text, lines, "", expected);
    }

    /// <summary>对小块位图做“放大 + 灰度 + 提对比”后再 OCR，返回纯文本。</summary>
    public async Task<string> OcrPlainTextAsync(Bitmap bmp, int scale = 3, CancellationToken ct = default)
    {
        scale = Math.Max(1, scale);
        using var big = new Bitmap(bmp.Width * scale, bmp.Height * scale, PixelFormat.Format32bppArgb);
        using (var g = Graphics.FromImage(big))
        {
            g.InterpolationMode = InterpolationMode.HighQualityBicubic;
            g.DrawImage(bmp, 0, 0, big.Width, big.Height);
        }
        using var ms = new MemoryStream();
        big.Save(ms, ImageFormat.Png);
        ms.Position = 0;
        using var ras = new InMemoryRandomAccessStream();
        await ras.WriteAsync(ms.ToArray().AsBuffer()).AsTask(ct).ConfigureAwait(false);
        ras.Seek(0);
        var decoder = await BitmapDecoder.CreateAsync(ras).AsTask(ct).ConfigureAwait(false);
        var software = await decoder.GetSoftwareBitmapAsync().AsTask(ct).ConfigureAwait(false);
        var engine = OcrEngine.TryCreateFromLanguage(new Windows.Globalization.Language(LanguageTag))
                     ?? OcrEngine.TryCreateFromUserProfileLanguages();
        if (engine == null) { LastError = "no_ocr_engine"; return ""; }
        var result = await engine.RecognizeAsync(software).AsTask(ct).ConfigureAwait(false);
        return string.Join("\n", result.Lines.Select(l => l.Text ?? ""));
    }

    /// <summary>灰度 + 对比增强（深色 UI 上的浅色字识别率更高）。</summary>
    private static Bitmap Enhance(Bitmap src)
    {
        var dst = new Bitmap(src.Width, src.Height, PixelFormat.Format32bppArgb);
        var rect = new Rectangle(0, 0, src.Width, src.Height);
        using var g = Graphics.FromImage(dst);
        var cm = new System.Drawing.Imaging.ColorMatrix(new[]
        {
            new[] { 1.6f, 0f, 0f, 0f, 0f },
            new[] { 1.6f, 0f, 0f, 0f, 0f },
            new[] { 1.6f, 0f, 0f, 0f, 0f },
            new[] { 0f, 0f, 0f, 1f, 0f },
            new[] { -0.25f, -0.25f, -0.25f, 0f, 1f },
        });
        using var ia = new ImageAttributes();
        ia.SetColorMatrix(cm);
        g.DrawImage(src, rect, 0, 0, src.Width, src.Height, GraphicsUnit.Pixel, ia);
        return dst;
    }

    /// <summary>位图 → 带坐标的 OCR 行（内部按 Scale 放大，坐标已换算回原图）。</summary>
    public async Task<IReadOnlyList<OcrLine>> OcrLinesAsync(Bitmap bmp, CancellationToken ct = default)
    {
        var scale = Math.Max(1, Scale);
        using var scaled = new Bitmap(bmp.Width * scale, bmp.Height * scale, PixelFormat.Format32bppArgb);
        using (var g = Graphics.FromImage(scaled))
        {
            g.InterpolationMode = InterpolationMode.HighQualityBicubic;
            g.DrawImage(bmp, 0, 0, scaled.Width, scaled.Height);
        }

        using var ms = new MemoryStream();
        scaled.Save(ms, ImageFormat.Png);
        ms.Position = 0;
        using var ras = new InMemoryRandomAccessStream();
        await ras.WriteAsync(ms.ToArray().AsBuffer()).AsTask(ct).ConfigureAwait(false);
        ras.Seek(0);

        var decoder = await BitmapDecoder.CreateAsync(ras).AsTask(ct).ConfigureAwait(false);
        var software = await decoder.GetSoftwareBitmapAsync().AsTask(ct).ConfigureAwait(false);

        var engine = OcrEngine.TryCreateFromLanguage(new Windows.Globalization.Language(LanguageTag))
                     ?? OcrEngine.TryCreateFromUserProfileLanguages();
        if (engine == null) { LastError = "no_ocr_engine"; return Array.Empty<OcrLine>(); }

        var result = await engine.RecognizeAsync(software).AsTask(ct).ConfigureAwait(false);
        var lines = new List<OcrLine>();
        foreach (var line in result.Lines)
        {
            double x0 = double.MaxValue, y0 = double.MaxValue, x1 = 0, y1 = 0;
            foreach (var word in line.Words)
            {
                var r = word.BoundingRect;
                x0 = Math.Min(x0, r.X); y0 = Math.Min(y0, r.Y);
                x1 = Math.Max(x1, r.X + r.Width); y1 = Math.Max(y1, r.Y + r.Height);
            }
            if (x1 <= x0 || y1 <= y0) continue;
            var rect = Rectangle.FromLTRB(
                (int)(x0 / scale), (int)(y0 / scale),
                (int)Math.Ceiling(x1 / scale), (int)Math.Ceiling(y1 / scale));
            lines.Add(new OcrLine(line.Text ?? "", rect));
        }
        return lines;
    }

    public static IReadOnlyList<string> AvailableLanguages =>
        OcrEngine.AvailableRecognizerLanguages.Select(l => l.LanguageTag).ToList();

    /// <summary>从 "7 / 144" 里取当前字数。</summary>
    private static int ParseCounter(string text)
    {
        var m = Regex.Match(text ?? "", @"(\d+)\s*/\s*(\d+)");
        return m.Success && int.TryParse(m.Groups[1].Value, out var n) ? n : -1;
    }

    /// <summary>候选文本打分：干净字符比例高、字数接近计数器的优先。</summary>
    private static string PickBest(IEnumerable<string> candidates, int expectedChars)
    {
        var best = "";
        var bestScore = double.MinValue;
        foreach (var raw in candidates)
        {
            var t = (raw ?? "").Replace("\n", "").Trim();
            if (t.Length == 0) continue;
            var good = t.Count(ch => char.IsLetterOrDigit(ch) || ch >= 0x4E00 && ch <= 0x9FFF);
            var score = (double)good / t.Length;
            if (expectedChars > 0)
                score -= Math.Abs(t.Length - expectedChars) * 0.08;
            if (score > bestScore) { bestScore = score; best = t; }
        }
        return best;
    }

    /// <summary>OCR 对中文字之间会插空格，去掉“单字之间的空格”。</summary>
    private static string Beautify(string s)
    {
        if (string.IsNullOrWhiteSpace(s)) return "";
        var t = Regex.Replace(s, @"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "");
        return t.Trim();
    }

    // 高 DPI：不声明的话 GetClientRect 返回逻辑像素（例如 1706x996），
    // 而实际窗口是 2559x1494 —— 抓出来的图只有左上角 2/3，聊天框会被“切掉”。
    static VrchatScreenService()
    {
        try
        {
            if (!NativeMethods.SetProcessDpiAwarenessContext(new IntPtr(-4)))   // PER_MONITOR_AWARE_V2
                NativeMethods.SetProcessDPIAware();
        }
        catch { /* 已设置过或系统不支持，忽略 */ }
    }

    private static class NativeMethods
    {
        public const int PW_RENDERFULLCONTENT = 0x00000002;

        [DllImport("user32.dll")]
        public static extern bool SetProcessDpiAwarenessContext(IntPtr value);

        [DllImport("user32.dll")]
        public static extern bool SetProcessDPIAware();

        [StructLayout(LayoutKind.Sequential)]
        public struct RECT { public int Left, Top, Right, Bottom; }

        [StructLayout(LayoutKind.Sequential)]
        public struct POINT { public int X, Y; }

        [DllImport("user32.dll")]
        public static extern bool GetClientRect(IntPtr hWnd, out RECT lpRect);

        [DllImport("user32.dll")]
        public static extern bool ClientToScreen(IntPtr hWnd, ref POINT lpPoint);

        [DllImport("user32.dll")]
        public static extern bool PrintWindow(IntPtr hWnd, IntPtr hdcBlt, int nFlags);

        [DllImport("user32.dll")]
        public static extern IntPtr GetForegroundWindow();

        [StructLayout(LayoutKind.Sequential)]
        public struct MIB_UDPROW_OWNER_PID
        {
            public uint dwLocalAddr;
            public uint dwLocalPort;
            public uint dwOwningPid;
        }

        [DllImport("iphlpapi.dll", SetLastError = true)]
        public static extern uint GetExtendedUdpTable(IntPtr pUdpTable, ref int pdwSize, bool bOrder,
                                                      int ulAf, int tableClass, uint reserved);

        [DllImport("user32.dll")]
        public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
    }
}
