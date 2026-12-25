param(
    [string]$InstallClientExe = "",
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$LogDir = Join-Path $env:ProgramData "ChuanyueRemote"
$LogPath = Join-Path $LogDir "install-standard.log"
$RulePrefix = "ChuanyueRemote-P2P-"

if (-not (Test-Path $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}

function Write-Log {
    param([string]$Message)
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path $LogPath -Value "[$ts] $Message" -Encoding UTF8 -ErrorAction SilentlyContinue
}

function Remove-P2PFirewallRules {
    try {
        Get-NetFirewallRule -Name ($RulePrefix + "*") -ErrorAction SilentlyContinue |
            Remove-NetFirewallRule -ErrorAction SilentlyContinue
        Write-Log "Removed existing $RulePrefix* firewall rules."
    } catch {
        Write-Log "Remove-P2PFirewallRules warning: $($_.Exception.Message)"
    }
}

function Add-P2PFirewallRules {
    param([string]$ProgramPath)
    if (-not (Test-Path $ProgramPath)) {
        Write-Log "Skip firewall rule: program not found at $ProgramPath"
        return
    }
    try {
        Remove-P2PFirewallRules
        foreach ($proto in @("TCP", "UDP")) {
            New-NetFirewallRule -Name "${RulePrefix}Inbound-$proto" `
                -DisplayName "川岳远程 P2P 加密直连 (Inbound $proto)" `
                -Direction Inbound -Action Allow -Enabled True `
                -Protocol $proto -Program $ProgramPath -Profile Private,Domain | Out-Null

            New-NetFirewallRule -Name "${RulePrefix}Outbound-$proto" `
                -DisplayName "川岳远程 P2P 加密直连 (Outbound $proto)" `
                -Direction Outbound -Action Allow -Enabled True `
                -Protocol $proto -Program $ProgramPath -Profile Any | Out-Null
        }
        Write-Log "Configured TCP/UDP P2P firewall rules for $ProgramPath"
    } catch {
        Write-Log "Add-P2PFirewallRules warning: $($_.Exception.Message)"
    }
}

Write-Log "=== setup-standard.ps1 started (Uninstall=$Uninstall, HasClientExe=$($InstallClientExe -ne '')) ==="

if ($Uninstall) {
    Remove-P2PFirewallRules
    Write-Log "Standard uninstall cleanup completed."
    exit 0
}

if ($InstallClientExe -and (Test-Path $InstallClientExe)) {
    Write-Log "Running ChuanyueRemote silent installer..."
    try {
        $proc = Start-Process -FilePath $InstallClientExe -ArgumentList "--silent-install" -PassThru -WindowStyle Hidden
        if ($proc) {
            for ($i = 0; $i -lt 30; $i++) {
                if (-not (Get-Process -Id $proc.Id -ErrorAction SilentlyContinue)) { break }
                Start-Sleep -Seconds 1
            }
        }
        Start-Sleep -Seconds 2
        for ($w = 0; $w -lt 30; $w++) {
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

$clientExeCandidates = @(
    "C:\Program Files\ChuanyueRemote\ChuanyueRemote.exe",
    "C:\Program Files (x86)\ChuanyueRemote\ChuanyueRemote.exe"
)
foreach ($exe in $clientExeCandidates) {
    if (Test-Path $exe) {
        Add-P2PFirewallRules -ProgramPath $exe
        break
    }
}

Write-Log "=== setup-standard.ps1 finished ==="
exit 0
