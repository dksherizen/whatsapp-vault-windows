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
if (Test-Path $BundleDir) { throw "A beta output folder exists. Build in a fresh checkout." }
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

# 6. Include migration instructions.
Copy-Item -LiteralPath (Join-Path $Root "BETA.md") -Destination (Join-Path $BundleDir "BETA.md")
Copy-Item -LiteralPath (Join-Path $Root "BETA.md") -Destination (Join-Path $BundleDir "QUICK-START.txt")

# Pinned standalone OneDrive client and its upstream license.
$RcloneName = "rclone-v1.76.1-windows-amd64"
$RcloneZip = Join-Path $CacheDir "$RcloneName.zip"
if (!(Test-Path $RcloneZip)) {
    Invoke-WebRequest -UseBasicParsing "https://github.com/rclone/rclone/releases/download/v1.76.1/$RcloneName.zip" -OutFile $RcloneZip
}
if ((Get-FileHash $RcloneZip -Algorithm SHA256).Hash -ne "dd427474e0cdb8bf1461c742340c893f153ec7bede92e5c1c80659248ec1dfa8") {
    throw "Unexpected rclone download digest"
}
Expand-Archive -LiteralPath $RcloneZip -DestinationPath $CacheDir -Force
Copy-Item "$CacheDir\$RcloneName\rclone.exe" $BundleDir
Copy-Item "$CacheDir\$RcloneName\README.txt" "$BundleDir\rclone-README.txt"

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
