; Extract a temporary offline wizard under the signed-in user.
#if (Ver < EncodeVer(6, 7, 1)) || (Ver >= EncodeVer(6, 7, 2))
  #error Review the new Inno Setup license and embedded components before changing the compiler.
#endif

[Setup]
AppName=Agent Teamwork
AppVersion={#Version}
OutputDir={#OutDir}
OutputBaseFilename=Agent-Teamwork-windows-x64
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
LicenseFile={#Bundle}\runtime\LICENSE.txt
CreateAppDir=no
Uninstallable=no
Compression=lzma2/fast
SolidCompression=yes
DisableFinishedPage=yes

[Files]
Source: "{#Bundle}\*"; DestDir: "{tmp}\teamwork"; Flags: recursesubdirs createallsubdirs ignoreversion

[Run]
Filename: "{tmp}\teamwork\runtime\pythonw.exe"; Parameters: "-IB -X utf8 scripts\install.py graphical"; WorkingDir: "{tmp}\teamwork"; Flags: waituntilterminated skipifsilent
Filename: "{tmp}\teamwork\runtime\python.exe"; Parameters: "-IB -X utf8 scripts\install.py runtime"; WorkingDir: "{tmp}\teamwork"; Flags: waituntilterminated skipifnotsilent

[Code]
function InitializeSetup(): Boolean;
begin
  Result := FileExists(ExpandConstant('{sys}\vcruntime140.dll')) and
            FileExists(ExpandConstant('{sys}\vcruntime140_1.dll'));
  if not Result then
    SuppressibleMsgBox('Install the Microsoft Visual C++ Redistributable (x64) from Microsoft, then run Setup again.' + #13#10 +
      'https://learn.microsoft.com/cpp/windows/latest-supported-vc-redist', mbError, MB_OK, IDOK);
end;
