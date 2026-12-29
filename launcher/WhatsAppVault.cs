// Native Windows desktop for WhatsApp Vault.
// Builds with built-in .NET Framework csc.exe (see build-windows.ps1 / build-bundle.ps1) — zero PowerShell window flash.

using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

namespace WhatsAppVaultLauncher
{
    internal static class Program
    {
        private static Process _backend;
        private static string _launchUrl;

        [STAThread]
        private static void Main()
        {
            Application.EnableVisualStyles();
            SynchronizationContext.SetSynchronizationContext(new System.Windows.Threading.DispatcherSynchronizationContext());
            Application.SetCompatibleTextRenderingDefault(false);
            // Reopening the desktop shortcut must not start a second USB watcher.
            string root = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "WhatsAppVault-Beta2");
            // The private test runner can only use a test profile inside its own build tree.
            string demo = Environment.GetEnvironmentVariable("WV2_TEST_PROFILE");
            if (!String.IsNullOrWhiteSpace(demo)) {
                string allowed = Path.GetFullPath(Path.Combine(AppDomain.CurrentDomain.BaseDirectory,"build")) + Path.DirectorySeparatorChar;
                string full = Path.GetFullPath(demo);
                if (!full.StartsWith(allowed,StringComparison.OrdinalIgnoreCase) ||
                    !Path.GetFileName(full).StartsWith("Demo",StringComparison.OrdinalIgnoreCase) ||
                    !File.Exists(Path.Combine(full,".synthetic-vault"))) return;
                root=full;
            }
            Environment.SetEnvironmentVariable("WHATSAPP_VAULT_DATA_DIR",root);
            string name = @"Local\WhatsAppVault-Open-" + Path.GetFullPath(root).TrimEnd('\\').ToUpperInvariant().GetHashCode().ToString("X8");
            bool first;
            using (var reopen = new EventWaitHandle(false, EventResetMode.AutoReset, name, out first))
            {
                if (!first)
                {
                    reopen.Set();
                    return;
                }
                using (var timer = new System.Windows.Forms.Timer())
                {
                    timer.Interval = 750;
                    timer.Tick += (s, e) => {
                        if (_backend != null && _backend.HasExited && _backend.ExitCode == 42)
                        {
                            System.Windows.Threading.Dispatcher.CurrentDispatcher.InvokeShutdown();
                            return;
                        }
                        if (!_quitting && !String.IsNullOrEmpty(_launchUrl) && reopen.WaitOne(0))
                            OpenAppWindow(_launchUrl);
                    };
                    timer.Start();
                    RunVault();
                }
            }
        }

        private static void RunVault()
        {
            string appDir = AppDomain.CurrentDomain.BaseDirectory;
            string urlFile = Path.Combine(Path.GetTempPath(), "whatsapp-vault-url-" + Guid.NewGuid().ToString("N") + ".txt");



            try
            {
                string pythonExe = ResolvePythonExecutable(appDir);
                if (string.IsNullOrWhiteSpace(pythonExe))
                {
                    MessageBox.Show(
                        "WhatsApp Vault could not find a Python runtime.\n\n" +
                        "If you are using the portable coworker bundle, make sure the 'python' folder stays next to WhatsAppVault.exe.\n" +
                        "Otherwise, install Python 3.10+ and add it to PATH.",
                        "WhatsApp Vault",
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Error);
                    return;
                }

                _backend = StartPythonBackend(pythonExe, appDir, urlFile);
                _launchUrl = WaitForLaunchUrl(urlFile, TimeSpan.FromSeconds(20));
                TryDelete(urlFile);

                if (string.IsNullOrWhiteSpace(_launchUrl))
                {
                    MessageBox.Show(
                        "WhatsApp Vault backend did not start in time.\n" +
                        "Python runtime used: " + pythonExe,
                        "WhatsApp Vault",
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Error);
                    return;
                }

                OpenAppWindow(_launchUrl);

                using (var tray = new NotifyIcon())
                {
                    tray.Icon = LoadTrayIcon();
                    tray.Text = "WhatsApp Vault 2.1";
                    tray.Visible = true;
                    _desktop.BackupReminder = text => tray.ShowBalloonTip(10000, "WhatsApp Vault", text, ToolTipIcon.Info);
                    tray.BalloonTipClicked += (s, e) => {
                        OpenAppWindow(_launchUrl);
                        _desktop.ShowBackup();
                    };

                    var menu = new ContextMenuStrip();
                    menu.Items.Add("Open WhatsApp Vault", null, (s, e) => OpenAppWindow(_launchUrl));
                    menu.Items.Add("Check Apple USB Driver", null, (s, e) => ShowAppleDriverStatusDialog());
                    menu.Items.Add(new ToolStripSeparator());
                    menu.Items.Add("Quit Vault 2.1", null, async (s, e) =>
                    {
                        if (_quitting) return;
                        _quitting = true;
                        try
                        {
                            if (!_backend.HasExited)
                            {
                                await _desktop.PrepareToQuit();
                                _desktop.Window.Hide();
                                tray.Text = "Finishing Vault writes before closing";
                                menu.Enabled = false;
                                // Hold the single-instance handle until Python drains active writes.
                                await System.Threading.Tasks.Task.Run(() => _backend.WaitForExit());
                            }
                        }
                        catch (Exception error)
                        {
                            if (!_backend.HasExited)
                            {
                                _quitting = false;
                                menu.Enabled = true;
                                MessageBox.Show("Could not close Vault safely. " + error.Message);
                                return;
                            }
                        }
                        tray.Visible = false;
                        System.Windows.Threading.Dispatcher.CurrentDispatcher.InvokeShutdown();
                    });

                    tray.ContextMenuStrip = menu;
                    tray.DoubleClick += (s, e) => OpenAppWindow(_launchUrl);
                    System.Windows.Threading.Dispatcher.Run();
                }
            }
            finally
            {
                TryDelete(urlFile);
                // On unexpected exit the backend watches this process and finishes pending writes.
            }
        }

        private static string ResolvePythonExecutable(string workingDir)
        {
            // 1. Prefer bundled portable Python right next to WhatsAppVault.exe
            string bundledPyW = Path.Combine(workingDir, "python", "pythonw.exe");
            if (File.Exists(bundledPyW)) return bundledPyW;

            string bundledPy = Path.Combine(workingDir, "python", "python.exe");
            if (File.Exists(bundledPy)) return bundledPy;

            // 2. Fallback to system Python on PATH
            return FindExecutable("pythonw.exe") ?? FindExecutable("python.exe");
        }

        private static bool IsAppleUsbDriverInstalled()
        {
            try
            {
                // Classic Apple Mobile Device Support / iTunes service
                using (RegistryKey key = Registry.LocalMachine.OpenSubKey(@"SYSTEM\CurrentControlSet\Services\AppleMobileDeviceService"))
                {
                    if (key != null) return true;
                }
            }
            catch { }

            try
            {
                // Program Files Apple Mobile Device Support folder
                string commonApple = Path.Combine(
                    Environment.GetFolderPath(Environment.SpecialFolder.CommonProgramFiles),
                    @"Apple\Mobile Device Support");
                if (Directory.Exists(commonApple)) return true;

                string commonAppleX86 = Path.Combine(
                    Environment.GetFolderPath(Environment.SpecialFolder.CommonProgramFilesX86),
                    @"Apple\Mobile Device Support");
                if (Directory.Exists(commonAppleX86)) return true;
            }
            catch { }

            try
            {
                // Microsoft Store "Apple Devices" or "iTunes" UWP package
                using (RegistryKey pkgRoot = Registry.CurrentUser.OpenSubKey(
                    @"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"))
                {
                    if (pkgRoot != null)
                    {
                        string[] names = pkgRoot.GetSubKeyNames();
                        for (int i = 0; i < names.Length; i++)
                        {
                            string n = names[i];
                            if (n.IndexOf("AppleInc.AppleDevices", StringComparison.OrdinalIgnoreCase) >= 0 ||
                                n.IndexOf("AppleInc.iTunes", StringComparison.OrdinalIgnoreCase) >= 0)
                            {
                                return true;
                            }
                        }
                    }
                }
            }
            catch { }

            return false;
        }

        private static void MaybeNotifyMissingAppleDriver()
        {
            if (IsAppleUsbDriverInstalled()) return;

            string stateDir = Environment.GetEnvironmentVariable("WHATSAPP_VAULT_DATA_DIR");
            string marker = Path.Combine(stateDir, ".apple-driver-notice-shown");
            if (File.Exists(marker)) return;

            try
            {
                Directory.CreateDirectory(stateDir);
                File.WriteAllText(marker, DateTime.UtcNow.ToString("o"));
            }
            catch { }

            MessageBox.Show(
                "Apple's iPhone USB driver was not detected on this PC yet.\n\n" +
                "WhatsApp Vault will still open normally for browsing, cloud sync, and chat exports.\n" +
                "To back up an iPhone directly over USB, install the free 'Apple Devices' app from the Microsoft Store (once per PC), then plug in your iPhone.",
                "WhatsApp Vault — Optional iPhone USB Driver",
                MessageBoxButtons.OK,
                MessageBoxIcon.Information);
        }

        private static void ShowAppleDriverStatusDialog()
        {
            if (IsAppleUsbDriverInstalled())
            {
                MessageBox.Show(
                    "Apple iPhone USB driver is detected on this PC. You are ready for filtered WhatsApp-only USB backups.",
                    "WhatsApp Vault — Apple USB Driver",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Information);
            }
            else
            {
                MessageBox.Show(
                    "Apple's iPhone USB driver is not installed yet.\n\n" +
                    "Install the free 'Apple Devices' app from the Microsoft Store (or iTunes for Windows), then plug in and unlock your iPhone.",
                    "WhatsApp Vault — Apple USB Driver",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Warning);
            }
        }

        private static Process StartPythonBackend(string pythonExe, string workingDir, string urlFile)
        {
            var psi = new ProcessStartInfo
            {
                FileName = pythonExe,
                Arguments = "-m whatsapp_vault --no-browser --desktop-pid " + Process.GetCurrentProcess().Id
                    + " --print-url-file \"" + urlFile + "\"",
                WorkingDirectory = workingDir,
                UseShellExecute = false,
                CreateNoWindow = true,
                WindowStyle = ProcessWindowStyle.Hidden
            };
            return Process.Start(psi);
        }

        private static string WaitForLaunchUrl(string urlFile, TimeSpan timeout)
        {
            DateTime deadline = DateTime.UtcNow + timeout;
            while (DateTime.UtcNow < deadline)
            {
                if (File.Exists(urlFile))
                {
                    string text = File.ReadAllText(urlFile).Trim();
                    if (text.StartsWith("http://127.0.0.1:", StringComparison.OrdinalIgnoreCase))
                        return text;
                }
                if (_backend != null && _backend.HasExited)
                    return null;
                Thread.Sleep(120);
            }
            return null;
        }

        private static Desktop _desktop;
        private static void OpenAppWindow(string url)
        {
            if (_desktop == null) _desktop = new Desktop(url);
            var window = _desktop.Window;
            window.WindowState = System.Windows.WindowState.Maximized;
            window.Show();
            window.Activate();
        }

        private static string FindExecutable(string exeName)
        {
            string pathEnv = Environment.GetEnvironmentVariable("PATH") ?? "";
            foreach (string dir in pathEnv.Split(';'))
            {
                if (string.IsNullOrWhiteSpace(dir)) continue;
                try
                {
                    string full = Path.Combine(dir.Trim(), exeName);
                    if (File.Exists(full)) return full;
                }
                catch { }
            }
            return null;
        }

        private static bool _quitting;

        private static Icon LoadTrayIcon()
        {
            try
            {
                Icon exeIcon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
                if (exeIcon != null) return exeIcon;
            }
            catch { }
            return SystemIcons.Application;
        }

        private static void TryDelete(string path)
        {
            try { if (File.Exists(path)) File.Delete(path); } catch { }
        }
    }
}
