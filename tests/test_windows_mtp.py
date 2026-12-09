"""Checks for extra_packages/mtp_access_windows (WPD in pure ctypes), on any OS.

Windows is not needed: the test builds *fake WPD COM objects* in memory, with
real vtables of C function pointers (ctypes callbacks), so the module's own
code runs unchanged: pointer handling, out-parameters, PROPVARIANTs, streams,
CoTaskMem strings, Release calls. Only ole32's four functions are replaced.

The fake interfaces are declared below as method lists in the order of the
Windows SDK headers, independently of the _SLOT_* constants of the module,
so a wrong slot in the module calls the wrong fake method and fails here.

What this cannot prove: that the real Windows headers have the same order and
GUIDs as written here. tools/check_mtp_windows.py checks that on Windows.

Every test also checks that nothing leaks: each fake object must be released
exactly as often as it was handed out, and every string or GUID the "API"
allocated must be freed (CoTaskMemFree or PropVariantClear).
"""

import ctypes
from ctypes import POINTER, Structure, c_int32, c_uint32, c_void_p, c_wchar_p
import importlib.util
import os
from pathlib import Path
import tempfile
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    'mtp_access_windows_under_test',
    ROOT / 'extra_packages' / 'mtp_access_windows' / 'mtp_access_windows.py')
wpd = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(wpd)

S_OK, S_FALSE, E_FAIL, E_NOTIMPL = 0, 1, -0x7FFFBFFB, -0x7FFFBFFF
HRESULT = c_int32
PKEY = POINTER(wpd.PROPERTYKEY)
PVAR = POINTER(wpd.PROPVARIANT)
OUT = POINTER(c_void_p)
U32P = POINTER(c_uint32)

# GUIDs written out again here, from PortableDevice*.h, to catch typos in the module.
GUIDS = {
    'CLSID_PortableDeviceManager': '0af10cec-2ecd-4b92-9581-34f6ae0637f3',
    'IID_IPortableDeviceManager': 'a1567595-4c2f-4574-a6fa-ecef917b9a40',
    'CLSID_PortableDevice': '728a21c5-3d9e-48d7-9810-864848f0f404',
    'IID_IPortableDevice': '625e2df8-6392-4cf0-9ad1-3cfa5f17775c',
    'CLSID_PortableDeviceValues': '0c15d503-d017-47ce-9016-7b3f978721cc',
    'IID_IPortableDeviceValues': '6848f6f2-3155-4f86-b6f5-263eeeab3143',
    'CLSID_PortableDevicePropVariantCollection': '08a99e2f-6d6d-4b80-af5a-baf2bcbe4cb9',
    'IID_IPortableDevicePropVariantCollection': '89b2e422-4f1b-4316-bcef-a44afea83eb3',
}
FOLDER = '27e2e392-a111-48e0-ab0c-e17705a05f85'
FUNCTIONAL = '99ed0160-17ff-4c44-9d98-1d7a6f941921'
GENERIC_FILE = '0085e0a6-8d34-45d7-bc5c-447e59c73d48'
OBJECT_FMTID = 'ef6b490d-5cd8-437a-affc-da8b60ee4a3c'
PID = {'parent': 3, 'name': 4, 'format': 6, 'type': 7, 'size': 11, 'file': 12, 'modified': 19}


def _text(guid_struct):
    import uuid
    return str(uuid.UUID(bytes_le=bytes(guid_struct)))


# ── Fake COM plumbing ─────────────────────────────────────────────────────

class World:
    """Everything the fake API owns, to check for leaks at the end."""

    def __init__(self):
        self.objects = {}        # address -> FakeObject still referenced
        self.allocated = {}      # address -> buffer handed out as CoTaskMem
        self.calls = []

    def alloc_string(self, text):
        buffer = ctypes.create_unicode_buffer(text)
        self.allocated[ctypes.addressof(buffer)] = buffer
        return ctypes.addressof(buffer)

    def alloc_guid(self, raw):
        buffer = wpd.GUID.from_buffer_copy(raw)
        self.allocated[ctypes.addressof(buffer)] = buffer
        return ctypes.addressof(buffer)

    def free(self, address):
        assert address in self.allocated, 'freeing memory the API did not allocate'
        del self.allocated[address]

    def assert_clean(self):
        leaked = {obj.interface for obj in self.objects.values()}
        assert not leaked, f'COM objects never released: {leaked}'
        assert not self.allocated, f'{len(self.allocated)} API allocations never freed'


class _Struct(Structure):
    _fields_ = [('vtable', c_void_p)]


class FakeObject:
    """A COM object: IUnknown + the methods given, in vtable order.

    `methods` is a list of (name, argtypes) in header order after IUnknown;
    the Python method of that name implements it, or the call fails the test."""

    METHODS = []
    interface = 'IUnknown'

    def __init__(self, world):
        self.world = world
        self.refs = 1
        table = [('QueryInterface', (c_void_p, OUT)), ('AddRef', ()), ('Release', ())] + self.METHODS
        self._callbacks = []
        for name, argtypes in table:
            restype = c_uint32 if name in ('AddRef', 'Release') else HRESULT
            self._callbacks.append(ctypes.CFUNCTYPE(restype, c_void_p, *argtypes)(self._dispatch(name)))
        self._vtable = (c_void_p * len(table))(*[ctypes.cast(cb, c_void_p) for cb in self._callbacks])
        self._struct = _Struct(ctypes.cast(self._vtable, c_void_p))
        self.address = ctypes.addressof(self._struct)
        world.objects[self.address] = self

    def _dispatch(self, name):
        def call(this, *args):
            assert this == self.address, f'{self.interface}::{name} called on the wrong object'
            self.world.calls.append(f'{self.interface}::{name}')
            method = getattr(self, name, None)
            if method is None:
                pytest.fail(f'unexpected call {self.interface}::{name}')
            return method(*args)
        return call

    def QueryInterface(self, _iid, _out):
        return E_NOTIMPL

    def AddRef(self):
        self.refs += 1
        return self.refs

    def Release(self):
        self.refs -= 1
        assert self.refs >= 0, f'{self.interface} released too often'
        if self.refs == 0:
            self.world.objects.pop(self.address, None)
        return self.refs

    def hand_out(self, out_pointer):
        """Write this object into an out-parameter (the caller owns one ref)."""
        out_pointer[0] = self.address
        return S_OK


def placeholder(name):
    return (name, (c_void_p,))


# ── The fake device tree ──────────────────────────────────────────────────

class Node:
    def __init__(self, oid, name, kind, parent=None, data=b'', mtime=45000.5):
        self.oid, self.name, self.kind, self.parent = oid, name, kind, parent
        self.data, self.mtime = data, mtime


class Device:
    """One MTP device: a tree of nodes, plus failure switches for tests."""

    def __init__(self, name):
        self.name = name
        self.nodes = {'DEVICE': Node('DEVICE', name, 'device')}
        self.counter = 0
        self.rename_allowed = True
        self.fail_write_after = None     # bytes; None = never
        self.opened = False

    def add(self, parent_oid, name, kind, data=b''):
        self.counter += 1
        oid = f'o{self.counter}'
        self.nodes[oid] = Node(oid, name, kind, parent_oid, data)
        return oid

    def path(self, path):
        current = 'DEVICE'
        for part in path.split('/'):
            current = next(n.oid for n in self.nodes.values() if n.parent == current and n.name == part)
        return current

    def children(self, oid):
        return sorted((n for n in self.nodes.values() if n.parent == oid), key=lambda n: n.name)

    def names(self, path):
        return [n.name for n in self.children(self.path(path))]


def rc_device(name='DJI RC 2'):
    device = Device(name)
    storage = device.add('DEVICE', 'Internal shared storage', 'storage')
    parent = storage
    for part in ['Android', 'data', 'dji.go.v5', 'files', 'waypoint']:
        parent = device.add(parent, part, 'folder')
    mission = device.add(parent, 'uuid-1', 'folder')
    device.add(mission, 'uuid-1.kmz', 'file', b'old mission')
    device.add(storage, 'Download', 'folder')
    return device


# ── Fake interfaces (method order from the SDK headers) ───────────────────

class Values(FakeObject):
    interface = 'IPortableDeviceValues'
    METHODS = [('GetCount', (U32P,)), placeholder('GetAt'),
               ('SetValue', (PKEY, PVAR)), ('GetValue', (PKEY, PVAR))]

    def __init__(self, world, items=None):
        super().__init__(world)
        self.items = dict(items or {})       # (fmtid text, pid) -> (kind, value)

    def key(self, pkey):
        return (_text(pkey.contents.fmtid), pkey.contents.pid)

    def SetValue(self, pkey, pvar):
        value = pvar.contents
        if value.vt == wpd.VT_LPWSTR:
            self.items[self.key(pkey)] = ('str', ctypes.wstring_at(value.value.pointer))
        elif value.vt == wpd.VT_CLSID:
            self.items[self.key(pkey)] = ('guid', ctypes.string_at(value.value.pointer, 16))
        elif value.vt == wpd.VT_UI8:
            self.items[self.key(pkey)] = ('u64', value.value.uint64)
        else:
            pytest.fail(f'unexpected VT {value.vt}')
        return S_OK

    def GetValue(self, pkey, pvar):
        item = self.items.get(self.key(pkey))
        if item is None:
            return E_FAIL
        kind, value = item
        out = pvar.contents
        if kind == 'str':
            out.vt, out.value.pointer = wpd.VT_LPWSTR, self.world.alloc_string(value)
        elif kind == 'guid':
            out.vt, out.value.pointer = wpd.VT_CLSID, self.world.alloc_guid(value)
        elif kind == 'u64':
            out.vt, out.value.uint64 = wpd.VT_UI8, value
        elif kind == 'date':
            out.vt, out.value.double = wpd.VT_DATE, value
        return S_OK

    def get(self, name):
        item = self.items.get((OBJECT_FMTID, PID[name]))
        return item[1] if item else None


class Collection(FakeObject):
    interface = 'IPortableDevicePropVariantCollection'
    METHODS = [('GetCount', (U32P,)), placeholder('GetAt'), ('Add', (PVAR,))]

    def __init__(self, world):
        super().__init__(world)
        self.items = []

    def Add(self, pvar):
        assert pvar.contents.vt == wpd.VT_LPWSTR
        self.items.append(ctypes.wstring_at(pvar.contents.value.pointer))
        return S_OK


class Enum(FakeObject):
    interface = 'IEnumPortableDeviceObjectIDs'
    METHODS = [('Next', (c_uint32, c_void_p, U32P)), placeholder('Skip'), placeholder('Reset'),
               placeholder('Clone'), placeholder('Cancel')]

    def __init__(self, world, ids):
        super().__init__(world)
        self.ids = list(ids)

    def Next(self, count, array, fetched):
        batch, self.ids = self.ids[:count], self.ids[count:]
        slots = ctypes.cast(array, POINTER(c_void_p))
        for index, oid in enumerate(batch):
            slots[index] = self.world.alloc_string(oid)
        fetched[0] = len(batch)
        return S_OK if len(batch) == count else S_FALSE


class Stream(FakeObject):
    interface = 'IStream'
    METHODS = [('Read', (c_void_p, c_uint32, U32P)), ('Write', (c_void_p, c_uint32, U32P)),
               placeholder('Seek'), placeholder('SetSize'), placeholder('CopyTo'),
               ('Commit', (c_uint32,)), placeholder('Revert')]

    def __init__(self, world, device, data=b'', on_commit=None):
        super().__init__(world)
        self.device, self.data, self.position = device, data, 0
        self.received, self.on_commit = b'', on_commit

    def Read(self, buffer, size, read):
        chunk = self.data[self.position:self.position + size]
        ctypes.memmove(buffer, chunk, len(chunk))
        self.position += len(chunk)
        read[0] = len(chunk)
        return S_OK if len(chunk) == size else S_FALSE

    def Write(self, buffer, size, written):
        limit = self.device.fail_write_after
        if limit is not None and len(self.received) + size > limit:
            return E_FAIL
        self.received += ctypes.string_at(buffer, size)
        written[0] = size
        return S_OK

    def Commit(self, flags):
        assert flags == 0
        self.on_commit(self.received)
        return S_OK


class Resources(FakeObject):
    interface = 'IPortableDeviceResources'
    METHODS = [placeholder('GetSupportedResources'), placeholder('GetResourceAttributes'),
               ('GetStream', (c_wchar_p, PKEY, c_uint32, U32P, OUT))]

    def __init__(self, world, device):
        super().__init__(world)
        self.device = device

    def GetStream(self, oid, pkey, mode, optimal, out):
        assert _text(pkey.contents.fmtid) == 'e81e79be-34f0-41bf-b53f-f1a06ae87842'
        assert mode == wpd.STGM_READ
        optimal[0] = 4             # tiny blocks: the read loop must go round
        return Stream(self.world, self.device, self.device.nodes[oid].data).hand_out(out)


class Properties(FakeObject):
    interface = 'IPortableDeviceProperties'
    METHODS = [placeholder('GetSupportedProperties'), placeholder('GetPropertyAttributes'),
               ('GetValues', (c_wchar_p, c_void_p, OUT)), ('SetValues', (c_wchar_p, c_void_p, OUT))]

    def __init__(self, world, device):
        super().__init__(world)
        self.device = device

    def GetValues(self, oid, keys, out):
        assert keys is None
        node = self.device.nodes[oid]
        kind = {'storage': FUNCTIONAL, 'folder': FOLDER, 'file': GENERIC_FILE}[node.kind]
        items = {(OBJECT_FMTID, PID['name']): ('str', node.name if node.kind != 'file' else node.name.split('.')[0]),
                 (OBJECT_FMTID, PID['type']): ('guid', ctypes.string_at(ctypes.addressof(wpd.guid(kind)), 16)),
                 (OBJECT_FMTID, PID['modified']): ('date', node.mtime)}
        if node.kind != 'storage':
            items[(OBJECT_FMTID, PID['file'])] = ('str', node.name)
        if node.kind == 'file':
            items[(OBJECT_FMTID, PID['size'])] = ('u64', len(node.data))
        return Values(self.world, items).hand_out(out)

    def SetValues(self, oid, values_address, results):
        values = self.world.objects[values_address]
        Values(self.world).hand_out(results)
        if not self.device.rename_allowed:
            return S_FALSE
        self.device.nodes[oid].name = values.get('file')
        return S_OK


class Content(FakeObject):
    interface = 'IPortableDeviceContent'
    METHODS = [('EnumObjects', (c_uint32, c_wchar_p, c_void_p, OUT)), ('Properties', (OUT,)),
               ('Transfer', (OUT,)), placeholder('CreateObjectWithPropertiesOnly'),
               ('CreateObjectWithPropertiesAndData', (c_void_p, OUT, U32P, OUT)),
               ('Delete', (c_uint32, c_void_p, c_void_p))]

    def __init__(self, world, device):
        super().__init__(world)
        self.device = device

    def EnumObjects(self, flags, parent, filter_values, out):
        assert flags == 0 and filter_values is None
        return Enum(self.world, [n.oid for n in self.device.children(parent)]).hand_out(out)

    def Properties(self, out):
        return Properties(self.world, self.device).hand_out(out)

    def Transfer(self, out):
        return Resources(self.world, self.device).hand_out(out)

    def CreateObjectWithPropertiesAndData(self, values_address, out, optimal, cookie):
        values = self.world.objects[values_address]
        parent, name = values.get('parent'), values.get('file')
        assert values.get('name') == os.path.splitext(name)[0]
        assert values.get('type') == ctypes.string_at(ctypes.addressof(wpd.guid(GENERIC_FILE)), 16)
        assert values.get('format') is not None
        size = values.get('size')
        if any(n.name == name for n in self.device.children(parent)):
            return E_FAIL                      # MTP refuses a second file of the same name

        def commit(data):
            assert len(data) == size
            self.device.add(parent, name, 'file', data)

        optimal[0] = 5
        cookie[0] = self.world.alloc_string('cookie')
        return Stream(self.world, self.device, on_commit=commit).hand_out(out)

    def Delete(self, options, ids_address, results):
        assert options == 0 and results is None
        for oid in self.world.objects[ids_address].items:
            del self.device.nodes[oid]
        return S_OK


class PortableDevice(FakeObject):
    interface = 'IPortableDevice'
    METHODS = [('Open', (c_wchar_p, c_void_p)), placeholder('SendCommand'), ('Content', (OUT,)),
               placeholder('Capabilities'), placeholder('Cancel'), ('Close', ())]

    def __init__(self, world, devices):
        super().__init__(world)
        self.devices, self.device = devices, None

    def Open(self, pnp_id, info):
        assert isinstance(self.world.objects[info], Values)
        self.device = self.devices[pnp_id]
        self.device.opened = True
        return S_OK

    def Content(self, out):
        return Content(self.world, self.device).hand_out(out)

    def Close(self):
        self.device.opened = False
        return S_OK


class Manager(FakeObject):
    interface = 'IPortableDeviceManager'
    METHODS = [('GetDevices', (c_void_p, U32P)), placeholder('RefreshDeviceList'),
               ('GetDeviceFriendlyName', (c_wchar_p, c_void_p, U32P))]

    def __init__(self, world, devices):
        super().__init__(world)
        self.devices = devices

    def GetDevices(self, array, count):
        ids = list(self.devices)
        if array:
            slots = ctypes.cast(array, POINTER(c_void_p))
            for index, pnp_id in enumerate(ids[:count[0]]):
                slots[index] = self.world.alloc_string(pnp_id)
        count[0] = len(ids)
        return S_OK

    def GetDeviceFriendlyName(self, pnp_id, buffer, length):
        name = self.devices[pnp_id].name
        if buffer:
            assert length[0] >= len(name) + 1
            ctypes.memmove(buffer, ctypes.create_unicode_buffer(name), (len(name) + 1) * ctypes.sizeof(ctypes.c_wchar))
        length[0] = len(name) + 1
        return S_OK


# ── Fixture: plug the fakes into the module ───────────────────────────────

@pytest.fixture
def fake(monkeypatch):
    world = World()
    world.devices = {}

    def create(clsid, iid):
        clsid, iid = _text(clsid), _text(iid)
        for prefix, cls in (('PortableDeviceManager', Manager), ('PortableDevice', PortableDevice),
                            ('PortableDeviceValues', Values),
                            ('PortableDevicePropVariantCollection', Collection)):
            if clsid == GUIDS['CLSID_' + prefix]:
                assert iid == GUIDS['IID_I' + prefix], f'wrong IID for {prefix}'
                if cls in (Manager, PortableDevice):
                    return cls(world, world.devices).address
                return cls(world).address
        pytest.fail(f'unexpected CoCreateInstance {clsid}')

    def clear(value):
        if value.vt in (wpd.VT_LPWSTR, wpd.VT_CLSID) and value.value.pointer:
            world.free(value.value.pointer)
        value.vt = wpd.VT_EMPTY

    monkeypatch.setattr(wpd, '_co_initialize', lambda: None)
    monkeypatch.setattr(wpd, '_co_create_instance', create)
    monkeypatch.setattr(wpd, '_co_task_mem_free', lambda address: address and world.free(address))
    monkeypatch.setattr(wpd, '_prop_variant_clear', clear)
    return world


def _local(data):
    handle, path = tempfile.mkstemp(suffix='.kmz')
    os.write(handle, data)
    os.close(handle)
    return path


WAYPOINT = 'Internal shared storage/Android/data/dji.go.v5/files/waypoint'


# ── Tests ─────────────────────────────────────────────────────────────────

def test_structures_have_the_windows_sizes():
    assert ctypes.sizeof(wpd.GUID) == 16
    assert ctypes.sizeof(wpd.PROPERTYKEY) == 20
    assert ctypes.sizeof(wpd.PROPVARIANT) == 24       # 64-bit Windows
    assert ctypes.sizeof(c_void_p) == 8


def test_module_guids_match_the_headers():
    for name, text in GUIDS.items():
        assert _text(getattr(wpd, name)) == text, name


def test_lists_devices_and_folders(fake):
    fake.devices.update({'usb#1': rc_device(), 'usb#2': rc_device(), 'usb#3': Device('Pixel 9')})
    client = wpd.MTPClient()
    try:
        assert client.list_devices() == ['DJI RC 2', 'DJI RC 2 (2)', 'Pixel 9']
        assert client.list_folder('DJI RC 2', '') == ['Internal shared storage']
        assert client.list_folder('DJI RC 2', 'Internal shared storage') == ['Android', 'Download']
        assert client.list_folder('DJI RC 2', WAYPOINT + '/uuid-1') == ['uuid-1.kmz']
        assert client.list_folder('DJI RC 2', 'internal shared storage/android') == ['data']   # case
        assert client.list_folder('DJI RC 2', 'Nope') == []
        is_dir, size, mtime = client.stat('DJI RC 2', WAYPOINT + '/uuid-1/uuid-1.kmz')
        assert (is_dir, size) == (False, len(b'old mission'))
        assert mtime == pytest.approx((45000.5 - 25569.0) * 86400.0)
        assert client.stat('DJI RC 2', WAYPOINT)[0] is True
        assert client.stat('DJI RC 2', 'Nope') is None
        assert client.walk_files('DJI RC 2', 'Internal shared storage/Android')[0][0] == \
            'data/dji.go.v5/files/waypoint/uuid-1/uuid-1.kmz'
    finally:
        client.close()
    fake.assert_clean()
    assert not fake.devices['usb#1'].opened


def test_downloads_files_and_folders(fake):
    fake.devices['usb#1'] = rc_device()
    client = wpd.MTPClient()
    with tempfile.TemporaryDirectory() as temp:
        try:
            client.copy_from_device_to_exact('DJI RC 2', WAYPOINT + '/uuid-1/uuid-1.kmz', temp + '/a.kmz')
            client.copy_from_device_to_exact('DJI RC 2', WAYPOINT, temp + '/tree')
            with pytest.raises(FileNotFoundError):
                client.copy_from_device_to_exact('DJI RC 2', 'Nope', temp + '/x')
        finally:
            client.close()
        assert Path(temp, 'a.kmz').read_bytes() == b'old mission'
        assert Path(temp, 'tree', 'uuid-1', 'uuid-1.kmz').read_bytes() == b'old mission'
    fake.assert_clean()


def test_uploads_a_new_file_and_refuses_an_existing_one(fake):
    device = fake.devices['usb#1'] = rc_device()
    source = _local(b'a new mission file')
    client = wpd.MTPClient()
    try:
        client.copy_to_device(source, 'DJI RC 2', 'Internal shared storage/Download/Survey.kmz')
        assert client.list_folder('DJI RC 2', 'Internal shared storage/Download') == ['Survey.kmz']
        with pytest.raises(FileExistsError):
            client.copy_to_device(source, 'DJI RC 2', 'Internal shared storage/Download/Survey.kmz')
        with pytest.raises(FileNotFoundError):
            client.copy_to_device(source, 'DJI RC 2', 'Internal shared storage/Nope/Survey.kmz')
    finally:
        client.close()
        os.remove(source)
    node = next(n for n in device.nodes.values() if n.name == 'Survey.kmz')
    assert node.data == b'a new mission file'
    fake.assert_clean()


def test_replaces_a_file_through_a_temporary_copy(fake):
    device = fake.devices['usb#1'] = rc_device()
    mission = WAYPOINT + '/uuid-1'
    # A temporary copy left behind by an interrupted replace is cleaned up.
    device.add(device.path(mission), 'uuid-1.kmz' + wpd.TEMP_SUFFIX, 'file', b'stale')
    source = _local(b'the replacement mission')
    client = wpd.MTPClient()
    try:
        client.copy_to_device(source, 'DJI RC 2', mission + '/uuid-1.kmz', overwrite=True)
        assert client.list_folder('DJI RC 2', mission) == ['uuid-1.kmz']
    finally:
        client.close()
        os.remove(source)
    assert [(n.name, n.data) for n in device.children(device.path(mission))] == \
        [('uuid-1.kmz', b'the replacement mission')]
    assert 'IPortableDeviceProperties::SetValues' in fake.calls
    fake.assert_clean()


def test_replace_falls_back_when_the_device_refuses_renaming(fake):
    device = fake.devices['usb#1'] = rc_device()
    device.rename_allowed = False
    mission = WAYPOINT + '/uuid-1'
    source = _local(b'the replacement mission')
    client = wpd.MTPClient()
    try:
        client.copy_to_device(source, 'DJI RC 2', mission + '/uuid-1.kmz', overwrite=True)
    finally:
        client.close()
        os.remove(source)
    assert [(n.name, n.data) for n in device.children(device.path(mission))] == \
        [('uuid-1.kmz', b'the replacement mission')]
    fake.assert_clean()


def test_a_failed_upload_leaves_the_old_file_alone(fake):
    device = fake.devices['usb#1'] = rc_device()
    device.fail_write_after = 6
    mission = WAYPOINT + '/uuid-1'
    source = _local(b'the replacement mission')
    client = wpd.MTPClient()
    try:
        with pytest.raises(wpd.WPDError) as error:
            client.copy_to_device(source, 'DJI RC 2', mission + '/uuid-1.kmz', overwrite=True)
        assert isinstance(error.value, OSError)
        assert 'IStream::Write' in str(error.value)
    finally:
        client.close()
        os.remove(source)
    assert [(n.name, n.data) for n in device.children(device.path(mission))] == \
        [('uuid-1.kmz', b'old mission')]
    fake.assert_clean()


def test_deletes_a_file(fake):
    device = fake.devices['usb#1'] = rc_device()
    client = wpd.MTPClient()
    try:
        client.delete('DJI RC 2', WAYPOINT + '/uuid-1/uuid-1.kmz')
        assert client.list_folder('DJI RC 2', WAYPOINT + '/uuid-1') == []
        with pytest.raises(FileNotFoundError):
            client.delete('DJI RC 2', WAYPOINT + '/uuid-1/uuid-1.kmz')
    finally:
        client.close()
    assert device.children(device.path(WAYPOINT + '/uuid-1')) == []
    fake.assert_clean()


def test_no_device_is_a_runtime_error(fake):
    with pytest.raises(RuntimeError):
        wpd.MTPClient()
    fake.assert_clean()


def test_windows_check_script_runs_on_the_fake_rc(fake, monkeypatch, capsys):
    """tools/check_mtp_windows.py, read-only then --write, against the fake RC:
    its own logic is checked here; on Windows it checks the real API."""
    spec = importlib.util.spec_from_file_location('check_mtp_windows', ROOT / 'tools' / 'check_mtp_windows.py')
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    uuid = '6f1c2a9e-0d4b-4c43-9d55-1b2a3c4d5e6f'
    device = fake.devices['usb#1'] = rc_device()
    mission = device.add(device.path(WAYPOINT), uuid, 'folder')
    kmz = tempfile.mktemp()
    with zipfile.ZipFile(kmz, 'w') as archive:
        archive.writestr('wpmz/template.kml', '<wpml:createTime>1700000000000</wpml:createTime>')
    device.add(mission, uuid + '.kmz', 'file', Path(kmz).read_bytes())
    os.remove(kmz)
    original = Path(tempfile.mktemp())
    original.write_bytes(device.nodes[device.path(f'{WAYPOINT}/{uuid}/{uuid}.kmz')].data)
    monkeypatch.setattr(script, 'load_module', lambda: wpd)
    monkeypatch.setattr(script.sys, 'platform', 'win32')

    monkeypatch.setattr(script.sys, 'argv', ['check'])
    assert script.main() == 0
    monkeypatch.setattr(script.sys, 'argv', ['check', '--write'])
    assert script.main() == 0, capsys.readouterr().out

    output = capsys.readouterr().out
    assert 'OK  safe replace' in output and 'OK  delete' in output
    assert device.names(f'{WAYPOINT}/{uuid}') == [uuid + '.kmz']
    assert device.nodes[device.path(f'{WAYPOINT}/{uuid}/{uuid}.kmz')].data == original.read_bytes()
    assert device.names('Internal shared storage/Download') == []
    original.unlink()
    fake.assert_clean()
