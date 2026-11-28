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


def boot(flash, target, max_steps=10000):
    cpu = SN8F22E80B(BytesIO(pack('<16384H', *flash)))
    for steps in range(max_steps):
        if cpu.pc == target:
            return cpu, steps
        cpu.step()
    raise TimeoutError('Boot instruction limit at PC %#04x' % cpu.pc)


def enumerate_loader(flash):
    modified = flash.copy()
    modified[0x100] &= 0xff00
    cpu, _ = boot(modified, 0x26)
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dump', type=Path)
    args = parser.parse_args()
    flash = load(args.dump)
    print('Input raw-flash SHA256:', hashlib.sha256(pack('<16384H', *flash)).hexdigest())
    for marker, target in ((flash[0x100], 0x118), (0xa400, 0x1e), (0x00a4, 0x118)):
        modified = flash.copy()
        modified[0x100] = marker
        cpu, steps = boot(modified, target)
        print('PASS shared CPU: marker=%04x entry=%04x instructions=%i engine_ticks=%i'
              % (marker, target, steps, cpu.cycle_count))
    cpu, device, config, report = enumerate_loader(flash)
    vendor, product = unpack_from('<HH', device, 8)
    print('PASS loader enumeration: %04x:%04x, USB address=%i, EP0=%i bytes'
          % (vendor, product, cpu.UDA & 0x7f, device[7]))
    print('Device descriptor:', device.hex())
    print('Configuration descriptor:', config.hex())
    print('HID report descriptor:', report.hex())
    print('PASS SET_ADDRESS, SET_CONFIGURATION and descriptors; simulated flash unchanged')


if __name__ == '__main__':
    main()
