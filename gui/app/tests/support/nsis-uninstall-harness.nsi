; Runs the uninstall hooks of nsis-hooks.nsh on a test folder, for nsis-uninstall.test.mjs, which passes the
; defines. It stands for Tauri's installer.nsi, with the parts of its uninstall section that the hooks work
; with: deleting the package's files by name, then its folders, then the uninstall entry.
;
; Every registry key it uses is in the private hive file ${HIVE}, mapped over HKCU and HKLM in this process
; only, so it never touches the computer's registry. It stops before anything else if that mapping fails.

Unicode true
Name "${PRODUCTNAME}"
OutFile "${OUTFILE}"
RequestExecutionLevel user
SilentInstall silent
; The uninstaller is silent only with /S; without it, it asks about the user's workspace.
UninstPage instfiles

!include "LogicLib.nsh"
!include "${HOOKS}"

!define MAINBINARYNAME "wgsextract-gui"
!define UNINSTKEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\${PRODUCTNAME}"
!define MANUKEY "Software\wgsextract-gui"
!define MANUPRODUCTKEY "${MANUKEY}\${PRODUCTNAME}"
!define OTHERPRODUCTKEY "Software\guiforcli\Another Product"

Var UpdateMode
Var DeleteAppDataCheckboxState

!macro CheckIfAppIsRunning executablePath productName
!macroend

!macro MapHive root name
  System::Call 'advapi32::RegCreateKeyExW(p r1, w "${name}", i 0, p 0, i 0, i 0xF003F, p 0, *p .r2, p 0) i .r0'
  ${If} $0 != 0
    SetErrorLevel 71
    Quit
  ${EndIf}
  System::Call 'advapi32::RegOverridePredefKey(p ${root}, p r2) i .r0'
  ${If} $0 != 0
    SetErrorLevel 72
    Quit
  ${EndIf}
!macroend

!macro ReportKey name key value
  ReadRegStr $1 SHCTX "${key}" "${value}"
  ${If} $1 == ""
    WriteINIStr "${REPORT}" "keys" "${name}" "gone"
  ${Else}
    WriteINIStr "${REPORT}" "keys" "${name}" "kept"
  ${EndIf}
!macroend

Section
  WriteUninstaller "${UNINSTALLER}"
SectionEnd

Function un.onInit
  StrCpy $UpdateMode ${UPDATEMODE}
  System::Call 'advapi32::RegLoadAppKeyW(w "${HIVE}", *p .r1, i 0xF003F, i 0, i 0) i .r0'
  ${If} $0 != 0
    SetErrorLevel 70
    Quit
  ${EndIf}
  !insertmacro MapHive 0x80000001 "HKCU"
  !insertmacro MapHive 0x80000002 "HKLM"
FunctionEnd

Section Uninstall
  SetAutoClose true
  WriteRegStr SHCTX "${UNINSTKEY}" "UninstallString" "$INSTDIR\uninstall.exe"
  WriteRegStr SHCTX "${MANUPRODUCTKEY}" "" "${RECORDEDFOLDER}"
  WriteRegStr SHCTX "${OTHERPRODUCTKEY}" "" "D:\elsewhere"

  !insertmacro NSIS_HOOK_PREUNINSTALL
  !include "${PACKAGEDFILES}"
  DeleteRegKey SHCTX "${UNINSTKEY}"
  !insertmacro NSIS_HOOK_POSTUNINSTALL

  !insertmacro ReportKey "uninstallEntry" "${UNINSTKEY}" "UninstallString"
  !insertmacro ReportKey "installFolder" "${MANUPRODUCTKEY}" ""
  !insertmacro ReportKey "otherProduct" "${OTHERPRODUCTKEY}" ""
SectionEnd
