"""Generic credentials in Windows Credential Manager.

Entries use the same layout as the `keyring` package (target = service name,
UTF-16 secret), so a client can read them with keyring.get_password().
"""
from __future__ import annotations

import ctypes
import os
from ctypes import wintypes


ASSISTANT_TOKEN = ("ZoomHub-AssistantApi", "work-assistant")
OPENAI_KEY = ("ZoomHub-OpenAI", "api-key")

_GENERIC = 1
_PERSIST_LOCAL_MACHINE = 2
_NOT_FOUND = 1168


class _Credential(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_char)), ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR),
    ]


def _api():
    if os.name != "nt":
        raise RuntimeError("Windows Credential Manager is only available on Windows.")
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    api.CredReadW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(_Credential)),
    ]
    api.CredWriteW.argtypes = [ctypes.POINTER(_Credential), wintypes.DWORD]
    api.CredFree.argtypes = [ctypes.c_void_p]
    api.CredFree.restype = None
    return api


def read_credential(entry: tuple[str, str]) -> str | None:
    api = _api()
    pointer = ctypes.POINTER(_Credential)()
    if not api.CredReadW(entry[0], _GENERIC, 0, ctypes.byref(pointer)):
        error = ctypes.get_last_error()
        if error == _NOT_FOUND:
            return None
        raise ctypes.WinError(error)
    try:
        item = pointer.contents
        return ctypes.string_at(item.CredentialBlob, item.CredentialBlobSize).decode("utf-16-le")
    finally:
        api.CredFree(pointer)


def write_credential(entry: tuple[str, str], secret: str) -> None:
    api = _api()
    blob = secret.encode("utf-16-le")
    buffer = ctypes.create_string_buffer(blob, len(blob))
    item = _Credential()
    item.Type = _GENERIC
    item.TargetName = entry[0]
    item.UserName = entry[1]
    item.CredentialBlobSize = len(blob)
    item.CredentialBlob = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))
    item.Persist = _PERSIST_LOCAL_MACHINE
    if not api.CredWriteW(ctypes.byref(item), 0):
        raise ctypes.WinError(ctypes.get_last_error())
