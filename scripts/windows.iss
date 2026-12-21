; Extract a temporary offline wizard under the signed-in user.
[Setup]
AppName=Agent Teamwork
AppVersion={#Version}
OutputDir={#OutDir}
OutputBaseFilename=Agent-Teamwork-windows-x64
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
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
