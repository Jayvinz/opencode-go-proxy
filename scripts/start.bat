@echo off
REM ============================================================
REM  opencode-go-proxy 一键启动 (Windows)
REM
REM  用法: 双击本文件, 或在命令行执行 scripts\start.bat
REM
REM  首次使用先设置 API Key:
REM    在项目根目录创建 .env, 内容为:
REM      OPENCODE_API_KEY=oc_sk_xxxxx
REM ============================================================
setlocal enabledelayedexpansion
cd /d "%~dp0.."

REM 读取 .env (如果存在), 避免把密钥写进代码或本文件
if exist ".env" (
    for /f "usebackq tokens=1,* delims==" %%a in (".env") do (
        set "k=%%a"
        set "v=%%b"
        if not "!k!"=="" if not "!k:~0,1!"=="#" (
            REM 去掉值两侧可能存在的引号
            set "v=!v:"=!"
            set "!k!=!v!"
        )
    )
)

REM OPENCODE_API_KEY 是可选的: 不配也能跑, 此时完全依赖下游自带 key
if "%OPENCODE_API_KEY%"=="" (
    echo [info] 未设置 OPENCODE_API_KEY, 仅接受下游自带 Key
    if "%PROXY_ACCESS_KEYS%"=="" (
        echo [info]   客户端需发送 Authorization: Bearer ^<key^>
    ) else (
        echo [info]   上游 key 走 X-Upstream-Key 请求头
    )
    echo.
)

REM 配了默认 key 又对外开放时提醒一句, 否则等于把额度送给整个网段
if not "%OPENCODE_API_KEY%"=="" if "%PROXY_ACCESS_KEYS%"=="" (
    echo [info] 提示: 未启用下游访问鉴权 ^(PROXY_ACCESS_KEYS^)
    echo [info]   仅本机使用没问题; 若要对外开放, 建议设置 PROXY_ACCESS_KEYS
    echo.
)

REM 45104 是冷门端口, 见 .env.example 里的说明
if "%PORT%"=="" set PORT=45104
REM 默认只绑本机; 改成 0.0.0.0 前请先配 PROXY_ACCESS_KEYS
if "%HOST%"=="" set HOST=127.0.0.1
if "%PROXY_LOG%"=="" set PROXY_LOG=cache.log

where python >nul 2>nul
if errorlevel 1 (
    echo 错误: 找不到 python, 请先安装 Python 3.8 或更高版本
    echo       安装时请勾选 "Add Python to PATH"
    pause
    exit /b 1
)

echo.
echo 正在启动 opencode-go-proxy ...
echo   面板:  http://%HOST%:%PORT%/
echo   接口:  http://%HOST%:%PORT%/v1/chat/completions
echo   本窗口需保持开启; 关闭窗口即停止服务。
echo.

python proxy.py --port %PORT% --host %HOST% --log-file "%PROXY_LOG%" %*

echo.
echo [proxy] 已退出, 按任意键关闭
pause >nul
