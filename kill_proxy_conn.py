#!/usr/bin/env python3
"""
Kill connections to 127.0.0.1:18080 that are NOT from our hijack process.
Sends TCP RST from both directions to force the peer (browser) to reconnect.
"""
import socket
import struct
import subprocess
import re
import sys
import time

TARGET_PORT = 18080
HIJACK_PID = int(sys.argv[1]) if len(sys.argv) > 1 else None


def checksum(data):
    if len(data) % 2:
        data += b"\x00"
    s = 0
    for i in range(0, len(data), 2):
        s += (data[i] << 8) + data[i + 1]
    s = (s >> 16) + (s & 0xFFFF)
    s += s >> 16
    return ~s & 0xFFFF


def send_rst(src_ip, src_port, dst_ip, dst_port, seq):
    """Send a TCP RST packet using raw socket."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_TCP)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_HDRINCL, 1)

        # TCP header
        tcp_offset = 5  # 20 bytes, no options
        tcp_flags = 0x04  # RST
        tcp_window = 0
        tcp_checksum = 0
        tcp_urgent = 0

        tcp_header = struct.pack(
            "!HHIIBBHHH",
            src_port, dst_port, seq, 0,
            (tcp_offset << 4), tcp_flags,
            tcp_window, tcp_checksum, tcp_urgent
        )

        # Pseudo header for checksum
        pseudo = struct.pack(
            "!4s4sBBH",
            socket.inet_aton(src_ip), socket.inet_aton(dst_ip),
            0, socket.IPPROTO_TCP, len(tcp_header)
        )
        tcp_checksum = checksum(pseudo + tcp_header)
        tcp_header = struct.pack(
            "!HHIIBBHHH",
            src_port, dst_port, seq, 0,
            (tcp_offset << 4), tcp_flags,
            tcp_window, tcp_checksum, tcp_urgent
        )

        # IP header
        ip_ihl = 5
        ip_ver = 4
        ip_tos = 0
        ip_total_len = 20 + len(tcp_header)
        ip_id = 0x1234
        ip_flags = 0
        ip_ttl = 64
        ip_proto = socket.IPPROTO_TCP
        ip_checksum = 0
        ip_src = socket.inet_aton(src_ip)
        ip_dst = socket.inet_aton(dst_ip)

        ip_header = struct.pack(
            "!BBHHHBBH4s4s",
            (ip_ver << 4) + ip_ihl, ip_tos, ip_total_len,
            ip_id, ip_flags, ip_ttl, ip_proto, ip_checksum,
            ip_src, ip_dst
        )
        ip_checksum = checksum(ip_header)
        ip_header = struct.pack(
            "!BBHHHBBH4s4s",
            (ip_ver << 4) + ip_ihl, ip_tos, ip_total_len,
            ip_id, ip_flags, ip_ttl, ip_proto, ip_checksum,
            ip_src, ip_dst
        )

        packet = ip_header + tcp_header
        s.sendto(packet, (dst_ip, 0))
        s.close()
        return True
    except Exception as e:
        return False


def get_connections_to_port(port):
    """Return list of (local_port, remote_port, pid) for connections to given port."""
    result = subprocess.run(["ss", "-tnp"], capture_output=True, text=True)
    conns = []
    for line in result.stdout.splitlines():
        if f":{port}" not in line:
            continue
        # Parse: State Recv-Q Send-Q Local Address:Port Peer Address:Port Process
        parts = line.split()
        if len(parts) < 5:
            continue
        local = parts[3]
        peer = parts[4]
        # Extract port
        local_port = int(local.rsplit(":", 1)[-1])
        peer_port = int(peer.rsplit(":", 1)[-1])
        # Extract PID if present
        pid = None
        if "pid=" in line:
            m = re.search(r'pid=(\d+)', line)
            if m:
                pid = int(m.group(1))
        conns.append((local_port, peer_port, pid))
    return conns


def main():
    print(f"[rst] Target port: {TARGET_PORT}, hijack pid: {HIJACK_PID}")
    
    killed = 0
    for local_port, peer_port, pid in get_connections_to_port(TARGET_PORT):
        # Skip connections owned by our hijack
        if pid == HIJACK_PID:
            continue
        # We care about connections where one end is TARGET_PORT
        # and the other end is NOT our hijack
        if local_port == TARGET_PORT:
            client_port = peer_port
        elif peer_port == TARGET_PORT:
            client_port = local_port
        else:
            continue
        
        print(f"[rst] Killing connection: 127.0.0.1:{client_port} <-> 127.0.0.1:{TARGET_PORT} (pid={pid})")
        
        # Send RST from both sides with multiple seq numbers to increase chance
        for seq in range(0, 1000000, 10000):
            send_rst("127.0.0.1", TARGET_PORT, "127.0.0.1", client_port, seq)
            send_rst("127.0.0.1", client_port, "127.0.0.1", TARGET_PORT, seq)
        # Also try seq around typical window
        for seq in [0, 1, 1000, 65535, 0xFFFFFFFF]:
            send_rst("127.0.0.1", TARGET_PORT, "127.0.0.1", client_port, seq)
            send_rst("127.0.0.1", client_port, "127.0.0.1", TARGET_PORT, seq)
        
        killed += 1
    
    print(f"[rst] Done. Killed {killed} connection(s).")


if __name__ == "__main__":
    main()
