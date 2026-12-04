Unicode true
RequestExecutionLevel user
SetCompressor /SOLID lzma
SetCompressorDictSize 32
SetOverwrite on
!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "FileFunc.nsh"
!include "TextFunc.nsh"
!include "nsDialogs.nsh"
!include "remove-payload.nsh"
!include "shortcuts.nsh"

!ifdef CERTIFICATE_THUMBPRINT
  !uninstfinalize 'call "$%NARRAVANT_SIGNTOOL%" sign /sha1 ${CERTIFICATE_THUMBPRINT} /fd SHA256 /tr "${TIMESTAMP_URL}" /td SHA256 "%1"' = 0
  !uninstfinalize 'call "$%NARRAVANT_SIGNTOOL%" verify /pa /tw "%1"' = 0
!endif

!ifndef INSTALL_NAME
  !define INSTALL_NAME "NARRAVANT"
!endif
!ifndef APP_ID
  !define APP_ID "io.narravant.desktop"
!endif
!ifndef PROFILE_NAME
  !define PROFILE_NAME "narravant"
!endif
!define MUI_ICON "${APP_ICON}"
!define MUI_UNICON "${APP_ICON}"
!define ARP "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APP_ID}"
Name "${INSTALL_NAME}"
InstallDir "$LOCALAPPDATA\Programs\${INSTALL_NAME}"
OutFile "${SETUP_EXE}"
VIProductVersion "${APP_VERSION}.0"
VIAddVersionKey /LANG=1033 "ProductName" "NARRAVANT"
VIAddVersionKey /LANG=1033 "FileDescription" "NARRAVANT Setup"
VIAddVersionKey /LANG=1033 "FileVersion" "${APP_VERSION}"
VIAddVersionKey /LANG=1033 "ProductVersion" "${APP_VERSION}"
VIAddVersionKey /LANG=1033 "Comments" "${APP_ID}"
VIAddVersionKey /LANG=1033 "LegalCopyright" "${COPYRIGHT_NOTICE}"
VIAddVersionKey /LANG=1033 "CompanyName" "${PUBLISHER}"
VIAddVersionKey /LANG=1033 "OriginalFilename" "NARRAVANT-win-x64-setup.exe"

!insertmacro MUI_PAGE_WELCOME
Page custom ShowInstallOptions SaveInstallOptions
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN "$INSTDIR\app\NARRAVANT.exe"
!define MUI_FINISHPAGE_RUN_TEXT "$(LaunchNarravant)"
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"
!insertmacro MUI_LANGUAGE "Japanese"

LangString Problem ${LANG_ENGLISH} "Close NARRAVANT and retry. Verify the installation folder and available space."
LangString Problem ${LANG_JAPANESE} "NARRAVANT を終了してから再試行してください。インストール先と空き容量も確認してください。"
LangString RemoveData ${LANG_ENGLISH} "Also move saved works, settings, and the locally stored key to the Recycle Bin?$\r$\n$APPDATA\${PROFILE_NAME}"
LangString RemoveData ${LANG_JAPANESE} "作品、設定、端末に保存したキーもごみ箱に移しますか？$\r$\n$APPDATA\${PROFILE_NAME}"
LangString KeepData ${LANG_ENGLISH} "The saved data could not be moved. Its location is $APPDATA\${PROFILE_NAME}."
LangString KeepData ${LANG_JAPANESE} "保存データを移動できませんでした。保存先は $APPDATA\${PROFILE_NAME} です。"
LangString InstallLocationTitle ${LANG_ENGLISH} "Installation location and shortcuts"
LangString InstallLocationTitle ${LANG_JAPANESE} "インストール先とショートカット"
LangString InstallScope ${LANG_ENGLISH} "Install for the current Windows user in this folder."
LangString InstallScope ${LANG_JAPANESE} "現在の Windows ユーザー用に、次のフォルダーへインストールします。"
LangString InstallAgain ${LANG_ENGLISH} "Replace the installed app. Saved works, settings, and the API key are kept."
LangString InstallAgain ${LANG_JAPANESE} "インストール済みのアプリを上書きします。作品・設定・API キーは保持されます。"
LangString StartMenuOption ${LANG_ENGLISH} "Create a Start menu shortcut"
LangString StartMenuOption ${LANG_JAPANESE} "スタートメニューにショートカットを作成する"
LangString DesktopOption ${LANG_ENGLISH} "Create a desktop shortcut"
LangString DesktopOption ${LANG_JAPANESE} "デスクトップにショートカットを作成する"
LangString LaunchNarravant ${LANG_ENGLISH} "Launch NARRAVANT"
LangString LaunchNarravant ${LANG_JAPANESE} "NARRAVANT を起動する"

Var StartMenuChoice
Var DesktopChoice
Var StartMenuControl
Var DesktopControl

Function .onInit
  SetShellVarContext current
  SetRegView 64
  ClearErrors
  ReadRegDWORD $StartMenuChoice HKCU "${ARP}" "StartMenuShortcut"
  ${If} ${Errors}
    StrCpy $StartMenuChoice ${BST_CHECKED}
  ${EndIf}
  ClearErrors
  ReadRegDWORD $DesktopChoice HKCU "${ARP}" "DesktopShortcut"
  ${If} ${Errors}
    StrCpy $DesktopChoice ${BST_UNCHECKED}
  ${EndIf}
FunctionEnd

Function ShowInstallOptions
  !insertmacro MUI_HEADER_TEXT "$(InstallLocationTitle)" "$(InstallScope)"
  nsDialogs::Create 1018
  Pop $0
  ${If} $0 == error
    Abort
  ${EndIf}
  ${NSD_CreateText} 0 5u 100% 14u "$INSTDIR"
  Pop $0
  ${NSD_Edit_SetReadOnly} $0 1
  ${If} ${FileExists} "$INSTDIR\app\.narravant-install"
    ${NSD_CreateLabel} 0 26u 100% 23u "$(InstallAgain)"
    Pop $0
  ${EndIf}
  ${NSD_CreateCheckBox} 0 60u 100% 12u "$(StartMenuOption)"
  Pop $StartMenuControl
  ${NSD_SetState} $StartMenuControl $StartMenuChoice
  ${NSD_CreateCheckBox} 0 80u 100% 12u "$(DesktopOption)"
  Pop $DesktopControl
  ${NSD_SetState} $DesktopControl $DesktopChoice
  nsDialogs::Show
FunctionEnd

Function SaveInstallOptions
  ${NSD_GetState} $StartMenuControl $StartMenuChoice
  ${NSD_GetState} $DesktopControl $DesktopChoice
FunctionEnd

!macro ValidateDirectory DIR
  System::Call 'kernel32::GetFileAttributesW(w "${DIR}") i.r9'
  ${If} $9 != -1
    IntOp $9 $9 & 0x410
    ${If} $9 != 16
      Goto invalid
    ${EndIf}
  ${EndIf}
!macroend

!macro CheckScope
  SetShellVarContext current
  SetRegView 64
  System::Alloc 64
  Pop $6
  System::Call 'kernel32::GetNativeSystemInfo(p r6)'
  System::Call '*$6(&i2 .r9)'
  System::Free $6
  ${If} $9 != 9
    Goto invalid
  ${EndIf}
  ${If} $INSTDIR != "$LOCALAPPDATA\Programs\${INSTALL_NAME}"
    Goto invalid
  ${EndIf}
  System::Call 'kernel32::CreateMutexW(p 0, i 0, w "Local\${APP_ID}.installer") p.r7 ?e'
  Pop $9
  ${If} $7 == 0
  ${OrIf} $9 == 183
    Goto invalid
  ${EndIf}
  !insertmacro ValidateDirectory "$LOCALAPPDATA\Programs"
  !insertmacro ValidateDirectory "$INSTDIR"
  !insertmacro ValidateDirectory "$INSTDIR\app"
  !insertmacro ValidateDirectory "$INSTDIR\app.next"
  !insertmacro ValidateDirectory "$INSTDIR\app.previous"
!macroend

!macro DeleteManaged DIR PREFIX
  ${If} ${FileExists} "${DIR}\."
    ${If} ${FileExists} "${DIR}\.narravant-install"
      Push "remove"
      Push "${DIR}"
      Call ${PREFIX}RemovePayload
      IfErrors invalid
    ${Else}
      RMDir "${DIR}"
    ${EndIf}
    ${If} ${FileExists} "${DIR}\."
      Goto invalid
    ${EndIf}
  ${EndIf}
!macroend

!macro RequireClosed
  ${If} ${FileExists} "$INSTDIR\app\NARRAVANT.exe"
    ; A scanner may read the file while the app is closed. A running image still denies write access.
    System::Call 'kernel32::CreateFileW(w "$INSTDIR\app\NARRAVANT.exe", i 0x40000000, i 7, p 0, i 3, i 0, p 0) p.r8'
    ${If} $8 P= -1
      Goto invalid
    ${EndIf}
    System::Call 'kernel32::CloseHandle(p r8)'
  ${EndIf}
!macroend

!macro Fail
  SetErrorLevel 2
  IfSilent finished
  MessageBox MB_OK|MB_ICONSTOP "$(Problem)"
finished:
  Quit
!macroend

Section
  !insertmacro CheckScope
  ${If} ${FileExists} "$INSTDIR\app\."
  ${AndIfNot} ${FileExists} "$INSTDIR\app\.narravant-install"
    Goto invalid
  ${EndIf}
  !insertmacro RequireClosed
  ${IfNot} ${FileExists} "$INSTDIR\app\."
  ${AndIf} ${FileExists} "$INSTDIR\app.previous\.narravant-install"
    ClearErrors
    Rename "$INSTDIR\app.previous" "$INSTDIR\app"
    IfErrors invalid
  ${EndIf}
  ${If} ${FileExists} "$INSTDIR\app\."
    Push "check"
    Push "$INSTDIR\app"
    Call RemovePayload
    IfErrors invalid
  ${EndIf}
  !insertmacro DeleteManaged "$INSTDIR\app.next" ""
  !insertmacro DeleteManaged "$INSTDIR\app.previous" ""

  ClearErrors
  SetOutPath "$INSTDIR\app.next"
  IfErrors invalid
  File /oname=.narravant-install "${FILE_LIST}"
  File /r "${PAYLOAD_FILES}"
  IfErrors invalid
  SetOutPath "$INSTDIR"
  IfErrors invalid
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  IfErrors invalid
  ${If} ${FileExists} "$INSTDIR\app\."
    Rename "$INSTDIR\app" "$INSTDIR\app.previous"
    IfErrors invalid
  ${EndIf}
  Rename "$INSTDIR\app.next" "$INSTDIR\app"
  ${If} ${Errors}
    Rename "$INSTDIR\app.previous" "$INSTDIR\app"
    Goto invalid
  ${EndIf}
  WriteRegStr HKCU "${ARP}" "DisplayName" "${INSTALL_NAME}"
  WriteRegStr HKCU "${ARP}" "DisplayVersion" "${APP_VERSION}"
  WriteRegStr HKCU "${ARP}" "Publisher" "${PUBLISHER}"
  WriteRegStr HKCU "${ARP}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${ARP}" "DisplayIcon" "$INSTDIR\app\resources\app\setup\icon.ico"
  WriteRegStr HKCU "${ARP}" "UninstallString" '$\"$INSTDIR\Uninstall.exe$\"'
  WriteRegDWORD HKCU "${ARP}" "NoModify" 1
  WriteRegDWORD HKCU "${ARP}" "NoRepair" 1
  WriteRegDWORD HKCU "${ARP}" "StartMenuShortcut" $StartMenuChoice
  WriteRegDWORD HKCU "${ARP}" "DesktopShortcut" $DesktopChoice
  SetOutPath "$INSTDIR\app"
  !insertmacro SetShortcut "$SMPROGRAMS\${INSTALL_NAME}.lnk" $StartMenuChoice
  !insertmacro SetShortcut "$DESKTOP\${INSTALL_NAME}.lnk" $DesktopChoice
  SetOutPath "$INSTDIR"
  !insertmacro DeleteManaged "$INSTDIR\app.previous" ""
  Goto done
invalid:
  !insertmacro Fail
done:
SectionEnd

Section "Uninstall"
  !insertmacro CheckScope
  !insertmacro RequireClosed
  SetOutPath "$TEMP"
  !insertmacro DeleteManaged "$INSTDIR\app.next" "un."
  !insertmacro DeleteManaged "$INSTDIR\app.previous" "un."
  !insertmacro DeleteManaged "$INSTDIR\app" "un."
  !insertmacro DeleteOwnedShortcut "$SMPROGRAMS\${INSTALL_NAME}.lnk" "un."
  !insertmacro DeleteOwnedShortcut "$DESKTOP\${INSTALL_NAME}.lnk" "un."
  DeleteRegKey HKCU "${ARP}"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
  IfSilent done
  Call un.RemoveSavedData
  Goto done
invalid:
  !insertmacro Fail
done:
SectionEnd

Function un.RemoveSavedData
  StrCmp $APPDATA "" done
  StrCpy $R0 "$APPDATA\${PROFILE_NAME}"
  System::Call 'kernel32::GetFileAttributesW(w r10) i.r11'
  IntCmp $R1 -1 done
  IntOp $R1 $R1 & 0x410
  IntCmp $R1 16 confirmed failed failed
confirmed:
  MessageBox MB_YESNO|MB_ICONQUESTION|MB_DEFBUTTON2 "$(RemoveData)" IDYES recycle
  Goto done
recycle:
  System::Call 'kernel32::GetFileAttributesW(w r10) i.r11'
  IntOp $R1 $R1 & 0x410
  IntCmp $R1 16 +2
  Goto failed
  ; A running sidecar keeps this file open. Do not move a workspace it is using.
  IfFileExists "$R0\workspace\writer.lock" 0 startRecycle
  System::Call 'kernel32::CreateFileW(w "$R0\workspace\writer.lock", i 0x80000000, i 0, p 0, i 3, i 0x200000, p 0) p.r14'
  StrCmp $R4 -1 failed
  System::Call 'kernel32::CloseHandle(p r14)'
startRecycle:
  System::Call 'ole32::CoInitializeEx(p 0, i 2) i.r11'
  IntCmp $R1 0 createOperation failed createOperation
createOperation:
  StrCpy $R2 0
  StrCpy $R3 0
  StrCpy $R5 0
  System::Call "ole32::CoCreateInstance(g '{3AD05575-8857-4850-9277-11B85BDB8E09}', p 0, i 1, g '{947AAB5F-0A5C-4C13-B4D6-4BF7836FC9F8}', *p .r13) i.r11"
  StrCmp $R1 0 +2
  Goto freeOperation
  System::Call "shell32::SHCreateItemFromParsingName(w r10, p 0, g '{43826D1E-E718-42EE-BC55-A1E261C37BFE}', *p .r12) i.r11"
  StrCmp $R1 0 +2
  Goto freeOperation
  ; FOFX_RECYCLEONDELETE requests recycling without a permanent-delete fallback.
  System::Call '$R3->5(i 0x00080410) i.r11'
  StrCmp $R1 0 +2
  Goto freeOperation
  System::Call '$R3->18(p r12, p 0) i.r11'
  StrCmp $R1 0 +2
  Goto freeOperation
  System::Call '$R3->21() i.r11'
  StrCmp $R1 0 +2
  Goto freeOperation
  System::Call '$R3->22(*i .r14) i.r11'
  StrCmp $R1 0 +2
  Goto freeOperation
  StrCmp $R4 0 0 freeOperation
  IfFileExists "$R0\." freeOperation
  StrCpy $R5 1
freeOperation:
  StrCmp $R2 0 +2
  System::Call '$R2->2()'
  StrCmp $R3 0 +2
  System::Call '$R3->2()'
  System::Call 'ole32::CoUninitialize()'
  StrCmp $R5 1 done
failed:
  MessageBox MB_OK|MB_ICONEXCLAMATION "$(KeepData)"
done:
FunctionEnd
