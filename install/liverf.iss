; Inno Setup script for LiveRF. Per-user install, no admin rights needed.
; iscc /DMyVersion=1.2.3 install\liverf.iss   (run from the repository root after PyInstaller)
#ifndef MyVersion
  #define MyVersion "0.0.0"
#endif

[Setup]
AppId={{8E41B3C6-27D9-4A5F-B1E8-6C93D0A27F14}
AppName=LiveRF
AppVersion={#MyVersion}
AppVerName=LiveRF {#MyVersion}
AppPublisher=Gergely Szarka
AppPublisherURL=https://github.com/jerjely/LiveRF
DefaultDirName={autopf}\LiveRF
DefaultGroupName=LiveRF
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=..\dist
OutputBaseFilename=LiveRF-{#MyVersion}-Windows-setup
SetupIconFile=..\assets\icon\liverf.ico
UninstallDisplayIcon={app}\LiveRF.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
LicenseFile=..\LICENSE

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"; Flags: unchecked

[Files]
Source: "..\dist\LiveRF\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\LiveRF"; Filename: "{app}\LiveRF.exe"
Name: "{group}\Uninstall LiveRF"; Filename: "{uninstallexe}"
Name: "{autodesktop}\LiveRF"; Filename: "{app}\LiveRF.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\LiveRF.exe"; Description: "Start LiveRF"; Flags: nowait postinstall skipifsilent
