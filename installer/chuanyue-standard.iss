; 川岳远程 v21 全中文纯净标准通用版安装向导（Inno Setup 6）
; 面向所有同事与外部分销商：0 EasyTier、0 虚拟网卡驱动、0 公司内网配置、100% 原生绿盾端到端加密。
; 不影响老板/核心内部电脑已有的 ChuanyueEasyTier 与极速 RDP。

#ifndef APP_VERSION
  #define APP_VERSION "1.5.3-v24"
#endif
#ifndef CLIENT_EXE
  #define CLIENT_EXE "..\out\ChuanyueRemote-1.5.3-v24-x86_64.exe"
#endif
#ifndef APP_ICON
  #define APP_ICON "..\res\icon.ico"
#endif
#ifndef OUT_DIR
  #define OUT_DIR "..\out"
#endif
#ifndef ISL_FILE
  #define ISL_FILE "ChineseSimplified.isl"
#endif

[Setup]
AppId={{7A3D9E41-5C28-4B16-A90E-8F24C1D6B312}
AppName=川岳远程
AppVersion={#APP_VERSION}
AppVerName=川岳远程 {#APP_VERSION}
AppPublisher=川岳科技
DefaultDirName=C:\Program Files\ChuanyueRemote
DisableDirPage=yes
DisableProgramGroupPage=yes
DefaultGroupName=川岳远程
DisableWelcomePage=no
DisableReadyPage=no
PrivilegesRequired=admin
ArchitecturesAllowed=x64
ArchitecturesInstallIn64BitMode=x64
SetupIconFile={#APP_ICON}
UninstallDisplayIcon={app}\setup-standard.ps1
OutputDir={#OUT_DIR}
OutputBaseFilename=ChuanyueRemote-{#APP_VERSION}-Setup
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
SetupLogging=yes
CloseApplications=no
RestartApplications=no

[Languages]
Name: "chinesesimp"; MessagesFile: "{#ISL_FILE}"

[CustomMessages]
chinesesimp.AppInstalling=正在安装川岳远程 {#APP_VERSION} 并配置安全 P2P 网络规则，请稍候...

[Files]
Source: "{#CLIENT_EXE}"; DestDir: "{tmp}"; DestName: "ChuanyueRemote-Setup.exe"; Flags: deleteafterinstall
Source: "setup-standard.ps1"; DestDir: "{app}"; Flags: ignoreversion

[Run]
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""{app}\setup-standard.ps1"" -InstallClientExe ""{tmp}\ChuanyueRemote-Setup.exe"""; StatusMsg: "{cm:AppInstalling}"; Flags: runhidden waituntilterminated

[UninstallRun]
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""{app}\setup-standard.ps1"" -Uninstall"; Flags: runhidden waituntilterminated; RunOnceId: "RemoveP2PFirewall"

[Code]
procedure InitializeWizard();
begin
  WizardForm.Caption := '川岳远程 {#APP_VERSION} 安装向导（纯净安全版）';
end;
