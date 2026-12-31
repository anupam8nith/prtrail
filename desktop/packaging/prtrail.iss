; Windows installer (Inno Setup 6). Installs for the current user, so it needs no administrator.
;   iscc /DAppVersion=0.2.0 desktop\packaging\prtrail.iss
#ifndef AppVersion
  #error Pass /DAppVersion=x.y.z
#endif

[Setup]
AppId={{6B0C4E3A-7F1D-4B7E-9C55-2D1F5A0E8B41}
AppName=prtrail
AppVersion={#AppVersion}
AppPublisher=Anupam Kumar
AppPublisherURL=https://github.com/anupam8nith/prtrail
DefaultDirName={localappdata}\Programs\prtrail
DefaultGroupName=prtrail
DisableProgramGroupPage=yes
DisableDirPage=auto
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
OutputDir=..\out
OutputBaseFilename=prtrail-{#AppVersion}-windows-x64-setup
SetupIconFile=prtrail.ico
UninstallDisplayIcon={app}\prtrail.exe
LicenseFile=..\..\LICENSE
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes

[Tasks]
Name: "desktopicon"; Description: "Put a shortcut on the desktop"; Flags: unchecked

[InstallDelete]
; An update must not leave files of the version before it
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\dist\prtrail\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\prtrail"; Filename: "{app}\prtrail.exe"
Name: "{autodesktop}\prtrail"; Filename: "{app}\prtrail.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\prtrail.exe"; Description: "Open prtrail"; Flags: nowait postinstall skipifsilent
