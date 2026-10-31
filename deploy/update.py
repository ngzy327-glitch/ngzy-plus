#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""远程一键更新脚本：本地执行，通过 SSH 更新阿里云服务器上的项目。

用法:
    python3 deploy/update.py            # 全量更新（后端 + 前端）
    python3 deploy/update.py backend    # 只更新后端
    python3 deploy/update.py frontend   # 只更新前端

前置条件:
    1. 本地已配置到服务器的 SSH 免密登录（ssh-copy-id 或 ~/.ssh/config）
    2. 服务器上项目是 git clone 下来的（有 .git 目录）
    3. 服务器上后端用 systemd 管理（服务名见下方配置）
"""
import argparse
import subprocess
import sys
from pathlib import Path

# ════════════ 配置区（按你的服务器实际情况修改）════════════
SSH_HOST = "root@your-server-ip"          # SSH 连接，如 root@39.104.x.x 或 ubuntu@wudie.work
REMOTE_DIR = "/opt/hongbao"               # 服务器上项目根目录
BACKEND_SERVICE = "hongbao"               # systemd 后端服务名（systemctl status hongbao 查看）
PYTHON = "python3"                        # 服务器上的 Python 解释器
VENV = ""                                 # 虚拟环境路径，留空表示不用 venv（如 /opt/hongbao/.venv/bin）
# ════════════════════════════════════════════════════════


def run_remote(cmd: str, check: bool = True) -> subprocess.CompletedProcess:
    """在远程服务器执行命令。"""
    full_cmd = f"ssh {SSH_HOST} 'cd {REMOTE_DIR} && {cmd}'"
    print(f"\n$ {full_cmd}")
    result = subprocess.run(full_cmd, shell=True, text=True)
    if check and result.returncode != 0:
        print(f"❌ 命令失败 (exit={result.returncode})", file=sys.stderr)
        sys.exit(1)
    return result


def check_git_clean():
    """确保本地工作区已提交（避免本地改动和远程冲突）。"""
    r = subprocess.run("git status --short", shell=True, capture_output=True, text=True)
    if r.stdout.strip():
        print("⚠️  本地有未提交的改动，请先 commit 再更新：")
        print(r.stdout)
        print("或使用 git stash 暂存后再试。")
        sys.exit(1)


def pull_code():
    """拉取最新代码。"""
    print("\n📥 拉取最新代码...")
    run_remote("git fetch origin && git reset --hard origin/main 2>/dev/null || git reset --hard origin/master")
    # 显示更新了哪些文件
    run_remote("git log --oneline -5", check=False)


def update_backend():
    """更新后端：装依赖 → 重启服务 → 健康检查。"""
    print("\n🔧 更新后端依赖...")
    pip = f"{VENV}/pip" if VENV else f"{PYTHON} -m pip"
    run_remote(f"{pip} install -r requirements.txt")

    print("\n🔄 重启后端服务...")
    run_remote(f"sudo systemctl restart {BACKEND_SERVICE}")

    # 等待服务启动 + 健康检查
    print("\n⏳ 等待服务启动...")
    run_remote("sleep 3")
    port = "8000"
    result = run_remote(f"curl -s -o /dev/null -w '%{{http_code}}' http://127.0.0.1:{port}/api/auth/me",
                        check=False)
    code = result.stdout.strip() if result.stdout else "000"
    if code in ("200", "401"):
        print(f"✅ 后端服务正常 (HTTP {code})")
    else:
        print(f"⚠️  后端可能未正常启动 (HTTP {code})，查看日志:")
        run_remote(f"sudo journalctl -u {BACKEND_SERVICE} --no-pager -n 30", check=False)


def update_frontend():
    """更新前端：装依赖 → 构建。"""
    print("\n🎨 构建前端...")
    run_remote("cd frontend && npm install --no-audit --no-fund")
    run_remote("cd frontend && npm run build")
    print("✅ 前端构建完成（dist 目录已更新）")


def show_status():
    """显示服务状态。"""
    print("\n📊 服务状态:")
    run_remote(f"sudo systemctl status {BACKEND_SERVICE} --no-pager -l", check=False)


def main():
    parser = argparse.ArgumentParser(description="远程更新阿里云服务器上的项目")
    parser.add_argument("target", nargs="?", default="all",
                        choices=["all", "backend", "frontend"],
                        help="更新目标: all(默认) / backend / frontend")
    args = parser.parse_args()

    print(f"🚀 远程更新 → {SSH_HOST}:{REMOTE_DIR}")
    print(f"   目标: {args.target}")

    check_git_clean()

    pull_code()

    if args.target in ("all", "backend"):
        update_backend()
    if args.target in ("all", "frontend"):
        update_frontend()

    show_status()
    print("\n🎉 更新完成！")


if __name__ == "__main__":
    main()
