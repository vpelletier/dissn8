#!/usr/bin/env python3
"""Linear E80B/E84B disassembly of a raw flash image or word-addressed dump.

This is diagnostic decoding, not code/data separation or a control-flow graph.
Addresses and --start/--count use ROM words. Banked SFR names are resolved only
when --rbank is explicitly supplied; fixed-page operands always use bank zero.
"""
import argparse
from pathlib import Path

from boot_probe import load
from sn8.e80dis import disassemble


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dump', type=Path)
    parser.add_argument('--start', type=lambda value: int(value, 0), default=0)
    parser.add_argument('--count', type=lambda value: int(value, 0), default=32)
    parser.add_argument('--rbank', type=lambda value: int(value, 0), choices=range(8))
    args = parser.parse_args()
    if not 0 <= args.start < 0x4000 or not 0 <= args.count <= 0x4000 - args.start:
        parser.error('ROM range must lie within 0000..3fff')
    flash = load(args.dump)
    for address in range(args.start, args.start + args.count):
        word = flash[address]
        print('%04x: %04x  %s' % (address, word, disassemble(word, rbank=args.rbank)))


if __name__ == '__main__':
    main()
