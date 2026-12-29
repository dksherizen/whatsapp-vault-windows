; Per-user 2.0 program files are separate from both generations of vault data.
Unicode True
!include "MUI2.nsh"
!include "FileFunc.nsh"

!ifndef APP_VERSION
  !define APP_VERSION "2.0.10"
!endif

!ifndef BUNDLE_DIR
  !define BUNDLE_DIR "..\dist\WhatsAppVault-Windows"
!endif

!ifndef OUT_FILE
  !define OUT_FILE "..\dist\WhatsApp-Vault-Setup-${APP_VERSION}.exe"
!endif

!define APP_NAME "WhatsApp Vault 2.0"
!define APP_PUBLISHER "WhatsApp Vault"
!define APP_EXE "WhatsAppVault.exe"
!define UNINST_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\WhatsAppVault2"

Name "${APP_NAME} ${APP_VERSION}"
OutFile "${OUT_FILE}"
InstallDir "$LOCALAPPDATA\Programs\WhatsAppVault2"
RequestExecutionLevel user
SetCompressor lzma
ShowInstDetails show
ShowUninstDetails show

; Modern UI configuration
!define MUI_ICON "whatsapp-vault.ico"
!define MUI_UNICON "whatsapp-vault.ico"
!define MUI_ABORTWARNING
!define MUI_FINISHPAGE_RUN "$INSTDIR\${APP_EXE}"
!define MUI_FINISHPAGE_RUN_TEXT "Launch ${APP_NAME} now"

; Fixed location. The 1.x updater supplies its own program directory via /D.
!insertmacro MUI_PAGE_COMPONENTS
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "English"

; An in-app update waits until the existing tray process releases the install folder.
Function .onInit
  ; Never install into the 1.x updater's /D path or the live profile.
  StrCpy $INSTDIR "$LOCALAPPDATA\Programs\WhatsAppVault2"
  IfFileExists "$INSTDIR\WhatsAppVault.exe" 0 checkdata
  ClearErrors
  FileOpen $4 "$INSTDIR\WhatsAppVault.exe" a
  IfErrors busy
  FileClose $4
  Goto checkdata
  busy:
  MessageBox MB_ICONSTOP "Quit WhatsApp Vault 2.0 from the system tray before installing." /SD IDOK
  Abort
  checkdata:
  IfFileExists "$INSTDIR\vault.db" 0 safe
  MessageBox MB_ICONSTOP "A database was found in the program directory. Installation stopped to protect it." /SD IDOK
  Abort
  safe:
  ${GetParameters} $0
  ClearErrors
  ${GetOptions} $0 "/WVUPDATE=" $1
  IfErrors done
  System::Call 'kernel32::OpenProcess(i 0x100000, i 0, i r1) p.r2'
  StrCmp $2 0 done
  System::Call 'kernel32::WaitForSingleObject(p r2, i 30000) i.r3'
  System::Call 'kernel32::CloseHandle(p r2)'
  StrCmp $3 0 done
  MessageBox MB_ICONSTOP "Vault is still open. Quit it from the system tray and retry the update." /SD IDOK
  Abort
  done:
FunctionEnd

Section "WhatsApp Vault (Required)" SecMain
  SectionIn RO
  SetOutPath "$INSTDIR"
  SetOverwrite on

  ; Copy full self-contained bundle (WhatsAppVault.exe, python\, whatsapp_vault\, version.txt, QUICK-START.txt, ...)
  File /r "${BUNDLE_DIR}\*.*"

  ; Save install location for clean future upgrades
  WriteRegStr HKCU "Software\WhatsAppVault2" "InstallDir" "$INSTDIR"
  WriteRegStr HKCU "Software\WhatsAppVault2" "Version" "${APP_VERSION}"

  ; Write uninstaller
  WriteUninstaller "$INSTDIR\Uninstall.exe"

  ; Start Menu shortcuts (SetOutPath sets shortcut working directory to $INSTDIR)
  CreateDirectory "$SMPROGRAMS\${APP_NAME}"
  CreateShortcut "$SMPROGRAMS\${APP_NAME}\${APP_NAME}.lnk" "$INSTDIR\${APP_EXE}" "" "$INSTDIR\${APP_EXE}" 0
  CreateShortcut "$SMPROGRAMS\${APP_NAME}\Quick Start Guide.lnk" "$INSTDIR\QUICK-START.txt"
  CreateShortcut "$SMPROGRAMS\${APP_NAME}\Uninstall ${APP_NAME}.lnk" "$INSTDIR\Uninstall.exe"

  ; Use fixed app-only size (~240 MB) so upgrades never stall scanning multi-GB usb_staging/media backups
  StrCpy $0 "240000"

  ; Per-user Windows Uninstall registry entry
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayName" "${APP_NAME}"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayVersion" "${APP_VERSION}"
  WriteRegStr HKCU "${UNINST_KEY}" "Publisher" "${APP_PUBLISHER}"
  WriteRegStr HKCU "${UNINST_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayIcon" "$INSTDIR\${APP_EXE},0"
  WriteRegStr HKCU "${UNINST_KEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKCU "${UNINST_KEY}" "QuietUninstallString" '"$INSTDIR\Uninstall.exe" /S'
  WriteRegDWORD HKCU "${UNINST_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINST_KEY}" "NoRepair" 1
  WriteRegDWORD HKCU "${UNINST_KEY}" "EstimatedSize" "$0"
  SetOverwrite ifnewer
SectionEnd

Section "Desktop Shortcut" SecDesktop
  SetOutPath "$INSTDIR"
  CreateShortcut "$DESKTOP\${APP_NAME}.lnk" "$INSTDIR\${APP_EXE}" "" "$INSTDIR\${APP_EXE}" 0
SectionEnd

Section "Uninstall"
  ; Remove shortcuts
  Delete "$DESKTOP\${APP_NAME}.lnk"
  Delete "$SMPROGRAMS\${APP_NAME}\${APP_NAME}.lnk"
  Delete "$SMPROGRAMS\${APP_NAME}\Quick Start Guide.lnk"
  Delete "$SMPROGRAMS\${APP_NAME}\Uninstall ${APP_NAME}.lnk"
  RMDir "$SMPROGRAMS\${APP_NAME}"

  ; Remove application files ONLY (preserves user's local vault.db, media\, and ai-archive\ data!)
  RMDir /r "$INSTDIR\python"
  RMDir /r "$INSTDIR\whatsapp_vault"
  Delete "$INSTDIR\${APP_EXE}"
  Delete "$INSTDIR\QUICK-START.txt"
  Delete "$INSTDIR\BETA.md"
  Delete "$INSTDIR\README.md"
  Delete "$INSTDIR\requirements.txt"
  Delete "$INSTDIR\rclone.exe"
  Delete "$INSTDIR\rclone-README.txt"
  Delete "$INSTDIR\version.txt"
  Delete "$INSTDIR\Uninstall.exe"
  ; Non-recursive RMDir removes $INSTDIR only if empty
  RMDir "$INSTDIR"

  ; Remove registry entries
  DeleteRegKey HKCU "${UNINST_KEY}"
  DeleteRegKey HKCU "Software\WhatsAppVault2"
SectionEnd
