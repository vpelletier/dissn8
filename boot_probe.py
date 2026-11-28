#!/usr/bin/env python3
"""Strict E80B reset-path probe, NOT a complete MCU/peripheral emulator.

Runs the actual dumped instructions until application/recovery entry.
Unimplemented instructions fail loudly. No USB access or flash writes.
"""
import argparse
from pathlib import Path
import re
import struct


def load(path):
    data = path.read_bytes()
    if path.suffix == ".txt":
        image = bytearray(0x8000)
        seen = set()
        for line in data.decode().splitlines():
            match = re.fullmatch(r"([0-9a-fA-F]{4}):\s*([0-9a-fA-F]+)\s*", line)
            if not match:
                continue
            start = int(match[1], 16) * 2
            payload = bytes.fromhex(match[2])
            if start + len(payload) > len(image):
                raise ValueError("Record exceeds flash")
            for offset, value in enumerate(payload, start):
                if offset in seen:
                    raise ValueError("Overlapping dump records")
                seen.add(offset)
                image[offset] = value
        if len(seen) != len(image):
            raise ValueError("Expected complete 32-KiB flash dump")
        data = bytes(image)
    if len(data) != 0x8000:
        raise ValueError("Expected raw 32-KiB flash, without compiler header")
    return list(struct.unpack("<16384H", data))


def run(flash, *, initial_ram=None, max_steps=4096):
    if len(flash) != 0x4000:
        raise ValueError("Expected 16384 ROM words")
    # Caller-supplied RAM permits checking that the real clearing loop executes.
    # Work on a copy: neither caller RAM nor flash is modified.
    ram = [0] * 0x800 if initial_ram is None else list(initial_ram)
    if len(ram) != 0x800:
        raise ValueError("Expected 2048 addressable RAM/register slots")
    stack = []
    pc = a = 0
    for steps in range(max_steps):
        if pc in (0x118, 0x1e):
            return pc, steps
        address = pc
        op = flash[pc]
        pc += 1
        if op & 0xc000 == 0xc000:  # CALL
            stack.append(pc)
            pc = op & 0x3fff
        elif op & 0xc000 == 0x8000:  # JMP
            pc = op & 0x3fff
        elif op & 0xf800 == 0x3000:  # B0MOV special register, immediate
            ram[0x80 + ((op >> 8) & 7)] = op & 0xff
        elif op >> 8 == 0x2d:  # MOV A, immediate
            a = op & 0xff
        elif op == 0x2fd2:  # Boot's initial UCFG write, recorded without USB effects
            ram[0xd2] = a
        elif op == 0x2b90:  # CLR @HL
            ram[(ram[0x81] << 8) | ram[0x80]] = 0
        elif op == 0x2680:  # DECMS L: skip next if result zero
            ram[0x80] = (ram[0x80] - 1) & 0xff
            if not ram[0x80]:
                pc += 1
        elif op == 0x0e00:
            if not stack:
                raise RuntimeError(f"ROM {address:04x}: return stack underflow")
            pc = stack.pop()
        elif op == 0x0d00:  # MOVC: ROM word to R:A
            word = flash[(ram[0x84] << 8) | ram[0x83]]
            a, ram[0x82] = word & 0xff, word >> 8
        elif op >> 8 == 0x06:  # CMPRS A, immediate
            if a == op & 0xff:
                pc += 1
        elif op != 0:
            raise NotImplementedError(f"ROM {address:04x}: opcode {op:04x}")
    raise RuntimeError("Instruction limit exceeded")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dump", type=Path)
    args = parser.parse_args()
    flash = load(args.dump)
    for name, marker, expected in (
        ("original", flash[0x100], 0x118),
        ("invalid marker", flash[0x100] & 0xff00, 0x1e),
        ("only low byte A4", 0x00a4, 0x118),
    ):
        modified = flash.copy()
        modified[0x100] = marker
        target, steps = run(modified)
        if target != expected:
            raise AssertionError(f"{name}: unexpected target {target:04x}")
        print(f"PASS {name}: marker={marker:04x}, entry={target:04x}, "
              f"{steps} instructions")


if __name__ == "__main__":
    main()
