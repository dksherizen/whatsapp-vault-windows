$ErrorActionPreference='Stop'
Add-Type -AssemblyName PresentationFramework
$exe=[Reflection.Assembly]::LoadFrom((Resolve-Path 'WhatsAppVault.exe'))
$type=$exe.GetType('WhatsAppVaultLauncher.Desktop')
$flags=[Reflection.BindingFlags]'Instance,NonPublic'
$app=$type.GetConstructors($flags)[0].Invoke(@([Console]::ReadLine()))
$win=$type.GetField('Window',$flags).GetValue($app)
[Threading.SynchronizationContext]::SetSynchronizationContext([Windows.Threading.DispatcherSynchronizationContext]::new($win.Dispatcher))
$win.ShowInTaskbar=$false
$win.ShowActivated=$false
$win.Opacity=0
[Console]::OutputEncoding=[System.Text.Encoding]::UTF8
$win.Show()
function Wait-View([scriptblock]$check) {
    $end=[DateTime]::UtcNow.AddSeconds(6)
    do {
        $win.Dispatcher.Invoke([action]{}, [Windows.Threading.DispatcherPriority]::ApplicationIdle)
        if (& $check) {Write-Output "Passed $check";return}
        Start-Sleep -Milliseconds 250
    } while([DateTime]::UtcNow -lt $end)
    Write-Output "Timed out"
    Write-Output ("Failed view check {0} status={1} rows={2} title={3}" -f $check,$win.FindName("Status").Text,$thread.Items.Count,$win.FindName("TitleLine").Text)
    throw "test failed"
}
function Invoke-VaultButton($name) {
    $win.FindName($name).RaiseEvent([Windows.RoutedEventArgs]::new([Windows.Controls.Button]::ClickEvent))
}
$thread=$win.FindName('Thread')
Wait-View {$thread.Items.Count -eq 100 -and $thread.Items[99].Body -eq 'Sample message 319'}
if ($env:WV_SYNTHETIC_RENDER) {
    $bitmap=[Windows.Media.Imaging.RenderTargetBitmap]::new(1210,800,96,96,[Windows.Media.PixelFormats]::Pbgra32)
    $bitmap.Render($win.Content)
    $encoder=[Windows.Media.Imaging.PngBitmapEncoder]::new()
    $encoder.Frames.Add([Windows.Media.Imaging.BitmapFrame]::Create($bitmap))
    $file=[IO.File]::Create((Join-Path (Resolve-Path build) 'desktop-sample.png'))
    $encoder.Save($file)
    $file.Dispose()
}
$thread.ScrollIntoView($thread.Items[0])
Wait-View {$thread.Items.Count -ge 200 -and $thread.Items[0].Body -eq 'Sample message 120'}
Invoke-VaultButton First
Wait-View {$thread.Items.Count -eq 100 -and $thread.Items[0].Body -eq 'Sample message 0'}
$thread.ScrollIntoView($thread.Items[99])
Wait-View {$thread.Items.Count -ge 200 -and $thread.Items[199].Body -eq 'Sample message 199'}
$win.FindName('Query').Text='Sample'
Invoke-VaultButton Find
Wait-View {$thread.Items.Count -eq 80}
$win.FindName('Tabs').SelectedIndex=1
Wait-View {$win.FindName('ProgressLabel').Text.Length -gt 0}
$win.FindName('Tabs').SelectedIndex=2
Wait-View {$win.FindName('Selection').Items.Count -eq 1}
$type.GetMethod("CheckScope",$flags).Invoke($app,@())
Wait-View {$win.FindName('Version').Text.StartsWith('Installed v')}
$win.Close()
if ($win.IsVisible) { throw 'Tray close failed' }
[Console]::OutputEncoding=[System.Text.Encoding]::UTF8
$win.Show()
if (!$win.IsVisible) { throw 'Reopen failed' }
$win.Hide()
Write-Output 'Native views passed'
