Unicode true
!include "MUI2.nsh"

Name "Mostrador Local"
OutFile "${OUTPUT_EXE}"
InstallDir "$LOCALAPPDATA\Programs\Mostrador Local"
InstallDirRegKey HKCU "Software\Mostrador Local" "InstallDir"
RequestExecutionLevel user

!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "Spanish"

Section "Mostrador Local"
    SetShellVarContext current
    SetOutPath "$INSTDIR\app"
    File /r "${APP_DIR}\*"
    WriteUninstaller "$INSTDIR\Uninstall.exe"
    CreateShortcut "$SMPROGRAMS\Mostrador Local.lnk" "$INSTDIR\app\MostradorLocal.exe"
    WriteRegStr HKCU "Software\Mostrador Local" "InstallDir" "$INSTDIR"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Mostrador Local" "DisplayName" "Mostrador Local"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Mostrador Local" "DisplayVersion" "${APP_VERSION}"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Mostrador Local" "UninstallString" '$\"$INSTDIR\Uninstall.exe$\"'
SectionEnd

Section "Uninstall"
    SetShellVarContext current
    Delete "$SMPROGRAMS\Mostrador Local.lnk"
    RMDir /r "$INSTDIR\app"
    Delete "$INSTDIR\Uninstall.exe"
    RMDir "$INSTDIR"
    DeleteRegKey HKCU "Software\Mostrador Local"
    DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Mostrador Local"
SectionEnd
