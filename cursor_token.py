"""Decode the access token Cursor keeps with Electron safeStorage.

Since 3.30 Cursor stores cursorAuth/accessToken in state.vscdb as
``cursor-safe-storage:v1:<base64>``. The base64 part is Electron's
safeStorage blob for Windows: ``v10`` + 12-byte nonce + AES-256-GCM
ciphertext + 16-byte tag. The AES key sits in Cursor's ``Local State`` under
os_crypt.encrypted_key, prefixed with ``DPAPI`` and protected by DPAPI for
the signed-in Windows user.

Only reading is done here: nothing is written back to Cursor, and the
refresh token is never touched. Windows' own DPAPI and BCrypt do the
cryptography, so the widget needs no extra package.
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
from ctypes import wintypes
from pathlib import Path

PREFIX = "cursor-safe-storage:v1:"
_BLOB_VERSION = b"v10"
_KEY_PREFIX = b"DPAPI"
_NONCE = 12
_TAG = 16


def local_state_path() -> Path:
    return Path(os.environ.get("APPDATA", "")) / "Cursor" / "Local State"


def is_encrypted(value: str) -> bool:
    return value.startswith(PREFIX)


def decode_token(value: str, local_state: Path | None = None) -> str:
    """Return the plain token; a value without the prefix is returned as is."""
    if not is_encrypted(value):
        return value
    blob = base64.b64decode(value[len(PREFIX):], validate=True)
    if not blob.startswith(_BLOB_VERSION) or len(blob) < len(_BLOB_VERSION) + _NONCE + _TAG:
        raise ValueError("unknown Cursor safeStorage blob")
    body = blob[len(_BLOB_VERSION):]
    nonce, data, tag = body[:_NONCE], body[_NONCE:-_TAG], body[-_TAG:]
    key = bytearray(read_key(local_state or local_state_path()))
    try:
        return aes_gcm(bytes(key), nonce, data, tag).decode("utf-8")
    finally:
        key[:] = bytes(len(key))


def read_key(local_state: Path) -> bytes:
    state = json.loads(local_state.read_text(encoding="utf-8"))
    sealed = base64.b64decode(state["os_crypt"]["encrypted_key"])
    if not sealed.startswith(_KEY_PREFIX):
        raise ValueError("Cursor key is not DPAPI-protected")
    key = dpapi(sealed[len(_KEY_PREFIX):], protect=False)
    if len(key) != 32:
        raise ValueError("Cursor key has an unexpected length")
    return key


# Structures are defined once at import: ctypes keeps every pointer type it
# makes for the life of the process (see tests/test_win32_calls.py).
class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


class _AuthInfo(ctypes.Structure):
    # BCRYPT_AUTHENTICATED_CIPHER_MODE_INFO
    _fields_ = [
        ("cbSize", wintypes.ULONG), ("dwInfoVersion", wintypes.ULONG),
        ("pbNonce", ctypes.c_void_p), ("cbNonce", wintypes.ULONG),
        ("pbAuthData", ctypes.c_void_p), ("cbAuthData", wintypes.ULONG),
        ("pbTag", ctypes.c_void_p), ("cbTag", wintypes.ULONG),
        ("pbMacContext", ctypes.c_void_p), ("cbMacContext", wintypes.ULONG),
        ("cbAAD", wintypes.ULONG), ("cbData", ctypes.c_ulonglong), ("dwFlags", wintypes.ULONG),
    ]


_APIS: dict[str, ctypes.WinDLL] = {}


def _crypt32() -> ctypes.WinDLL:
    if "crypt32" not in _APIS:
        api = ctypes.WinDLL("crypt32", use_last_error=True)
        for name in ("CryptUnprotectData", "CryptProtectData"):
            fn = getattr(api, name)
            fn.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                           ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
            fn.restype = wintypes.BOOL
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        _APIS["crypt32"], _APIS["kernel32"] = api, kernel
    return _APIS["crypt32"]


def _bcrypt() -> ctypes.WinDLL:
    if "bcrypt" not in _APIS:
        api = ctypes.WinDLL("bcrypt")
        handle = ctypes.c_void_p
        api.BCryptOpenAlgorithmProvider.argtypes = [ctypes.POINTER(handle), wintypes.LPCWSTR,
                                                    wintypes.LPCWSTR, wintypes.ULONG]
        api.BCryptSetProperty.argtypes = [handle, wintypes.LPCWSTR, ctypes.c_void_p, wintypes.ULONG,
                                          wintypes.ULONG]
        api.BCryptGenerateSymmetricKey.argtypes = [handle, ctypes.POINTER(handle), ctypes.c_void_p,
                                                   wintypes.ULONG, ctypes.c_char_p, wintypes.ULONG,
                                                   wintypes.ULONG]
        for name in ("BCryptDecrypt", "BCryptEncrypt"):
            getattr(api, name).argtypes = [handle, ctypes.c_char_p, wintypes.ULONG, ctypes.POINTER(_AuthInfo),
                                           ctypes.c_void_p, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG,
                                           ctypes.POINTER(wintypes.ULONG), wintypes.ULONG]
        api.BCryptDestroyKey.argtypes = [handle]
        api.BCryptCloseAlgorithmProvider.argtypes = [handle, wintypes.ULONG]
        for name in ("BCryptOpenAlgorithmProvider", "BCryptSetProperty", "BCryptGenerateSymmetricKey",
                     "BCryptDecrypt", "BCryptEncrypt", "BCryptDestroyKey", "BCryptCloseAlgorithmProvider"):
            getattr(api, name).restype = ctypes.c_long
        _APIS["bcrypt"] = api
    return _APIS["bcrypt"]


def dpapi(data: bytes, protect: bool) -> bytes:
    api = _crypt32()
    buf = ctypes.create_string_buffer(data, len(data))
    src = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = _Blob()
    call = api.CryptProtectData if protect else api.CryptUnprotectData
    if not call(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out)):
        raise OSError(ctypes.get_last_error(), "DPAPI call failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        _APIS["kernel32"].LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def aes_gcm(key: bytes, nonce: bytes, data: bytes, tag: bytes | None = None) -> bytes:
    """AES-GCM without associated data. With ``tag`` it decrypts and checks
    the tag; without it, it encrypts and returns ciphertext + tag."""
    api = _bcrypt()
    alg, handle = ctypes.c_void_p(), ctypes.c_void_p()

    def check(status: int, what: str) -> None:
        if status != 0:
            raise OSError(f"{what} failed (0x{status & 0xFFFFFFFF:08X})")

    check(api.BCryptOpenAlgorithmProvider(ctypes.byref(alg), "AES", None, 0), "BCryptOpenAlgorithmProvider")
    try:
        mode = ctypes.create_unicode_buffer("ChainingModeGCM")
        check(api.BCryptSetProperty(alg, "ChainingMode", mode, ctypes.sizeof(mode), 0), "BCryptSetProperty")
        check(api.BCryptGenerateSymmetricKey(alg, ctypes.byref(handle), None, 0, key, len(key), 0),
              "BCryptGenerateSymmetricKey")
        try:
            nonce_buf = ctypes.create_string_buffer(nonce, len(nonce))
            tag_buf = ctypes.create_string_buffer(tag if tag is not None else bytes(_TAG), _TAG)
            info = _AuthInfo(cbSize=ctypes.sizeof(_AuthInfo), dwInfoVersion=1,
                             pbNonce=ctypes.addressof(nonce_buf), cbNonce=len(nonce),
                             pbTag=ctypes.addressof(tag_buf), cbTag=_TAG)
            out = ctypes.create_string_buffer(max(len(data), 1))
            done = wintypes.ULONG()
            call = api.BCryptDecrypt if tag is not None else api.BCryptEncrypt
            check(call(handle, data, len(data), ctypes.byref(info), None, 0, out, len(data),
                       ctypes.byref(done), 0), "BCryptDecrypt" if tag is not None else "BCryptEncrypt")
            result = out.raw[:done.value]
            ctypes.memset(out, 0, len(out))
            return result if tag is not None else result + tag_buf.raw
        finally:
            api.BCryptDestroyKey(handle)
    finally:
        api.BCryptCloseAlgorithmProvider(alg, 0)
