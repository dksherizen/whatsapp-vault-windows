# Build a self-contained portable Windows bundle for coworkers:
#   dist\WhatsAppVault-Windows-Portable.zip
# Includes:
#   - Official pinned Python 3.12 Windows Embeddable runtime (python\)
#   - Pre-installed pymobiledevice3 for direct filtered iPhone USB backups
#   - Compiled windowless WhatsAppVault.exe launcher (auto-detects bundled python\)
#   - whatsapp_vault\ app package + friendly QUICK-START.txt
#
# Coworkers only need Apple Devices (free from Microsoft Store) for iPhone USB drivers,
# then double-click WhatsAppVault.exe — zero Python or pip setup required!

param(
    [string]$PythonVersion = "3.12.8"
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$AppVersion = (Get-Content -Raw (Join-Path $Root "version.txt")).Trim()
if (-not $AppVersion) { throw "version.txt is empty" }
$DistDir = Join-Path $Root "dist"
$BundleDir = Join-Path $DistDir "WhatsAppVault-Windows"
$PythonDir = Join-Path $BundleDir "python"
$CacheDir = Join-Path $DistDir ".cache"
$ZipOutput = Join-Path $DistDir "WhatsAppVault-Windows-Portable.zip"

$PyMajorMinor = ($PythonVersion.Split('.')[0] + $PythonVersion.Split('.')[1])
$EmbedZipName = "python-$PythonVersion-embed-amd64.zip"
$EmbedZipUrl = "https://www.python.org/ftp/python/$PythonVersion/$EmbedZipName"
$EmbedZipPath = Join-Path $CacheDir $EmbedZipName
$GetPipUrl = "https://bootstrap.pypa.io/get-pip.py"
$GetPipPath = Join-Path $CacheDir "get-pip.py"

Write-Host "=== Building WhatsApp Vault v$AppVersion Portable Windows Bundle (Python $PythonVersion) ==="

New-Item -ItemType Directory -Force -Path $CacheDir | Out-Null
if (Test-Path $BundleDir) { Remove-Item -Recurse -Force $BundleDir }
if (Test-Path $ZipOutput) { Remove-Item -Force $ZipOutput }
New-Item -ItemType Directory -Force -Path $PythonDir | Out-Null

# 1. Download official pinned Python 3.12 Windows Embeddable ZIP
if (-not (Test-Path $EmbedZipPath)) {
    Write-Host "Downloading $EmbedZipUrl ..."
    Invoke-WebRequest -Uri $EmbedZipUrl -OutFile $EmbedZipPath -UseBasicParsing
}
Write-Host "Extracting embeddable Python into $PythonDir ..."
Expand-Archive -Path $EmbedZipPath -DestinationPath $PythonDir -Force

# 2. Enable site-packages & parent directory import in python312._pth
$PthFile = Join-Path $PythonDir "python$PyMajorMinor._pth"
if (-not (Test-Path $PthFile)) {
    throw "Expected $PthFile not found in embeddable Python archive."
}
$PthContent = @"
python$PyMajorMinor.zip
.
..
Lib\site-packages
import site
"@
Set-Content -Path $PthFile -Value $PthContent -Encoding ASCII

# 3. Bootstrap pip + install pymobiledevice3 into bundled portable Python
if (-not (Test-Path $GetPipPath)) {
    Write-Host "Downloading get-pip.py ..."
    Invoke-WebRequest -Uri $GetPipUrl -OutFile $GetPipPath -UseBasicParsing
}
$BundledPython = Join-Path $PythonDir "python.exe"
Write-Host "Installing pip into portable Python ..."
& $BundledPython $GetPipPath --no-warn-script-location --disable-pip-version-check
if ($LASTEXITCODE -ne 0) { throw "get-pip.py failed with exit code $LASTEXITCODE" }

Write-Host "Installing pymobiledevice3, iphone-backup-decrypt, and requirements into portable Python ..."
& $BundledPython -m pip install --no-cache-dir --no-warn-script-location --disable-pip-version-check -r (Join-Path $Root "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "pip install failed with exit code $LASTEXITCODE" }

# Trim pip/wheel build caches inside bundle to keep ZIP lean
Get-ChildItem -Path $PythonDir -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

# 4. Compile windowless WhatsAppVault.exe using built-in .NET csc.exe
$CscCandidates = @(
    "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe",
    "$env:WINDIR\Microsoft.NET\Framework\v4.0.30319\csc.exe"
)
$Csc = $CscCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $Csc) {
    throw "Could not locate .NET csc.exe on this Windows machine."
}
$LauncherSrc = Join-Path $Root "launcher\WhatsAppVault.cs"
$LauncherOut = Join-Path $BundleDir "WhatsAppVault.exe"
$IconPath = Join-Path $Root "installer\whatsapp-vault.ico"
$CscArgs = @("/nologo", "/target:winexe", "/optimize+", "/out:$LauncherOut", "/reference:System.Windows.Forms.dll", "/reference:System.Drawing.dll")
$Wpf = Join-Path (Split-Path -Parent $Csc) "WPF"
$CscArgs += @("/codepage:65001", "/reference:System.Web.Extensions.dll", "/reference:System.Xaml.dll",
    "/reference:$Wpf\WindowsBase.dll", "/reference:$Wpf\PresentationCore.dll", "/reference:$Wpf\PresentationFramework.dll",
    "/resource:$Root\launcher\Vault.xaml,Vault.xaml", "$Root\launcher\Desktop.cs")
if (Test-Path $IconPath) { $CscArgs += "/win32icon:$IconPath" }
$CscArgs += $LauncherSrc
Write-Host "Compiling WhatsAppVault.exe with $Csc ..."
& $Csc @CscArgs
if ($LASTEXITCODE -ne 0) { throw "csc.exe failed with exit code $LASTEXITCODE" }

# 5. Copy WhatsApp Vault application package & docs
Write-Host "Copying whatsapp_vault application files ..."
$AppDest = Join-Path $BundleDir "whatsapp_vault"
Copy-Item -Path (Join-Path $Root "whatsapp_vault") -Destination $AppDest -Recurse -Force
Get-ChildItem -Path $AppDest -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

Copy-Item -Path (Join-Path $Root "version.txt") -Destination (Join-Path $BundleDir "version.txt") -Force
Copy-Item -Path (Join-Path $Root "README.md") -Destination (Join-Path $BundleDir "README.md") -Force
Copy-Item -Path (Join-Path $Root "requirements.txt") -Destination (Join-Path $BundleDir "requirements.txt") -Force

# 6. Write coworker-friendly QUICK-START.txt
$QuickStart = @"
====================================================================
  WhatsApp Vault — Portable Windows Edition
====================================================================

Zero Python installation needed — everything is bundled right here!

STEP 1 (One-Time, for iPhone USB Backup):
  Install the free "Apple Devices" app from the Microsoft Store so
  Windows has Apple's official iPhone USB driver.
  (Skip this if you already have Apple Devices or iTunes installed.)

STEP 2 (Launch the App):
  1. Unzip this entire folder somewhere permanent (e.g. C:\Tools\WhatsAppVault).
     Keep the "python" and "whatsapp_vault" folders next to WhatsAppVault.exe.
  2. Double-click WhatsAppVault.exe.
     Only run a copy from a trusted source.
  3. WhatsApp Vault opens cleanly in its own desktop window and places a
     shield icon in your system tray (right-click it anytime to Quit).

STEP 3 (Keep Personal Chats Private — Work-Chats-Only Mode):
  - Before syncing to a shared Google Drive, OneDrive or Dropbox folder:
    Open "AI & Sync" -> "Privacy"
    and choose "Selected Work Chats Only".
  - Check ONLY your work chats (or type work keywords like "Project, Ops, Client").
  - Check the count and click Save before configuring a shared folder.
    Keywords also include future matching chats. Removing a chat does
    not recall bundles or attachments already shared.
  - Full downloads contain every chat. Keep backups in a private folder.
  - Optional API processing sends enabled media to the configured provider.
  - Or when importing from an existing iTunes/Apple Devices backup folder,
    click "Preview & Pick Chats" to exclude personal chats before importing.

QUICK BACKUP AND MEDIA BACKUP
  - Open Backup and choose Quick Backup to save all messages and replies.
    Automatic backups on USB connection also use this mode.
  - Choose Media Backup separately for available photos, videos, voice
    notes and files. Both modes keep the originals you already imported.
  - Each mode has its own incremental history. The phone can still send
    a full device backup over USB, especially on the first run.

COMPACT TEXT ARCHIVE
  - In AI & Sync, review Privacy and open Cloud Sync & Exports.
  - Under Compact text archive, enter a new or empty folder inside
    Google Drive, OneDrive, Dropbox or another synced location.
  - Choose Save & Update. Vault updates changed CSVs and the index
    after each import. Your desktop sync app uploads these files.
    Do not use this same folder for multi-PC sync or another exporter.

  - Ask any assistant with folder access to read AGENTS.md first.
    The media CSVs point to the message and, when available, a Media.md
    entry on this PC. Originals stay separate. Customized guides are kept.
  - Indexing needs no API key. Optional transcription is in Advanced.

BROWSE CHATS
  - Scroll through messages and media in either direction. In long
    conversations drag the scrollbar to preview a date and jump there.

SELECT CHATS ON THIS COMPUTER
  - In Backup, use Find Apple Backups to read a finished local backup with
    no new phone transfer. Select a backup and enter its password if needed.
  - To get current chats, connect the iPhone and use the chat picker in
    Backup. Unlock and trust the computer if asked. A matching prior
    backup can speed this up. Otherwise Apple's initial device backup
    stream still crosses the cable. The PC keeps the WhatsApp database
    and backup metadata, skipping attachments and the phone address book.
  - Search and select chats in the desktop list. Review and import the
    selection. The staged database can contain all chats. Keep it private.
  - Refreshing a completed chat picker backup needs temporary disk space
    for the WhatsApp database and Apple index. Use Detect iPhone first
    to verify an encrypted refresh with your optional backup password.
  - If a refresh stops, use Preview Previous Backup Offline or reconnect
    the same iPhone and use Retry Sync & Pick Chats. Reopen Vault after
    an unexpected shutdown to recover an interrupted folder switch.
  - To add attachments after Sync & Pick Chats, choose the file types
    and try Find Local Originals. Choose a backup of the same iPhone,
    select Preview Attachments, then Import Without USB. Vault keeps
    the current messages and skips unavailable originals.
  - Check free space and allow room for temporary files. Choosing USB
    for missing originals requests a second full iPhone backup stream.
    Leave all attachment types off for text only.

REVIEW CHATS WITH CHATGPT, CLAUDE, MUSE OR ANOTHER FILE READER
  - Open AI & Sync > AI Archive. The local archive includes all chats.
  - For the full shared archive with media, review Privacy before
    setting up multi-PC sync. Save the folder and choose Sync Now.
  - Give the assistant access to just the ai-archive folder. Use Copy
    review prompt or ask a question starting with INDEX.md. Your
    assistant may send data to its provider.
  - Leave Auto-update on import & sync enabled to keep the folder current.
"@
Set-Content -Path (Join-Path $BundleDir "QUICK-START.txt") -Value $QuickStart -Encoding UTF8

# 7. Smoke-test the bundled Python + app + pymobiledevice3
Write-Host "Running portable bundle smoke test ..."
Push-Location $BundleDir
try {
    & $BundledPython -c "import whatsapp_vault.verify_bundle, pymobiledevice3, iphone_backup_decrypt; print('Bundle OK:', whatsapp_vault.__version__)"
    if ($LASTEXITCODE -ne 0) { throw "Portable bundle import verification failed!" }
} finally {
    Pop-Location
}

# 8. Zip into dist\WhatsAppVault-Windows-Portable.zip
Write-Host "Creating $ZipOutput ..."
Compress-Archive -Path (Join-Path $BundleDir "*") -DestinationPath $ZipOutput -CompressionLevel Optimal -Force

$ZipSizeMB = [Math]::Round((Get-Item $ZipOutput).Length / 1MB, 1)
Write-Host "SUCCESS: Created $ZipOutput ($ZipSizeMB MB)"
