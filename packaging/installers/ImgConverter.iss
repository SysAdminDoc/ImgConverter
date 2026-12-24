; Per-user Windows installer for the one-file exe. Build it with
;     python packaging/installers/build_installer.py
; which passes the version and exe path and writes out\associations.iss
; (one "Open with" entry per input format the app reads).
; Needs Inno Setup 6.

#ifndef AppVersion
  #error Run build_installer.py, which passes /DAppVersion
#endif
#ifndef ExePath
  #define ExePath "..\..\dist\ImgConverter.exe"
#endif
#ifndef OutputDir
  #define OutputDir "..\..\dist"
#endif

#define AppExe "ImgConverter.exe"
#define ProgId "ImgConverter.Image"

[Setup]
AppId={{5B3C4B93-1648-4622-B32E-00A51CBBEDCE}
AppName=ImgConverter
AppVersion={#AppVersion}
AppVerName=ImgConverter v{#AppVersion}
AppPublisher=SysAdminDoc
AppPublisherURL=https://github.com/SysAdminDoc/ImgConverter
AppSupportURL=https://github.com/SysAdminDoc/ImgConverter/issues
AppUpdatesURL=https://github.com/SysAdminDoc/ImgConverter/releases
VersionInfoVersion={#AppVersion}
; Installs for the current user only, so Windows never asks for an administrator.
PrivilegesRequired=lowest
DefaultDirName={autopf}\ImgConverter
DisableProgramGroupPage=yes
DisableDirPage=auto
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir={#OutputDir}
OutputBaseFilename=ImgConverter-Setup-{#AppVersion}
SetupIconFile=..\..\icon.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName=ImgConverter
WizardStyle=modern
Compression=lzma2/max
SolidCompression=yes
ChangesAssociations=yes
CloseApplications=yes

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "rightclick"; Description: "Add ""Convert with ImgConverter"" to the right-click menu (on Windows 11, Windows asks once for permission)"; GroupDescription: "Right-click menu:"; Flags: unchecked

[Files]
Source: "{#ExePath}"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\..\THIRD_PARTY_NOTICES.txt"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\..\LICENSE"; DestDir: "{app}"; DestName: "LICENSE.txt"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\ImgConverter"; Filename: "{app}\{#AppExe}"; Comment: "Batch image converter"
Name: "{autodesktop}\ImgConverter"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Registry]
; "Open with" for every format the app reads, plus Run box and Start search by name.
Root: HKA; Subkey: "Software\Classes\{#ProgId}"; ValueType: string; ValueName: ""; ValueData: "Image (ImgConverter)"; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\{#ProgId}\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: "{app}\{#AppExe},0"
Root: HKA; Subkey: "Software\Classes\{#ProgId}\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#AppExe}"" ""%1"""
Root: HKA; Subkey: "Software\Classes\Applications\{#AppExe}"; ValueType: string; ValueName: "FriendlyAppName"; ValueData: "ImgConverter"; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\Applications\{#AppExe}\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: "{app}\{#AppExe},0"
Root: HKA; Subkey: "Software\Classes\Applications\{#AppExe}\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#AppExe}"" ""%1"""
Root: HKA; Subkey: "Software\Microsoft\Windows\CurrentVersion\App Paths\{#AppExe}"; ValueType: string; ValueName: ""; ValueData: "{app}\{#AppExe}"; Flags: uninsdeletekey
#include "out\associations.iss"

[Run]
Filename: "{app}\{#AppExe}"; Parameters: "--register-shell"; StatusMsg: "Adding the right-click menu..."; Flags: runhidden waituntilterminated; Tasks: rightclick
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchProgram,ImgConverter}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
; Takes the right-click menu away too, whether the installer or the app added it.
Filename: "{app}\{#AppExe}"; Parameters: "--unregister-shell"; Flags: runhidden waituntilterminated; RunOnceId: "UnregisterShell"
