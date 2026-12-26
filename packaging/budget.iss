; Installateur Windows de Budget (Inno Setup 6).
; Installation par utilisateur, sans droits d'administrateur. Les données
; (%USERPROFILE%\Budget) ne sont jamais touchées par l'installation, la mise à
; jour ou la désinstallation.
#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{6B0E2F4C-3D1A-4C8E-9B57-2A7E1D5C9F30}
AppName=Budget
AppVersion={#AppVersion}
AppPublisher=Budget
DefaultDirName={localappdata}\Programs\Budget
DefaultGroupName=Budget
DisableProgramGroupPage=yes
DisableDirPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=Budget-{#AppVersion}-installation
SetupIconFile=budget.ico
UninstallDisplayIcon={app}\Budget.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
ShowLanguageDialog=no

[Languages]
Name: "fr"; MessagesFile: "compiler:Languages\French.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[InstallDelete]
; Une mise à jour remplace complètement le programme (pas les données).
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\dist\Budget\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Budget"; Filename: "{app}\Budget.exe"
Name: "{autodesktop}\Budget"; Filename: "{app}\Budget.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\Budget.exe"; Description: "{cm:LaunchProgram,Budget}"; Flags: nowait postinstall skipifsilent
