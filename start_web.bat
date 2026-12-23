@echo off
rem 鳄鱼派实时盯盘网页 · 守护启动（进程崩溃自动拉起）
cd /d G:\Workbuddy\鳄鱼派
:loop
"C:\Users\Administrator\.workbuddy\binaries\python\envs\tq313\Scripts\python.exe" -X utf8 -m gator_web.server
echo [%date% %time%] 服务退出，5秒后自动重启...
timeout /t 5 /nobreak >nul
goto loop
