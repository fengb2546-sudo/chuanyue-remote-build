; 川岳远程 v15 全中文一体化安装脚本（Inno Setup 6）
; 注意：本文件绝不含任何密钥/密文，极速通道配置完全由用户登录川岳账号后从 HTTPS 接口动态拉取。

#ifndef APP_VERSION
  #define APP_VERSION "1.5.3-v15"
#endif
#ifndef CLIENT_EXE
  #define CLIENT_EXE "..\out\ChuanyueRemote-1.5.3-v15-x86_64.exe"
#endif
#ifndef EASYTIER_DIR
  #define EASYTIER_DIR "..\easytier-core"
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
AppId={{B4E7E8A2-6F91-4B39-9E5C-4D2A1F8E7C01}
AppName=川岳远程
AppVersion={#APP_VERSION}
AppVerName=川岳远程 {#APP_VERSION} 一体化版
AppPublisher=川岳科技
DefaultDirName=C:\Program Files\ChuanyueEasyTier
DisableDirPage=yes
DisableProgramGroupPage=yes
DefaultGroupName=川岳远程
DisableWelcomePage=no
DisableReadyPage=no
PrivilegesRequired=admin
ArchitecturesAllowed=x64
ArchitecturesInstallIn64BitMode=x64
SetupIconFile={#APP_ICON}
UninstallDisplayIcon={app}\easytier-core.exe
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
chinesesimp.AppInstalling=正在安装川岳远程 {#APP_VERSION} 并配置极速 P2P 融合通道，请稍候...

[Files]
; 1. 川岳远程 v7 主程序安装器（解压至临时目录并静默安装）
Source: "{#CLIENT_EXE}"; DestDir: "{tmp}"; DestName: "ChuanyueRemote-Setup.exe"; Flags: deleteafterinstall
; 2. EasyTier 2.6.4 无界面后台核心（不装英文 GUI）
Source: "{#EASYTIER_DIR}\easytier-core.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#EASYTIER_DIR}\easytier-cli.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#EASYTIER_DIR}\wintun.dll"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#EASYTIER_DIR}\Packet.dll"; DestDir: "{app}"; Flags: ignoreversion
; 3. 中文配置与辅助管理脚本
Source: "setup-easytier.ps1"; DestDir: "{app}"; Flags: ignoreversion
Source: "activate-easytier.cmd"; DestDir: "{app}"; DestName: "激活极速通道.cmd"; Flags: ignoreversion
Source: "{#EASYTIER_DIR}\WinDivert64.sys"; DestDir: "{app}"; Flags: ignoreversion skipifsourcedoesntexist

[Icons]
Name: "{group}\极速桌面-公司电脑"; Filename: "mstsc.exe"; Parameters: """{app}\极速桌面-公司电脑.rdp"""; Comment: "通过极速内网通道直接连接公司电脑桌面"
Name: "{group}\激活或查看极速通道"; Filename: "{app}\激活极速通道.cmd"; Comment: "激活或查看川岳极速 P2P 内网通道状态"

[Run]
Filename: "powershell.exe"; Parameters: "{code:GetSetupPsArgs}"; StatusMsg: "{cm:AppInstalling}"; Flags: runhidden waituntilterminated

[Code]
var
  AccountPage: TInputQueryWizardPage;
  RdpCheckBox: TNewCheckBox;
  HasExistingConfig: Boolean;

function Utf8ToHex(const S: String): String;
var
  U: AnsiString;
  I: Integer;
begin
  Result := '';
  if S = '' then Exit;
  U := UTF8Encode(S);
  for I := 1 to Length(U) do
    Result := Result + Format('%.2x', [Ord(U[I])]);
end;

function CmdQuote(const S: String): String;
var
  T: String;
begin
  T := S;
  StringChangeEx(T, '"', '', True);
  Result := '"' + T + '"';
end;

procedure InitializeWizard();
begin
  HasExistingConfig := FileExists('C:\Program Files\ChuanyueEasyTier\config.toml');

  WizardForm.Caption := '川岳远程 {#APP_VERSION} 全中文一体化安装向导';

  AccountPage := CreateInputQueryPage(
    wpWelcome,
    '接入川岳极速内网通道（强烈推荐）',
    '登录一次川岳远程账号，自动打通家里↔公司 P2P 极速线路',
    '请输入您的川岳远程账号和密码，安装程序将自动从服务器获取加密内网通道并在桌面生成「极速桌面-公司电脑.rdp」（绝不卡顿）。' + #13#10 +
    '如暂不配置，可将密码留空直接点“下一步”，日后可随时从开始菜单「激活或查看极速通道」补登。'
  );
  AccountPage.Add('川岳账号：', False);
  AccountPage.Add('登录密码（留空跳过）：', True);
  AccountPage.Values[0] := 'admin';
  AccountPage.Values[1] := '';

  RdpCheckBox := TNewCheckBox.Create(AccountPage);
  RdpCheckBox.Parent := AccountPage.Surface;
  RdpCheckBox.Top := AccountPage.Edits[1].Top + AccountPage.Edits[1].Height + ScaleY(14);
  RdpCheckBox.Left := 0;
  RdpCheckBox.Width := AccountPage.SurfaceWidth;
  RdpCheckBox.Height := ScaleY(24);
  RdpCheckBox.Caption := '允许公司内网极速远程连接本机（仅限内网，严格屏蔽公网）';
  RdpCheckBox.Checked := True;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
begin
  Result := '';
  Exec(ExpandConstant('{sys}\schtasks.exe'), '/End /TN EasyTierChuanyue', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM easytier-core.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Sleep(1200);
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := False;
  if (PageID = AccountPage.ID) and HasExistingConfig then
    Result := True;
end;

function GetSetupPsArgs(Param: String): String;
var
  UserNameStr, PassHexStr, RdpFlag: String;
begin
  UserNameStr := Trim(AccountPage.Values[0]);
  PassHexStr := Utf8ToHex(AccountPage.Values[1]);

  if RdpCheckBox.Checked then
    RdpFlag := ' -EnableLocalRdp'
  else
    RdpFlag := '';

  Result :=
    '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ' +
    CmdQuote(ExpandConstant('{app}\setup-easytier.ps1')) +
    ' -InstallClientExe ' + CmdQuote(ExpandConstant('{tmp}\ChuanyueRemote-Setup.exe')) +
    RdpFlag;

  if (not HasExistingConfig) and (UserNameStr <> '') and (PassHexStr <> '') then
  begin
    Result := Result +
      ' -Username ' + CmdQuote(UserNameStr) +
      ' -PasswordHex ' + PassHexStr;
  end;
end;
