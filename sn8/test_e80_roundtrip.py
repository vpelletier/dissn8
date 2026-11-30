"""Exhaustive E80B assembler/disassembler and firmware round-trip tests."""
import os
from pathlib import Path
from struct import pack, unpack
import sys
import tempfile
import unittest

from . import assn8, dissn8
from .libsn8 import opcode_dict, e80b_opcode_dict


def _run_dissn8(binary_bytes, cfg_paths, method='walker'):
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        in_bin = tmp / 'input.bin'
        out_asm = tmp / 'output.asm'
        in_bin.write_bytes(binary_bytes)
        argv = ['dissn8', '-m', method]
        for cfg_path in cfg_paths:
            argv.extend(['-c', str(cfg_path)])
        argv.extend(['-o', str(out_asm), str(in_bin)])
        old_argv = sys.argv
        try:
            sys.argv = argv
            dissn8.main()
        finally:
            sys.argv = old_argv
        return out_asm.read_text(encoding='utf-8')


class E80BAssemblerDisassemblerTest(unittest.TestCase):
    CFG_PATH = Path(__file__).with_name('sn8f22e84b.cfg')

    def test_classic_opcode_dict_unchanged(self):
        self.assertEqual(opcode_dict[0x04][4], 'PUSH')
        self.assertEqual(opcode_dict[0x05][4], 'POP')
        self.assertIn(0x2c, opcode_dict)
        self.assertNotIn(0x38, opcode_dict)
        self.assertEqual(e80b_opcode_dict[0x04][4], 'COM')
        self.assertEqual(e80b_opcode_dict[0x05][4], 'COMM')
        self.assertNotIn(0x2c, e80b_opcode_dict)

    def test_e80b_extended_instructions_assemble_to_exact_words(self):
        source = '\n'.join([
            'CHIP SN8F22E84B',
            '.CODE',
            'ORG 0x0000',
            'TS0M 0x10',
            'COM 0x11',
            'COMM 0x12',
            'DAA',
            'B0MOV L, #0x34',
            'B0MOV H, #0x02',
            'B0MOV X, #0x56',
            'MUL A, 0x13',
            'INC 0x14',
            'INCM 0x15',
            'DEC 0x16',
            'DECM 0x17',
            'CALLHL',
            'CALLYZ',
            'RETLW #0xa4',
            'B0MOV @HL, A',
            'B0MOV A, @YZ',
            'B0BSET FUDE',
            'B0BCLR FUSBIRQ',
            'ENDP',
            '',
        ])
        binary = assn8.assemble(source)
        self.assertEqual(len(binary), 0x8000)
        words = unpack('<16384H', binary)
        self.assertEqual(words[:19], (
            0x0110, 0x0411, 0x0512, 0x0c00,
            0x3034, 0x3102, 0x3556, 0x3813,
            0x3914, 0x3a15, 0x3b16, 0x3e17,
            0x3c00, 0x3d00, 0x3fa4,
            0x2f90, 0x2e91, 0x6fcc, 0x6497,
        ))

    def test_removed_sn8f2288_mnemonics_rejected_on_e80b(self):
        for mnemonic in ('PUSH', 'POP', 'XCH A, 0x10'):
            with self.subTest(mnemonic=mnemonic):
                source = f'CHIP SN8F22E84B\n.CODE\nORG 0\n{mnemonic}\nENDP\n'
                with self.assertRaises((NameError, SyntaxError)):
                    assn8.assemble(source)

    def test_exhaustive_65536_word_round_trip(self):
        for bank in range(4):
            base = bank * 0x4000
            original = pack('<16384H', *range(base, base + 0x4000))
            with self.subTest(bank=bank):
                asm = _run_dissn8(original, [self.CFG_PATH], method='systematic')
                reassembled = assn8.assemble(asm)
                self.assertEqual(reassembled, original)

    def test_noncanonical_nul_space_and_reserved_words_preserved(self):
        words = [0] * 0x4000
        words[0x0000] = 0x8020  # JMP 0x0020
        words[0x0020] = 0x0000  # canonical NOP
        words[0x0021] = 0x0001  # noncanonical NOP
        words[0x0022] = 0x0c66  # noncanonical DAA
        words[0x0023] = 0x0d12  # noncanonical MOVC
        words[0x0024] = 0x0e34  # noncanonical RET
        words[0x0025] = 0x0f56  # noncanonical RETI
        words[0x0026] = 0x3c78  # noncanonical CALLHL
        words[0x0027] = 0x3d9a  # noncanonical CALLYZ
        words[0x0028] = 0x2c10  # illegal XCH on E80B
        words[0x0029] = 0x0e00  # canonical RET
        words[0x3e00:0x3e10] = [0xffff] * 16
        words[0x3ff8:0x4000] = [0x0000, 0xffff, 0x1234, 0xabcd, 0x2543, 0x8610, 0xfa5a, 0xf500]
        original = pack('<16384H', *words)
        for method in ('walker', 'systematic'):
            with self.subTest(method=method):
                asm = _run_dissn8(original, [self.CFG_PATH], method=method)
                self.assertEqual(assn8.assemble(asm), original)

    def test_jump_table_with_ret_and_retlw_round_trips_in_walker(self):
        words = [0] * 0x4000
        words[0x0000] = 0x8020  # JMP 0x0020
        words[0x0020] = 0x0393  # B0ADD PCL, A
        words[0x0021] = 0x8030  # JMP 0x0030
        words[0x0022] = 0x0e00  # RET
        words[0x0023] = 0x3fa4  # RETLW #0xa4
        words[0x0024] = 0x8032  # JMP 0x0032
        words[0x0030] = 0x0000  # NOP
        words[0x0031] = 0x0e00  # RET
        words[0x0032] = 0x0c00  # DAA
        words[0x0033] = 0x0e00  # RET
        original = pack('<16384H', *words)
        asm = _run_dissn8(original, [self.CFG_PATH], method='walker')
        self.assertIn('RETLW\t#0xa4', asm)
        self.assertIn('DAA', asm)
        self.assertEqual(assn8.assemble(asm), original)


def _load_dump_bytes(dump_path):
    from boot_probe import load
    return pack('<16384H', *load(Path(dump_path)))


class RealFirmwareRoundTripTest(unittest.TestCase):
    CFG_PATH = Path(__file__).with_name('sn8f22e84b.cfg')

    def _assert_dump_round_trips(self, dump_path):
        original = _load_dump_bytes(dump_path)
        for method in ('walker', 'systematic'):
            with self.subTest(method=method):
                asm = _run_dissn8(original, [self.CFG_PATH], method=method)
                self.assertEqual(assn8.assemble(asm), original)

    @unittest.skipUnless(os.environ.get('SN8_USB_DUMP'), 'Set SN8_USB_DUMP for J95 round-trip test')
    def test_j95_dump_round_trip(self):
        self._assert_dump_round_trips(os.environ['SN8_USB_DUMP'])

    @unittest.skipUnless(os.environ.get('SN8_E80B_DUMP'), 'Set SN8_E80B_DUMP for J90S round-trip test')
    def test_j90s_dump_round_trip(self):
        self._assert_dump_round_trips(os.environ['SN8_E80B_DUMP'])


if __name__ == '__main__':
    unittest.main()
