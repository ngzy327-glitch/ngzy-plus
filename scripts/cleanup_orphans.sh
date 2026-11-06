#!/bin/bash
for pid in $(pgrep -f "playwright/driver/package/cli.js" 2>/dev/null); do
    ppid=$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d " ")
    if [ -z "$ppid" ] || [ "$ppid" = "0" ]; then
        echo "[$(date "+%F %T")] kill 孤儿 driver PID=$pid (无父进程)"
        kill -9 "$pid" 2>/dev/null; continue
    fi
    if ! kill -0 "$ppid" 2>/dev/null; then
        echo "[$(date "+%F %T")] kill 孤儿 driver PID=$pid (父 $ppid 已死)"
        kill -9 "$pid" 2>/dev/null; continue
    fi
    parent_comm=$(ps -o comm= -p "$ppid" 2>/dev/null)
    case "$parent_comm" in python*|uvicorn|gunicorn) : ;;
        *) echo "[$(date "+%F %T")] kill 孤儿 driver PID=$pid (父 $ppid 是 $parent_comm)"; kill -9 "$pid" 2>/dev/null ;;
    esac
done
for pid in $(pgrep -f "chrome_crashpad|/chromium" 2>/dev/null); do
    ppid=$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d " ")
    if [ -z "$ppid" ] || [ "$ppid" = "0" ]; then
        echo "[$(date "+%F %T")] kill 孤儿 chromium PID=$pid"; kill -9 "$pid" 2>/dev/null; continue
    fi
    if ! kill -0 "$ppid" 2>/dev/null; then
        echo "[$(date "+%F %T")] kill 孤儿 chromium PID=$pid (父 $ppid 已死)"; kill -9 "$pid" 2>/dev/null
    fi
done
exit 0
