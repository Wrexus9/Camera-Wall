#ifndef AppVersion
  #error AppVersion must match version.json
#endif

[Setup]
AppId=CameraWall.Desktop
AppName=Camera Wall
AppVersion={#AppVersion}
AppPublisher=Wrexus9
AppPublisherURL=https://github.com/Wrexus9/Camera-Wall
DefaultDirName={localappdata}\Programs\CameraWall
DefaultGroupName=Camera Wall
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist
OutputBaseFilename=Camera_Wall_Setup_x64
SetupIconFile=..\release-stage\app\CameraWall.ico
UninstallDisplayIcon={app}\CameraWall.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern

[Files]
Source: "..\release-stage\app\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\release-stage\runtime\*"; DestDir: "{app}\runtime"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\Camera Wall"; Filename: "{app}\CameraWall.exe"; WorkingDir: "{app}"; IconFilename: "{app}\CameraWall.exe"; AppUserModelID: "CameraWall.Desktop"
