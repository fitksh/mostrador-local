Unicode true
!include "MUI2.nsh"
!include "FileFunc.nsh"
!include "LogicLib.nsh"

!define PRODUCT "Mostral"
!define APP_EXE "Mostral.exe"
!define LEGACY_PRODUCT "Mostrador Local"
!define LEGACY_EXE "MostradorLocal.exe"
!define PRODUCT_KEY "Software\${PRODUCT}"
!define LEGACY_KEY "Software\${LEGACY_PRODUCT}"
!define UNINSTALL_BASE "Software\Microsoft\Windows\CurrentVersion\Uninstall"

Name "${PRODUCT}"
OutFile "${OUTPUT_EXE}"
InstallDir "$LOCALAPPDATA\Programs\${PRODUCT}"
InstallDirRegKey HKCU "${PRODUCT_KEY}" "InstallDir"
RequestExecutionLevel user
CRCCheck force

Var UpdateMode
Var HandoffEvent
Var InstallerLock
Var AppLock
Var PendingApp
Var UpdateResult
Var CatalogPath
Var CatalogCopy
Var ReadyEvent
Var PreviousExe

!define MUI_ICON "${APP_ICON}"
!define MUI_UNICON "${APP_ICON}"
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "Spanish"

Section "${PRODUCT}"
    SetShellVarContext current
    ${If} $UpdateMode == 1
        Call ApplyUpdate
        Goto finish
    ${EndIf}
    SetOutPath "$INSTDIR"
    Call LockInstaller
    ${If} $InstallerLock == -1
        MessageBox MB_OK|MB_ICONSTOP "Ya hay una instalación de ${PRODUCT} en curso." /SD IDOK
        Abort
    ${EndIf}
    Call LockApp
    ${If} $AppLock == -1
        MessageBox MB_OK|MB_ICONSTOP "Cerrá la aplicación antes de instalar ${PRODUCT}." /SD IDOK
        Abort
    ${EndIf}
    SetOutPath "$INSTDIR\app"
    ClearErrors
    Call ExtractApp
    ${If} ${Errors}
        SetErrorLevel 2
        Abort
    ${EndIf}
    Call RegisterMostral
finish:
SectionEnd

Function .onInit
    ${GetParameters} $0
    ${GetOptionsS} $0 "/MOSTRADOR-UPDATE" $1
    ${IfNot} ${Errors}
        StrCpy $UpdateMode 1
        SetSilent silent
        ${GetOptionsS} $0 "/HANDOFF=" $HandoffEvent
    ${ElseIf} $INSTDIR == "$LOCALAPPDATA\Programs\${PRODUCT}"
        ; Reuse a registered legacy install while respecting a custom directory.
        ReadRegStr $0 HKCU "${PRODUCT_KEY}" "InstallDir"
        ${If} $0 == ""
            ReadRegStr $0 HKCU "${LEGACY_KEY}" "InstallDir"
            ${If} $0 != ""
                StrCpy $INSTDIR $0
            ${EndIf}
        ${EndIf}
    ${EndIf}
FunctionEnd

Function RegisterMostral
    SetOutPath "$INSTDIR\app"
    WriteUninstaller "$INSTDIR\Uninstall.exe"
    CreateShortcut "$SMPROGRAMS\${PRODUCT}.lnk" "$INSTDIR\app\${APP_EXE}" "" "$INSTDIR\app\${APP_EXE}" 0
    WriteRegStr HKCU "${PRODUCT_KEY}" "InstallDir" "$INSTDIR"
    WriteRegStr HKCU "${UNINSTALL_BASE}\${PRODUCT}" "DisplayName" "${PRODUCT}"
    WriteRegStr HKCU "${UNINSTALL_BASE}\${PRODUCT}" "DisplayVersion" "${APP_VERSION}"
    WriteRegStr HKCU "${UNINSTALL_BASE}\${PRODUCT}" "DisplayIcon" "$INSTDIR\app\${APP_EXE}"
    WriteRegStr HKCU "${UNINSTALL_BASE}\${PRODUCT}" "UninstallString" '$\"$INSTDIR\Uninstall.exe$\"'
    ReadRegStr $0 HKCU "${LEGACY_KEY}" "InstallDir"
    ${If} $0 == $INSTDIR
        Delete "$SMPROGRAMS\${LEGACY_PRODUCT}.lnk"
        DeleteRegKey HKCU "${LEGACY_KEY}"
        DeleteRegKey HKCU "${UNINSTALL_BASE}\${LEGACY_PRODUCT}"
    ${EndIf}

    ; Keep existing pinned or custom shortcuts working, with the new executable.
    IfFileExists "$INSTDIR\app\${LEGACY_EXE}" alias
    IfFileExists "$INSTDIR\app-anterior\${LEGACY_EXE}" alias done
alias:
    System::Call 'kernel32::CopyFileW(w "$INSTDIR\app\${APP_EXE}", w "$INSTDIR\app\${LEGACY_EXE}", i 0) i.r0'
done:
FunctionEnd

Function LockInstaller
    System::Call 'kernel32::CreateFileW(w "$INSTDIR\actualizar.lock", i 0xC0000000, i 0, p 0, i 4, i 0x80, p 0) p.r0'
    StrCpy $InstallerLock $0
FunctionEnd

Function LockApp
    System::Call 'kernel32::CreateFileW(w "$INSTDIR\instalacion.lock", i 0xC0000000, i 0, p 0, i 4, i 0x80, p 0) p.r0'
    StrCpy $AppLock $0
FunctionEnd

Function ExtractApp
    File /r "${APP_DIR}\*"
FunctionEnd

Function ApplyUpdate
    IfFileExists "$INSTDIR\Uninstall.exe" 0 invalid
    Call LockInstaller
    ${If} $InstallerLock == -1
        SetErrorLevel 2
        Abort
    ${EndIf}
    System::Call 'kernel32::OpenEventW(i 2, i 0, w "$HandoffEvent") p.r0'
    ${If} $0 == 0
        SetErrorLevel 2
        Abort
    ${EndIf}
    System::Call 'kernel32::SetEvent(p r0) i.r1'
    System::Call 'kernel32::CloseHandle(p r0)'
    ${If} $1 == 0
        SetErrorLevel 2
        Abort
    ${EndIf}

    StrCpy $1 150
wait_for_app:
    Call LockApp
    ${If} $AppLock == -1
        Sleep 100
        IntOp $1 $1 - 1
        ${If} $1 > 0
            Goto wait_for_app
        ${EndIf}
        StrCpy $UpdateResult "No se pudo obtener acceso exclusivo a la instalación."
        Goto failure
    ${EndIf}
    StrCpy $PreviousExe "${APP_EXE}"
    ${IfNot} ${FileExists} "$INSTDIR\app\$PreviousExe"
        StrCpy $PreviousExe "${LEGACY_EXE}"
    ${EndIf}
    IfFileExists "$INSTDIR\app\$PreviousExe" 0 invalid

    ; Capture the closed SQLite file before the new program can migrate it.
    ReadEnvStr $0 "LOCALAPPDATA"
    ${If} $0 == ""
        StrCpy $0 "$PROFILE"
    ${EndIf}
    StrCpy $1 "$0\${PRODUCT}\datos"
    ${If} ${FileExists} "$0\${LEGACY_PRODUCT}\datos\catalogo.sqlite3"
        StrCpy $1 "$0\${LEGACY_PRODUCT}\datos"
    ${EndIf}
    StrCpy $CatalogPath "$1\catalogo.sqlite3"
    StrCpy $UpdateResult "No se pudo preparar la copia del catálogo para la recuperación."
    IfFileExists "$CatalogPath-journal" recovery
    IfFileExists "$CatalogPath-wal" recovery
    IfFileExists "$CatalogPath-shm" recovery
    ClearErrors
    GetTempFileName $CatalogCopy "$1"
    IfErrors recovery
    System::Call 'kernel32::CopyFileW(w "$CatalogPath", w "$CatalogCopy", i 0) i.r0'
    ${If} $0 == 0
        Goto recovery
    ${EndIf}

    ; Build the new directory on the same volume before touching the current app.
    StrCpy $UpdateResult "No se pudo preparar la carpeta de la nueva versión."
    ClearErrors
    GetTempFileName $PendingApp "$INSTDIR"
    IfErrors recovery
    Delete "$PendingApp"
    IfErrors recovery
    SetOutPath "$PendingApp"
    IfErrors recovery
    StrCpy $UpdateResult "No se pudieron extraer los archivos de la nueva versión."
    Call ExtractApp
    IfErrors recovery
    IfFileExists "$PendingApp\${APP_EXE}" 0 recovery
    SetOutPath "$INSTDIR"

    StrCpy $UpdateResult "No se pudo reemplazar la carpeta del programa."
    IfFileExists "$INSTDIR\app-anterior\." 0 swap
    RMDir /r "$INSTDIR\app-anterior"
    IfErrors recovery
swap:
    Rename "$INSTDIR\app" "$INSTDIR\app-anterior"
    IfErrors recovery
    Rename "$PendingApp" "$INSTDIR\app"
    IfErrors restore

    Call VerifyStartup
    ${If} $UpdateResult != ""
        Call LockApp
        ${If} $AppLock == -1
            Goto failure
        ${EndIf}
        ClearErrors
        Rename "$INSTDIR\app" "$PendingApp"
        IfErrors failure
        Rename "$INSTDIR\app-anterior" "$INSTDIR\app"
        IfErrors failure
        Call RestoreCatalog
        IfErrors failure
        StrCpy $UpdateResult "$UpdateResult Se repusieron la versión anterior y el catálogo."
        Goto recovery
    ${EndIf}

    Delete "$CatalogCopy"
    StrCpy $CatalogCopy ""
    ReadRegStr $0 HKCU "${PRODUCT_KEY}" "InstallDir"
    ReadRegStr $1 HKCU "${LEGACY_KEY}" "InstallDir"
    ${If} $0 == $INSTDIR
    ${OrIf} $1 == $INSTDIR
        Call RegisterMostral
    ${EndIf}
    StrCpy $UpdateResult "Se instaló la nueva versión y el buscador abrió el catálogo."
    Goto write_result

restore:
    ClearErrors
    Rename "$INSTDIR\app-anterior" "$INSTDIR\app"
    IfErrors failure
recovery:
    SetOutPath "$INSTDIR"
    ${If} $PendingApp != ""
        RMDir /r "$PendingApp"
    ${EndIf}
    ${If} $CatalogCopy != ""
        Delete "$CatalogCopy"
        StrCpy $CatalogCopy ""
    ${EndIf}
    System::Call 'kernel32::CloseHandle(p $AppLock)'
    Call WriteUpdateLog
    System::Call 'kernel32::CloseHandle(p $InstallerLock)'
    ClearErrors
    Exec '"$INSTDIR\app\$PreviousExe" --actualizacion-fallida'
    IfErrors restart_failed
    SetErrorLevel 2
    Abort

invalid:
    SetErrorLevel 2
    Abort
failure:
    Call WriteUpdateLog
restart_failed:
    MessageBox MB_OK|MB_ICONSTOP "La actualización no se completó. Revisá $INSTDIR\actualizacion.log." /SD IDOK
    SetErrorLevel 2
    Abort
write_result:
    Call WriteUpdateLog
FunctionEnd

Function VerifyStartup
    StrCpy $UpdateResult "Windows no pudo iniciar la nueva versión."
    System::Call 'kernel32::CreateEventW(p 0, i 1, i 0, w "$HandoffEvent-lista") p.r0'
    StrCpy $ReadyEvent $0
    ; The program acquires its own lock. The installer lock still excludes other launches.
    System::Call 'kernel32::CloseHandle(p $AppLock)'
    ${If} $ReadyEvent == 0
        Return
    ${EndIf}

    ; STARTUPINFOW and PROCESS_INFORMATION are x86 structs in the NSIS installer.
    System::Alloc 68
    Pop $1
    System::Call '*$1(i 68)'
    System::Alloc 16
    Pop $2
    System::Call 'kernel32::CreateProcessW(w "$INSTDIR\app\${APP_EXE}", w `"$INSTDIR\app\${APP_EXE}" --verificar-arranque $HandoffEvent-lista`, p 0, p 0, i 0, i 0, p 0, w "$INSTDIR", p r1, p r2) i.r0'
    System::Free $1
    ${If} $0 != 0
        System::Call '*$2(p.r3, p.r4)'
        System::Call 'kernel32::CloseHandle(p r4)'
        ; Process exit wins if the process exits before or as it confirms readiness.
        System::Call '*(p r3, p $ReadyEvent) p.r1'
        System::Call 'kernel32::WaitForMultipleObjects(i 2, p r1, i 0, i 30000) i.r0'
        System::Free $1
        ${If} $0 == 1
            StrCpy $UpdateResult ""
        ${ElseIf} $0 == 0
            StrCpy $UpdateResult "La nueva versión se cerró antes de abrir el buscador."
        ${Else}
            StrCpy $UpdateResult "La nueva versión no confirmó el arranque a tiempo."
            System::Call 'kernel32::TerminateProcess(p r3, i 1)'
            System::Call 'kernel32::WaitForSingleObject(p r3, i 5000) i.r0'
            ${If} $0 != 0
                System::Call 'kernel32::CloseHandle(p r3)'
                System::Call 'kernel32::CloseHandle(p $ReadyEvent)'
                ; Do not touch the program or database if Windows did not confirm termination.
                Call WriteUpdateLog
                SetErrorLevel 2
                Abort
            ${EndIf}
        ${EndIf}
        System::Call 'kernel32::CloseHandle(p r3)'
    ${EndIf}
    System::Free $2
    System::Call 'kernel32::CloseHandle(p $ReadyEvent)'
FunctionEnd

Function RestoreCatalog
    ; These sidecars can only belong to the failed attempt. The snapshot was taken without them.
    ClearErrors
    Delete "$CatalogPath-journal"
    Delete "$CatalogPath-wal"
    Delete "$CatalogPath-shm"
    IfErrors restore_error
    System::Call 'kernel32::MoveFileExW(w "$CatalogCopy", w "$CatalogPath", i 9) i.r0'
    ${If} $0 == 0
        Goto restore_error
    ${EndIf}
    StrCpy $CatalogCopy ""
    Return
restore_error:
    StrCpy $UpdateResult "$UpdateResult No se pudo reponer el catálogo. Usá el respaldo."
    SetErrors
FunctionEnd

Function WriteUpdateLog
    ClearErrors
    FileOpen $0 "$INSTDIR\actualizacion.log" w
    IfErrors done
    FileWrite $0 "Versión solicitada: ${APP_VERSION}$\r$\n$UpdateResult$\r$\n"
    ${If} $CatalogCopy != ""
        FileWrite $0 "Copia del catálogo: $CatalogCopy$\r$\n"
    ${EndIf}
    FileClose $0
done:
FunctionEnd

Section "Uninstall"
    SetShellVarContext current
    Delete "$SMPROGRAMS\${PRODUCT}.lnk"
    RMDir /r "$INSTDIR\app"
    Delete "$INSTDIR\Uninstall.exe"
    Delete "$INSTDIR\instalacion.lock"
    Delete "$INSTDIR\actualizar.lock"
    RMDir "$INSTDIR"
    DeleteRegKey HKCU "${PRODUCT_KEY}"
    DeleteRegKey HKCU "${UNINSTALL_BASE}\${PRODUCT}"
SectionEnd
