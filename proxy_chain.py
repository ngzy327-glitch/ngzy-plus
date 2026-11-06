#!/usr/bin/env python3
"""
双层 HTTP 代理转发器：
  Browser -> [本脚本 127.0.0.1:8888] -> 127.0.0.1:18080 -> disp.oxylabs.io:8001 (US) -> target

支持 HTTP (GET http://...) 和 HTTPS (CONNECT host:443)。
"""
import asyncio
import base64
import sys

LISTEN_HOST = "0.0.0.0"
LISTEN_PORT = 8888

LOCAL_PROXY_HOST = "127.0.0.1"
LOCAL_PROXY_PORT = 18080

OXY_HOST = "disp.oxylabs.io"
OXY_PORT = 8001
OXY_USER = "disp_47dfa99a"
OXY_PASS = "Yqu87PaDR~=r"

BASIC_AUTH = base64.b64encode(f"{OXY_USER}:{OXY_PASS}".encode()).decode()


async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter):
    try:
        while True:
            data = await src.read(65536)
            if not data:
                break
            dst.write(data)
            await dst.drain()
    except Exception:
        pass
    finally:
        try:
            dst.close()
            await dst.wait_closed()
        except Exception:
            pass


async def read_headers(reader: asyncio.StreamReader):
    """读取直到 \r\n\r\n，返回字节。"""
    buf = b""
    while not buf.endswith(b"\r\n\r\n") and not buf.endswith(b"\n\n"):
        chunk = await reader.read(1)
        if not chunk:
            break
        buf += chunk
        if len(buf) > 65536:
            break
    return buf


async def handle_client(client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter):
    try:
        # 1. 读取客户端请求行 + 头
        raw = await read_headers(client_r)
        if not raw:
            client_w.close()
            return

        header_block = raw
        lines = header_block.split(b"\r\n")
        if len(lines) < 1:
            client_w.close()
            return

        request_line = lines[0]
        parts = request_line.split(b" ", 2)
        if len(parts) < 2:
            client_w.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
            client_w.close()
            return

        method = parts[0].upper()
        target = parts[1]

        # 2. 连接到本地代理并打隧道到 Oxylabs
        try:
            lp_r, lp_w = await asyncio.open_connection(LOCAL_PROXY_HOST, LOCAL_PROXY_PORT)
        except Exception as e:
            sys.stderr.write(f"[chain] cannot connect to local proxy: {e}\n")
            client_w.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            client_w.close()
            return

        connect_req = (
            f"CONNECT {OXY_HOST}:{OXY_PORT} HTTP/1.1\r\n"
            f"Host: {OXY_HOST}:{OXY_PORT}\r\n"
            f"Proxy-Connection: keep-alive\r\n\r\n"
        ).encode()
        lp_w.write(connect_req)
        await lp_w.drain()

        resp_line = await lp_r.readline()
        # 吃掉本地代理的响应头
        while True:
            h = await lp_r.readline()
            if h in (b"\r\n", b"\n", b""):
                break

        if b"200" not in resp_line:
            sys.stderr.write(f"[chain] tunnel to oxylabs failed: {resp_line!r}\n")
            client_w.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            lp_w.close()
            client_w.close()
            return

        # 3. 现在 lp_r/lp_w 是直通 Oxylabs 的隧道，向 Oxylabs 发原始请求并注入认证
        # 重新组装请求头：加入 Proxy-Authorization
        new_lines = [request_line]
        has_host = False
        has_auth = False
        for ln in lines[1:]:
            stripped = ln.strip()
            if not stripped:
                continue
            lower = stripped.lower()
            if lower.startswith(b"proxy-authorization:"):
                has_auth = True
                new_lines.append(ln)
                continue
            if lower.startswith(b"host:"):
                has_host = True
                new_lines.append(ln)
                continue
            # 去掉可能干扰的头
            if lower.startswith(b"proxy-connection:") or lower.startswith(b"connection:"):
                continue
            new_lines.append(ln)

        if not has_auth:
            new_lines.append(f"Proxy-Authorization: Basic {BASIC_AUTH}".encode())

        # 对于 CONNECT 请求，请求头里没有 Host 是正常的，Oxylabs 会用请求行的 host
        new_header = b"\r\n".join(new_lines) + b"\r\n\r\n"
        lp_w.write(new_header)
        await lp_w.drain()

        # 4. 双向转发
        await asyncio.gather(
            pipe(client_r, lp_w),
            pipe(lp_r, client_w),
        )
    except Exception as e:
        sys.stderr.write(f"[chain] error: {e}\n")
    finally:
        try:
            client_w.close()
            await client_w.wait_closed()
        except Exception:
            pass


async def main():
    server = await asyncio.start_server(handle_client, LISTEN_HOST, LISTEN_PORT)
    sys.stderr.write(f"[chain] listening on {LISTEN_HOST}:{LISTEN_PORT}\n")
    sys.stderr.flush()
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
