using System;
using System.Diagnostics;
using System.IO;
using System.Net.Http;
using System.Text;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Threading;

namespace MyAgentAdminPanel.Pages
{
    /// <summary>
    /// VRChat 启动器：控制逻辑在 vrchat\pilot（Python），面板只负责启动/停止并显示健康状态。
    /// </summary>
    public partial class VrchatPage : Page
    {
        private static readonly HttpClient Http = new() { Timeout = TimeSpan.FromSeconds(3) };

        private readonly DispatcherTimer _timer;
        private Process? _proc;
        private string _pilotDir = "";

        public VrchatPage()
        {
            InitializeComponent();
            _pilotDir = DefaultPilotDir();
            TxtPilotDir.Text = _pilotDir;

            _timer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(2) };
            _timer.Tick += async (_, _) => await RefreshAsync();
            _timer.Start();
            Log("启动器就绪。pilot 目录：" + _pilotDir);
        }

        private static string DefaultPilotDir()
        {
            // 从 app 运行目录向上找仓库根（含 vrchat\pilot\main.py）
            var dir = new DirectoryInfo(AppContext.BaseDirectory);
            for (var i = 0; i < 8 && dir != null; i++, dir = dir.Parent)
            {
                var candidate = Path.Combine(dir.FullName, "vrchat", "pilot");
                if (File.Exists(Path.Combine(candidate, "main.py")))
                {
                    return candidate;
                }
            }
            return Path.Combine(AppContext.BaseDirectory, "vrchat", "pilot");
        }

        private void OnBrowse(object sender, RoutedEventArgs e)
        {
            var dlg = new System.Windows.Forms.FolderBrowserDialog
            {
                Description = "选择 vrchat\\pilot 目录",
                SelectedPath = Directory.Exists(TxtPilotDir.Text) ? TxtPilotDir.Text : "",
            };
            if (dlg.ShowDialog() == System.Windows.Forms.DialogResult.OK)
            {
                TxtPilotDir.Text = dlg.SelectedPath;
                _pilotDir = dlg.SelectedPath;
            }
        }

        private void OnStartStop(object sender, RoutedEventArgs e)
        {
            if (_proc is { HasExited: false })
            {
                StopPilot();
                return;
            }
            StartPilot();
        }

        /// <summary>
        /// 启动 AI 侧 VR：调用 vrchat\pilot\start_ai_vr.bat
        /// （bat 负责：起 VRChat --vr --osc=9010 → 等 9010 → 确保 pilot → FBT 校准）
        /// </summary>
        private void OnStartAiVr(object sender, RoutedEventArgs e)
        {
            _pilotDir = TxtPilotDir.Text.Trim();
            var bat = Path.Combine(_pilotDir, "start_ai_vr.bat");
            if (!File.Exists(bat))
            {
                Log("找不到 start_ai_vr.bat：" + bat);
                return;
            }
            try
            {
                var psi = new ProcessStartInfo
                {
                    FileName = "cmd.exe",
                    Arguments = "/c \"" + bat + "\"",
                    WorkingDirectory = _pilotDir,
                    UseShellExecute = false,
                    RedirectStandardOutput = true,
                    RedirectStandardError = true,
                    CreateNoWindow = true,
                    StandardOutputEncoding = Encoding.UTF8,
                    StandardErrorEncoding = Encoding.UTF8,
                };
                var proc = new Process { StartInfo = psi, EnableRaisingEvents = true };
                proc.OutputDataReceived += (_, ev) => { if (ev.Data != null) Log("[ai-vr] " + ev.Data); };
                proc.ErrorDataReceived += (_, ev) => { if (ev.Data != null) Log("[ai-vr:err] " + ev.Data); };
                proc.Exited += (_, _) => Dispatcher.Invoke(() =>
                    Log("[ai-vr] 流程结束（code=" + TryExitCode(proc) + "）"));
                proc.Start();
                proc.BeginOutputReadLine();
                proc.BeginErrorReadLine();
                Log("[ai-vr] 已启动：起 VR → 等 OSC → FBT 校准");
            }
            catch (Exception ex)
            {
                Log("[ai-vr] 启动失败：" + ex.Message);
            }
        }

        private void StartPilot()
        {
            _pilotDir = TxtPilotDir.Text.Trim();
            var main = Path.Combine(_pilotDir, "main.py");
            if (!File.Exists(main))
            {
                Log("找不到 main.py：" + main);
                return;
            }
            try
            {
                var psi = new ProcessStartInfo
                {
                    FileName = "python",
                    Arguments = "main.py --config pilot.json",
                    WorkingDirectory = _pilotDir,
                    UseShellExecute = false,
                    RedirectStandardOutput = true,
                    RedirectStandardError = true,
                    CreateNoWindow = true,
                    StandardOutputEncoding = Encoding.UTF8,
                    StandardErrorEncoding = Encoding.UTF8,
                };
                var proc = new Process { StartInfo = psi, EnableRaisingEvents = true };
                proc.OutputDataReceived += (_, ev) => { if (ev.Data != null) Log("[pilot] " + ev.Data); };
                proc.ErrorDataReceived += (_, ev) => { if (ev.Data != null) Log("[err] " + ev.Data); };
                proc.Exited += (_, _) => Dispatcher.Invoke(() =>
                {
                    Log("pilot 已退出（code=" + TryExitCode(proc) + "）");
                    UpdateUi(false);
                });
                proc.Start();
                proc.BeginOutputReadLine();
                proc.BeginErrorReadLine();
                _proc = proc;
                Log("已启动 pilot：pid=" + proc.Id);
                UpdateUi(true);
            }
            catch (Exception ex)
            {
                Log("启动失败：" + ex.Message);
            }
        }

        private static string TryExitCode(Process p)
        {
            try { return p.ExitCode.ToString(); } catch { return "?"; }
        }

        private void StopPilot()
        {
            try
            {
                if (_proc is { HasExited: false })
                {
                    _proc.Kill(entireProcessTree: true);
                    Log("已停止 pilot");
                }
            }
            catch (Exception ex)
            {
                Log("停止失败：" + ex.Message);
            }
            finally
            {
                _proc = null;
                UpdateUi(false);
            }
        }

        private void UpdateUi(bool running)
        {
            BtnStartStop.Content = running ? "停止" : "启动";
            DotStatus.Fill = Brushes.Gray;
            TxtStatus.Text = running ? "运行中（等待健康检查）" : "未启动";
            TxtHealth.Text = "";
        }

        private async Task RefreshAsync()
        {
            var running = _proc is { HasExited: false };
            BtnStartStop.Content = running ? "停止" : "启动";
            if (!running)
            {
                DotStatus.Fill = Brushes.Gray;
                TxtStatus.Text = "未启动";
                TxtHealth.Text = "";
                return;
            }
            try
            {
                var body = await Http.GetStringAsync("http://127.0.0.1:5401/health");
                DotStatus.Fill = Brushes.LimeGreen;
                TxtStatus.Text = "运行中";
                TxtHealth.Text = body.Length > 160 ? body[..160] : body;
            }
            catch
            {
                DotStatus.Fill = Brushes.Orange;
                TxtStatus.Text = "进程在跑，健康检查不通";
                TxtHealth.Text = "";
            }
        }

        private void Log(string line)
        {
            TxtLog.AppendText($"[{DateTime.Now:HH:mm:ss}] {line}{Environment.NewLine}");
            TxtLog.ScrollToEnd();
        }
    }
}
