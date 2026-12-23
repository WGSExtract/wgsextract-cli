!include "LogicLib.nsh"

; One UnlinkFolder for each folder of the package, written by scripts/package-files.mjs for each build.
!define PACKAGEFOLDERS "${__FILEDIR__}\resources\package-folders.nsh"

; Tauri deletes the package's files by path, so in a package folder that someone replaced with a link or junction
; it would delete files elsewhere that have the same names. Remove such a link, never what it points to, or stop
; the uninstall before anything is deleted through it.
!macro UnlinkFolder folder
  System::Call 'kernel32::GetFileAttributesW(w "$INSTDIR\${folder}") i .r0'
  ; FILE_ATTRIBUTE_DIRECTORY and FILE_ATTRIBUTE_REPARSE_POINT; a missing path has every bit set.
  IntOp $1 $0 & 0x410
  ${If} $0 <> -1
  ${AndIf} $1 = 0x410
    DetailPrint "Removing the link $INSTDIR\${folder}, not what it points to..."
    RmDir "$INSTDIR\${folder}"
    System::Call 'kernel32::GetFileAttributesW(w "$INSTDIR\${folder}") i .r0'
    ${If} $0 <> -1
      DetailPrint "$INSTDIR\${folder} is a link that could not be removed."
      MessageBox MB_ICONSTOP|MB_OK "$INSTDIR\${folder} is a link to another folder and could not be removed. The uninstall stopped so that no files there are deleted. Remove the link, then uninstall again." /SD IDOK
      SetErrorLevel 2
      Abort
    ${EndIf}
  ${EndIf}
!macroend

!macro NSIS_HOOK_PREINSTALL
  ; Releases up to 0.8.6 named the app's executable gui-for-cli-webui-tauri.exe. Tauri deletes that file
  ; and retargets the shortcuts when installing over one, but only checks whether the new executable runs,
  ; so close the old one first or it stays behind, locked, next to the new one.
  !insertmacro CheckIfAppIsRunning "$INSTDIR\gui-for-cli-webui-tauri.exe" "${PRODUCTNAME}"

  ; Releases up to 0.8.6 had another identifier, so their install folder is recorded under another
  ; manufacturer key, which this installer doesn't read. Installed in another folder than this one, the old
  ; app would stay there: remove it as an update does (its setup's tools and the user's data stay; the
  ; app moves them itself), then its key.
  ReadRegStr $R9 SHCTX "Software\guiforcli\${PRODUCTNAME}" ""
  ${If} $R9 != ""
  ${AndIf} $R9 != $INSTDIR
  ${AndIf} ${FileExists} "$R9\uninstall.exe"
    !insertmacro CheckIfAppIsRunning "$R9\gui-for-cli-webui-tauri.exe" "${PRODUCTNAME}"
    DetailPrint "Removing the earlier version in $R9..."
    ExecWait '"$R9\uninstall.exe" /S /UPDATE _?=$R9'
    Delete "$R9\uninstall.exe"
    RmDir "$R9"
  ${EndIf}
  DeleteRegKey SHCTX "Software\guiforcli\${PRODUCTNAME}"
  DeleteRegKey /ifempty SHCTX "Software\guiforcli"
  DeleteRegKey HKCU "Software\guiforcli\${PRODUCTNAME}"
  DeleteRegKey /ifempty HKCU "Software\guiforcli"

  ; Installed for every user (Program Files) over a copy installed for this user only, as releases up to
  ; 0.14 always were: remove that copy as an update does, so one copy stays. Its setup's tools and the
  ; user's data stay where they are and the app keeps using them. Its shortcuts go too, which an
  ; update's uninstall leaves.
  ${If} $MultiUser.InstallMode == "AllUsers"
    ReadRegStr $R8 HKCU "${MANUPRODUCTKEY}" ""
    ${If} $R8 != ""
    ${AndIf} $R8 != $INSTDIR
    ${AndIf} ${FileExists} "$R8\uninstall.exe"
      !insertmacro CheckIfAppIsRunning "$R8\${MAINBINARYNAME}.exe" "${PRODUCTNAME}"
      DetailPrint "Removing the copy installed for this user only in $R8..."
      ExecWait '"$R8\uninstall.exe" /S /UPDATE _?=$R8'
      Delete "$R8\uninstall.exe"
      RmDir "$R8"
      DeleteRegKey HKCU "${UNINSTKEY}"
      DeleteRegKey HKCU "${MANUPRODUCTKEY}"
      DeleteRegKey /ifempty HKCU "${MANUKEY}"
      SetShellVarContext current
      Delete "$SMPROGRAMS\${PRODUCTNAME}.lnk"
      Delete "$DESKTOP\${PRODUCTNAME}.lnk"
      SetShellVarContext all
    ${EndIf}
  ${EndIf}
!macroend

!macro NSIS_HOOK_POSTINSTALL
  ; Installed for every user: offer Windows long paths, which let the tools that support them use paths
  ; longer than 260 characters. A setting for the whole computer, so the administrator is asked; a silent
  ; install or an update leaves it as it is.
  ${If} $UpdateMode <> 1
  ${AndIf} $MultiUser.InstallMode == "AllUsers"
    ClearErrors
    ReadRegDWORD $R7 HKLM "SYSTEM\CurrentControlSet\Control\FileSystem" "LongPathsEnabled"
    ${If} ${Errors}
    ${OrIf} $R7 <> 1
      ${If} ${Cmd} `MessageBox MB_ICONQUESTION|MB_YESNO "Turn on Windows long paths?$\r$\n$\r$\nWGS Extract's tools can then use file paths longer than 260 characters. This changes a setting for the whole computer (LongPathsEnabled)." /SD IDNO IDYES`
        WriteRegDWORD HKLM "SYSTEM\CurrentControlSet\Control\FileSystem" "LongPathsEnabled" 1
        DetailPrint "Turned on Windows long paths."
      ${EndIf}
    ${EndIf}
  ${EndIf}
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  ; Not while the app runs (Tauri checks this again right after the hook).
  !insertmacro CheckIfAppIsRunning "$INSTDIR\${MAINBINARYNAME}.exe" "${PRODUCTNAME}"
  ${If} $UpdateMode <> 1
    ; Remove what the app's setup installed (for WGSExtract: its CLI runtime, and the Pixi and MSYS2 it
    ; installed), with the bundle's own uninstall steps, as the app's uninstall runs them, and its hidden
    ; bundle workspace. The users workspace, with the user's settings, libraries and outputs, goes only if
    ; the user says so; a silent uninstall keeps it.
    nsExec::ExecToStack '"$INSTDIR\wgsextractd.exe" uninstall-bundle --print-workspace "$INSTDIR\examples\EmbeddedBundle"'
    Pop $0
    Pop $1
    StrCpy $2 ""
    ${If} $0 == 0
    ${AndIf} $1 != ""
      ${If} ${Cmd} `MessageBox MB_ICONQUESTION|MB_YESNO|MB_DEFBUTTON2 "Also delete ${PRODUCTNAME}'s users workspace?$\r$\n$\r$\n$1$\r$\nThis deletes the settings file, outputs and libraries kept there (My Genomes, Reference Data, Reference Genomes), including any shared with other users. Choose No to keep them." /SD IDNO IDYES`
        StrCpy $2 "--remove-workspace"
      ${EndIf}
    ${EndIf}
    StrCpy $3 ""
    ${If} $DeleteAppDataCheckboxState = 1
      ; The app's data folder (%LOCALAPPDATA%\WGSExtract-gui: its settings, and any workspace the user keeps
      ; there). After this hook Tauri deletes the webview's and the logs' folders, named for the identifier.
      StrCpy $3 "--remove-app-data"
    ${EndIf}
    DetailPrint "Removing what the app's setup installed..."
    nsExec::ExecToLog '"$INSTDIR\wgsextractd.exe" uninstall-bundle $2 $3 "$INSTDIR\examples\EmbeddedBundle"'
    Pop $0
    ${If} $0 != 0
      DetailPrint "Removing what the app's setup installed failed ($0)."
      MessageBox MB_ICONEXCLAMATION|MB_OK "Some of what ${PRODUCTNAME}'s setup installed could not be removed. Click Show details for what failed." /SD IDOK
      SetErrorLevel 2
    ${EndIf}
  ${EndIf}

  !include "${PACKAGEFOLDERS}"

  ; Tauri deletes this version's files by name. An install over an earlier version leaves that one's files whose
  ; names this package no longer has, such as the UI's scripts, whose names change with their contents. Delete
  ; those too, but only files with a path and contents that a package's list has: the user can keep anything in
  ; the install folder, even their workspace. A folder goes only when it is empty.
  nsExec::ExecToLog '"$INSTDIR\wgsextractd.exe" remove-package-files "$INSTDIR\."'
  Pop $0
  ${If} $0 != 0
    DetailPrint "Removing earlier versions' files failed ($0)."
    SetErrorLevel 2
  ${EndIf}
!macroend

!macro NSIS_HOOK_POSTUNINSTALL
  ${If} $UpdateMode <> 1
    ; The record of this install's folder, which Tauri keeps unless the user deletes the app's data too. A copy
    ; installed in another folder has its own. An earlier product under another name (WGSExtract Windows
    ; WebUI) is another app, with its own uninstaller, and stays as it is.
    ReadRegStr $0 SHCTX "${MANUPRODUCTKEY}" ""
    ${If} $0 == $INSTDIR
      DeleteRegKey SHCTX "${MANUPRODUCTKEY}"
      DeleteRegKey /ifempty SHCTX "${MANUKEY}"
    ${EndIf}

    SetShellVarContext current

    Delete /REBOOTOK "$INSTDIR\uninstall.exe"
    RmDir /REBOOTOK "$INSTDIR"
    RmDir /REBOOTOK "$LOCALAPPDATA\${PRODUCTNAME}"
    RmDir /REBOOTOK "$LOCALAPPDATA\Programs\${PRODUCTNAME}"
  ${EndIf}
!macroend
