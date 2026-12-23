@echo off
title 狗蛋问问
rem %~dp0 = 本 bat 所在目录（自适应任意安装路径）
cd /d %~dp0
if not exist tmp mkdir tmp

rem 崩溃自愈：python 异常退出（非 0）→ 记一笔到 tmp\goudan.log，3 秒后自动拉起
rem 防死循环：连续 5 次「刚起就崩」就停下显示原因；正常退出（关掉本窗口）不重启
set /a CRASHES=0

:loop
rem 上次跑满 30 秒会留下健康标记 → 不是刚起就崩，计数归零
if exist tmp\healthy set /a CRASHES=0
python -m app.main
set RC=%errorlevel%
if "%RC%"=="0" goto :end

set /a CRASHES+=1
echo [%date% %time%] exit=%RC% crash#%CRASHES% >> tmp\goudan.log
if %CRASHES% GEQ 5 goto :toomany
echo.
echo  狗蛋问问异常退出（退出码 %RC%），3 秒后自动重启… 关掉本窗口可阻止
timeout /t 3 /nobreak >nul
goto :loop

:toomany
echo.
echo  [失败] 狗蛋问问连续崩溃 5 次，已停止自动重启。
echo         请把 tmp\goudan.log 和 tmp\goudan-crash.log 发给 AI 排查。
pause
goto :eof

:end
