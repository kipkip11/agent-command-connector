#ifndef AppVersion
  #define AppVersion "2.5.0"
#endif
#ifndef BuildDir
  #define BuildDir "..\build\windows\x64\runner\Release"
#endif
#ifndef PayloadDir
  #define PayloadDir "..\runtime_payload"
#endif
#ifndef OutputDir
  #define OutputDir "..\dist"
#endif

[Setup]
AppId={{8D6B5F88-39B4-4F92-8B1A-9D8C7A652500}
AppName=Agent Command Connector
AppVersion={#AppVersion}
AppPublisher=Hoang Quoc
AppPublisherURL=https://update.hoangquoc.click
DefaultDirName={localappdata}\Programs\Agent Command Connector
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
RestartApplications=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "{#BuildDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#PayloadDir}\*"; DestDir: "{app}\runtime_payload"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Agent Command Connector"; Filename: "{app}\agent_command_connector.exe"
Name: "{group}\Uninstall Agent Command Connector"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Agent Command Connector"; Filename: "{app}\agent_command_connector.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\agent_command_connector.exe"; Description: "Mo phan mem Agent Command Connector (dang nhap & bat 3 Agent chay ngam)"; Flags: nowait postinstall skipifsilent
Filename: "{app}\agent_command_connector.exe"; Flags: nowait skipifnotsilent
