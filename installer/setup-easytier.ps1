param(
    [string]$Username = "",
    [string]$PasswordB64 = "",
    [string]$PasswordHex = "",
    [string]$BearerToken = "",
    [string]$InstallClientExe = "",
    [switch]$EnableLocalRdp,
    [switch]$Interactive,
    [switch]$ForceReconfig
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$InstallDir = "C:\Program Files\ChuanyueEasyTier"
$ConfigPath = Join-Path $InstallDir "config.toml"
$CoreExe = Join-Path $InstallDir "easytier-core.exe"
$CliExe = Join-Path $InstallDir "easytier-cli.exe"
$LogPath = Join-Path $InstallDir "setup.log"
$RdpPath = Join-Path $InstallDir "极速桌面-公司电脑.rdp"
$ProvisionUrl = "__CHUANYUE_PROVISION_URL__"
$OfficeVip = "__CHUANYUE_OFFICE_VIP__"
$LanCidrsCsv = "__CHUANYUE_LAN_CIDRS__"
$TaskName = "EasyTierChuanyue"

if (-not (Test-Path $InstallDir)) {
    New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
}

function Write-Log {
    param([string]$Message)
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    $line = "[$ts] $Message"
    Add-Content -Path $LogPath -Value $line -Encoding UTF8 -ErrorAction SilentlyContinue
}

function Write-Utf8NoBom {
    param([string]$Path, [string]$Text)
    $enc = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Text, $enc)
}

function Get-MachineGuid {
    try {
        $reg = Get-ItemProperty -Path "HKLM:\SOFTWARE\Microsoft\Cryptography" -Name "MachineGuid" -ErrorAction Stop
        if ($reg.MachineGuid) { return [string]$reg.MachineGuid }
    } catch {}
    return $env:COMPUTERNAME
}

function Write-RdpFiles {
    $rdpBody = @"
full address:s:$OfficeVip
username:s:.\Administrator
prompt for credentials:i:1
administrative session:i:0
screen mode id:i:2
use multimon:i:0
smart sizing:i:1
compression:i:1
networkautodetect:i:1
bandwidthautodetect:i:1
redirectclipboard:i:1
redirectprinters:i:0
redirectcomports:i:0
redirectsmartcards:i:0
redirectdrives:i:1
"@
    Write-Utf8NoBom -Path $RdpPath -Text ($rdpBody + "`r`n")
    $publicDesktop = [Environment]::GetFolderPath("CommonDesktopDirectory")
    if ($publicDesktop) {
        $legacyDesktopRdp = Join-Path $publicDesktop "极速桌面-公司电脑.rdp"
        if (Test-Path $legacyDesktopRdp) {
            Remove-Item -Path $legacyDesktopRdp -Force -ErrorAction SilentlyContinue
            Write-Log "Removed legacy Public Desktop RDP shortcut (desktop keeps unified ChuanyueRemote icon)."
        }
    }
    Write-Log "Generated standby RDP file at $RdpPath."
}

function Configure-DirectLanFirewall {
    try {
        $lanCidrs = @($LanCidrsCsv -split "," | ForEach-Object { $_.Trim() } | Where-Object { $_ })
        $ruleName = "Chuanyue-Direct-LAN-Only-TCP"
        $existing = Get-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue
        if ($existing) { Remove-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue }
        if ($lanCidrs.Count -gt 0) {
            New-NetFirewallRule -Name $ruleName `
                -DisplayName "川岳远程-仅限内网直连 (TCP 21118)" `
                -Direction Inbound -Action Allow -Enabled True `
                -Protocol TCP -LocalPort 21118 `
                -RemoteAddress $lanCidrs -Profile Any | Out-Null
        }

        if (Test-Path $CoreExe) {
            foreach ($dir in @("Inbound", "Outbound")) {
                $appRule = "Chuanyue-EasyTier-Core-$dir"
                if (Get-NetFirewallRule -Name $appRule -ErrorAction SilentlyContinue) {
                    Remove-NetFirewallRule -Name $appRule -ErrorAction SilentlyContinue
                }
                New-NetFirewallRule -Name $appRule `
                    -DisplayName "川岳极速内网核心 ($dir)" `
                    -Direction $dir -Action Allow -Enabled True `
                    -Program $CoreExe -Profile Any | Out-Null
            }
        }
        foreach ($proto in @("UDP", "TCP")) {
            $pRule = "Chuanyue-EasyTier-11010-$proto-In"
            if (Get-NetFirewallRule -Name $pRule -ErrorAction SilentlyContinue) {
                Remove-NetFirewallRule -Name $pRule -ErrorAction SilentlyContinue
            }
            New-NetFirewallRule -Name $pRule `
                -DisplayName "川岳极速内网穿透 ($proto 11010 Inbound)" `
                -Direction Inbound -Action Allow -Enabled True `
                -Protocol $proto -LocalPort 11010 -Profile Any | Out-Null
        }
        Write-Log "Configured LAN-only direct P2P firewall (TCP 21118 + EasyTier 11010)."
    } catch {
        Write-Log "Configure-DirectLanFirewall warning: $($_.Exception.Message)"
    }
}

function Configure-LocalRdpFirewall {
    try {
        Set-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server" -Name "fDenyTSConnections" -Value 0 -Type DWord -Force
        Set-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server\WinStations\RDP-Tcp" -Name "UserAuthentication" -Value 1 -Type DWord -Force
        Set-Service -Name "TermService" -StartupType Automatic -ErrorAction SilentlyContinue
        Start-Service -Name "TermService" -ErrorAction SilentlyContinue

        foreach ($grp in @("远程桌面", "Remote Desktop")) {
            $rules = Get-NetFirewallRule -DisplayGroup $grp -ErrorAction SilentlyContinue
            foreach ($r in $rules) {
                if ($r.Direction -eq "Inbound" -and $r.Enabled -eq "True" -and $r.Action -eq "Allow") {
                    $af = $r | Get-NetFirewallAddressFilter -ErrorAction SilentlyContinue
                    if ($af -and ($af.RemoteAddress -contains "Any" -or $af.RemoteAddress -contains "*")) {
                        Disable-NetFirewallRule -Name $r.Name -ErrorAction SilentlyContinue
                    }
                }
            }
        }

        $lanCidrs = @($LanCidrsCsv -split "," | ForEach-Object { $_.Trim() } | Where-Object { $_ })
        if ($lanCidrs.Count -gt 0) {
            foreach ($proto in @("TCP", "UDP")) {
                $ruleName = "Chuanyue-RDP-LAN-Only-$proto"
                $existing = Get-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue
                if ($existing) { Remove-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue }
                New-NetFirewallRule -Name $ruleName `
                    -DisplayName "川岳远程-仅限内网RDP ($proto 3389)" `
                    -Direction Inbound -Action Allow -Enabled True `
                    -Protocol $proto -LocalPort 3389 `
                    -RemoteAddress $lanCidrs -Profile Any | Out-Null
            }
        }
        Write-Log "Configured NLA RDP and LAN-only firewall ($($lanCidrs -join ', '))."
    } catch {
        Write-Log "Configure-LocalRdpFirewall warning: $($_.Exception.Message)"
    }
}

function Ensure-EasyTierTask {
    param([switch]$RestartProcess)
    if (-not (Test-Path $CoreExe) -or -not (Test-Path $ConfigPath)) {
        return
    }
    try {
        icacls $ConfigPath /inheritance:r /grant:r "SYSTEM:(R)" "Administrators:(F)" | Out-Null
    } catch {}

    if ($RestartProcess) {
        try { Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue } catch {}
        Get-Process -Name "easytier-core" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 600
    }

    $action = New-ScheduledTaskAction -Execute $CoreExe -Argument ('-c "' + $ConfigPath + '"') -WorkingDirectory $InstallDir
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $principal = New-ScheduledTaskPrincipal -UserId "NT AUTHORITY\SYSTEM" -LogonType ServiceAccount -RunLevel Highest
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Days 0)
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null

    $proc = Get-Process -Name "easytier-core" -ErrorAction SilentlyContinue
    if (-not $proc) {
        Start-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 2
    }
    if (Test-Path $CliExe) {
        $peerOut = (& $CliExe peer 2>&1) | Out-String
        Write-Log "EasyTier peer snapshot:`r`n$peerOut"
        $stunOut = (& $CliExe stun 2>&1) | Out-String
        Write-Log "EasyTier stun snapshot:`r`n$stunOut"
    }
}

function Show-LoginDialog {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    [System.Windows.Forms.Application]::EnableVisualStyles()

    $form = New-Object System.Windows.Forms.Form
    $form.Text = "激活川岳极速内网通道"
    $form.Size = New-Object System.Drawing.Size(410, 250)
    $form.StartPosition = "CenterScreen"
    $form.FormBorderStyle = "FixedDialog"
    $form.MaximizeBox = $false
    $form.MinimizeBox = $false
    $form.TopMost = $true

    $lblTip = New-Object System.Windows.Forms.Label
    $lblTip.Text = "请输入您的川岳远程账号和密码，自动接入高速 P2P 内网通道："
    $lblTip.Location = New-Object System.Drawing.Point(20, 16)
    $lblTip.Size = New-Object System.Drawing.Size(360, 24)
    $form.Controls.Add($lblTip)

    $lblU = New-Object System.Windows.Forms.Label
    $lblU.Text = "川岳账号："
    $lblU.Location = New-Object System.Drawing.Point(20, 56)
    $lblU.Size = New-Object System.Drawing.Size(80, 22)
    $form.Controls.Add($lblU)

    $txtU = New-Object System.Windows.Forms.TextBox
    $txtU.Text = "admin"
    $txtU.Location = New-Object System.Drawing.Point(105, 53)
    $txtU.Size = New-Object System.Drawing.Size(260, 24)
    $form.Controls.Add($txtU)

    $lblP = New-Object System.Windows.Forms.Label
    $lblP.Text = "登录密码："
    $lblP.Location = New-Object System.Drawing.Point(20, 95)
    $lblP.Size = New-Object System.Drawing.Size(80, 22)
    $form.Controls.Add($lblP)

    $txtP = New-Object System.Windows.Forms.TextBox
    $txtP.UseSystemPasswordChar = $true
    $txtP.Location = New-Object System.Drawing.Point(105, 92)
    $txtP.Size = New-Object System.Drawing.Size(260, 24)
    $form.Controls.Add($txtP)

    $chkRdp = New-Object System.Windows.Forms.CheckBox
    $chkRdp.Text = "允许公司内网极速远程连接本机（仅限内网，屏蔽公网）"
    $chkRdp.Checked = $true
    $chkRdp.Location = New-Object System.Drawing.Point(20, 132)
    $chkRdp.Size = New-Object System.Drawing.Size(360, 24)
    $form.Controls.Add($chkRdp)

    $btnOk = New-Object System.Windows.Forms.Button
    $btnOk.Text = "立即激活"
    $btnOk.DialogResult = [System.Windows.Forms.DialogResult]::OK
    $btnOk.Location = New-Object System.Drawing.Point(185, 172)
    $btnOk.Size = New-Object System.Drawing.Size(85, 30)
    $form.Controls.Add($btnOk)

    $btnCancel = New-Object System.Windows.Forms.Button
    $btnCancel.Text = "取消"
    $btnCancel.DialogResult = [System.Windows.Forms.DialogResult]::Cancel
    $btnCancel.Location = New-Object System.Drawing.Point(280, 172)
    $btnCancel.Size = New-Object System.Drawing.Size(85, 30)
    $form.Controls.Add($btnCancel)

    $form.AcceptButton = $btnOk
    $form.CancelButton = $btnCancel

    $res = $form.ShowDialog()
    if ($res -eq [System.Windows.Forms.DialogResult]::OK) {
        return @{
            Ok = $true
            User = $txtU.Text.Trim()
            Pass = $txtP.Text
            Rdp = $chkRdp.Checked
        }
    }
    return @{ Ok = $false }
}

function Get-LocalRustDeskId {
    $candidates = @(
        "C:\Windows\ServiceProfiles\LocalService\AppData\Roaming\ChuanyueRemote\config\ChuanyueRemote2.toml",
        (Join-Path $env:APPDATA "ChuanyueRemote\config\ChuanyueRemote2.toml")
    )
    foreach ($p in $candidates) {
        if (Test-Path $p) {
            try {
                $raw = Get-Content -Path $p -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
                if ($raw -match "(?m)^\s*id\s*=\s*['""]([^'""]+)['""]") {
                    return $Matches[1].Trim()
                }
            } catch {}
        }
    }
    return ""
}

function Provision-FromServer {
    param([string]$User = "", [string]$Pass = "", [string]$Token = "")
    $machGuid = Get-MachineGuid
    $hostTag = ($env:COMPUTERNAME -replace '[^a-zA-Z0-9_-]', '-').ToLower()
    if (-not $hostTag) { $hostTag = "chuanyue-pc" }
    $curIp = ""
    if (Test-Path $ConfigPath) {
        try {
            $cfgRaw = Get-Content -Path $ConfigPath -Raw -Encoding UTF8
            if ($cfgRaw -match '(?m)^\s*ipv4\s*=\s*["\x27]([0-9./]+)') {
                $curIp = $Matches[1]
            }
        } catch {}
    }
    $rdId = Get-LocalRustDeskId
    $reqObj = @{
        username = $User
        password = $Pass
        hostname = $hostTag
        machine_id = "$hostTag-$machGuid"
        rustdesk_id = $rdId
        current_ipv4 = $curIp
    }
    $reqJson = $reqObj | ConvertTo-Json -Compress
    $tmpReq = Join-Path $env:TEMP ("cy_req_" + [Guid]::NewGuid().ToString("N") + ".json")
    $tmpResp = Join-Path $env:TEMP ("cy_resp_" + [Guid]::NewGuid().ToString("N") + ".json")
    try {
        Write-Utf8NoBom -Path $tmpReq -Text $reqJson
        $curlArgs = @(
            "--noproxy", "*",
            "-sS",
            "--max-time", "15",
            "-o", $tmpResp,
            "-w", "%{http_code}",
            "-H", "Content-Type: application/json; charset=utf-8"
        )
        if ($Token) {
            $curlArgs += @("-H", ("Authorization: Bearer " + $Token))
        }
        $curlArgs += @(
            "--data-binary", ("@" + $tmpReq),
            $ProvisionUrl
        )
        $httpCode = (& curl.exe @curlArgs) | Out-String
        $httpCode = $httpCode.Trim()
        if (-not (Test-Path $tmpResp)) {
            return @{ Ok = $false; Error = "网络请求未收到响应" }
        }
        $respText = Get-Content -Path $tmpResp -Raw -Encoding UTF8
        $resp = $respText | ConvertFrom-Json
        if ($httpCode -eq "200" -and $resp.ok -and $resp.config_toml) {
            Write-Utf8NoBom -Path $ConfigPath -Text ([string]$resp.config_toml)
            if ($resp.peers) {
                $peersJson = $resp.peers | ConvertTo-Json -Compress
                Write-Utf8NoBom -Path (Join-Path $InstallDir "easytier_peers.json") -Text $peersJson
            }
            Write-Log "Provisioned EasyTier config successfully. Assigned IP=$($resp.ipv4), host=$($resp.hostname), rustdesk_id=$rdId"
            return @{ Ok = $true; Ipv4 = [string]$resp.ipv4 }
        }
        $errMsg = "认证失败 (HTTP $httpCode)"
        if ($resp.error) { $errMsg = [string]$resp.error }
        Write-Log "Provision failed: $errMsg"
        return @{ Ok = $false; Error = $errMsg }
    } catch {
        Write-Log "Provision exception: $($_.Exception.Message)"
        return @{ Ok = $false; Error = $_.Exception.Message }
    } finally {
        Remove-Item -Path $tmpReq, $tmpResp -Force -ErrorAction SilentlyContinue
    }
}

Write-Log "=== setup-easytier.ps1 started (Interactive=$Interactive, ForceReconfig=$ForceReconfig, EnableLocalRdp=$EnableLocalRdp, HasClientExe=$($InstallClientExe -ne '')) ==="

if ($InstallClientExe -and (Test-Path $InstallClientExe)) {
    Write-Log "Running ChuanyueRemote silent installer..."
    try {
        $proc = Start-Process -FilePath $InstallClientExe -ArgumentList "--silent-install" -PassThru -WindowStyle Hidden
        if ($proc) {
            for ($i = 0; $i -lt 25; $i++) {
                if (-not (Get-Process -Id $proc.Id -ErrorAction SilentlyContinue)) { break }
                Start-Sleep -Seconds 1
            }
        }
        Start-Sleep -Seconds 2
        for ($w = 0; $w -lt 35; $w++) {
            $installing = Get-CimInstance Win32_Process -Filter "Name='ChuanyueRemote.exe'" -ErrorAction SilentlyContinue |
                Where-Object { $_.CommandLine -and ($_.CommandLine -match '--silent-install|--install-service|--install-idd') }
            if (-not $installing) { break }
            Start-Sleep -Seconds 1
        }
        Write-Log "ChuanyueRemote silent install completed."
    } catch {
        Write-Log "ChuanyueRemote install warning: $($_.Exception.Message)"
    }
}

$Password = ""
if ($PasswordHex) {
    try {
        $byteList = New-Object System.Collections.Generic.List[byte]
        for ($i = 0; $i -lt ($PasswordHex.Length - 1); $i += 2) {
            $byteList.Add([Convert]::ToByte($PasswordHex.Substring($i, 2), 16))
        }
        $Password = [System.Text.Encoding]::UTF8.GetString($byteList.ToArray())
    } catch {
        $Password = ""
    }
} elseif ($PasswordB64) {
    try {
        $Password = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($PasswordB64))
    } catch {
        $Password = ""
    }
}

if ($EnableLocalRdp) {
    Configure-LocalRdpFirewall
}

Configure-DirectLanFirewall
Write-RdpFiles

if ((Test-Path $ConfigPath) -and (-not $ForceReconfig)) {
    Write-Log "Existing config.toml detected; preserving existing node configuration."
    Ensure-EasyTierTask
    if ($Interactive) {
        Add-Type -AssemblyName System.Windows.Forms
        [System.Windows.Forms.MessageBox]::Show("本机极速通道已激活，现有配置已保留并正在运行。`n`n如需切换账号或重置内网 IP，请先联系管理员或重新激活。", "川岳极速通道", "OK", "Information") | Out-Null
    }
    exit 0
}

if ($Interactive -and (-not $BearerToken) -and ((-not $Username) -or (-not $Password))) {
    $dlg = Show-LoginDialog
    if (-not $dlg.Ok) {
        Write-Log "User cancelled interactive activation."
        exit 0
    }
    $Username = $dlg.User
    $Password = $dlg.Pass
    if ($dlg.Rdp) { Configure-LocalRdpFirewall }
}

if ($BearerToken -or ($Username -and $Password)) {
    $res = Provision-FromServer -User $Username -Pass $Password -Token $BearerToken
    if ($res.Ok) {
        Ensure-EasyTierTask -RestartProcess
        if ($Interactive) {
            Add-Type -AssemblyName System.Windows.Forms
            [System.Windows.Forms.MessageBox]::Show("川岳极速 P2P 融合通道已激活！`n`n本机分配内网 IP：$($res.Ipv4)`n以后打开「川岳远程」直接点进入桌面即可极速直连。", "激活成功", "OK", "Information") | Out-Null
        }
        exit 0
    } else {
        if ($Interactive) {
            Add-Type -AssemblyName System.Windows.Forms
            [System.Windows.Forms.MessageBox]::Show("极速通道激活失败：$($res.Error)`n`n您仍可正常使用川岳远程，或稍后重新双击「激活极速通道」。", "激活未成功", "OK", "Warning") | Out-Null
            exit 1
        }
        # 安装器静默阶段即使密码输错也不阻断主程序安装，只记日志供排查
        Write-Log "Installer stage provision failed cleanly; user can retry via 激活极速通道.cmd"
        exit 0
    }
} else {
    Write-Log "No credentials supplied; EasyTier skipped (can activate later via 激活极速通道.cmd)."
    exit 0
}
