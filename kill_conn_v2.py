#!/usr/bin/env python3
"""
Kill an established TCP connection on loopback by:
1. Sending a probe ACK to elicit a challenge ACK (reveals rcv_nxt)
2. Sending a RST with the correct sequence number
"""
import socket
import struct
import time

BROWSER_PORT = 36934
PROXY_PORT = 18080
SRC_IP = "127.0.0.1"
DST_IP = "127.0.0.1"


def checksum(data):
    if len(data) % 2:
        data += b"\x00"
    s = 0
    for i in range(0, len(data), 2):
        s += (data[i] << 8) + data[i + 1]
    while s >> 16:
        s = (s >> 16) + (s & 0xFFFF)
    return ~s & 0xFFFF


def build_tcp_packet(src_port, dst_port, seq, ack, flags, window=65535):
    tcp_offset = 5
    tcp_header = struct.pack(
        "!HHIIBBHHH",
        src_port, dst_port, seq, ack,
        (tcp_offset << 4), flags,
        window, 0, 0
    )
    pseudo = struct.pack(
        "!4s4sBBH",
        socket.inet_aton(SRC_IP), socket.inet_aton(DST_IP),
        0, socket.IPPROTO_TCP, len(tcp_header)
    )
    cksum = checksum(pseudo + tcp_header)
    tcp_header = struct.pack(
        "!HHIIBBHHH",
        src_port, dst_port, seq, ack,
        (tcp_offset << 4), flags,
        window, cksum, 0
    )

    ip_header = struct.pack(
        "!BBHHHBBH4s4s",
        0x45, 0, 20 + len(tcp_header),
        0x1234, 0, 64, socket.IPPROTO_TCP, 0,
        socket.inet_aton(SRC_IP), socket.inet_aton(DST_IP)
    )
    ip_cksum = checksum(ip_header)
    ip_header = struct.pack(
        "!BBHHHBBH4s4s",
        0x45, 0, 20 + len(tcp_header),
        0x1234, 0, 64, socket.IPPROTO_TCP, ip_cksum,
        socket.inet_aton(SRC_IP), socket.inet_aton(DST_IP)
    )
    return ip_header + tcp_header


def send_packet(sock, packet):
    sock.sendto(packet, (DST_IP, 0))


def main():
    # Create raw socket for sending
    send_sock = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_TCP)
    send_sock.setsockopt(socket.IPPROTO_IP, socket.IP_HDRINCL, 1)

    # Create raw socket for receiving challenge ACKs
    recv_sock = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_TCP)
    recv_sock.bind(("127.0.0.1", 0))
    recv_sock.settimeout(2)

    print(f"[kill] Probing connection {SRC_IP}:{PROXY_PORT} -> {DST_IP}:{BROWSER_PORT}")

    # Step 1: Send a probe ACK to get a challenge ACK
    # Send from proxy to browser with arbitrary seq
    probe = build_tcp_packet(PROXY_PORT, BROWSER_PORT, seq=0, ack=0, flags=0x10)  # ACK flag
    send_packet(send_sock, probe)

    # Listen for challenge ACK from browser
    challenge_seq = None
    try:
        while True:
            data, addr = recv_sock.recvfrom(65535)
            # Parse IP header (20 bytes for IPv4)
            ip_hdr = data[:20]
            proto = ip_hdr[9]
            if proto != 6:
                continue
            tcp_hdr = data[20:40]
            src_port, dst_port, seq, ack_seq, offset, flags = struct.unpack("!HHIIBB", tcp_hdr[:14])
            window = struct.unpack("!H", tcp_hdr[14:16])[0]
            # We want a packet from BROWSER_PORT to PROXY_PORT
            if src_port == BROWSER_PORT and dst_port == PROXY_PORT:
                print(f"[kill] Got response: seq={seq} ack={ack_seq} flags={flags:#x} window={window}")
                # This is the browser's response. The ack_seq is what the browser expects next from us.
                challenge_seq = ack_seq
                break
    except socket.timeout:
        print("[kill] No challenge ACK received, trying RST with guessed seq")

    if challenge_seq is not None:
        print(f"[kill] Got challenge ack_seq={challenge_seq}, sending RST with that seq")
        # Send RST from proxy to browser with seq = ack_seq (which is rcv_nxt on browser side)
        rst = build_tcp_packet(PROXY_PORT, BROWSER_PORT, seq=challenge_seq, ack=0, flags=0x04)
        send_packet(send_sock, rst)
        print("[kill] RST sent")
    else:
        # Fallback: try many sequence numbers
        print("[kill] Trying RST with many seq numbers...")
        for seq in range(0, 0xFFFFFFFF, 65536):
            rst = build_tcp_packet(PROXY_PORT, BROWSER_PORT, seq=seq, ack=0, flags=0x04)
            send_packet(send_sock, rst)
        print("[kill] Done sending RSTs")

    # Also send RST from browser side to proxy side
    print("[kill] Also trying from browser side...")
    for seq in range(0, 0xFFFFFFFF, 65536):
        rst = build_tcp_packet(BROWSER_PORT, PROXY_PORT, seq=seq, ack=0, flags=0x04)
        send_packet(send_sock, rst)

    send_sock.close()
    recv_sock.close()
    print("[kill] Done")


if __name__ == "__main__":
    main()
