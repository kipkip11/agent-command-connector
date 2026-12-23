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
AppName=HQ Node Link
AppVersion={#AppVersion}
AppPublisher=Hoang Quoc
AppPublisherURL=https://update.hoangquoc.click
SetupIconFile=..\windows\runner\resources\app_icon.ico
UninstallDisplayIcon={app}\agent_command_connector.exe
DefaultDirName={localappdata}\Programs\HQ Node Link
DefaultGroupName=HQ Node Link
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

[InstallDelete]
Type: files; Name: "{autodesktop}\Agent Command Connector.lnk"
Type: files; Name: "{userdesktop}\Agent Command Connector.lnk"
Type: filesandordirs; Name: "{userprograms}\Agent Command Connector"
Type: filesandordirs; Name: "{commonprograms}\Agent Command Connector"

[Icons]
Name: "{group}\HQ Node Link"; Filename: "{app}\agent_command_connector.exe"
Name: "{group}\Uninstall HQ Node Link"; Filename: "{uninstallexe}"
Name: "{autodesktop}\HQ Node Link"; Filename: "{app}\agent_command_connector.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\agent_command_connector.exe"; Description: "Mo HQ Node Link (ket noi tai khoan & bat 3 Agent chay ngam)"; Flags: nowait postinstall skipifsilent
Filename: "{app}\agent_command_connector.exe"; Flags: nowait skipifnotsilent

[Code]
function InitializeSetup(): Boolean;
var
  ResultCode: Integer;
begin
  Result := True;
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM agent_command_connector.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Sleep(400);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
begin
  Result := '';
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM agent_command_connector.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Sleep(400);
end;
