; What Elamness adds to Tauri's installer for Windows.

; Tauri would put a program for one account in %LOCALAPPDATA%\Elamness. Windows does not
; tell that from %LOCALAPPDATA%\elamness, where the daemon keeps its log and its token.
!macro ElamnessFolder
  ${If} $INSTDIR == "$LOCALAPPDATA\Elamness"
    StrCpy $INSTDIR "$LOCALAPPDATA\Programs\Elamness"
  ${EndIf}
!macroend

!define MUI_CUSTOMFUNCTION_GUIINIT ElamnessFolderPage
Function ElamnessFolderPage
  !insertmacro ElamnessFolder
FunctionEnd

; Leaves 1 in $0 when a program of the installed runtime is running, and with ACTION ends
; it. The path goes in the environment: a name can hold a character PowerShell reads. This
; asks for it through WMI, since a 32-bit program cannot see the path of a 64-bit one.
!macro ElamnessRuntime ACTION
  System::Call 'Kernel32::SetEnvironmentVariable(t "ELAM_RUNTIME", t "$INSTDIR\runtime\")'
  nsExec::Exec `"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -Command "$$found = @(Get-CimInstance Win32_Process | Where-Object { $$_.ExecutablePath -and $$_.ExecutablePath.StartsWith($$env:ELAM_RUNTIME, 'OrdinalIgnoreCase') }); ${ACTION} exit [int]($$found.Count -gt 0)"`
  Pop $0
!macroend

!macro ElamnessStop
  !insertmacro ElamnessRuntime ""
  ${If} $0 == 1
    MessageBox MB_OKCANCEL|MB_ICONEXCLAMATION "Elamness is running in the background. Going on stops it, with any agent it is running. What they did so far is kept." /SD IDOK IDOK +2
      Abort
    !insertmacro ElamnessRuntime "$$found | ForEach-Object { Stop-Process -Id $$_.ProcessId -Force -ErrorAction SilentlyContinue }; Start-Sleep 1;"
  ${EndIf}
!macroend

!macro NSIS_HOOK_PREINSTALL
  !insertmacro ElamnessFolder
  SetOutPath $INSTDIR
  ; The section made the other folder before this ran. Only an empty one is removed.
  RMDir "$LOCALAPPDATA\Elamness"
  !insertmacro ElamnessStop
  ; Nothing of an older version's runtime may stay among the new one's files.
  RMDir /r "$INSTDIR\runtime"
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  !insertmacro ElamnessStop
!macroend

; The log, the token and the workspaces in %LOCALAPPDATA%\elamness stay.
!macro NSIS_HOOK_POSTUNINSTALL
  SetOutPath "$TEMP"
  RMDir /r "$INSTDIR\runtime"
  RMDir "$INSTDIR"
!macroend
