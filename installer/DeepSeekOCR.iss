; DeepSeek OCR v2.0 - Inno Setup 安装/卸载脚本
; 先运行 build\build_all.bat 生成 output\dist\DeepSeekOCR，再编译本脚本。

#define MyAppName "DeepSeek OCR"
#define MyAppVersion "2.0.1"
#define MyAppPublisher "DeepSeek OCR Project"
#define MyAppExeName "DeepSeekOCR.exe"
#define MyAppId "{{0078BBD2-D025-4014-82E8-B0EA3098B224}}"

[Setup]
AppId={#MyAppId}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\DeepSeek OCR
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=no

; 安装包输出到 output\installer
OutputDir=..\output\installer
OutputBaseFilename=DeepSeekOCR_Setup_v{#MyAppVersion}
Compression=lzma2
SolidCompression=yes
SetupIconFile=..\app\assets\app.ico
WizardStyle=modern
WizardSizePercent=110

; 需要管理员权限（默认安装到 Program Files，并写入 HKLM）
PrivilegesRequired=admin
SetupArchitecture=x64
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

Uninstallable=yes
CreateUninstallRegKey=yes
UninstallDisplayName={#MyAppName}
UninstallDisplayIcon={app}\{#MyAppExeName}

CloseApplications=yes
RestartApplications=no

VersionInfoVersion={#MyAppVersion}.0
VersionInfoDescription={#MyAppName} Installer
VersionInfoProductName={#MyAppName}
VersionInfoCompany={#MyAppPublisher}

[Languages]
Name: "chinesesimp"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "快捷方式"; Flags: unchecked

[Files]
Source: "..\output\dist\DeepSeekOCR\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\使用说明.txt"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#MyAppName}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"
Name: "{autoprograms}\{#MyAppName}\使用说明"; Filename: "{app}\使用说明.txt"
Name: "{autoprograms}\{#MyAppName}\卸载 {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon

[Registry]
; 应用信息（与 Inno Setup 自动生成的卸载注册表项相互独立）
Root: HKLM; Subkey: "Software\DeepSeek OCR"; ValueType: string; ValueName: "InstallPath"; ValueData: "{app}"; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\DeepSeek OCR"; ValueType: string; ValueName: "Version"; ValueData: "{#MyAppVersion}"; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\DeepSeek OCR"; ValueType: string; ValueName: "Executable"; ValueData: "{app}\{#MyAppExeName}"; Flags: uninsdeletevalue

[UninstallRun]
; 先结束可能仍在运行的程序/引擎，避免文件被占用导致卸载残留
Filename: "{cmd}"; Parameters: "/c taskkill /f /im DeepSeekOCR.exe /im DeepSeekOCR_CPU.exe /im DeepSeekOCR_GPU.exe >nul 2>&1"; Flags: runhidden; RunOnceId: "KillApp"
; 彻底删除应用注册表键（含空键），避免残留
Filename: "{cmd}"; Parameters: "/c reg delete ""HKLM\Software\DeepSeek OCR"" /f"; Flags: runhidden; RunOnceId: "DelRegKey"

[UninstallDelete]
; 删除安装目录（含运行期可能写入的文件，确保彻底清除）
Type: filesandordirs; Name: "{app}"

[Run]
; 安装完成后可直接启动（静默安装不启动）
Filename: "{app}\{#MyAppExeName}"; Description: "启动 {#MyAppName}"; Flags: nowait postinstall skipifsilent
