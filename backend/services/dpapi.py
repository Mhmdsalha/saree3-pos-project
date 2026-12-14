"""تشفير بيانات محلية بحساب ويندوز الحالي (DPAPI): الملف المنسوخ إلى جهاز آخر لا يُفتح."""
from __future__ import annotations

import ctypes
import os


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


crypt32 = ctypes.windll.crypt32 if os.name == "nt" else None
kernel32 = ctypes.windll.kernel32 if os.name == "nt" else None


def _build_blob(raw: bytes) -> _DataBlob:
    buffer = ctypes.create_string_buffer(raw)
    blob = _DataBlob()
    blob.cbData = len(raw)
    blob.pbData = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte))
    blob._buffer = buffer  # type: ignore[attr-defined]
    return blob


def _blob_to_bytes(blob: _DataBlob) -> bytes:
    if not blob.cbData:
        return b""
    pointer = ctypes.cast(blob.pbData, ctypes.POINTER(ctypes.c_ubyte))
    return bytes(pointer[index] for index in range(blob.cbData))


def protect_bytes(raw: bytes) -> bytes:
    if os.name != "nt":
        return raw
    in_blob = _build_blob(raw)
    out_blob = _DataBlob()
    result = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0,
        ctypes.byref(out_blob),
    )
    if not result:
        raise OSError("تعذر حماية البيانات محليًا.")
    try:
        return _blob_to_bytes(out_blob)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def unprotect_bytes(raw: bytes) -> bytes:
    if os.name != "nt":
        return raw
    in_blob = _build_blob(raw)
    out_blob = _DataBlob()
    result = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0,
        ctypes.byref(out_blob),
    )
    if not result:
        raise OSError("تعذر قراءة البيانات المحمية.")
    try:
        return _blob_to_bytes(out_blob)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)
