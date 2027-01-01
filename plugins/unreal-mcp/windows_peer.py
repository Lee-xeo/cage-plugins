"""Find the Windows process owning the peer of a connected loopback socket."""

import ctypes as c
import ntpath
import socket
import struct
import sys
from ctypes import wintypes as w


class TcpRow4(c.Structure):
    _fields_ = [
        (name, w.DWORD) for name in (
            "state", "local_address", "local_port", "remote_address", "remote_port", "pid"
        )
    ]


class TcpRow6(c.Structure):
    _fields_ = [
        ("local_address", c.c_ubyte * 16),
        ("local_scope", w.DWORD),
        ("local_port", w.DWORD),
        ("remote_address", c.c_ubyte * 16),
        ("remote_scope", w.DWORD),
        ("remote_port", w.DWORD),
        ("state", w.DWORD),
        ("pid", w.DWORD),
    ]


def tcp_rows(family):
    get_table = c.WinDLL("iphlpapi").GetExtendedTcpTable
    get_table.argtypes = (c.c_void_p, c.POINTER(w.DWORD), w.BOOL, w.DWORD, c.c_int, w.DWORD)
    get_table.restype = w.DWORD
    size = w.DWORD()
    buffer = None
    for _ in range(4):
        # TCP_TABLE_OWNER_PID_CONNECTIONS
        status = get_table(buffer, c.byref(size), False, family, 4, 0)
        if status == 0:
            row_type = TcpRow4 if family == socket.AF_INET else TcpRow6
            count = w.DWORD.from_buffer_copy(buffer).value
            return (row_type * count).from_buffer_copy(buffer, c.sizeof(w.DWORD))
        if status != 122:  # ERROR_INSUFFICIENT_BUFFER
            break
        buffer = c.create_string_buffer(size.value)
    raise OSError("Unable to inspect the local TCP connection.")


def process_name(pid):
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
    kernel.OpenProcess.restype = w.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = (w.HANDLE, w.DWORD, w.LPWSTR, c.POINTER(w.DWORD))
    kernel.QueryFullProcessImageNameW.restype = w.BOOL
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    kernel.CloseHandle.restype = w.BOOL
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        raise OSError("Unable to inspect the process serving the editor connection.")
    try:
        length = w.DWORD(32768)
        image = c.create_unicode_buffer(length.value)
        if not kernel.QueryFullProcessImageNameW(handle, 0, image, c.byref(length)):
            raise OSError("Unable to inspect the process serving the editor connection.")
        return ntpath.basename(image.value)
    finally:
        kernel.CloseHandle(handle)


def packed_address(value):
    return struct.pack("=I", value) if isinstance(value, int) else bytes(value)


def peer_process(connection):
    if sys.platform != "win32":
        raise OSError("Unreal Editor connection verification requires Windows.")
    family = connection.family
    local_ip, local_port = connection.getsockname()[:2]
    peer_ip, peer_port = connection.getpeername()[:2]
    local_address = socket.inet_pton(family, local_ip)
    peer_address = socket.inet_pton(family, peer_ip)
    for row in tcp_rows(family):
        # The peer sees our local endpoint as its remote endpoint.
        if (
            row.state == 5  # MIB_TCP_STATE_ESTAB
            and socket.ntohs(row.local_port & 0xFFFF) == peer_port
            and socket.ntohs(row.remote_port & 0xFFFF) == local_port
            and packed_address(row.local_address) == peer_address
            and packed_address(row.remote_address) == local_address
        ):
            return process_name(row.pid)
    raise OSError("Unable to verify the process serving the editor connection.")
