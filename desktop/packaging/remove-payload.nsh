; The input is a managed directory. File and directory removal never recurses.
!macro DefineRemovePayload PREFIX
Function ${PREFIX}CountPayloadChildren
  ClearErrors
  FindFirst $3 $4 "$R4\*"
  IfErrors count_failed
count_entry:
  ${If} $4 != "."
  ${AndIf} $4 != ".."
    IntOp $2 $2 + 1
  ${EndIf}
  FindNext $3 $4
  IfErrors count_complete count_entry
count_complete:
  FindClose $3
  ClearErrors
  Return
count_failed:
  SetErrors
FunctionEnd

Function ${PREFIX}RemovePayload
  Pop $R0
  Pop $5
  System::Call 'kernel32::GetFileAttributesW(w "$R0\.narravant-install") i.r9'
  IntOp $9 $9 & 0x410
  ${If} $9 != 0
    Goto rejected
  ${EndIf}
  ClearErrors
  FileOpen $R1 "$R0\.narravant-install" r
  IfErrors rejected
  StrCpy $R9 0
  StrCpy $1 1
  StrCpy $2 0
  StrCpy $R4 "$R0"
  Call ${PREFIX}CountPayloadChildren
  IfErrors close_rejected
header:
  FileRead $R1 $R2
  ${TrimNewLines} "$R2" $R2
  ${If} $R2 != "NARRAVANT-INSTALL-1"
    Goto close_rejected
  ${EndIf}
read_record:
  ClearErrors
  FileRead $R1 $R2
  IfErrors records_end
  ${TrimNewLines} "$R2" $R2
  StrCpy $R3 $R2 2
  ${If} $R3 != "F|"
  ${AndIf} $R3 != "D|"
    Goto close_rejected
  ${EndIf}
  StrCpy $R2 $R2 "" 2
  StrCpy $R4 "$R0\$R2"
  System::Call 'kernel32::GetFullPathNameW(w "$R4", i 1024, w .r0, p 0) i.r9'
  StrCpy $R5 "$0"
  ${If} $R5 != $R4
  ${OrIf} $9 == 0
  ${OrIf} $9 >= 1024
  ${OrIf} $R2 == ""
  ${OrIf} $R2 == ".narravant-install"
    Goto close_rejected
  ${EndIf}
  System::Call 'kernel32::GetFileAttributesW(w "$R4") i.r9'
  ${If} $9 == -1
    Goto read_record
  ${EndIf}
  IntOp $9 $9 & 0x410
  ${If} $R3 == "F|"
    ${If} $9 != 0
      Goto close_rejected
    ${EndIf}
  ${ElseIf} $9 != 16
    Goto close_rejected
  ${EndIf}
  ${GetParent} "$R4" $R5
parent_loop:
  ${If} $R5 != $R0
    ${If} $R5 == ""
      Goto close_rejected
    ${EndIf}
    System::Call 'kernel32::GetFileAttributesW(w "$R5") i.r9'
    IntOp $9 $9 & 0x410
    ${If} $9 != 16
      Goto close_rejected
    ${EndIf}
    ${GetParent} "$R5" $R5
    Goto parent_loop
  ${EndIf}
  ${If} $R9 == 0
    IntOp $1 $1 + 1
    ${If} $R3 == "D|"
      Call ${PREFIX}CountPayloadChildren
      IfErrors close_rejected
    ${EndIf}
    Goto read_record
  ${EndIf}
  ${If} $R3 == "F|"
    ClearErrors
    Delete "$R4"
    IfErrors close_rejected
  ${Else}
    RMDir "$R4"
  ${EndIf}
  Goto read_record
records_end:
  ${If} $R9 == 0
    ${If} $1 != $2
      Goto close_rejected
    ${EndIf}
    ${If} $5 == "check"
      FileClose $R1
      ClearErrors
      Return
    ${EndIf}
    StrCpy $R9 1
    FileSeek $R1 0 SET
    Goto header
  ${EndIf}
  FileClose $R1
  ClearErrors
  FindFirst $R7 $R8 "$R0\*"
  IfErrors rejected
root_entries:
  ${If} $R8 != "."
  ${AndIf} $R8 != ".."
  ${AndIf} $R8 != ".narravant-install"
    FindClose $R7
    Goto rejected
  ${EndIf}
  FindNext $R7 $R8
  IfErrors root_end root_entries
root_end:
  FindClose $R7
  ClearErrors
  Delete "$R0\.narravant-install"
  IfErrors rejected
  RMDir "$R0"
  Return
close_rejected:
  FileClose $R1
rejected:
  SetErrors
FunctionEnd
!macroend

!insertmacro DefineRemovePayload ""
!insertmacro DefineRemovePayload "un."
