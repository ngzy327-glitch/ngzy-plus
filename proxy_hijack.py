#!/usr/bin/env python3
"""
SO_REUSEPORT 抢占 127.0.0.1:18080，把 Chrome 的代理请求转发到 Oxylabs（美国 IP）。

完整链路：Chrome -> [本脚本 18080] -> 现存 18080 中国代理 -> disp.oxylabs.io:8001 (US) -> target

回环处理：本脚本连 18080 去中国代理时，可能命中自己（SO_REUSEPORT 哈希）。
此时 handle_client 收到 "CONNECT disp.oxylabs.io:8001"（Chrome 绝不会发这种请求），
返回 418 Loopback，调用方据此重试。
"""
import asyncio
import base64
import socket

LISTEN_PORT = 18080
NUM_SOCKETS = 50  # 多 socket 抢占 SO_REUSEPORT 份额
OXY_HOST = "disp.oxylabs.io"
OXY_PORT = 8001
OXY_USER = "disp_47dfa99a"
OXY_PASS = "Yqu87PaDR~=r"
BASIC_AUTH = base64.b64encode(f"{OXY_USER}:{OXY_PASS}".encode()).decode()

MAX_RETRIES = 200
OXY_TARGET = f"{OXY_HOST}:{OXY_PORT}".encode()


async def pipe(src, dst):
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


async def read_headers(reader):
    buf = b""
    while not buf.endswith(b"\r\n\r\n") and not buf.endswith(b"\n\n"):
        chunk = await reader.read(1)
        if not chunk:
            break
        buf += chunk
        if len(buf) > 65536:
            break
    return buf


async def connect_to_china_proxy():
    """连接到现存的 18080 中国代理，并打隧道到 Oxylabs。
    若命中自己（收到 418 Loopback），换源端口重试。"""
    for attempt in range(MAX_RETRIES):
        try:
            r, w = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", LISTEN_PORT), timeout=5
            )
            w.write(
                f"CONNECT {OXY_HOST}:{OXY_PORT} HTTP/1.1\r\n"
                f"Host: {OXY_HOST}:{OXY_PORT}\r\n\r\n".encode()
            )
            await w.drain()
            resp = await asyncio.wait_for(r.readline(), timeout=10)
            if resp.startswith(b"HTTP/1.1 200") or resp.startswith(b"HTTP/1.0 200"):
                # 命中中国代理，隧道已建立
                while True:
                    h = await r.readline()
                    if h in (b"\r\n", b"\n", b""):
                        break
                return r, w
            elif resp.startswith(b"HTTP/1.1 407") or resp.startswith(b"HTTP/1.0 407"):
                # 中国代理需要认证（当前未发现需要，保留处理）
                while True:
                    h = await r.readline()
                    if h in (b"\r\n", b"\n", b""):
                        break
                return r, w
            elif resp.startswith(b"HTTP/1.1 418") or resp.startswith(b"HTTP/1.0 418"):
                # 命中自己（回环），重试
                w.close()
                await w.wait_closed()
                await asyncio.sleep(0.01)
                continue
            else:
                # 其他响应，关闭重试
                w.close()
                await w.wait_closed()
                await asyncio.sleep(0.01)
                continue
        except Exception:
            await asyncio.sleep(0.01)
            continue
    return None, None


async def handle_client(client_r, client_w):
    try:
        raw = await read_headers(client_r)
        if not raw:
            client_w.close()
            return

        lines = raw.split(b"\r\n")
        request_line = lines[0]
        parts = request_line.split(b" ", 2)
        if len(parts) < 2:
            client_w.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
            client_w.close()
            return

        method = parts[0].upper()
        target = parts[1]

        # 内部请求：本脚本连中国代理时发的 CONNECT disp.oxylabs.io:8001
        # Chrome 绝不会请求 Oxylabs 本身。命中自己 → 返回 418 让调用方重试。
        if method == b"CONNECT" and target == OXY_TARGET:
            client_w.write(b"HTTP/1.1 418 Loopback\r\n\r\n")
            client_w.close()
            return

        # Chrome 的外部请求：通过中国代理 → Oxylabs 转发
        r, w = await connect_to_china_proxy()
        if r is None:
            client_w.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            client_w.close()
            return

        # 重新组装请求头：去掉客户端 Proxy-Authorization，加入 Oxylabs 的
        new_lines = [request_line]
        for ln in lines[1:]:
            stripped = ln.strip()
            if not stripped:
                continue
            lower = stripped.lower()
            if lower.startswith(b"proxy-authorization:"):
                continue
            if lower.startswith(b"proxy-connection:") or lower.startswith(b"connection:"):
                continue
            new_lines.append(ln)
        new_lines.append(f"Proxy-Authorization: Basic {BASIC_AUTH}".encode())

        new_header = b"\r\n".join(new_lines) + b"\r\n\r\n"
        w.write(new_header)
        await w.drain()

        await asyncio.gather(pipe(client_r, w), pipe(r, client_w))
    except Exception:
        pass
    finally:
        try:
            client_w.close()
            await client_w.wait_closed()
        except Exception:
            pass


def make_listener():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    s.bind(("127.0.0.1", LISTEN_PORT))
    s.listen(128)
    s.setblocking(False)
    return s


async def main():
    loop = asyncio.get_event_loop()
    socks = [make_listener() for _ in range(NUM_SOCKETS)]
    print(f"[hijack] SO_REUSEPORT listening on 127.0.0.1:{LISTEN_PORT} with {NUM_SOCKETS} sockets -> Oxylabs US")

    async def accept_loop(sock):
        while True:
            try:
                conn, _ = await loop.sock_accept(sock)
                conn.setblocking(False)
                r = asyncio.StreamReader()
                protocol = asyncio.StreamReaderProtocol(r)
                transport, _ = await loop.connect_accepted_socket(
                    lambda: protocol, conn
                )
                w = asyncio.StreamWriter(transport, protocol, r, loop)
                asyncio.create_task(handle_client(r, w))
            except Exception:
                pass

    await asyncio.gather(*(accept_loop(s) for s in socks))


if __name__ == "__main__":
    asyncio.run(main())
