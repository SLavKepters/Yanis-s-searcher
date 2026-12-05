; Inno Setup 6 script for Yanis's Searcher
; Compile with: iscc /DMyAppVersion=1.0.0 installer\setup.iss

#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif

#define MyAppName "Yanis's Searcher"
#define MyAppExeName "YanisSearcher.exe"
#define MyAppPublisher "SLavKepters"
#define MyAppURL "https://github.com/SLavKepters/Yanis-s-searcher"
#define ContextMenuKey "QuickFileSearcher"
#define ContextMenuLabel "用 Yanis's Searcher 搜索此处"

[Setup]
AppId={{8E9B7D4A-6F2C-4A91-B3E5-92D7F1C4A820}}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={autopf}\YanisSearcher
DefaultGroupName={#MyAppName}
AllowNoIcons=yes
LicenseFile=..\LICENSE
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=..\dist\installer
OutputBaseFilename=YanisSearcher_Setup_v{#MyAppVersion}
SetupIconFile=..\app_icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式 (Create a desktop shortcut)"; GroupDescription: "附加选项 (Additional options):"
Name: "contextmenu"; Description: "添加到 Windows 资源管理器右键菜单 (Add to Explorer context menu)"; GroupDescription: "附加选项 (Additional options):"

[Files]
Source: "..\dist\YanisSearcher\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Registry]
; Optional Explorer context menu entries (HKCU, no admin required)
Root: HKCU; Subkey: "Software\Classes\Directory\shell\{#ContextMenuKey}"; ValueType: string; ValueName: ""; ValueData: "{#ContextMenuLabel}"; Flags: uninsdeletekey; Tasks: contextmenu
Root: HKCU; Subkey: "Software\Classes\Directory\shell\{#ContextMenuKey}"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\{#MyAppExeName},0"; Tasks: contextmenu
Root: HKCU; Subkey: "Software\Classes\Directory\shell\{#ContextMenuKey}\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExeName}"" ""%1"""; Tasks: contextmenu

Root: HKCU; Subkey: "Software\Classes\Directory\Background\shell\{#ContextMenuKey}"; ValueType: string; ValueName: ""; ValueData: "{#ContextMenuLabel}"; Flags: uninsdeletekey; Tasks: contextmenu
Root: HKCU; Subkey: "Software\Classes\Directory\Background\shell\{#ContextMenuKey}"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\{#MyAppExeName},0"; Tasks: contextmenu
Root: HKCU; Subkey: "Software\Classes\Directory\Background\shell\{#ContextMenuKey}\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExeName}"" ""%V"""; Tasks: contextmenu

Root: HKCU; Subkey: "Software\Classes\Drive\shell\{#ContextMenuKey}"; ValueType: string; ValueName: ""; ValueData: "{#ContextMenuLabel}"; Flags: uninsdeletekey; Tasks: contextmenu
Root: HKCU; Subkey: "Software\Classes\Drive\shell\{#ContextMenuKey}"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\{#MyAppExeName},0"; Tasks: contextmenu
Root: HKCU; Subkey: "Software\Classes\Drive\shell\{#ContextMenuKey}\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExeName}"" ""%1"""; Tasks: contextmenu

; Always clean up context menu keys on uninstall (even if enabled later inside the app)
Root: HKCU; Subkey: "Software\Classes\Directory\shell\{#ContextMenuKey}"; Flags: dontcreatekey uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\Directory\Background\shell\{#ContextMenuKey}"; Flags: dontcreatekey uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\Drive\shell\{#ContextMenuKey}"; Flags: dontcreatekey uninsdeletekey

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "启动 {#MyAppName} (Launch {#MyAppName})"; Flags: nowait postinstall skipifsilent
