using System;
using System.Runtime.InteropServices;
using System.Windows;

namespace MyAgentAdminPanel;

public partial class App : Application
{
    [DllImport("user32.dll")]
    private static extern bool SetProcessDpiAwarenessContext(IntPtr value);

    [DllImport("user32.dll")]
    private static extern bool SetProcessDPIAware();

    protected override void OnStartup(StartupEventArgs e)
    {
        // 必须在创建任何窗口之前声明 DPI 感知，否则 GetClientRect 返回的是逻辑像素，
        // 抓图会只抓到窗口左上角一部分（例如 1706x996 而不是 2560x1494）。
        try
        {
            if (!SetProcessDpiAwarenessContext(new IntPtr(-4))) // PER_MONITOR_AWARE_V2
                SetProcessDPIAware();
        }
        catch
        {
            // 已被 manifest/系统设置过，忽略
        }
        base.OnStartup(e);
    }
}
