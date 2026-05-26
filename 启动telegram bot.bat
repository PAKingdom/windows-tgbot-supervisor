@echo off
chcp 65001 >nul
REM 用 start 在新窗口启动 python,本 batch 立即退 —— 避免 cmd.exe 在
REM Ctrl+C 时弹出 "Terminate batch job (Y/N)?" 干扰停止流程。
REM 新窗口里 python 是直接前台进程,Ctrl+C 直接干净退,关 X 也只关 bot 自己 ——
REM bot 启动的子进程用 DETACHED_PROCESS 起,不受影响,会继续在后台跑。
start "tgbot" python tgbot.py
