#ifndef AppVersion
  #define AppVersion "2.4.0"
#endif
#ifndef SourceDir
  #define SourceDir "..\..\dist\connector_win_stage"
#endif
#ifndef OutputDir
  #define OutputDir "..\..\dist"
#endif

[Setup]
AppId={{8D6B5F88-39B4-4F92-8B1A-9D8C7A652401}
AppName=Agent Command Connector
AppVersion={#AppVersion}
AppPublisher=Hoang Quoc
AppPublisherURL=https://update.hoangquoc.click
DefaultDirName={localappdata}\AgentCommandConnector
DefaultGroupName=Agent Command Connector
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDir}
OutputBaseFilename=AgentCommand-Connector-Setup
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Files]
Source: "{#SourceDir}\gateway\*"; DestDir: "{app}\gateway"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#SourceDir}\scripts\*"; DestDir: "{app}\scripts"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#SourceDir}\VERSION"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\hub.defaults.env"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\Ket noi & Dang nhap AI Agent"; Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\scripts\install_windows.ps1"""; WorkingDir: "{app}"
Name: "{group}\Go cai dat Agent Command Connector"; Filename: "{uninstallexe}"

[Run]
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\scripts\install_windows.ps1"""; WorkingDir: "{app}"; Description: "Khoi chay thiet lap & dang nhap tai khoan AI Agent (chay nen + tu dong cap nhat)"; Flags: postinstall skipifsilent waituntilterminated
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\scripts\install_windows.ps1"" -OpenBrowser $false"; WorkingDir: "{app}"; Flags: runhidden skipifnotsilent waituntilterminated
