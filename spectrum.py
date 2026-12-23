"""Minimal Spectrum preset transport. Protocol reference: VitaminDB/linux-legion."""
import fcntl
import time
from pathlib import Path

LENGTH = 960


def report_length(desc):
    pos, report, size, count, bits = 0, 0, 0, 0, 0
    stack = []
    while pos < len(desc):
        prefix = desc[pos]
        if prefix == 0xfe:
            pos += 3 + desc[pos + 1]
            continue
        length = (0, 1, 2, 4)[prefix & 3]
        value = int.from_bytes(desc[pos + 1:pos + 1 + length], 'little')
        tag = prefix & 0xfc
        if tag == 0x84: report = value
        elif tag == 0x74: size = value
        elif tag == 0x94: count = value
        elif tag == 0xa4: stack.append((report, size, count))
        elif tag == 0xb4: report, size, count = stack.pop()
        elif tag == 0xb0 and report == 7: bits += size * count
        pos += length + 1
    return bits // 8


class Keyboard:
    def __enter__(self):
        candidates = []
        for node in sorted(Path('/sys/class/hidraw').glob('hidraw*')):
            device = node / 'device'
            event = (device / 'uevent').read_text()
            if 'HID_ID=0003:0000048D:0000C988' not in event.upper():
                continue
            if report_length((device / 'report_descriptor').read_bytes()) == LENGTH - 1:
                candidates.append(Path('/dev') / node.name)
        if len(candidates) != 1:
            raise RuntimeError(f'Expected one Spectrum 048d:c988 interface, found {len(candidates)}.')
        self.file = candidates[0].open('r+b', buffering=0)
        try:
            fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if self.query(0xd1)[4] != 0:
                raise RuntimeError('Controller rejected Spectrum compatibility query.')
        except BaseException:
            self.file.close()
            raise
        return self

    def __exit__(self, *args):
        self.file.close()

    def send(self, opcode, *params):
        packet = bytearray(LENGTH)
        packet[:4] = bytes([7, opcode, 0xc0, 3])
        packet[4:4 + len(params)] = bytes(params)
        fcntl.ioctl(self.file, 0xc3c04806, packet)

    def receive(self):
        packet = bytearray(LENGTH)
        packet[0] = 7
        fcntl.ioctl(self.file, 0xc3c04807, packet)
        return packet

    def query(self, opcode, *params):
        for delay in (0.05, 0.1, 0.2):
            self.receive()
            self.send(opcode, *params)
            time.sleep(delay)
            reply = self.receive()
            if reply[0] == 7 and reply[1] == opcode:
                return reply
        raise RuntimeError(f'No Spectrum response to 0x{opcode:02x}; close other RGB apps and retry.')

    def preset(self):
        slot = self.query(0xca)[4]
        if slot not in range(1, 7):
            raise RuntimeError(f'Unexpected preset value: {slot}')
        return slot

    def set_preset(self, slot):
        if slot not in range(1, 7):
            raise ValueError('Preset must be between 1 and 6.')
        self.send(0xc8, slot)
        time.sleep(0.1)
        actual = self.preset()
        if actual != slot:
            raise RuntimeError(f'Requested preset {slot}; controller reports {actual}.')
        return actual

    def zones(self):
        reply = self.query(0xc4, 7)
        height, width = reply[5:7]
        if not 0 < height <= 32 or not 0 < width <= 64:
            raise RuntimeError('Invalid keyboard matrix dimensions.')
        codes = []
        for y in range(height):
            page = self.query(0xc5, 7, y)
            if page[4:6] != bytes([7, y]):
                raise RuntimeError('Keyboard matrix response mismatch.')
            for x in range(width):
                code = int.from_bytes(page[7 + 3*x:9 + 3*x], 'little')
                if code and code not in codes:
                    codes.append(code)
        page = self.query(0xc5, 8, 0)
        if page[4:6] != bytes([8, 0]):
            raise RuntimeError('Extra lighting zone response mismatch.')
        for x in range(width):
            code = int.from_bytes(page[7 + 3*x:9 + 3*x], 'little')
            if code and code not in codes:
                codes.append(code)
        return codes

    def inspect(self):
        slot = self.preset()
        zones = self.zones()
        raw = self.query(0xcc, slot)
        if raw[4] != slot:
            raise RuntimeError('Preset readback mismatch.')
        layers = decode_layers(raw)
        colors = {}
        for header, palette, keys in layers:
            if header[2] == 11 and len(palette) == 3:
                for key in (zones if keys == [0x65] else keys):
                    colors[str(key)] = '#' + palette.hex()
        return dict(slot=slot, zones=zones, colors=colors, original=raw.hex())

    def paint(self, data):
        slot = data['slot']
        if self.preset() != slot:
            raise RuntimeError('Active preset changed. Reopen the editor.')
        original = bytes.fromhex(data['original'])
        if len(original) != LENGTH or original[0:2] != bytes([7, 0xcc]) or original[4] != slot:
            raise ValueError('Invalid original preset.')
        current = self.query(0xcc, slot)
        if current[4] != slot or current[7:] != original[7:]:
            raise RuntimeError('Preset was changed elsewhere. Reopen the editor.')
        zones = self.zones()
        edits = {int(k): bytes.fromhex(v.removeprefix('#')) for k, v in data['edits'].items()}
        if not edits or any(k not in zones or len(v) != 3 for k, v in edits.items()):
            raise ValueError('Invalid key colors or unsupported zones.')
        layers = []
        for header, palette, keys in decode_layers(original):
            # Global effects cannot reliably be restricted to individual zones.
            if header[2] in (1, 2, 3, 9, 10, 13) and keys == [0x65]:
                raise ValueError('This preset uses a global effect. Choose a static or zoned preset before painting.')
            remaining = [k for k in (zones if keys == [0x65] else keys) if k not in edits]
            if remaining:
                layers.append((header, palette, remaining))
        for color in set(edits.values()):
            header = bytes([6, 1, 11, 2, 1, 3, 0, 4, 0, 5, 2, 6, 0])
            layers.append((header, color, [k for k, v in edits.items() if v == color]))
        packet = bytearray([7, 0xcb, 0xc0, 3, slot, 1, 1])
        for i, (header, palette, keys) in enumerate(layers, 1):
            if i > 255 or len(keys) > 255:
                raise ValueError('Too many lighting layers or keys.')
            packet.extend(bytes([i]) + header + bytes([len(palette)//3]) + palette + bytes([len(keys)]))
            for key in keys:
                packet.extend(key.to_bytes(2, 'little'))
        if len(packet) > LENGTH:
            raise ValueError('Too many colors for one preset. Use fewer different colors.')
        packet.extend(bytes(LENGTH - len(packet)))
        fcntl.ioctl(self.file, 0xc3c04806, packet)
        time.sleep(0.1)
        readback = self.query(0xcc, slot)
        if decode_layers(readback) != layers:
            raise RuntimeError('Preset write could not be verified. Reopen the editor to inspect it.')
        return slot


def decode_layers(raw):
    layers, pos = [], 7
    while pos < len(raw) and raw[pos]:
        if pos + 16 > len(raw):
            raise ValueError('Truncated lighting layer.')
        header = bytes(raw[pos+1:pos+14])
        if not 1 <= header[2] <= 13:
            raise ValueError('Unknown lighting effect; refusing to modify it.')
        count = raw[pos+14]
        pos += 15
        palette = bytes(raw[pos:pos+count*3])
        pos += count*3
        if pos >= len(raw):
            raise ValueError('Truncated palette.')
        count = raw[pos]
        pos += 1
        if pos + count*2 > len(raw):
            raise ValueError('Truncated zone list.')
        keys = [int.from_bytes(raw[pos+i*2:pos+i*2+2], 'little') for i in range(count)]
        pos += count*2
        layers.append((header, palette, keys))
    return layers
