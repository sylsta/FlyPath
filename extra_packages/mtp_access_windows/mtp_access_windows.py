"""
mtp_access_windows.py
=====================
MTP device access on Windows through the native WPD (Windows Portable Devices)
COM API, in pure ``ctypes``: no comtypes, no generated code, nothing written next
to this module at run time.

Public API (same as mtp_access_kio_gvfs.MTPClient, plus writing)::

    client = MTPClient()
    client.list_devices()                           -> ['DJI RC 2']
    client.get_display_name('DJI RC 2')             -> 'DJI RC 2'
    client.list_folder('DJI RC 2', '')              -> ['Internal shared storage']
    client.list_folder('DJI RC 2', 'Internal shared storage/DCIM') -> [...]
    client.stat('DJI RC 2', 'Internal shared storage/DCIM')        -> (True, None, 1764950100.0)
    client.copy_from_device_to_exact('DJI RC 2', 'Internal shared storage/...', r'C:\\tmp\\...')
    client.get_modification_time('DJI RC 2', 'Internal shared storage/.../a.kmz') -> 1764950100.0
    client.copy_to_device(r'C:\\tmp\\a.kmz', 'DJI RC 2', 'Internal shared storage/.../a.kmz',
                          overwrite=True)
    client.delete('DJI RC 2', 'Internal shared storage/.../old.kmz')
    client.close()

How COM is reached without comtypes
-----------------------------------
A COM object is a pointer to a structure whose first field points to a table of
function pointers, the *vtable*. Every interface starts with the three IUnknown
methods (slot 0 QueryInterface, 1 AddRef, 2 Release), followed by its own
methods in the order of its declaration in the Windows SDK headers
(PortableDeviceApi.h, PortableDeviceTypes.h, objidl.h). A method is called by
reading its address from the vtable and calling it with the object pointer as
first argument. ``_ComPtr`` below does exactly that; the slot numbers are the
``_SLOT_*`` constants, each with the header declaration it comes from.

Getting a slot number or an argument type wrong does not raise a Python
exception: it crashes the process. Every slot and signature is therefore
written once, next to its header declaration, and nowhere else.

Memory rules followed throughout:
  * every interface pointer received is released exactly once (``_ComPtr``
    is a context manager, and ``release()`` is idempotent);
  * every string the API allocates (device ids, object ids, cookies) is freed
    with CoTaskMemFree;
  * every PROPVARIANT filled by the API is cleared with PropVariantClear;
  * PROPVARIANTs FlyPath builds itself point to Python-owned buffers and are
    never cleared: IPortableDeviceValues::SetValue and
    IPortableDevicePropVariantCollection::Add copy the value they are given.

Threads: COM must be initialised in every thread that uses it, and an
MTPClient must be created and used in one thread. MTPClient() initialises COM
for the calling thread when needed (see _co_initialize); thread_init() and
thread_done() remain for callers that manage worker threads themselves.
"""

from __future__ import annotations

import ctypes
import functools
import os
import uuid as _uuid
from collections import namedtuple
from ctypes import (
    POINTER,
    Structure,
    Union,
    byref,
    c_double,
    c_int32,
    c_ubyte,
    c_uint16,
    c_uint32,
    c_uint64,
    c_void_p,
    c_wchar_p,
)
from pathlib import Path

# ---------------------------------------------------------------------------
# Basic COM types
# ---------------------------------------------------------------------------
# Fixed-size integer types are used everywhere instead of c_ulong & co: DWORD
# and ULONG are 32 bits on Windows, while c_ulong is 64 bits on Linux, where
# the unit tests of this module run against fake COM objects.

HRESULT = c_int32               # signed: failures are negative
S_OK = 0
S_FALSE = 1                     # "succeeded, but not entirely" (see each use)
RPC_E_CHANGED_MODE = -0x7FFEFEFA  # 0x80010106: COM already set up in another mode
COINIT_APARTMENTTHREADED = 0x2
CLSCTX_INPROC_SERVER = 0x1
STGM_READ = 0x0
STGC_DEFAULT = 0x0
PORTABLE_DEVICE_DELETE_NO_RECURSION = 0x0
WPD_DEVICE_OBJECT_ID = "DEVICE"     # the root object of every WPD device

_CHUNK = 256 * 1024             # read/write block when the device suggests none


class WPDError(OSError):
    """A WPD/COM call failed. ``hresult`` holds the unsigned HRESULT.

    A subclass of OSError, so callers that already handle I/O errors (FlyPath
    does) handle WPD failures too."""

    def __init__(self, hresult: int, what: str):
        self.hresult = hresult & 0xFFFFFFFF
        super().__init__(f"{what} failed (HRESULT 0x{self.hresult:08X})")


class GUID(Structure):
    """The Windows GUID structure (16 bytes, first three fields little-endian)."""

    _fields_ = [("Data1", c_uint32), ("Data2", c_uint16), ("Data3", c_uint16), ("Data4", c_ubyte * 8)]


def guid(text: str) -> GUID:
    """Build a GUID from its usual text form. uuid's ``bytes_le`` is exactly
    the in-memory layout of a Windows GUID."""
    return GUID.from_buffer_copy(_uuid.UUID(text).bytes_le)


def _guid_bytes(value: GUID) -> bytes:
    """Bytes of a GUID, for comparisons (ctypes structures have no __eq__)."""
    return bytes(value)


class PROPERTYKEY(Structure):
    """A WPD property key: a property set (fmtid) and a property id (pid)."""

    _fields_ = [("fmtid", GUID), ("pid", c_uint32)]


def _key(fmtid: GUID, pid: int) -> PROPERTYKEY:
    key = PROPERTYKEY()
    key.fmtid = fmtid
    key.pid = pid
    return key


class _PropValue(Union):
    """The value part of a PROPVARIANT, as far as WPD needs it."""

    _fields_ = [
        ("pointer", c_void_p),  # VT_LPWSTR (string), VT_CLSID (pointer to a GUID)
        ("uint32", c_uint32),   # VT_UI4
        ("uint64", c_uint64),   # VT_UI8, VT_FILETIME (two DWORDs, low part first)
        ("double", c_double),   # VT_DATE
        ("raw", c_ubyte * 16),  # sets the size: 16 bytes on 64-bit Windows
    ]


class PROPVARIANT(Structure):
    """A PROPVARIANT: type tag, three reserved words, then the value (24 bytes
    on 64-bit Windows, the only Windows QGIS runs on)."""

    _fields_ = [
        ("vt", c_uint16),
        ("reserved1", c_uint16),
        ("reserved2", c_uint16),
        ("reserved3", c_uint16),
        ("value", _PropValue),
    ]


# PROPVARIANT type tags used by WPD (wtypes.h).
VT_EMPTY = 0
VT_DATE = 7
VT_UI4 = 19
VT_UI8 = 21
VT_LPWSTR = 31
VT_FILETIME = 64
VT_CLSID = 72

# ---------------------------------------------------------------------------
# Class and interface ids (PortableDeviceApi.h, PortableDeviceTypes.h)
# ---------------------------------------------------------------------------
# Only objects FlyPath creates itself need their interface id (IID): every
# other interface is handed out by a method that already returns the right
# pointer.

CLSID_PortableDeviceManager = guid("0AF10CEC-2ECD-4B92-9581-34F6AE0637F3")
IID_IPortableDeviceManager = guid("A1567595-4C2F-4574-A6FA-ECEF917B9A40")
CLSID_PortableDevice = guid("728A21C5-3D9E-48D7-9810-864848F0F404")
IID_IPortableDevice = guid("625E2DF8-6392-4CF0-9AD1-3CFA5F17775C")
CLSID_PortableDeviceValues = guid("0C15D503-D017-47CE-9016-7B3F978721CC")
IID_IPortableDeviceValues = guid("6848F6F2-3155-4F86-B6F5-263EEEAB3143")
CLSID_PortableDevicePropVariantCollection = guid("08A99E2F-6D6D-4B80-AF5A-BAF2BCBE4CB9")
IID_IPortableDevicePropVariantCollection = guid("89B2E422-4F1B-4316-BCEF-A44AFEA83EB3")

# ---------------------------------------------------------------------------
# Property keys and GUID values (PortableDevice.h)
# ---------------------------------------------------------------------------

_FMTID_OBJECT = guid("EF6B490D-5CD8-437A-AFFC-DA8B60EE4A3C")  # WPD_OBJECT_PROPERTIES_V1
KEY_PARENT_ID = _key(_FMTID_OBJECT, 3)            # WPD_OBJECT_PARENT_ID, VT_LPWSTR
KEY_NAME = _key(_FMTID_OBJECT, 4)                 # WPD_OBJECT_NAME, VT_LPWSTR
KEY_FORMAT = _key(_FMTID_OBJECT, 6)               # WPD_OBJECT_FORMAT, VT_CLSID
KEY_CONTENT_TYPE = _key(_FMTID_OBJECT, 7)         # WPD_OBJECT_CONTENT_TYPE, VT_CLSID
KEY_SIZE = _key(_FMTID_OBJECT, 11)                # WPD_OBJECT_SIZE, VT_UI8
KEY_ORIGINAL_FILE_NAME = _key(_FMTID_OBJECT, 12)  # WPD_OBJECT_ORIGINAL_FILE_NAME, VT_LPWSTR
KEY_DATE_MODIFIED = _key(_FMTID_OBJECT, 19)       # WPD_OBJECT_DATE_MODIFIED, VT_DATE

# WPD_RESOURCE_DEFAULT: the data of an object (the file contents).
KEY_RESOURCE_DEFAULT = _key(guid("E81E79BE-34F0-41BF-B53F-F1A06AE87842"), 0)

CONTENT_TYPE_FOLDER = guid("27E2E392-A111-48E0-AB0C-E17705A05F85")      # WPD_CONTENT_TYPE_FOLDER
CONTENT_TYPE_FUNCTIONAL = guid("99ED0160-17FF-4C44-9D98-1D7A6F941921")  # ..._FUNCTIONAL_OBJECT (a storage)
CONTENT_TYPE_GENERIC_FILE = guid("0085E0A6-8D34-45D7-BC5C-447E59C73D48")  # ..._GENERIC_FILE
FORMAT_UNSPECIFIED = guid("30000000-AE6C-4804-98BA-C57B46965FE7")       # WPD_OBJECT_FORMAT_UNSPECIFIED

# ---------------------------------------------------------------------------
# Vtable slots
# ---------------------------------------------------------------------------
# Slot = position in the vtable: 0-2 are IUnknown, then the interface's own
# methods in header order. The header declaration of each one used is given.

_SLOT_RELEASE = 2  # IUnknown::Release()

# IPortableDeviceManager (PortableDeviceApi.h)
#   3 GetDevices(LPWSTR *pPnPDeviceIDs, DWORD *pcPnPDeviceIDs)
#   4 RefreshDeviceList()
#   5 GetDeviceFriendlyName(LPCWSTR pszPnPDeviceID, WCHAR *pDeviceFriendlyName, DWORD *pcchDeviceFriendlyName)
_SLOT_MANAGER_GET_DEVICES = 3
_SLOT_MANAGER_GET_FRIENDLY_NAME = 5

# IPortableDevice (PortableDeviceApi.h)
#   3 Open(LPCWSTR pszPnPDeviceID, IPortableDeviceValues *pClientInfo)
#   4 SendCommand(...)
#   5 Content(IPortableDeviceContent **ppContent)
#   6 Capabilities(...)  7 Cancel()
#   8 Close()
_SLOT_DEVICE_OPEN = 3
_SLOT_DEVICE_CONTENT = 5
_SLOT_DEVICE_CLOSE = 8

# IPortableDeviceContent (PortableDeviceApi.h)
#   3 EnumObjects(DWORD dwFlags, LPCWSTR pszParentObjectID, IPortableDeviceValues *pFilter,
#                 IEnumPortableDeviceObjectIDs **ppEnum)
#   4 Properties(IPortableDeviceProperties **ppProperties)
#   5 Transfer(IPortableDeviceResources **ppResources)
#   6 CreateObjectWithPropertiesOnly(...)
#   7 CreateObjectWithPropertiesAndData(IPortableDeviceValues *pValues, IStream **ppData,
#                                       DWORD *pdwOptimalWriteBufferSize, LPWSTR *ppszCookie)
#   8 Delete(DWORD dwOptions, IPortableDevicePropVariantCollection *pObjectIDs,
#            IPortableDevicePropVariantCollection **ppResults)
_SLOT_CONTENT_ENUM_OBJECTS = 3
_SLOT_CONTENT_PROPERTIES = 4
_SLOT_CONTENT_TRANSFER = 5
_SLOT_CONTENT_CREATE_WITH_DATA = 7
_SLOT_CONTENT_DELETE = 8

# IEnumPortableDeviceObjectIDs (PortableDeviceApi.h)
#   3 Next(ULONG cObjects, LPWSTR *pObjIDs, ULONG *pcFetched)
_SLOT_ENUM_NEXT = 3

# IPortableDeviceProperties (PortableDeviceApi.h)
#   3 GetSupportedProperties(...)  4 GetPropertyAttributes(...)
#   5 GetValues(LPCWSTR pszObjectID, IPortableDeviceKeyCollection *pKeys, IPortableDeviceValues **ppValues)
#   6 SetValues(LPCWSTR pszObjectID, IPortableDeviceValues *pValues, IPortableDeviceValues **ppResults)
_SLOT_PROPERTIES_GET_VALUES = 5
_SLOT_PROPERTIES_SET_VALUES = 6

# IPortableDeviceResources (PortableDeviceApi.h)
#   3 GetSupportedResources(...)  4 GetResourceAttributes(...)
#   5 GetStream(LPCWSTR pszObjectID, REFPROPERTYKEY Key, DWORD dwMode,
#               DWORD *pdwOptimalBufferSize, IStream **ppStream)
_SLOT_RESOURCES_GET_STREAM = 5

# IPortableDeviceValues (PortableDeviceTypes.h)
#   3 GetCount(DWORD *pcelt)  4 GetAt(...)
#   5 SetValue(REFPROPERTYKEY key, const PROPVARIANT *pValue)
#   6 GetValue(REFPROPERTYKEY key, PROPVARIANT *pValue)
# Only these two generic methods are used: one pair of slots, already proven by
# the earlier comtypes version of this module, covers strings, GUIDs and numbers.
_SLOT_VALUES_SET_VALUE = 5
_SLOT_VALUES_GET_VALUE = 6

# IPortableDevicePropVariantCollection (PortableDeviceTypes.h)
#   3 GetCount(DWORD *pcElems)  4 GetAt(...)
#   5 Add(const PROPVARIANT *pValue)
_SLOT_COLLECTION_ADD = 5

# ISequentialStream / IStream (objidl.h)
#   3 Read(void *pv, ULONG cb, ULONG *pcbRead)
#   4 Write(const void *pv, ULONG cb, ULONG *pcbWritten)
#   5 Seek  6 SetSize  7 CopyTo
#   8 Commit(DWORD grfCommitFlags)
_SLOT_STREAM_READ = 3
_SLOT_STREAM_WRITE = 4
_SLOT_STREAM_COMMIT = 8

# ---------------------------------------------------------------------------
# ole32 functions
# ---------------------------------------------------------------------------
# Kept behind these small functions so the module imports on any system (the
# DLL is only loaded on first use) and so the tests can replace them.


@functools.lru_cache(maxsize=None)
def _ole32():
    """Load ole32.dll and declare the signatures of the functions used."""
    dll = ctypes.WinDLL("ole32")
    dll.CoInitializeEx.argtypes = [c_void_p, c_uint32]
    dll.CoInitializeEx.restype = HRESULT
    dll.CoUninitialize.argtypes = []
    dll.CoUninitialize.restype = None
    dll.CoCreateInstance.argtypes = [POINTER(GUID), c_void_p, c_uint32, POINTER(GUID), POINTER(c_void_p)]
    dll.CoCreateInstance.restype = HRESULT
    dll.CoTaskMemFree.argtypes = [c_void_p]
    dll.CoTaskMemFree.restype = None
    dll.PropVariantClear.argtypes = [POINTER(PROPVARIANT)]
    dll.PropVariantClear.restype = HRESULT
    return dll


def _co_initialize() -> None:
    """Make sure COM is initialised for the calling thread.

    S_OK: this call initialised it; S_FALSE: it already was, in the same
    (single-threaded apartment) mode, as in the QGIS main thread, where Qt
    initialises COM; RPC_E_CHANGED_MODE: it already was, in multi-threaded
    mode, which WPD also accepts. In all three cases COM is usable. The
    initialisation is deliberately not undone: the thread may use COM again,
    and undoing an initialisation made by Qt would break Qt."""
    hr = _ole32().CoInitializeEx(None, COINIT_APARTMENTTHREADED)
    if hr not in (S_OK, S_FALSE, RPC_E_CHANGED_MODE):
        raise WPDError(hr, "CoInitializeEx")


def _co_uninitialize() -> None:
    _ole32().CoUninitialize()


def _co_create_instance(clsid: GUID, iid: GUID) -> int:
    """Create an in-process COM object and return its interface pointer."""
    out = c_void_p()
    hr = _ole32().CoCreateInstance(byref(clsid), None, CLSCTX_INPROC_SERVER, byref(iid), byref(out))
    if hr != S_OK or not out.value:
        raise WPDError(hr, f"CoCreateInstance({_uuid.UUID(bytes_le=bytes(clsid))})")
    return out.value


def _co_task_mem_free(address) -> None:
    if address:
        _ole32().CoTaskMemFree(address)


def _prop_variant_clear(value: PROPVARIANT) -> None:
    _ole32().PropVariantClear(byref(value))


# ---------------------------------------------------------------------------
# Calling COM methods
# ---------------------------------------------------------------------------

# WINFUNCTYPE (stdcall) only exists on Windows; on 64-bit Windows it is the
# same calling convention as CFUNCTYPE, which the Linux tests use.
_FUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)


@functools.lru_cache(maxsize=None)
def _prototype(restype, argtypes: tuple):
    """ctypes function type for a COM method: the object pointer comes first."""
    return _FUNCTYPE(restype, c_void_p, *argtypes)


class _ComPtr:
    """One reference to a COM interface pointer, released exactly once.

    Usage::

        with _ComPtr(address, "IPortableDeviceContent") as content:
            content.call(_SLOT_..., "EnumObjects", (argtypes...), args...)
    """

    def __init__(self, address, interface: str):
        if not address:
            raise WPDError(-0x7FFFBFFD, f"{interface}: no object")  # E_POINTER
        self.address = address
        self.interface = interface

    def function(self, slot: int, argtypes: tuple, restype=HRESULT):
        """The callable for vtable slot ``slot``: address read from the vtable."""
        vtable = ctypes.cast(self.address, POINTER(POINTER(c_void_p)))[0]
        return _prototype(restype, tuple(argtypes))(vtable[slot])

    def call(self, slot: int, name: str, argtypes: tuple, *args, accept=(S_OK,)) -> int:
        """Call a method and return its HRESULT; raise WPDError unless it is in
        ``accept`` (by default only S_OK: S_FALSE often means a partial failure)."""
        if not self.address:
            raise WPDError(-0x7FFFBFFD, f"{self.interface}::{name} on a released object")
        hr = self.function(slot, argtypes)(self.address, *args)
        if hr not in accept:
            raise WPDError(hr, f"{self.interface}::{name}")
        return hr

    def release(self) -> None:
        """IUnknown::Release, once; later calls do nothing."""
        if self.address:
            # Read Release's address from the vtable while the pointer is
            # still known, then forget the pointer before calling: even if
            # Release raised, a second release() would not call it again.
            release = self.function(_SLOT_RELEASE, (), restype=c_uint32)
            address, self.address = self.address, None
            release(address)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.release()


def _create(clsid: GUID, iid: GUID, interface: str) -> _ComPtr:
    return _ComPtr(_co_create_instance(clsid, iid), interface)


def _out_object(name: str):
    """An out-parameter for an interface pointer, and how to wrap it after."""
    out = c_void_p()
    return out, (lambda: _ComPtr(out.value, name))


# ---------------------------------------------------------------------------
# PROPVARIANT values in IPortableDeviceValues
# ---------------------------------------------------------------------------


def _get_value(values: _ComPtr, key: PROPERTYKEY):
    """Return the PROPVARIANT of ``key``, or None when the object has no such
    property. The caller must clear the returned value (_prop_variant_clear)."""
    value = PROPVARIANT()
    hr = values.function(_SLOT_VALUES_GET_VALUE, (POINTER(PROPERTYKEY), POINTER(PROPVARIANT)))(
        values.address, byref(key), byref(value)
    )
    if hr != S_OK:
        return None
    return value


def _read_string(values: _ComPtr, key: PROPERTYKEY):
    value = _get_value(values, key)
    if value is None:
        return None
    try:
        if value.vt == VT_LPWSTR and value.value.pointer:
            return ctypes.wstring_at(value.value.pointer)
        return None
    finally:
        _prop_variant_clear(value)


def _read_guid(values: _ComPtr, key: PROPERTYKEY):
    """GUID property as bytes (see _guid_bytes), or None."""
    value = _get_value(values, key)
    if value is None:
        return None
    try:
        if value.vt == VT_CLSID and value.value.pointer:
            return ctypes.string_at(value.value.pointer, ctypes.sizeof(GUID))
        return None
    finally:
        _prop_variant_clear(value)


def _read_size(values: _ComPtr):
    """WPD_OBJECT_SIZE in bytes (VT_UI8, or VT_UI4 on some drivers), or None."""
    value = _get_value(values, KEY_SIZE)
    if value is None:
        return None
    try:
        if value.vt == VT_UI8:
            return int(value.value.uint64)
        if value.vt == VT_UI4:
            return int(value.value.uint32)
        return None
    finally:
        _prop_variant_clear(value)


_OLE_DATE_UNIX_EPOCH = 25569.0         # days between 1899-12-30 and 1970-01-01
_FILETIME_UNIX_EPOCH = 11644473600     # seconds between 1601-01-01 and 1970-01-01


def _read_modified(values: _ComPtr):
    """WPD_OBJECT_DATE_MODIFIED as a POSIX timestamp, or None.

    WPD gives a VT_DATE (days since 1899-12-30, as a double); VT_FILETIME
    (100 ns ticks since 1601-01-01) is accepted too."""
    value = _get_value(values, KEY_DATE_MODIFIED)
    if value is None:
        return None
    try:
        if value.vt == VT_DATE:
            return (value.value.double - _OLE_DATE_UNIX_EPOCH) * 86400.0
        if value.vt == VT_FILETIME:
            return value.value.uint64 / 1e7 - _FILETIME_UNIX_EPOCH
        return None
    finally:
        _prop_variant_clear(value)


def _set_value(values: _ComPtr, key: PROPERTYKEY, value: PROPVARIANT) -> None:
    """IPortableDeviceValues::SetValue: the value is copied by the object, so
    the PROPVARIANT and what it points to only need to live during the call."""
    values.call(
        _SLOT_VALUES_SET_VALUE, "SetValue", (POINTER(PROPERTYKEY), POINTER(PROPVARIANT)), byref(key), byref(value)
    )


def _string_variant(text: str):
    """A VT_LPWSTR PROPVARIANT pointing to a Python buffer. Returns the
    buffer too: it must stay referenced while the PROPVARIANT is used."""
    buffer = ctypes.create_unicode_buffer(text)
    value = PROPVARIANT()
    value.vt = VT_LPWSTR
    value.value.pointer = ctypes.cast(buffer, c_void_p).value
    return value, buffer


def _set_string(values: _ComPtr, key: PROPERTYKEY, text: str) -> None:
    value, buffer = _string_variant(text)
    _set_value(values, key, value)
    del buffer  # kept alive until here on purpose


def _set_uint64(values: _ComPtr, key: PROPERTYKEY, number: int) -> None:
    value = PROPVARIANT()
    value.vt = VT_UI8
    value.value.uint64 = number
    _set_value(values, key, value)


def _set_guid(values: _ComPtr, key: PROPERTYKEY, item: GUID) -> None:
    held = GUID.from_buffer_copy(bytes(item))   # the PROPVARIANT points to it
    value = PROPVARIANT()
    value.vt = VT_CLSID
    value.value.pointer = ctypes.addressof(held)
    _set_value(values, key, value)
    del held


# ---------------------------------------------------------------------------
# Device manager
# ---------------------------------------------------------------------------


def _device_ids(manager: _ComPtr) -> list:
    """Plug and Play ids of the WPD devices (two calls: count, then ids).

    Each id string is allocated by the API and freed here."""
    argtypes = (c_void_p, POINTER(c_uint32))
    count = c_uint32(0)
    manager.call(_SLOT_MANAGER_GET_DEVICES, "GetDevices", argtypes, None, byref(count))
    if count.value == 0:
        return []
    ids = (c_void_p * count.value)()
    manager.call(_SLOT_MANAGER_GET_DEVICES, "GetDevices", argtypes, ctypes.cast(ids, c_void_p), byref(count))
    result = []
    for index in range(count.value):
        if ids[index]:
            result.append(ctypes.wstring_at(ids[index]))
            _co_task_mem_free(ids[index])
    return result


def _friendly_name(manager: _ComPtr, pnp_id: str) -> str:
    """The name Windows shows for a device ("DJI RC 2"), or its id.

    Two calls: the first asks for the length (characters, ending zero
    included), the second fills a buffer of that length. Some drivers have
    no friendly name: the call then fails, and the id is used."""
    argtypes = (c_wchar_p, c_void_p, POINTER(c_uint32))
    length = c_uint32(0)
    try:
        manager.call(_SLOT_MANAGER_GET_FRIENDLY_NAME, "GetDeviceFriendlyName", argtypes, pnp_id, None, byref(length))
        if length.value == 0:
            return pnp_id
        buffer = ctypes.create_unicode_buffer(length.value)
        manager.call(
            _SLOT_MANAGER_GET_FRIENDLY_NAME,
            "GetDeviceFriendlyName",
            argtypes,
            pnp_id,
            ctypes.cast(buffer, c_void_p),
            byref(length),
        )
        return buffer.value or pnp_id
    except WPDError:
        return pnp_id


# ---------------------------------------------------------------------------
# One open device
# ---------------------------------------------------------------------------

# One entry of a folder: object id, name, folder or not, size, modification time.
Entry = namedtuple("Entry", "oid name is_folder size mtime")

# Root of the device: the "DEVICE" object, whose children are the storages.
_ROOT = Entry(WPD_DEVICE_OBJECT_ID, "", True, None, None)

# Name of the temporary copy while a file is replaced (see replace_file).
TEMP_SUFFIX = ".flypath-tmp"


class _WPDDevice:
    """One open connection to one device, with the folder cache used while it
    stays open. Paths are '/'-separated names below the device root, the
    first name being the storage ("Internal shared storage/Android/...")."""

    def __init__(self, pnp_id: str, label: str):
        self.pnp_id = pnp_id
        self.label = label
        # Children of each folder already listed, by folder object id. WPD
        # lists a folder one object (and one property request) at a time, so
        # resolving a path twice would cost twice; writing invalidates the
        # folder written to.
        self._cache = {}
        self._content = None
        self._device = _create(CLSID_PortableDevice, IID_IPortableDevice, "IPortableDevice")
        try:
            # Open() wants client information; an empty set is accepted, and
            # the device is then opened for reading and writing.
            with _create(CLSID_PortableDeviceValues, IID_IPortableDeviceValues, "IPortableDeviceValues") as info:
                self._device.call(_SLOT_DEVICE_OPEN, "Open", (c_wchar_p, c_void_p), pnp_id, info.address)
            out, wrap = _out_object("IPortableDeviceContent")
            self._device.call(_SLOT_DEVICE_CONTENT, "Content", (POINTER(c_void_p),), byref(out))
            self._content = wrap()
        except Exception:
            self._device.release()
            raise

    def close(self) -> None:
        """Release the content interface, close and release the device."""
        if self._content is not None:
            self._content.release()
            self._content = None
        if self._device is not None and self._device.address:
            try:
                self._device.call(_SLOT_DEVICE_CLOSE, "Close", ())
            except WPDError:
                pass  # closing a device that vanished: nothing left to do
            self._device.release()
        self._cache.clear()

    # -- listing ------------------------------------------------------------

    def _object_ids(self, parent_id: str) -> list:
        """Ids of the direct children of an object (EnumObjects + Next).

        Next returns at most ``batch`` ids per call, S_FALSE when it returned
        fewer (the end). Each id is allocated by the API and freed here; the
        enumerator is released afterwards."""
        out, wrap = _out_object("IEnumPortableDeviceObjectIDs")
        self._content.call(
            _SLOT_CONTENT_ENUM_OBJECTS,
            "EnumObjects",
            (c_uint32, c_wchar_p, c_void_p, POINTER(c_void_p)),
            0,
            parent_id,
            None,
            byref(out),
        )
        ids = []
        batch = 32
        with wrap() as enum:
            while True:
                buffer = (c_void_p * batch)()
                fetched = c_uint32(0)
                hr = enum.call(
                    _SLOT_ENUM_NEXT,
                    "Next",
                    (c_uint32, c_void_p, POINTER(c_uint32)),
                    batch,
                    ctypes.cast(buffer, c_void_p),
                    byref(fetched),
                    accept=(S_OK, S_FALSE),
                )
                for index in range(min(fetched.value, batch)):
                    if buffer[index]:
                        ids.append(ctypes.wstring_at(buffer[index]))
                        _co_task_mem_free(buffer[index])
                if hr == S_FALSE or fetched.value < batch:
                    break
        return ids

    def _properties(self) -> _ComPtr:
        out, wrap = _out_object("IPortableDeviceProperties")
        self._content.call(_SLOT_CONTENT_PROPERTIES, "Properties", (POINTER(c_void_p),), byref(out))
        return wrap()

    def children(self, parent_id: str) -> list:
        """Entries of a folder (cached while the device is open).

        The properties interface is held only while reading the names: the
        earlier version of this module found that keeping it open while
        reading a file makes the device answer ERROR_BUSY.

        The name is WPD_OBJECT_ORIGINAL_FILE_NAME (the file name on the
        device, what a rename changes) when there is one, else WPD_OBJECT_NAME
        (storages have no file name: "Internal shared storage")."""
        if parent_id in self._cache:
            return self._cache[parent_id]
        ids = self._object_ids(parent_id)
        entries = []
        with self._properties() as properties:
            for oid in ids:
                out, wrap = _out_object("IPortableDeviceValues")
                try:
                    properties.call(
                        _SLOT_PROPERTIES_GET_VALUES,
                        "GetValues",
                        (c_wchar_p, c_void_p, POINTER(c_void_p)),
                        oid,
                        None,  # no key list: all properties
                        byref(out),
                    )
                except WPDError:
                    continue  # an object that vanished meanwhile
                with wrap() as values:
                    name = _read_string(values, KEY_ORIGINAL_FILE_NAME) or _read_string(values, KEY_NAME) or oid
                    kind = _read_guid(values, KEY_CONTENT_TYPE)
                    is_folder = kind in (_guid_bytes(CONTENT_TYPE_FOLDER), _guid_bytes(CONTENT_TYPE_FUNCTIONAL))
                    entries.append(
                        Entry(oid, name, is_folder, None if is_folder else _read_size(values), _read_modified(values))
                    )
        self._cache[parent_id] = entries
        return entries

    def find(self, parent: Entry, name: str):
        """The entry called ``name`` in folder ``parent``, or None.

        An exact match wins; otherwise case is ignored, as Windows does, so a
        path typed as "download" still finds "Download"."""
        entries = self.children(parent.oid)
        for entry in entries:
            if entry.name == name:
                return entry
        lowered = name.lower()
        for entry in entries:
            if entry.name.lower() == lowered:
                return entry
        return None

    def resolve(self, path: str):
        """The entry at a '/'-separated path ('' is the device root), or None."""
        current = _ROOT
        for part in [p for p in path.replace("\\", "/").split("/") if p]:
            if not current.is_folder:
                return None
            current = self.find(current, part)
            if current is None:
                return None
        return current

    def resolve_folder(self, path: str) -> Entry:
        entry = self.resolve(path)
        if entry is None or not entry.is_folder:
            raise FileNotFoundError(f"Folder not found on {self.label!r}: {path!r}")
        return entry

    # -- reading ------------------------------------------------------------

    def download(self, entry: Entry, destination: Path) -> None:
        """Copy one file of the device to ``destination`` (a file path).

        Transfer() gives the resources interface, GetStream() a read stream on
        the file's default resource; both are released afterwards so the
        device is not kept busy."""
        out, wrap = _out_object("IPortableDeviceResources")
        self._content.call(_SLOT_CONTENT_TRANSFER, "Transfer", (POINTER(c_void_p),), byref(out))
        with wrap() as resources:
            stream_out, wrap_stream = _out_object("IStream")
            optimal = c_uint32(0)
            resources.call(
                _SLOT_RESOURCES_GET_STREAM,
                "GetStream",
                (c_wchar_p, POINTER(PROPERTYKEY), c_uint32, POINTER(c_uint32), POINTER(c_void_p)),
                entry.oid,
                byref(KEY_RESOURCE_DEFAULT),
                STGM_READ,
                byref(optimal),
                byref(stream_out),
            )
            chunk = optimal.value or _CHUNK
            with wrap_stream() as stream:
                buffer = ctypes.create_string_buffer(chunk)
                destination.parent.mkdir(parents=True, exist_ok=True)
                with open(destination, "wb") as handle:
                    while True:
                        read = c_uint32(0)
                        # S_FALSE: fewer bytes than asked, the end of the file.
                        hr = stream.call(
                            _SLOT_STREAM_READ,
                            "Read",
                            (c_void_p, c_uint32, POINTER(c_uint32)),
                            ctypes.cast(buffer, c_void_p),
                            chunk,
                            byref(read),
                            accept=(S_OK, S_FALSE),
                        )
                        if read.value:
                            handle.write(buffer.raw[: read.value])
                        if hr == S_FALSE or read.value == 0:
                            break

    def copy_tree(self, entry: Entry, destination: Path) -> None:
        """Copy a file, or a folder and everything below it."""
        if entry.is_folder:
            destination.mkdir(parents=True, exist_ok=True)
            for child in self.children(entry.oid):
                self.copy_tree(child, destination / child.name)
        else:
            self.download(entry, destination)

    # -- writing ------------------------------------------------------------

    def upload(self, parent: Entry, name: str, source: Path) -> None:
        """Create the file ``name`` in folder ``parent`` with the bytes of
        ``source``.

        MTP creates a file in one go: its properties first (parent, name,
        size, type), then its data through a stream, and the object only
        exists once the stream is committed. The properties are the ones
        Microsoft's WPD sample sets for a new file; the name without its
        extension goes to WPD_OBJECT_NAME, the full name to
        WPD_OBJECT_ORIGINAL_FILE_NAME, which is the file name on the device."""
        size = source.stat().st_size
        stream_out, wrap_stream = _out_object("IStream")
        optimal = c_uint32(0)
        cookie = c_void_p()
        with _create(CLSID_PortableDeviceValues, IID_IPortableDeviceValues, "IPortableDeviceValues") as values:
            _set_string(values, KEY_PARENT_ID, parent.oid)
            _set_uint64(values, KEY_SIZE, size)
            _set_string(values, KEY_ORIGINAL_FILE_NAME, name)
            _set_string(values, KEY_NAME, os.path.splitext(name)[0] or name)
            _set_guid(values, KEY_CONTENT_TYPE, CONTENT_TYPE_GENERIC_FILE)
            _set_guid(values, KEY_FORMAT, FORMAT_UNSPECIFIED)
            self._content.call(
                _SLOT_CONTENT_CREATE_WITH_DATA,
                "CreateObjectWithPropertiesAndData",
                (c_void_p, POINTER(c_void_p), POINTER(c_uint32), POINTER(c_void_p)),
                values.address,
                byref(stream_out),
                byref(optimal),
                byref(cookie),
            )
        _co_task_mem_free(cookie.value)  # a cancel cookie FlyPath does not use
        self._cache.pop(parent.oid, None)
        chunk = optimal.value or _CHUNK
        # Released without Commit on any error: the device then drops the
        # unfinished object.
        with wrap_stream() as stream, open(source, "rb") as handle:
            sent = 0
            while True:
                data = handle.read(chunk)
                if not data:
                    break
                buffer = ctypes.create_string_buffer(data, len(data))
                written = c_uint32(0)
                stream.call(
                    _SLOT_STREAM_WRITE,
                    "Write",
                    (c_void_p, c_uint32, POINTER(c_uint32)),
                    ctypes.cast(buffer, c_void_p),
                    len(data),
                    byref(written),
                )
                if written.value != len(data):
                    raise WPDError(-0x7FFFBFFB, f"IStream::Write wrote {written.value} of {len(data)} bytes")
                sent += len(data)
            if sent != size:
                raise WPDError(-0x7FFFBFFB, f"{source} changed while it was sent")
            stream.call(_SLOT_STREAM_COMMIT, "Commit", (c_uint32,), STGC_DEFAULT)

    def delete(self, parent: Entry, entry: Entry) -> None:
        """Delete one object (not recursively: a folder must be empty).

        Delete() takes a collection of object ids; S_FALSE means some ids
        could not be deleted, which for one id is a failure."""
        with _create(
            CLSID_PortableDevicePropVariantCollection,
            IID_IPortableDevicePropVariantCollection,
            "IPortableDevicePropVariantCollection",
        ) as ids:
            value, buffer = _string_variant(entry.oid)
            ids.call(_SLOT_COLLECTION_ADD, "Add", (POINTER(PROPVARIANT),), byref(value))  # copies the value
            del buffer
            self._content.call(
                _SLOT_CONTENT_DELETE,
                "Delete",
                (c_uint32, c_void_p, c_void_p),
                PORTABLE_DEVICE_DELETE_NO_RECURSION,
                ids.address,
                None,  # no per-object results wanted
            )
        self._cache.pop(parent.oid, None)

    def rename(self, parent: Entry, entry: Entry, new_name: str) -> None:
        """Rename a file by setting WPD_OBJECT_ORIGINAL_FILE_NAME.

        Only that property is set: Android accepts a new file name, but may
        refuse WPD_OBJECT_NAME, and one refused property makes the whole call
        return S_FALSE. The per-property results are not needed and are
        released at once."""
        results = c_void_p()
        with self._properties() as properties, _create(
            CLSID_PortableDeviceValues, IID_IPortableDeviceValues, "IPortableDeviceValues"
        ) as values:
            _set_string(values, KEY_ORIGINAL_FILE_NAME, new_name)
            try:
                properties.call(
                    _SLOT_PROPERTIES_SET_VALUES,
                    "SetValues",
                    (c_wchar_p, c_void_p, POINTER(c_void_p)),
                    entry.oid,
                    values.address,
                    byref(results),
                )
            finally:
                if results.value:
                    _ComPtr(results.value, "IPortableDeviceValues").release()
        self._cache.pop(parent.oid, None)

    def replace_file(self, parent: Entry, name: str, source: Path) -> None:
        """Replace (or create) file ``name`` in ``parent``, never leaving the
        folder without a complete copy of the file.

        MTP cannot rewrite a file: the old one must be deleted and a new one
        created. Deleting first would lose the file if the upload then failed
        (cable pulled, RC asleep). So:
          1. remove a temporary copy left by an earlier, interrupted replace;
          2. upload the new file under a temporary name (name + TEMP_SUFFIX):
             if this fails, the old file is untouched;
          3. delete the old file;
          4. rename the temporary copy to ``name``;
          5. if the device refuses the rename, upload the file again under
             its final name, then delete the temporary copy.
        Between 3 and 4/5, the complete new file exists under the temporary
        name, so nothing is lost even if the connection drops there."""
        temp_name = name + TEMP_SUFFIX
        stale = self.find(parent, temp_name)
        if stale is not None:
            self.delete(parent, stale)
        self.upload(parent, temp_name, source)
        temp = self.find(parent, temp_name)
        if temp is None:
            raise WPDError(-0x7FFFBFFB, f"{temp_name} is not on the device after its upload")
        old = self.find(parent, name)
        if old is not None and old.oid != temp.oid:
            self.delete(parent, old)
        try:
            self.rename(parent, temp, name)
            renamed = self.find(parent, name)
            if renamed is None or renamed.name != name:
                raise WPDError(-0x7FFFBFFB, f"the device did not rename {temp_name}")
        except WPDError:
            self.upload(parent, name, source)
            temp = self.find(parent, temp_name)
            if temp is not None:
                self.delete(parent, temp)


# ---------------------------------------------------------------------------
# Threads
# ---------------------------------------------------------------------------


def thread_init() -> None:
    """Initialise COM for the calling thread (MTPClient() also does it)."""
    _co_initialize()


def thread_done() -> None:
    """Release COM for the calling thread, once its MTPClient is closed.

    Only for threads that called thread_init() themselves: never in the QGIS
    main thread, whose COM belongs to Qt."""
    _co_uninitialize()


# ---------------------------------------------------------------------------
# MTPClient — public API
# ---------------------------------------------------------------------------


class MTPClient:
    """Windows WPD MTP client. Same public API as mtp_access_kio_gvfs.MTPClient,
    plus copy_to_device(..., overwrite) and delete().

    Devices are identified by their friendly name ("DJI RC 2"). Two devices
    with the same name get " (2)", " (3)"... added, so neither hides the other.
    A device is opened on first use and stays open until close(): call close()
    when done (FlyPath makes one client per operation).

    Raises:
        RuntimeError: when no WPD device is connected.
        WPDError (an OSError): when COM or the device fails.
    """

    backend = "wpd"

    def __init__(self):
        _co_initialize()
        self._registry = {}  # label -> [PnP device id, _WPDDevice or None]
        with _create(CLSID_PortableDeviceManager, IID_IPortableDeviceManager, "IPortableDeviceManager") as manager:
            for pnp_id in _device_ids(manager):
                base = _friendly_name(manager, pnp_id)
                label, number = base, 2
                while label in self._registry:
                    label, number = f"{base} ({number})", number + 1
                self._registry[label] = [pnp_id, None]
        if not self._registry:
            raise RuntimeError("No WPD/MTP devices found. Connect and unlock the device.")

    def _dev(self, name: str) -> _WPDDevice:
        if name not in self._registry:
            raise KeyError(f"Unknown device: {name!r}")
        slot = self._registry[name]
        if slot[1] is None:
            slot[1] = _WPDDevice(slot[0], name)
        return slot[1]

    # -- listing ------------------------------------------------------------

    def list_devices(self) -> list:
        return list(self._registry)

    def get_display_name(self, device: str) -> str:
        return device

    def list_root_folders(self) -> dict:
        return {name: self.list_folder(name, "") for name in self._registry}

    def list_folder(self, device: str, path: str) -> list:
        """Names in a folder; [] when it does not exist or is a file."""
        dev = self._dev(device)
        entry = dev.resolve(path)
        if entry is None or not entry.is_folder:
            return []
        return [child.name for child in dev.children(entry.oid)]

    def stat(self, device: str, path: str):
        """(is_dir, size, modification time) of a path, or None if missing."""
        try:
            entry = self._dev(device).resolve(path)
        except KeyError:
            return None
        if entry is None:
            return None
        return entry.is_folder, entry.size, entry.mtime

    def get_modification_time(self, device: str, path: str):
        info = self.stat(device, path)
        return info[2] if info else None

    def walk_files(self, device: str, path: str) -> list:
        """(relative path, size, modification time) of every file below a
        folder, hidden ones (".name") left out; nothing is downloaded."""
        dev = self._dev(device)
        start = dev.resolve(path)
        if start is None or not start.is_folder:
            return []
        files, folders = [], [(start, "")]
        while folders:
            folder, relative = folders.pop()
            for child in dev.children(folder.oid):
                if child.name.startswith("."):
                    continue
                child_path = f"{relative}/{child.name}" if relative else child.name
                if child.is_folder:
                    folders.append((child, child_path))
                else:
                    files.append((child_path, child.size, child.mtime))
        return sorted(files)

    def close(self) -> None:
        """Close every open device connection."""
        for slot in self._registry.values():
            if slot[1] is not None:
                slot[1].close()
                slot[1] = None

    # -- copy: device -> host -----------------------------------------------

    def copy_from_device(self, device: str, src_path: str, dst_local: str) -> None:
        self.copy_from_device_to_exact(device, src_path, str(Path(dst_local) / Path(src_path).name))

    def copy_from_device_to_exact(self, device: str, src_path: str, dst_exact: str) -> None:
        """Copy a file to exactly ``dst_exact``, or a folder's contents into it."""
        dev = self._dev(device)
        entry = dev.resolve(src_path)
        if entry is None:
            raise FileNotFoundError(f"Not found on {device!r}: {src_path!r}")
        dev.copy_tree(entry, Path(dst_exact))

    # -- copy: host -> device -----------------------------------------------

    def copy_to_device(self, src_local: str, device: str, dst_path: str, overwrite: bool = False) -> None:
        """Copy one local file to ``dst_path`` (folder path + file name).

        The folder must exist. With ``overwrite``, an existing file is
        replaced safely (see _WPDDevice.replace_file); without it, an existing
        file raises FileExistsError. Folders are not uploaded: FlyPath only
        sends files.
        """
        source = Path(src_local)
        if not source.is_file():
            raise FileNotFoundError(f"Not a file: {src_local}")
        folder, _, name = dst_path.replace("\\", "/").strip("/").rpartition("/")
        if not name:
            raise ValueError(f"No file name in {dst_path!r}")
        dev = self._dev(device)
        parent = dev.resolve_folder(folder)
        if overwrite:
            dev.replace_file(parent, name, source)
            return
        if dev.find(parent, name) is not None:
            raise FileExistsError(f"Already on {device!r}: {dst_path!r}")
        dev.upload(parent, name, source)

    def delete(self, device: str, path: str) -> None:
        """Delete one file (or empty folder) of the device."""
        dev = self._dev(device)
        folder, _, name = path.replace("\\", "/").strip("/").rpartition("/")
        parent = dev.resolve_folder(folder)
        entry = dev.find(parent, name)
        if entry is None:
            raise FileNotFoundError(f"Not found on {device!r}: {path!r}")
        dev.delete(parent, entry)


# ---------------------------------------------------------------------------
# Self-test (lists the devices and their storages; writes nothing)
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    client = MTPClient()
    try:
        print("Devices:", client.list_devices())
        for dev, folders in client.list_root_folders().items():
            print(f" {dev}: {folders}")
    finally:
        client.close()
