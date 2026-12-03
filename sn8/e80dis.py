# SPDX-License-Identifier: GPL-2.0-or-later
"""Side-effect-free E80B/E84B instruction rendering for diagnostics.

Reuses this project's common instruction metadata with family-specific
overrides. Decoding an instruction does not implement its execution.
No changes are made to SN8F2288's global opcode table.
"""
from .libsn8 import opcode_dict, NUL_SPACE, ZRO_SPACE, RAM_SPACE, ROM_SPACE, IMM_SPACE, NoOperand
from .e80regs import SFR_NAMES

# E80B additions/differences, checked against the family instruction list.
# entry: operand space, mnemonic, left/right operand captions.
EXTRA = {
    0x01: (RAM_SPACE, 'TS0M', None, NoOperand),
    0x04: (RAM_SPACE, 'COM', None, NoOperand),
    0x05: (RAM_SPACE, 'COMM', None, NoOperand),
    0x0c: (NUL_SPACE, 'DAA', NoOperand, NoOperand),
    0x38: (RAM_SPACE, 'MUL', 'A', None),
    0x39: (RAM_SPACE, 'INC', None, NoOperand),
    0x3a: (RAM_SPACE, 'INCM', None, NoOperand),
    0x3b: (RAM_SPACE, 'DEC', None, NoOperand),
    0x3c: (NUL_SPACE, 'CALLHL', NoOperand, NoOperand),
    0x3d: (NUL_SPACE, 'CALLYZ', NoOperand, NoOperand),
    0x3e: (RAM_SPACE, 'DECM', None, NoOperand),
    0x3f: (IMM_SPACE, 'RETLW', None, NoOperand),
}


def disassemble(instruction, *, rbank=None):
    if not 0 <= instruction <= 0xffff:
        raise ValueError('Expected a 16-bit instruction')
    if rbank is not None and not 0 <= rbank <= 7:
        raise ValueError('Expected RBANK 0..7 or unknown')
    high, low = instruction >> 8, instruction & 0xff
    if 0x30 <= high <= 0x37:
        return 'B0MOV %s, #0x%02x' % (SFR_NAMES[0x80 + (high & 7)], low)
    key = high & (0xc0 if high >= 0x80 else 0xf8) if high >= 0x40 else high
    if key in EXTRA:
        space, mnemonic, left, right = EXTRA[key]
        mask = 0xff
    elif key in opcode_dict:
        mask, space, _, _, mnemonic, left, right = opcode_dict[key]
    else:
        return 'DW 0x%04x ; unknown E80B opcode' % instruction
    # B0MOV 2Fxx addresses bank zero, unlike a banked MOV.
    if key == 0x2f:
        space = ZRO_SPACE
    if space == NUL_SPACE:
        # Only render the canonical encoding for no-operand instructions.
        if low:
            return 'DW 0x%04x ; noncanonical E80B opcode' % instruction
        return mnemonic
    operand = instruction & mask
    if space == IMM_SPACE:
        text = '#0x%02x' % operand
    elif space == ROM_SPACE:
        text = '0x%04x' % operand
    else:
        if space == ZRO_SPACE or rbank == 0:
            text = SFR_NAMES.get(operand, '0x%02x' % operand)
        elif rbank is None:
            text = '[RBANK]:0x%02x' % operand
        else:
            text = '0x%03x' % ((rbank << 8) | operand)
        if 0x40 <= high < 0x80:
            text += '.%i' % ((instruction >> 8) & 7)
    captions = [caption if isinstance(caption, str) else text
                for caption in (left, right) if caption is not NoOperand]
    return mnemonic + (' ' + ', '.join(captions) if captions else '')
