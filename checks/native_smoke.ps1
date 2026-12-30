$ErrorActionPreference='Stop'
Add-Type -AssemblyName PresentationFramework
$exe=[Reflection.Assembly]::LoadFrom((Resolve-Path 'WhatsAppVaultBeta.exe'))
$type=$exe.GetType('WhatsAppVaultLauncher.Desktop')
$flags=[Reflection.BindingFlags]'Instance,NonPublic'
$app=$type.GetConstructors($flags)[0].Invoke(@([Console]::ReadLine()))
$win=$type.GetField('Window',$flags).GetValue($app)
[Threading.SynchronizationContext]::SetSynchronizationContext([Windows.Threading.DispatcherSynchronizationContext]::new($win.Dispatcher))
$win.ShowInTaskbar=$false
$win.ShowActivated=$true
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
    Write-Output $win.FindName("AutoStatus").Text
    foreach ($label in 'FolderStage','LastSuccess','SyncInfo','FolderActivity') {
        Write-Output "$label=$($win.FindName($label).Text)"
    }
    Write-Output ("Failed view check {0} status={1} rows={2} title={3}" -f $check,$win.FindName("Status").Text,$thread.Items.Count,$win.FindName("TitleLine").Text)
    throw "test failed"
}
function Invoke-VaultButton($name) {
    $win.FindName($name).RaiseEvent([Windows.RoutedEventArgs]::new([Windows.Controls.Button]::ClickEvent))
}
$thread=$win.FindName('Thread')
Wait-View {$thread.Items.Count -eq 100 -and $thread.Items[99].Body -eq 'Sample message 319'}
Wait-View {$thread.Items[99].Attachment.Contains("Play voice") -and $thread.Items[99].VoiceSave -eq 'Visible'}
$notePath='/media/'+$thread.Items[99].Data['media_sha256']
$playing=$type.GetMethod('PlayNote',$flags).Invoke($app,@($notePath,'Synthetic note'))
Wait-View {$playing.IsCompleted -and $win.FindName('NoteStatus').Text.StartsWith('Playing voice note') -and $win.FindName('NowPlaying').IsVisible}
Invoke-VaultButton StopNote
Wait-View {!$win.FindName('NowPlaying').IsVisible}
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
Wait-View {$thread.Items.Count -eq 80 -and $thread.Items[0].Match -eq 'Sample' -and $thread.Items[0].Body -like 'Sample message*'}
$win.FindName('Filter').Text='impossibleFilter'
Wait-View {$thread.Items.Count -eq 0 -and !$win.FindName('Export').IsEnabled -and $win.FindName('TitleLine').Text.StartsWith('No matching')}
$win.FindName('Filter').Clear()
$win.FindName('Chats').SelectedIndex=0
Wait-View {$thread.Items.Count -eq 100}
$win.FindName('Kind').SelectedIndex=2
Wait-View {$thread.Items.Count -eq 0 -and $win.FindName('Chats').SelectedIndex -eq -1}
$win.FindName('Kind').SelectedIndex=0
try {
    $type.GetMethod("SelectFolder",$flags).Invoke($app,@([string]$env:TEMP))
    throw 'Empty input accepted'
} catch {
    if (!$_.Exception.InnerException.Message.Contains('Nothing imported')) {throw}
}
Wait-View {$win.FindName('Sources').SelectedIndex -eq -1}
$win.FindName('Tabs').SelectedIndex=1
Wait-View {$win.FindName('Previous').Content -eq 'Import from previous Vault' -and $win.FindName('PreviousPanel').Visibility -eq 'Collapsed' -and $win.FindName('Version').Text.Contains('Version 2.1.1')}
Wait-View {$win.FindName('ProgressLabel').Text.Length -gt 0}
Wait-View {$win.FindName('Stage').Text.Contains('100%') -and $win.FindName('ReadyPanel').IsVisible}
Wait-View {$win.FindName('ReadyImport').IsEnabled -and $win.FindName('Sources').SelectedItem.Tag.udid -eq 'SAMPLE'}
Wait-View {$win.FindName('Logs').Text.StartsWith('Synthetic event 0') -and $win.FindName('Logs').Text.EndsWith('Synthetic event 200')}
Wait-View {$win.FindName('CopyLog').IsEnabled -and $win.FindName('SaveLog').IsEnabled}
Invoke-VaultButton Staged
Wait-View {$win.FindName('Import').IsEnabled -and $win.FindName('Sources').Items.Count -eq 2}
$win.FindName('Tabs').SelectedIndex=2
Wait-View {$win.FindName('Selection').Items.Count -eq 1}
foreach ($retired in 'DriveChoose','DriveClean','DirectUpload','MergeFind','SpaceGuide','Quick','Full','Incremental') {
    if ($win.FindName($retired)) {throw "Retired action is present: $retired"}
}
Wait-View {$win.FindName('LocalPath').Text.EndsWith('local') -and $win.FindName('Shared').Text.EndsWith('mirror')}
Wait-View {$win.FindName('LocalCounts').Text.Contains('320 messages') -and $win.FindName('Scope').Text.Contains('320 messages')}
Wait-View {$win.FindName('OpenReadable').IsVisible -and $win.FindName('OpenReadable').Content -eq 'Open AI-readable chats'}
Wait-View {$win.FindName('OpenShared').IsVisible -and $win.FindName('Share').Content -eq 'Change location'}
Wait-View {$win.FindName('LastSuccess').Text.StartsWith('Last successful folder check on this PC') -and $win.FindName('SyncInfo').Text.Contains('320 messages')}
# The peer can already have posted a new bundle after the initial local check.
Wait-View {$win.FindName('UploadNotice').IsVisible -and !$win.FindName('FolderStage').Text.Contains('100%')}
Wait-View {$win.FindName('SyncInfo').Text.Contains('1 media file') -and $win.FindName('SyncInfo').Text.Contains('AI archive files written to folder')}
$report=[System.Collections.Generic.Dictionary[string,object]]::new()
$report['synced_at']=1700000600
$report['messages_pushed']=40
$report['messages_pulled']=$report['media_pushed']=$report['media_pulled']=0
$report['ai_archive_files_written']=22
$summary=$type.GetMethod('TransferText',$flags).Invoke($app,@($report))
if (!$summary.Contains('40 messages') -or !$summary.Contains('0 media files') -or !$summary.Contains('22 AI archive files written to folder')) {throw 'Text-only transfer counts are unclear'}
$type.GetMethod("CheckScope",$flags).Invoke($app,@())
Wait-View {$win.FindName('Coverage').Text.Contains('320 messages') -and $win.WindowState -eq 'Maximized'}
Invoke-VaultButton ReviewScope
Wait-View {$win.FindName('Tabs').SelectedIndex -eq 3 -and $win.FindName('PrivacyPanel').IsExpanded}
$win.FindName('Tabs').SelectedIndex=2
Invoke-VaultButton SpaceReview
Wait-View {$win.FindName('SpaceReport').Text.Contains('USB backups') -and $win.FindName('SpaceReport').Text.Contains('Shared media')}
$win.Close()
if ($win.IsVisible) { throw 'Tray close failed' }
Wait-View {$win.FindName('AutoStatus').Text.StartsWith('Local folder checked')}
$next=$type.GetField('nextSync',$flags)
Wait-View {[Math]::Round(($next.GetValue($app)-[DateTime]::UtcNow).TotalSeconds) -in 285..300}
$win.FindName('AutoStatus').Text=''
$next.SetValue($app,[DateTime]::UtcNow)
Wait-View {$win.FindName('AutoStatus').Text.StartsWith('Local folder checked') -and !$win.IsVisible}
Wait-View {$win.FindName('Selection').Items.Count -eq 2 -and $win.FindName('Coverage').Text.Contains('321 messages') -and !$win.IsVisible}
Wait-View {$win.FindName('ReaderZone').Text -eq 'America/New_York' -and $win.FindName('ReaderName').Text.Length -gt 0}
$win.FindName('ReaderName').Text='Sample PC'
$win.FindName('ReaderZone').Text='America/Chicago'
Invoke-VaultButton SaveReader
Wait-View {$win.FindName('ReaderNotice').Text.StartsWith('Saved.')}
Wait-View {[Math]::Round(($next.GetValue($app)-[DateTime]::UtcNow).TotalSeconds) -in 285..300}
$win.FindName('Patterns').Text='unsaved'
$next.SetValue($app,[DateTime]::UtcNow)
Wait-View {$win.FindName('AutoStatus').Text.StartsWith('Auto sync paused') -and $win.FindName('Patterns').Text -eq 'unsaved'}
[Console]::OutputEncoding=[System.Text.Encoding]::UTF8
$win.Show()
if (!$win.IsVisible) { throw 'Reopen failed' }
$win.FindName('Patterns').Text=''
$win.FindName('Tabs').SelectedIndex=1
Wait-View {$win.FindName('ReadyImport').IsEnabled -and $win.FindName('PasswordHint').Text.Contains('press Enter')}
Wait-View {$win.FindName('KeepPassword').IsVisible -and !$win.FindName('KeepPassword').IsChecked}
Wait-View {$win.FindName('LegacyCsv').IsEnabled}
Wait-View {$win.FindName('BackupSpace').Text.Contains('GB free') -and $win.FindName('BackupLocation').Text.Contains('usb_staging') -and $win.FindName('VaultLocation').Text.EndsWith('local')}
Wait-View {$win.FindName('OpenBackupFiles').IsEnabled -and $win.FindName('OpenVaultFiles').IsEnabled}
Wait-View {$win.FindName('PhoneActivity').Text.Contains('Import pending') -and $win.FindName('FolderActivity').Text.Contains('Folder check complete on this PC')}
$sample=[System.Collections.Generic.Dictionary[string,object]]::new()
$sample['state']='running'
$sample['run']='test'
$sample['stage']='Saving AI archive files'
$sample['elapsed']=260
$sample['done']=1500
$sample['total']=6727
$render=$type.GetMethod('RenderFolder',$flags)
$render.Invoke($app,@($sample))
if (!$win.FindName('FolderActivity').Text.Contains('22.2%') -or !$win.FindName('FolderActivity').Text.Contains('00:04:20') -or !$win.FindName('FolderActivityBar').IsVisible) {throw 'Missing archive progress on Backup'}
$sample['done']=1
$sample['total']=4000
$render.Invoke($app,@($sample))
if (!$win.FindName('FolderActivity').Text.Contains('<0.1%')) {throw 'Low progress rounded down to zero'}
$type.GetMethod('DelayedFolderStatus',$flags).Invoke($app,@())
if (!$win.FindName('FolderActivity').Text.Contains('Time left unknown') -or $win.FindName('FolderActivityBar').IsVisible) {throw 'Stale estimate displayed'}
Wait-View {$win.FindName('FolderActivity').Text.Contains('Folder check complete on this PC') -and $win.FindName('FolderStage').Text -eq 'Folder check complete on this PC'}
if (!$win.FindName('FolderActivity').Text.Contains('Cloud upload unverified') -or $win.FindName('FolderActivity').Text.Contains('100%') -or $win.FindName('FolderActivityBar').IsVisible) {throw 'Local completion must not claim cloud delivery'}
$reminders=[System.Collections.Generic.List[string]]::new()
$type.GetField('BackupReminder',$flags).SetValue($app,[Action[string]]{ param($message) $reminders.Add($message) })
$checkReminder=$type.GetMethod('CheckReminder',$flags).Invoke($app,@())
Wait-View {$checkReminder.IsCompleted -and $reminders.Count -eq 1 -and $reminders[0].Contains('waiting for your password')}
$win.FindName('KeepPassword').IsChecked=$true
$win.FindName('Password').Password='test-only'
$keyArgs=[Windows.Input.KeyEventArgs]::new([Windows.Input.Keyboard]::PrimaryDevice,[Windows.PresentationSource]::FromVisual($win),[Environment]::TickCount,[Windows.Input.Key]::Enter)
$keyArgs.RoutedEvent=[Windows.Input.Keyboard]::PreviewKeyDownEvent
$win.FindName('Password').RaiseEvent($keyArgs)
Wait-View {!$win.FindName('ReadyPanel').IsVisible -and $win.FindName('Stage').Text.Contains('Import complete')}
Wait-View {$win.FindName('Password').Password.Length -eq 0 -and !$win.FindName('KeepPassword').IsChecked}
Wait-View {$win.FindName('Logs').Text.StartsWith('Synthetic event 0') -and !$win.FindName('Logs').Text.Contains('test-only')}
Wait-View {$win.FindName('ProgressLabel').Text.Contains('Password saved in Windows') -and $win.FindName('AutoLabel').Text.Contains('Off')}
Wait-View {$win.FindName('AutoMedia').IsVisible -and $win.FindName('AutoMedia').IsEnabled -and $win.FindName('AutoMedia').Content -eq 'Turn on automatic backup'}
Wait-View {$win.FindName('BackUp').IsEnabled -and $win.FindName('BackUp').Content -eq 'Back Up Now' -and !$win.FindName('Pause').IsVisible}
if ($win.FindName('BackupOptions').IsExpanded -or $win.FindName('ImportTools').IsExpanded -or $win.FindName('TextOnly').IsChecked) {throw "Unexpected backup defaults"}
# Exercise the post-confirmation request with a stub Windows credential and no USB access.
$setting=$type.GetMethod('SaveAutomatic',$flags).Invoke($app,@('SAMPLE',$true,$null))
Wait-View {$setting.IsCompleted -and $win.FindName('AutoLabel').Text.Contains('Messages + media') -and !$win.FindName('AutoMedia').IsEnabled}
Invoke-VaultButton Pause
Wait-View {$win.FindName('AutoLabel').Text.Contains('Off') -and $win.FindName('AutoMedia').IsEnabled}
$phones=$win.FindName('Phones')
foreach ($serial in 'SAMPLE','OTHERPHONE') {
    $phone=[Windows.Controls.ComboBoxItem]::new()
    $phone.Tag=$serial
    $phone.Content='Synthetic phone'
    $null=$phones.Items.Add($phone)
}
$phones.SelectedIndex=0
Wait-View {$win.FindName('PasswordHint').Text.Contains('use the saved password')}
$phones.SelectedIndex=1
Invoke-VaultButton BackUp
Wait-View {$win.FindName('UnlockLater').IsVisible -and $win.FindName('PasswordHint').Text.Contains('press Enter to start a backup with media')}
$win.FindName('BackupOptions').IsExpanded=$true
$win.FindName('TextOnly').IsChecked=$true
Invoke-VaultButton BackUp
Wait-View {$win.FindName('PasswordHint').Text.Contains('press Enter to start a messages-only backup')}
$win.Hide()
$win.Show()
$win.FindName('Tabs').SelectedIndex=0
Wait-View {$win.FindName('PhoneActivity').IsVisible -and $win.FindName('PhoneActivity').Text.Contains('Import complete') -and $win.FindName('FolderActivity').IsVisible}
$win.Hide()
Write-Output 'Native views passed'
