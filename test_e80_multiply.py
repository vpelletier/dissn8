"""E80B MUL semantics from the family manual instruction summary."""
import unittest

from sn8.libsn8 import opcode_dict
from sn8.simsn8e80 import UnsupportedHardware
from test_e80 import cpu_for


class MultiplyTest(unittest.TestCase):
    def test_all_unsigned_byte_products_and_low_byte_zero_flag(self):
        cpu = cpu_for()
        cpu.flash[0] = 0x3809
        cpu.RBANK = 3
        for accumulator in range(256):
            for operand in range(256):
                cpu.pc = 0
                cpu.A = accumulator
                cpu.ram[0x309] = operand
                product = accumulator * operand
                # Start Z opposite to its expected result. Exercise every
                # combination of carry/digit-carry while preserving other bits.
                flags = 0xf8 | ((accumulator & 3) << 1) | bool(product & 255)
                cpu.PFLAG = flags
                before = cpu.cycle_count
                cpu.step()
                self.assertEqual(cpu.A, product & 255)
                self.assertEqual(cpu.R, product >> 8)
                self.assertEqual(cpu.PFLAG, (flags & ~1) | ((product & 255) == 0))
                self.assertEqual(cpu.ram[0x309], operand)
                self.assertEqual(cpu.pc, 1)
                self.assertEqual(cpu.cycle_count - before, 2)

    def test_live_fault_instruction_address_and_bank(self):
        cpu = cpu_for()
        cpu.flash[0x182f] = 0x3809
        cpu.pc, cpu.RBANK = 0x182f, 3
        cpu.A = 128
        cpu.ram[0x009], cpu.ram[0x309] = 3, 2
        cpu.step()
        self.assertEqual((cpu.R, cpu.A, cpu.FZ), (1, 0, True))
        self.assertEqual(cpu.pc, 0x1830)  # ROM PC counts words.
        self.assertEqual(cpu.last_instruction_pc, 0x182f)
        self.assertEqual(cpu.ram[0x309], 2)  # RAM operand is one byte.
        self.assertEqual(cpu.ram[0x009], 3)

    def test_r_operand_is_read_before_r_result_is_written(self):
        cpu = cpu_for()
        cpu.flash[0] = 0x3882
        cpu.A, cpu.R = 0xff, 0xff
        cpu.step()
        self.assertEqual((cpu.R, cpu.A), (0xfe, 1))

    def test_indirect_operand_uses_existing_ram_access_checks(self):
        cpu = cpu_for()
        cpu.flash[0] = 0x3890  # MUL A, @HL in bank zero.
        cpu.H, cpu.L = 3, 9
        cpu.ram[0x309] = 7
        cpu.A = 9
        cpu.step()
        self.assertEqual((cpu.R, cpu.A), (0, 63))
        self.assertEqual((cpu.H, cpu.L), (3, 9))

    def test_undefined_accumulator_and_operand_are_not_zero_filled(self):
        cpu = cpu_for()
        cpu.flash[0] = 0x3809
        cpu.ram[9] = 1
        with self.assertRaisesRegex(ValueError, 'accumulator'):
            cpu.step()
        cpu.pc, cpu.A, cpu.R = 0, 3, 0x55
        cpu.ram[9] = None
        with self.assertRaisesRegex(ValueError, 'Uninitialized E80B RAM'):
            cpu.step()
        self.assertEqual((cpu.A, cpu.R), (3, 0x55))

    def test_unmapped_bank_operand_still_fails(self):
        cpu = cpu_for()
        cpu.flash[0] = 0x3809
        cpu.A, cpu.RBANK = 3, 7
        with self.assertRaisesRegex(UnsupportedHardware, 'Unmapped'):
            cpu.step()

    def test_two_cycles_advance_timer_without_splitting_instruction(self):
        cpu = cpu_for()
        cpu.flash[0] = 0x3809
        cpu.A, cpu.ram[9] = 0x80, 2
        cpu.TC1C, cpu.TC1M = 255, 0xf0
        cpu.INTEN1, cpu.FGIE = 4, 1
        cpu.step()
        self.assertEqual((cpu.R, cpu.A, cpu.pc), (1, 0, 1))
        self.assertEqual(cpu.TC1C, 1)
        self.assertEqual(cpu.INTRQ1 & 4, 4)
        cpu.step()
        self.assertEqual(cpu.pc, 0x12)
        self.assertEqual(cpu.STK0L, 1)
        self.assertEqual(cpu.STK0H, 0)

    def test_classic_opcode_table_is_not_changed(self):
        self.assertNotIn(0x38, opcode_dict)


if __name__ == '__main__':
    unittest.main()
