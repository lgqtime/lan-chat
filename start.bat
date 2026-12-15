@echo off
setlocal
chcp 65001 >nul
title 局域网聊天
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
  echo 未找到 Python。请先安装 Python 3.8 或更高版本，安装时勾选 "Add Python to PATH"。
  echo.
  pause
  exit /b 1
)

python server.py %*
if errorlevel 1 (
  echo.
  echo 服务异常退出，请查看上面的错误信息。
  pause
)

endlocal
