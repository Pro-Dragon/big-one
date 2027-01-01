; Tauri v2 NSIS hooks for Big-one per-user installation.
; Removes the per-user Windows logon autostart entry on uninstall so no broken
; Run key remains after Big-one is removed.

!macro NSIS_HOOK_PREUNINSTALL
  DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "BigOneUserMonitor"
!macroend

