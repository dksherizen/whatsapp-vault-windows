# Compile launcher\WhatsAppVault.cs into a standalone windowless WhatsAppVaultBeta.exe
# Uses Windows' built-in .NET Framework compiler (no Visual Studio or SDK required).

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Source = Join-Path $Root "launcher\WhatsAppVault.cs"
$Output = Join-Path $Root "WhatsAppVaultBeta.exe"

$CscCandidates = @(
    "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe",
    "$env:WINDIR\Microsoft.NET\Framework\v4.0.30319\csc.exe"
)

$Csc = $CscCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $Csc) {
    throw "Could not locate .NET csc.exe on this Windows machine."
}

$IconPath = Join-Path $Root "installer\whatsapp-vault.ico"
$CscArgs = @("/nologo", "/target:winexe", "/optimize+", "/out:$Output", "/reference:System.Windows.Forms.dll", "/reference:System.Drawing.dll")
$Wpf = Join-Path (Split-Path -Parent $Csc) "WPF"
$CscArgs += @("/codepage:65001", "/reference:System.Web.Extensions.dll", "/reference:System.Xaml.dll",
    "/reference:$Wpf\WindowsBase.dll", "/reference:$Wpf\PresentationCore.dll", "/reference:$Wpf\PresentationFramework.dll",
    "/resource:$Root\launcher\Vault.xaml,Vault.xaml", "$Root\launcher\Desktop.cs")
if (Test-Path $IconPath) { $CscArgs += "/win32icon:$IconPath" }
$CscArgs += $Source
Write-Host "Building WhatsAppVaultBeta.exe with $Csc ..."
& $Csc @CscArgs
if ($LASTEXITCODE -ne 0) {
    throw "csc.exe failed with exit code $LASTEXITCODE"
}

Write-Host "Built $Output successfully."
