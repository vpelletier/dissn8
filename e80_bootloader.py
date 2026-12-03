#!/usr/bin/env python3
"""Run J90S loader enumeration in the experimental E80B shared-engine target.

The marker is invalidated only in a private flash copy to enter recovery.
This script never opens USB devices or writes dump/firmware files.
"""
import argparse
import hashlib
from io import BytesIO
from pathlib import Path
from struct import pack, unpack_from

from boot_probe import load
from sn8.simsn8e80 import SN8F22E80B, BootloaderHost


def boot(flash, target, max_steps=10000, *, emulate_flash=False, usb_ram_initial_byte=None):
    cpu = SN8F22E80B(BytesIO(pack('<16384H', *flash)), emulate_flash=emulate_flash,
                   usb_ram_initial_byte=usb_ram_initial_byte)
    for steps in range(max_steps):
        if cpu.pc == target:
            return cpu, steps
        cpu.step()
    raise TimeoutError('Boot instruction limit at PC %#04x' % cpu.pc)


def enumerate_loader(flash, *, emulate_flash=False):
    modified = flash.copy()
    modified[0x100] &= 0xff00
    cpu, _ = boot(modified, 0x26, emulate_flash=emulate_flash)
    host = BootloaderHost(cpu)
    host.reset()
    short = host.controlRead(0x80, 6, 0x0100, 0, 8)
    host.controlWrite(0x00, 5, 1, 0, b'')
    if cpu.UDA & 0x7f != 1:
        raise AssertionError('Firmware did not apply SET_ADDRESS')
    device = host.controlRead(0x80, 6, 0x0100, 0, 18)
    if device[:8] != short or len(device) != 18 or device[7] != 64:
        raise AssertionError('Inconsistent device descriptor')
    config_head = host.controlRead(0x80, 6, 0x0200, 0, 9)
    config_length = unpack_from('<H', config_head, 2)[0]
    config = host.controlRead(0x80, 6, 0x0200, 0, config_length)
    if len(config) != config_length or config[:9] != config_head:
        raise AssertionError('Inconsistent configuration descriptor')
    host.controlWrite(0x00, 9, config[5], 0, b'')
    report = host.controlRead(0x81, 6, 0x2200, 0, 255)
    if not report:
        raise AssertionError('Empty HID report descriptor')
    if cpu.flash != modified:
        raise AssertionError('Enumeration unexpectedly modified flash')
    return cpu, device, config, report


def program_packet(address, words, *, erase=False):
    """Build a report for the SIMULATED loader, not a physical USB transport."""
    if not 0 <= address < 0x4000:
        raise ValueError('Expected a physical ROM word address')
    if not 1 <= len(words) <= 28 or any(not 0 <= word <= 0xffff for word in words):
        raise ValueError('A loader report carries 1..28 16-bit words')
    header = bytes([7, 1, (len(words) - 1) << 3,
                    address >> 8, address & 0xff, 0x80 if erase else 0, 0, 0])
    return (header + pack('<%iH' % len(words), *words)).ljust(64, b'\x00')


def flash_probe(cpu):
    """Erase/program one scratch page in the enumerated emulator ONLY."""
    if not cpu.emulate_flash:
        raise ValueError('In-memory flash must be enabled explicitly')
    original = cpu.flash.copy()
    start = 0x2200
    expected = [(0x1234 + index * 257) & 0xffff for index in range(256)]
    host = BootloaderHost(cpu)
    offset = 0
    while offset < 256:
        # Payload <=28 words; never cross a 32-word programming boundary.
        count = min(28, 32 - (offset & 31), 256 - offset)
        packet = program_packet(start + offset, expected[offset:offset + count],
                                erase=offset == 0)
        host.controlWrite(0x21, 9, 0x0307, 0, packet)
        offset += count
    if cpu.flash[start:start + 256] != expected:
        raise AssertionError('In-memory programmed data differs')
    if cpu.flash[:start] != original[:start] or cpu.flash[start + 256:] != original[start + 256:]:
        raise AssertionError('Flash outside scratch page changed')
    return cpu.flash_operations


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dump', type=Path)
    parser.add_argument('--flash-test', action='store_true',
                        help='Opt into erase/program testing in emulator memory only')
    args = parser.parse_args()
    flash = load(args.dump)
    print('Input raw-flash SHA256:', hashlib.sha256(pack('<16384H', *flash)).hexdigest())
    for marker, target in ((flash[0x100], 0x118), (0xa400, 0x1e), (0x00a4, 0x118)):
        modified = flash.copy()
        modified[0x100] = marker
        cpu, steps = boot(modified, target)
        print('PASS shared CPU: marker=%04x entry=%04x instructions=%i engine_ticks=%i'
              % (marker, target, steps, cpu.cycle_count))
    cpu, device, config, report = enumerate_loader(flash, emulate_flash=args.flash_test)
    vendor, product = unpack_from('<HH', device, 8)
    print('PASS loader enumeration: %04x:%04x, USB address=%i, EP0=%i bytes'
          % (vendor, product, cpu.UDA & 0x7f, device[7]))
    print('Device descriptor:', device.hex())
    print('Configuration descriptor:', config.hex())
    print('HID report descriptor:', report.hex())
    print('PASS SET_ADDRESS, SET_CONFIGURATION and descriptors; simulated flash unchanged')
    if args.flash_test:
        operations = flash_probe(cpu)
        erases = sum(op.command == 0xc3 for op in operations)
        programs = sum(op.command == 0x5a for op in operations)
        print('PASS in-memory flash: %i erase + %i program commands, ROM 2200..22ff verified'
              % (erases, programs))
        print('PASS all other flash words unchanged, including BOTH bootloader pages')


if __name__ == '__main__':
    main()
