!macro DefineShortcutTarget PREFIX
Function ${PREFIX}ShortcutTargetsApp
  Pop $R0
  StrCpy $R1 0
  System::Call 'kernel32::GetFileAttributesW(w r10) i.r12'
  IntOp $R2 $R2 & 0x410
  ${If} $R2 != 0
    Goto done
  ${EndIf}

  System::Call 'ole32::CoInitializeEx(p 0, i 2) i.r12'
  ${If} $R2 < 0
    Goto done
  ${EndIf}
  StrCpy $R3 0
  StrCpy $R4 0
  System::Call "ole32::CoCreateInstance(g '{00021401-0000-0000-C000-000000000046}', p 0, i 1, g '{000214F9-0000-0000-C000-000000000046}', *p .r13) i.r12"
  ${If} $R2 == 0
    System::Call "$R3->0(g '{0000010b-0000-0000-C000-000000000046}', *p .r14) i.r12"
    ${If} $R2 == 0
      System::Call '$R4->5(w r10, i 0) i.r12'
      ${If} $R2 == 0
        ; SLGP_RAWPATH also works after the target has been removed.
        System::Call '$R3->3(w .r15, i ${NSIS_MAX_STRLEN}, p 0, i 4) i.r12'
        ${If} $R2 == 0
        ${AndIf} $R5 == "$INSTDIR\app\NARRAVANT.exe"
          StrCpy $R1 1
        ${EndIf}
      ${EndIf}
      System::Call '$R4->2()'
    ${EndIf}
    System::Call '$R3->2()'
  ${EndIf}
  System::Call 'ole32::CoUninitialize()'
done:
  Push $R1
FunctionEnd
!macroend

!macro DeleteOwnedShortcut LINK PREFIX
  Push "${LINK}"
  Call ${PREFIX}ShortcutTargetsApp
  Pop $0
  ${If} $0 == 1
    Delete "${LINK}"
  ${EndIf}
!macroend

!macro SetShortcut LINK SELECTED
  ${If} ${SELECTED} == ${BST_CHECKED}
    System::Call 'kernel32::GetFileAttributesW(w "${LINK}") i.r9'
    ${If} $9 == -1
      CreateShortcut "${LINK}" "$INSTDIR\app\NARRAVANT.exe" "" "$INSTDIR\app\resources\app\setup\icon.ico"
    ${EndIf}
  ${Else}
    !insertmacro DeleteOwnedShortcut "${LINK}" ""
  ${EndIf}
!macroend

!insertmacro DefineShortcutTarget ""
!insertmacro DefineShortcutTarget "un."
