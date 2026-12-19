@echo off
chcp 65001 >nul
setlocal
set "DIR=%~dp0"
if "%DIR:~-1%"=="\" set "DIR=%DIR:~0,-1%"

:: 自动提权为管理员
net session >nul 2>&1
if %errorlevel% neq 0 (
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)

:menu
cls
echo ====================================================
echo          川岳远程 - 极速内网通道管理工具
echo ====================================================
echo.
if exist "%DIR%\config.toml" (
  echo  当前状态：已配置极速通道
) else (
  echo  当前状态：尚未激活（需输入川岳账号密码一次激活）
)
echo.
echo   [1] 激活 / 登录极速内网通道
echo   [2] 查看当前 P2P 连接与延迟状态
echo   [3] 立即打开「极速桌面-公司电脑」(mstsc)
echo   [4] 强制重新从服务器拉取配置（重设通道）
echo   [0] 退出
echo.
set /p choice=请输入数字并按回车: 
if "%choice%"=="1" goto activate
if "%choice%"=="2" goto status
if "%choice%"=="3" goto rdp
if "%choice%"=="4" goto force_activate
if "%choice%"=="0" exit /b
goto menu

:activate
powershell -NoProfile -ExecutionPolicy Bypass -File "%DIR%\setup-easytier.ps1" -Interactive
pause
goto menu

:force_activate
powershell -NoProfile -ExecutionPolicy Bypass -File "%DIR%\setup-easytier.ps1" -Interactive -ForceReconfig
pause
goto menu

:status
echo.
echo --- 后台核心进程 ---
tasklist /FI "IMAGENAME eq easytier-core.exe"
echo.
echo --- 内网节点与延迟 ---
if exist "%DIR%\easytier-cli.exe" (
  "%DIR%\easytier-cli.exe" peer
) else (
  echo 未找到 easytier-cli.exe
)
echo.
pause
goto menu

:rdp
if exist "%DIR%\极速桌面-公司电脑.rdp" (
  start "" mstsc.exe "%DIR%\极速桌面-公司电脑.rdp"
) else (
  echo 尚未生成极速桌面配置，请先选择 [1] 激活极速内网通道。
  pause
)
goto menu
