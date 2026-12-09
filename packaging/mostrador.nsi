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
!define PREPARING "actualizacion-preparando"
!define PENDING "actualizacion-pendiente"
!define CONFIRMED "actualizacion-confirmada"
!define DISCARDED "actualizacion-descartada"

Name "${PRODUCT}"
OutFile "${OUTPUT_EXE}"
!ifdef PILOT_BUILD
    InstallDir "$TEMP\Mostral-piloto"
!else
    InstallDir "$LOCALAPPDATA\Programs\${PRODUCT}"
    InstallDirRegKey HKCU "${PRODUCT_KEY}" "InstallDir"
!endif
RequestExecutionLevel user
CRCCheck force

Var UpdateMode
Var RecoverMode
Var HandoffEvent
Var InstallerLock
Var AppLock
Var UpdateResult
Var ProfileData
Var DatabaseName
Var ReadyEvent
Var PreviousExe
Var CandidateProcess

!define MUI_ICON "${APP_ICON}"
!define MUI_UNICON "${APP_ICON}"
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "Spanish"

Section "${PRODUCT}"
    SetShellVarContext current
    SetOutPath "$INSTDIR"
    Call LockInstaller
    ${If} $InstallerLock == -1
        MessageBox MB_OK|MB_ICONSTOP "Ya hay una instalación de ${PRODUCT} en curso." /SD IDOK
        Abort
    ${EndIf}
    ${If} $RecoverMode == 1
        Call RecoverInterrupted
        Goto finish
    ${EndIf}
    ${If} ${FileExists} "$INSTDIR\${PENDING}\."
        StrCpy $UpdateResult "Hay una actualización interrumpida. Ejecutá el instalador con /MOSTRADOR-RECOVER."
        Call FailUpdate
    ${EndIf}
    ${If} $UpdateMode == 1
        Call AcceptHandoff
    ${EndIf}
    Call WaitForApp
    ${If} $AppLock == -1
        MessageBox MB_OK|MB_ICONSTOP "Cerrá la aplicación antes de instalar ${PRODUCT}." /SD IDOK
        Abort
    ${EndIf}
    Call FindPreviousExe
    ${If} $PreviousExe != ""
        Call ApplyUpdate
        Goto finish
    ${EndIf}
    ${If} $UpdateMode == 1
        SetErrorLevel 2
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
    !ifdef PILOT_BUILD
        ReadEnvStr $2 "MOSTRAL_PILOT_ROOT"
        ReadEnvStr $3 "LOCALAPPDATA"
        ${If} $2 == ""
        ${OrIf} $INSTDIR != "$2\instalacion"
        ${OrIf} $3 != "$2\local"
        ${OrIfNot} ${FileExists} "$2\mostral-piloto.txt"
            MessageBox MB_OK|MB_ICONSTOP "Este paquete requiere un perfil de ensayo y una ruta de instalación aislada." /SD IDOK
            SetErrorLevel 2
            Abort
        ${EndIf}
    !endif
    ${GetOptionsS} $0 "/MOSTRADOR-RECOVER" $1
    ${IfNot} ${Errors}
        StrCpy $RecoverMode 1
        SetSilent silent
        Return
    ${EndIf}
    ${GetOptionsS} $0 "/MOSTRADOR-UPDATE" $1
    ${IfNot} ${Errors}
        StrCpy $UpdateMode 1
        SetSilent silent
        ${GetOptionsS} $0 "/HANDOFF=" $HandoffEvent
    ${Else}
        System::Call 'kernel32::GetCurrentProcessId() i.r1'
        StrCpy $HandoffEvent "Local\Mostral-instalador-$1"
    ${EndIf}
    !ifndef PILOT_BUILD
    ${If} $UpdateMode != 1
    ${AndIf} $INSTDIR == "$LOCALAPPDATA\Programs\${PRODUCT}"
        ; Reuse a registered legacy install while respecting a custom directory.
        ReadRegStr $0 HKCU "${PRODUCT_KEY}" "InstallDir"
        ${If} $0 == ""
            ReadRegStr $0 HKCU "${LEGACY_KEY}" "InstallDir"
            ${If} $0 != ""
                StrCpy $INSTDIR $0
            ${EndIf}
        ${EndIf}
    ${EndIf}
    !endif
FunctionEnd

Function RegisterMostral
    SetOutPath "$INSTDIR\app"
    WriteUninstaller "$INSTDIR\Uninstall.exe"
    !ifndef PILOT_BUILD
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
    !endif

    ; Keep existing pinned or custom shortcuts working, with the new executable.
    IfFileExists "$INSTDIR\app\${LEGACY_EXE}" alias
    IfFileExists "$INSTDIR\${CONFIRMED}\anterior\${LEGACY_EXE}" alias done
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

Function AcceptHandoff
    IfFileExists "$INSTDIR\Uninstall.exe" 0 invalid
    Call FindPreviousExe
    ${If} $PreviousExe == ""
        Goto invalid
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
    Return
invalid:
    SetErrorLevel 2
    Abort
FunctionEnd

Function WaitForApp
    StrCpy $1 1
    ${If} $UpdateMode == 1
        StrCpy $1 150
    ${EndIf}
wait_for_app:
    Call LockApp
    ${If} $AppLock == -1
        Sleep 100
        IntOp $1 $1 - 1
        ${If} $1 > 0
            Goto wait_for_app
        ${EndIf}
    ${EndIf}
FunctionEnd

Function FindPreviousExe
    StrCpy $PreviousExe "${APP_EXE}"
    ${IfNot} ${FileExists} "$INSTDIR\app\$PreviousExe"
        StrCpy $PreviousExe "${LEGACY_EXE}"
    ${EndIf}
    ${IfNot} ${FileExists} "$INSTDIR\app\$PreviousExe"
        StrCpy $PreviousExe ""
    ${EndIf}
FunctionEnd

Function ProfileRoot
    ReadEnvStr $0 "LOCALAPPDATA"
    ${If} $0 == ""
        StrCpy $0 "$PROFILE"
    ${EndIf}
    StrCpy $ProfileData "$0\${PRODUCT}\datos"
FunctionEnd

Function ApplyUpdate
    StrCpy $UpdateResult "No se pudo preparar el respaldo y la nueva versión."
    ClearErrors
    ${If} ${FileExists} "$INSTDIR\${PREPARING}\."
        RMDir /r "$INSTDIR\${PREPARING}"
    ${EndIf}
    ${If} ${FileExists} "$INSTDIR\${DISCARDED}\."
        RMDir /r "$INSTDIR\${DISCARDED}"
    ${EndIf}
    IfErrors before_swap
    CreateDirectory "$INSTDIR\${PREPARING}"
    IfErrors before_swap
    Call ProfileRoot
    ; Match profile_directory(), including a legacy profile whose catalogue cache was deleted.
    ${If} ${FileExists} "$0\${LEGACY_PRODUCT}\datos\catalogo.sqlite3"
    ${OrIf} ${FileExists} "$0\${LEGACY_PRODUCT}\datos\operativa.sqlite3"
        StrCpy $ProfileData "$0\${LEGACY_PRODUCT}\datos"
        FileOpen $1 "$INSTDIR\${PREPARING}\perfil-anterior" w
        IfErrors before_swap
        FileClose $1
    ${EndIf}
    StrCpy $DatabaseName "catalogo.sqlite3"
    Call SaveDatabase
    IfErrors before_swap
    StrCpy $DatabaseName "operativa.sqlite3"
    Call SaveDatabase
    IfErrors before_swap
    SetOutPath "$INSTDIR\${PREPARING}\nueva"
    IfErrors before_swap
    Call ExtractApp
    IfErrors before_swap
    IfFileExists "$OUTDIR\${APP_EXE}" 0 before_swap
    SetOutPath "$INSTDIR"
    ${If} ${FileExists} "$INSTDIR\${CONFIRMED}\."
        RMDir /r "$INSTDIR\${CONFIRMED}"
        IfErrors before_swap
    ${EndIf}
    Rename "$INSTDIR\${PREPARING}" "$INSTDIR\${PENDING}"
    IfErrors before_swap

    StrCpy $UpdateResult "No se pudo completar el reemplazo del programa."
    Rename "$INSTDIR\app" "$INSTDIR\${PENDING}\anterior"
    IfErrors rollback
    Rename "$INSTDIR\${PENDING}\nueva" "$INSTDIR\app"
    IfErrors rollback
    !ifdef PILOT_BUILD
        ; Give the TechPaez test time to cut the installer at this boundary.
        IfFileExists "$INSTDIR\pausar-antes-del-reinicio" 0 +2
        Sleep 30000
    !endif

    Call VerifyStartup
    ${If} $UpdateResult != ""
        Call LockApp
        ${If} $AppLock == -1
            Call FailUpdate
        ${EndIf}
        Goto rollback
    ${EndIf}

    ; Publish the durable decision before the candidate starts taking sales or background jobs.
    ClearErrors
    Rename "$INSTDIR\${PENDING}" "$INSTDIR\${CONFIRMED}"
    ${If} ${Errors}
        StrCpy $UpdateResult "No se pudo confirmar el reemplazo del programa."
        Call StopCandidate
        Call LockApp
        ${If} $AppLock == -1
            Call FailUpdate
        ${EndIf}
        Goto rollback
    ${EndIf}
    System::Call 'kernel32::CloseHandle(p $CandidateProcess)'
    ${If} $UpdateMode == 0
        Call RegisterMostral
    ${Else}
        !ifdef PILOT_BUILD
            Call RegisterMostral
        !else
            ReadRegStr $0 HKCU "${PRODUCT_KEY}" "InstallDir"
            ReadRegStr $1 HKCU "${LEGACY_KEY}" "InstallDir"
            ${If} $0 == $INSTDIR
            ${OrIf} $1 == $INSTDIR
                Call RegisterMostral
            ${EndIf}
        !endif
    ${EndIf}
    StrCpy $UpdateResult "Se confirmó la nueva versión con el catálogo y la base operativa."
    Call WriteUpdateLog
    Return

before_swap:
    SetOutPath "$INSTDIR"
    RMDir /r "$INSTDIR\${PREPARING}"
    Goto restart
rollback:
    Call RollbackPending
    StrCpy $UpdateResult "$UpdateResult Se repusieron la versión anterior y sus bases."
restart:
    System::Call 'kernel32::CloseHandle(p $AppLock)'
    Call WriteUpdateLog
    System::Call 'kernel32::CloseHandle(p $InstallerLock)'
    ClearErrors
    Exec '"$INSTDIR\app\$PreviousExe" --actualizacion-fallida'
    IfErrors 0 +2
    Call FailUpdate
    SetErrorLevel 2
    Abort
FunctionEnd

Function RecoverInterrupted
    IfFileExists "$INSTDIR\${PENDING}\." 0 done
    Call LockApp
    ${If} $AppLock == -1
        StrCpy $UpdateResult "Cerrá Mostral antes de recuperar la instalación."
        Call FailUpdate
    ${EndIf}
    Call RollbackPending
    StrCpy $UpdateResult "Se recuperó la versión anterior a la interrupción con sus bases."
    Call WriteUpdateLog
done:
FunctionEnd

Function RollbackPending
    StrCpy $2 "$UpdateResult"
    StrCpy $UpdateResult "No se pudo reponer la instalación. Conservá la carpeta ${PENDING} con los respaldos."
    Call ProfileRoot
    ${If} ${FileExists} "$INSTDIR\${PENDING}\perfil-anterior"
        StrCpy $ProfileData "$0\${LEGACY_PRODUCT}\datos"
    ${EndIf}
    StrCpy $DatabaseName "catalogo.sqlite3"
    Call RestoreDatabase
    IfErrors failed
    StrCpy $DatabaseName "operativa.sqlite3"
    Call RestoreDatabase
    IfErrors failed
    ${If} ${FileExists} "$INSTDIR\${PENDING}\anterior\."
        ${If} ${FileExists} "$INSTDIR\app\."
            Rename "$INSTDIR\app" "$INSTDIR\${PENDING}\nueva"
            IfErrors failed
        ${EndIf}
        Rename "$INSTDIR\${PENDING}\anterior" "$INSTDIR\app"
        IfErrors failed
    ${EndIf}
    Rename "$INSTDIR\${PENDING}" "$INSTDIR\${DISCARDED}"
    IfErrors failed
    RMDir /r "$INSTDIR\${DISCARDED}"
    StrCpy $UpdateResult "$2"
    Return
failed:
    Call FailUpdate
FunctionEnd

Function SaveDatabase
    ClearErrors
    StrCpy $1 "$ProfileData\$DatabaseName"
    IfFileExists "$1-journal" failed
    IfFileExists "$1-wal" failed
    IfFileExists "$1-shm" failed
    IfFileExists "$1" 0 done
    System::Call 'kernel32::CopyFileW(w r1, w "$INSTDIR\${PREPARING}\$DatabaseName", i 1) i.r0'
    ${If} $0 == 0
        SetErrors
    ${EndIf}
done:
    Return
failed:
    SetErrors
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
        StrCpy $CandidateProcess $3
        ; Process exit wins if the process exits before or as it confirms readiness.
        System::Call '*(p r3, p $ReadyEvent) p.r1'
        System::Call 'kernel32::WaitForMultipleObjects(i 2, p r1, i 0, i 30000) i.r0'
        System::Free $1
        ${If} $0 == 1
            StrCpy $UpdateResult ""
        ${ElseIf} $0 == 0
            StrCpy $UpdateResult "La nueva versión se cerró antes de abrir el buscador."
            System::Call 'kernel32::CloseHandle(p $CandidateProcess)'
        ${Else}
            StrCpy $UpdateResult "La nueva versión no confirmó el arranque a tiempo."
            Call StopCandidate
        ${EndIf}
    ${EndIf}
    System::Free $2
    System::Call 'kernel32::CloseHandle(p $ReadyEvent)'
FunctionEnd

Function StopCandidate
    System::Call 'kernel32::TerminateProcess(p $CandidateProcess, i 1)'
    System::Call 'kernel32::WaitForSingleObject(p $CandidateProcess, i 5000) i.r0'
    System::Call 'kernel32::CloseHandle(p $CandidateProcess)'
    ${If} $0 != 0
        Call FailUpdate
    ${EndIf}
FunctionEnd

Function RestoreDatabase
    ; A snapshot is never consumed, so the restore can be retried after another interruption.
    StrCpy $1 "$ProfileData\$DatabaseName"
    ClearErrors
    ${If} ${FileExists} "$1-journal"
        Delete "$1-journal"
    ${EndIf}
    ${If} ${FileExists} "$1-wal"
        Delete "$1-wal"
    ${EndIf}
    ${If} ${FileExists} "$1-shm"
        Delete "$1-shm"
    ${EndIf}
    IfErrors done
    ${If} ${FileExists} "$INSTDIR\${PENDING}\$DatabaseName"
        System::Call 'kernel32::CopyFileW(w "$INSTDIR\${PENDING}\$DatabaseName", w "$1-mostral-restaurando", i 0) i.r0'
        ${If} $0 == 0
            Goto failed
        ${EndIf}
        System::Call 'kernel32::MoveFileExW(w "$1-mostral-restaurando", w r1, i 9) i.r0'
        ${If} $0 == 0
            Goto failed
        ${EndIf}
    ${ElseIf} ${FileExists} "$1"
        ; The candidate may have initialized a database that did not exist originally.
        Delete "$1"
    ${EndIf}
done:
    Return
failed:
    SetErrors
FunctionEnd

Function FailUpdate
    Call WriteUpdateLog
    MessageBox MB_OK|MB_ICONSTOP "La actualización no se completó. Revisá $INSTDIR\actualizacion.log." /SD IDOK
    SetErrorLevel 2
    Abort
FunctionEnd

Function WriteUpdateLog
    ClearErrors
    FileOpen $0 "$INSTDIR\actualizacion.log" w
    IfErrors done
    FileWrite $0 "Versión solicitada: ${APP_VERSION}$\r$\n$UpdateResult$\r$\n"
    FileClose $0
done:
FunctionEnd

Section "Uninstall"
    SetShellVarContext current
    ${If} ${FileExists} "$INSTDIR\${PENDING}\."
        MessageBox MB_OK|MB_ICONSTOP "Recuperá la actualización pendiente antes de desinstalar." /SD IDOK
        SetErrorLevel 2
        Abort
    ${EndIf}
    !ifndef PILOT_BUILD
    Delete "$SMPROGRAMS\${PRODUCT}.lnk"
    !endif
    RMDir /r "$INSTDIR\app"
    RMDir /r "$INSTDIR\${PREPARING}"
    RMDir /r "$INSTDIR\${DISCARDED}"
    Delete "$INSTDIR\Uninstall.exe"
    Delete "$INSTDIR\instalacion.lock"
    Delete "$INSTDIR\actualizar.lock"
    RMDir "$INSTDIR"
    !ifndef PILOT_BUILD
        DeleteRegKey HKCU "${PRODUCT_KEY}"
        DeleteRegKey HKCU "${UNINSTALL_BASE}\${PRODUCT}"
    !endif
SectionEnd
