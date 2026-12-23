@echo off
rem gator_v2 watch service on port 8643 - double click to run, keep this window open.
rem Uses %~dp0 so no non-ASCII path is hard-coded (cmd reads .bat in ANSI codepage,
rem a UTF-8 saved Chinese path here would be garbled and cd would fail).
cd /d "%~dp0"
title gator_v2 :8643 - DO NOT CLOSE
:loop
"C:\Users\Administrator\.workbuddy\binaries\python\envs\tq313\Scripts\python.exe" -X utf8 -m gator_v2.server >> logs\server_stdout.log 2>&1
echo [%date% %time%] service exited, restart in 5s...
timeout /t 5 /nobreak >nul
goto loop
