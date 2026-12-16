[Setup]
SetupIconFile=app\static\icon.ico
UninstallDisplayIcon={app}\GazelCRM.exe
AppName=ГазельСервисСпб CRM
AppVersion=1.5.9
DefaultDirName={localappdata}\Programs\GazelCRM
DefaultGroupName=ГазельСервисСпб CRM
OutputDir=installer
OutputBaseFilename=GazelCRM_Setup
Compression=lzma
SolidCompression=yes
PrivilegesRequired=lowest

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
Name: "desktopicon"; Description: "Создать ярлык на рабочем столе"; GroupDescription: "Дополнительные значки:"

[Files]
Source: "dist\GazelCRM\*"; DestDir: "{app}"; Excludes: "gazel.db,sync_config.json,integrations_config.json"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\ГазельСервисСпб CRM"; Filename: "{app}\GazelCRM.exe"
Name: "{autodesktop}\ГазельСервисСпб CRM"; Filename: "{app}\GazelCRM.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\GazelCRM.exe"; Description: "Запустить ГазельСервисСпб CRM"; Flags: nowait postinstall skipifsilent