"""Read Core Audio UIDs and match them conservatively to PortAudio rows."""
import ctypes as C
from collections import Counter
import json
import sys

VIRTUAL_MIC_UID = 'cn.voxmod.audio.virtual-microphone.v1'
VIRTUAL_MIC_NAME = '声域虚拟麦克风'


def is_virtual_microphone(row):
    """An output-only virtual device cannot be selected by OBS as an input."""
    return bool(row.get('virtual') and row.get('max_input_channels', 0) > 0
                and row.get('max_output_channels', 0) > 0)


def routing_status(rows):
    own = [row for row in rows if row.get('uid') == VIRTUAL_MIC_UID and is_virtual_microphone(row)]
    compatible = [row for row in rows if is_virtual_microphone(row)]
    return dict(driver_ready=len(own) == 1, driver_uid=VIRTUAL_MIC_UID,
                virtual_microphones=[dict(name=row['name'], key=row['key'], uid=row['uid']) for row in compatible],
                physical_microphones=sum(not row['virtual'] and row['max_input_channels'] > 0 for row in rows))


def validate_route(rows, config):
    microphone = select_device(rows, config['input_key'], 'input')
    output = select_device(rows, config['output_key'], 'output')
    mode = config.get('route_mode', 'preview')
    if mode == 'virtual':
        if not is_virtual_microphone(output):
            raise ValueError('OBS／游戏需要同时具备录音和播放通道的虚拟麦克风，请安装驱动后刷新')
    elif mode == 'preview':
        if output['virtual'] or not config.get('headphones_confirmed'):
            raise ValueError('耳机试听请选择实体耳机，并确认已佩戴，避免声反馈')
    else:
        raise ValueError('未知的 Mac 音频路由模式')
    if microphone['key'] == output['key']:
        raise ValueError('原声输入和变声输出不能使用同一设备')
    return microphone, output


def _fourcc(value):
    return int.from_bytes(value.encode('ascii'), 'big')


class _Address(C.Structure):
    _fields_ = [('selector', C.c_uint32), ('scope', C.c_uint32), ('element', C.c_uint32)]


def core_audio_inventory():
    if sys.platform != 'darwin':
        raise RuntimeError('Core Audio 仅在 macOS 可用')
    audio = C.CDLL('/System/Library/Frameworks/CoreAudio.framework/CoreAudio')
    cf = C.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
    audio.AudioObjectGetPropertyDataSize.argtypes = [C.c_uint32, C.POINTER(_Address), C.c_uint32, C.c_void_p, C.POINTER(C.c_uint32)]
    audio.AudioObjectGetPropertyDataSize.restype = C.c_int32
    audio.AudioObjectGetPropertyData.argtypes = [C.c_uint32, C.POINTER(_Address), C.c_uint32, C.c_void_p, C.POINTER(C.c_uint32), C.c_void_p]
    audio.AudioObjectGetPropertyData.restype = C.c_int32
    cf.CFStringGetLength.argtypes = [C.c_void_p]
    cf.CFStringGetLength.restype = C.c_long
    cf.CFStringGetCString.argtypes = [C.c_void_p, C.c_void_p, C.c_long, C.c_uint32]
    cf.CFStringGetCString.restype = C.c_bool
    cf.CFRelease.argtypes = [C.c_void_p]
    cf.CFRelease.restype = None

    def property_data(identifier, selector, scope='glob'):
        address = _Address(_fourcc(selector), _fourcc(scope), 0)
        size = C.c_uint32()
        if audio.AudioObjectGetPropertyDataSize(identifier, C.byref(address), 0, None, C.byref(size)) or size.value > 65536:
            return None
        value = C.create_string_buffer(size.value)
        if audio.AudioObjectGetPropertyData(identifier, C.byref(address), 0, None, C.byref(size), value):
            return None
        return value.raw[:size.value]

    def string(identifier, selector):
        raw = property_data(identifier, selector)
        if not raw or len(raw) != C.sizeof(C.c_void_p):
            return ''
        pointer = C.c_void_p.from_buffer_copy(raw)
        if not pointer.value:
            return ''
        try:
            length = cf.CFStringGetLength(pointer)
            if length < 0 or length > 16384:
                return ''
            buffer = C.create_string_buffer(length * 4 + 1)
            return buffer.value.decode('utf-8') if cf.CFStringGetCString(pointer, buffer, len(buffer), 0x08000100) else ''
        finally:
            cf.CFRelease(pointer)

    raw = property_data(1, 'dev#')
    if raw is None or len(raw) % 4:
        raise RuntimeError('无法枚举 Core Audio 设备')
    result = []
    for identifier in (C.c_uint32 * (len(raw) // 4)).from_buffer_copy(raw):
        transport = property_data(identifier, 'tran')
        uid = string(identifier, 'uid ')
        if not uid:
            continue
        result.append(dict(uid=uid, name=string(identifier, 'lnam'),
                           virtual=bool(transport and int.from_bytes(transport, sys.byteorder) == _fourcc('virt')),
                           has_input=bool(property_data(identifier, 'stm#', 'inpt')),
                           has_output=bool(property_data(identifier, 'stm#', 'outp'))))
    return result


def match_devices(portaudio_rows, apis, native_rows):
    """Reject ambiguous joins; saved selections contain native UIDs, not indexes."""
    result = []
    native_uids = Counter(row['uid'] for row in native_rows)
    for index, row in enumerate(portaudio_rows):
        if apis[row['hostapi']]['name'] != 'Core Audio':
            continue
        candidates = [item for item in native_rows if item['name'] == row['name']
                      and item['has_input'] == (row['max_input_channels'] > 0)
                      and item['has_output'] == (row['max_output_channels'] > 0)]
        if len(candidates) != 1 or native_uids[candidates[0]['uid']] != 1:
            continue
        native = candidates[0]
        result.append(dict(index=index, name=row['name'], uid=native['uid'],
                           key=json.dumps(['coreaudio-v1', native['uid']], ensure_ascii=False),
                           virtual=native['virtual'], max_input_channels=int(row['max_input_channels']),
                           max_output_channels=int(row['max_output_channels'])))
    keys = Counter(row['key'] for row in result)
    return [row for row in result if keys[row['key']] == 1]


def devices():
    import sounddevice as sd
    return match_devices(sd.query_devices(), sd.query_hostapis(), core_audio_inventory())


def select_device(rows, key, direction):
    if direction not in ('input', 'output'):
        raise ValueError('无效的音频方向')
    matches = [row for row in rows if row['key'] == key and row[f'max_{direction}_channels'] > 0]
    if len(matches) != 1:
        raise ValueError('设备已断开或无法唯一确认，请刷新后重新选择')
    if direction == 'input' and matches[0]['virtual']:
        raise ValueError('原声输入请选择实体麦克风，避免虚拟设备回授')
    return matches[0]
