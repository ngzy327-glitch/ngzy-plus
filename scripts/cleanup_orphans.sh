#!/bin/bash
"""清理孤儿 Playwright driver / chromium 进程

Playwright 在某些失败路径下会残留 driver (node) 进程和 chromium 子进程，
父进程已不存在（孤儿）但仍占内存（每个 driver ~130MB，chromium ~50MB）。

每分钟跑一次（systemd timer），只杀孤儿，不碰正常父子关系的进程。
"""

# 只处理 run-driver 进程（Playwright 的 Node.js driver）
# 父进程应该是 uvicorn/python 主进程；如果父进程不存在或不是 Python 进程 → 孤儿
for pid in $(pgrep -f 'playwright/driver/package/cli.js' 2>/dev/null); do
    ppid=$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ')
    if [ -z "$ppid" ] || [ "$ppid" = "0" ]; then
        echo "[$(date '+%F %T')] kill 孤儿 driver PID=$pid (无父进程)"
        kill -9 "$pid" 2>/dev/null
        continue
    fi
    # 检查父进程是否存活且是 python/uvicorn
    if ! kill -0 "$ppid" 2>/dev/null; then
        echo "[$(date '+%F %T')] kill 孤儿 driver PID=$pid (父进程 $ppid 已死)"
        kill -9 "$pid" 2>/dev/null
    else
        parent_comm=$(ps -o comm= -p "$ppid" 2>/dev/null)
        case "$parent_comm" in
            python*|uvicorn|gunicorn) : ;;  # 正常父子，放过
            *)
                echo "[$(date '+%F %T')] kill 孤儿 driver PID=$pid (父进程 $ppid 是 $parent_comm，非 python)"
                kill -9 "$pid" 2>/dev/null
                ;;
        esac
    fi
done

# 清 chromium 孤儿（父进程是上面的 driver，driver 死了 chromium 也活不了）
for pid in $(pgrep -f 'chrome_crashpad|/chromium' 2>/dev/null); do
    ppid=$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ')
    if [ -z "$ppid" ] || [ "$ppid" = "0" ]; then
        echo "[$(date '+%F %T')] kill 孤儿 chromium PID=$pid"
        kill -9 "$pid" 2>/dev/null
        continue
    fi
    if ! kill -0 "$ppid" 2>/dev/null; then
        echo "[$(date '+%F %T')] kill 孤儿 chromium PID=$pid (父进程 $ppid 已死)"
        kill -9 "$pid" 2>/dev/null
    fi
done

exit 0
