import unittest
import ast
import os
from pathlib import Path

from sn8.e80dis import disassemble
from sn8.e80regs import SFR_NAMES
from sn8.libsn8 import opcode_dict
from sn8.simsn8e80 import REGISTERS, UnsupportedHardware
from test_e80 import cpu_for


class E80DisassemblyTest(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('SN8DIS_CHIPS'), 'Set SN8DIS_CHIPS for optional read-only reference audit')
    def test_reference_e84b_tables_agree_without_importing_reference_code(self):
        tree = ast.parse(Path(os.environ['SN8DIS_CHIPS']).read_text())
        assignment, = [node for node in tree.body if isinstance(node, ast.Assign)
                       and any(isinstance(target, ast.Name) and target.id == 'SN8F22E84B'
                               for target in node.targets)]
        # Read literal metadata only: no execution/import or bytecode writes
        # inside the user's read-only sn8dis checkout.
        chip = assignment.value
        registers = dict(ast.literal_eval(chip.args[2].args[0]))
        self.assertEqual(SFR_NAMES, registers)
        for entry in chip.args[1].args[0].elts:
            word = ast.literal_eval(entry.elts[0])
            mnemonic = ast.literal_eval(entry.elts[1].args[0]).split('_')[0]
            with self.subTest(word=word):
                self.assertEqual(disassemble(word).split()[0], mnemonic)

    def test_e84b_differences_and_extended_instructions(self):
        cases = {
            0x04bc: 'COM TC1M', 0x05bc: 'COMM TC1M',
            0x01bc: 'TS0M TC1M', 0x3800: 'MUL A, 0x00',
            0x3900: 'INC 0x00', 0x3a00: 'INCM 0x00',
            0x3b00: 'DEC 0x00', 0x3e00: 'DECM 0x00',
            0x3c00: 'CALLHL', 0x3d00: 'CALLYZ',
            0x3fa4: 'RETLW #0xa4', 0x0c00: 'DAA',
        }
        for word, text in cases.items():
            with self.subTest(word=word):
                self.assertEqual(disassemble(word, rbank=0), text)

    def test_fixed_page_sfr_names(self):
        self.assertEqual(disassemble(0x2fbc), 'B0MOV TC1M, A')
        self.assertEqual(disassemble(0x6a9b), 'B0BSET P0W.2')
        self.assertEqual(disassemble(0x3101), 'B0MOV H, #0x01')

    def test_banked_names_require_bank_context(self):
        self.assertEqual(disassemble(0x1ebc), 'MOV A, [RBANK]:0xbc')
        self.assertEqual(disassemble(0x1ebc, rbank=0), 'MOV A, TC1M')
        self.assertEqual(disassemble(0x1ebc, rbank=1), 'MOV A, 0x1bc')

    def test_rom_addresses(self):
        self.assertEqual(disassemble(0xbf00), 'JMP 0x3f00')
        self.assertEqual(disassemble(0xc118), 'CALL 0x0118')

    def test_noncanonical_no_operand_encoding_not_silently_accepted(self):
        self.assertIn('DW 0x0001', disassemble(1))
        self.assertIn('noncanonical', disassemble(0x3c01))

    def test_classic_instruction_table_not_modified(self):
        self.assertEqual(opcode_dict[4][4], 'PUSH')
        self.assertEqual(opcode_dict[5][4], 'POP')

    def test_named_metadata_is_not_hardware_implementation(self):
        cpu = cpu_for()
        self.assertEqual(SFR_NAMES[0xbc], 'TC1M')
        with self.assertRaisesRegex(UnsupportedHardware, r'register 0xbc \(TC1M\)'):
            cpu.write(0xbc, 0)

    def test_implemented_register_names_agree(self):
        for name, address in REGISTERS.items():
            if name != 'UFRECTL':  # Historical alias for PHYPRM.
                self.assertEqual(SFR_NAMES[address], name)

    def test_all_words_render_without_mutating_classic_metadata(self):
        before = opcode_dict.copy()
        for word in range(0x10000):
            self.assertTrue(disassemble(word))
        self.assertEqual(opcode_dict, before)

    def test_invalid_input_rejected(self):
        for word in (-1, 0x10000):
            with self.assertRaises(ValueError):
                disassemble(word)
        with self.assertRaises(ValueError):
            disassemble(0, rbank=8)


if __name__ == '__main__':
    unittest.main()
