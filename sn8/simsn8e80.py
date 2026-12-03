"""Experimental SN8F22E80B bootloader target using the shared SN8 CPU engine.

Reference: SONiX SN8F22E80B family manual v1.9, sections 2, 5.7, 7, 11, 13, 14.
Normal-mode CPU execution, USB EP0 and opt-in in-memory flash are supported.
Vectored IRQ entry/RETI and host-driven application USB are functional models.
No clock-accurate timing or watchdog expiry.
Unsupported registers/peripherals/operations fail, rather than act as RAM.
"""
from dataclasses import dataclass
from struct import pack, unpack
from typing import Optional

from .simsn8 import SN8, ByteProperty, BitProperty, EndpointNAK, EndpointStall
from .e80regs import SFR_NAMES
from .e80dis import disassemble as disassemble_e80


class UnsupportedHardware(NotImplementedError):
    """Execution reached hardware outside the implemented functional subset."""


class FlashPolicyError(UnsupportedHardware):
    """Conservative simulator guardrail; NOT evidence of hardware protection."""


@dataclass(frozen=True)
class FlashOperation:
    command: int
    address: int
    word_count: int
    requested_word_count: int
    source: Optional[int] = None


REGISTERS = {
    'L': 0x80, 'H': 0x81, 'R': 0x82, 'Z': 0x83, 'Y': 0x84, 'X': 0x85,
    'PFLAG': 0x86, 'RBANK': 0x87,
    '@HL': 0x90, '@YZ': 0x91,
    'UPLL': 0x92, 'PCL': 0x93, 'PCH': 0x94, 'OSCM': 0x95, 'WDTR': 0x96,
    'INTRQ0': 0x97, 'INTRQ1': 0x98, 'INTEN0': 0x99, 'INTEN1': 0x9a,
    # Manual 5.7.3/5.7.4: per-pin wake enables, reset zero.
    # These store configuration only; GPIO edge/wakeup execution is unmodeled.
    'P0W': 0x9b, 'P1W': 0x9c,
    'P0M': 0xa0, 'P1M': 0xa1, 'P2M': 0xa2, 'P4M': 0xa3, 'P5M': 0xa4,
    'P0': 0xa5, 'P1': 0xa6, 'P2': 0xa7, 'P4': 0xa8, 'P5': 0xa9,
    'P0UR': 0xaa, 'P1UR': 0xab, 'P2UR': 0xac, 'P4UR': 0xad, 'P5UR': 0xae,
    'T0M': 0xb3, 'T0C': 0xb4, 'T1M': 0xb5, 'T1C_L': 0xb6, 'T1C_H': 0xb7,
    'TC0M': 0xb8, 'TC0C': 0xb9, 'TC0R': 0xba, 'TC0D': 0xbb,
    'TC1M': 0xbc, 'TC1C': 0xbd, 'TC1R': 0xbe, 'TC1D': 0xbf,
    'TC2M': 0xc0, 'TC2C': 0xc1, 'TC2R': 0xc2, 'TC2D': 0xc3,
    'PECMD': 0xaf, 'UDA': 0xcc, 'USTATUS': 0xcd, 'USTATUS1': 0xce,
    'USB_INT_EN': 0xcf, 'EP_ACK': 0xd0, 'EP_NAK': 0xd1,
    'UCFG': 0xd2, 'UEPDIR': 0xd3, 'UEPISO': 0xd4,
    'UPID': 0xe3, 'UFRMNO_L': 0xe4, 'UFRMNO_H': 0xe5,
    'PHYPRM': 0xe6, 'UFRECTL': 0xe6,  # Old name retained as a compatibility alias.
    'UTOGGLE': 0xe8, 'STKP': 0xef,
}
for _index in range(8):
    REGISTERS['W%i' % _index] = 0x88 + _index
    REGISTERS['STK%iL' % _index] = 0xfe - 2 * _index
    REGISTERS['STK%iH' % _index] = 0xff - 2 * _index
for _index in range(7):
    REGISTERS['UE%iR' % _index] = 0xd5 + 2 * _index
    REGISTERS['UE%iR_C' % _index] = 0xd6 + 2 * _index
for _index in range(2, 7):
    REGISTERS['EP%iFIFO_ADDR' % _index] = 0xe7 + _index

# Manual 7.2-7.4: data, direction, pull-up, available pins, writable pins.
# P2.0 is input-only; P5.7 does not exist. Alternate pin functions are not modeled.
GPIO_PORTS = {
    0: (0xa5, 0xa0, 0xaa, 0xff, 0xff),
    1: (0xa6, 0xa1, 0xab, 0xff, 0xff),
    2: (0xa7, 0xa2, 0xac, 0xff, 0xfe),
    4: (0xa8, 0xa3, 0xad, 0xff, 0xff),
    5: (0xa9, 0xa4, 0xae, 0x7f, 0x7f),
}
GPIO_DATA_PORT = {layout[0]: port for port, layout in GPIO_PORTS.items()}
GPIO_WRITE_MASKS = {
    address: writable
    for data, mode, pull, valid, writable in GPIO_PORTS.values()
    for address in (data, mode, pull)
}

BITS = {
    'FZ': (0x86, 0), 'FDC': (0x86, 1), 'FC': (0x86, 2),
    'FGIE': (0xef, 7), 'FUDE': (0xcc, 7),
    'FUSBIRQ': (0x97, 4), 'FT1IRQ': (0x98, 0), 'FT1ENB': (0xb5, 7),
    'FEP0OUT': (0xcd, 0), 'FEP0IN': (0xcd, 1), 'FEP0SETUP': (0xcd, 2),
    'FSUSPEND': (0xce, 0),
}


class EP0:
    """Host-injected USB transactions; data is read/written by actual firmware."""
    max_packet_size = 64

    def __init__(self, cpu):
        self.cpu = cpu

    def _enabled(self, endpoint=True):
        cpu = self.cpu
        if not cpu.FUDE or (endpoint and not cpu.UE0R & 0x80) or cpu.UCFG & 0x31 != 0x31:
            raise RuntimeError('USB EP0/PHY/pull-up/RAM is not enabled')

    def _event(self, register, mask, enable):
        cpu = self.cpu
        cpu.ram[register] |= mask
        if cpu.USB_INT_EN & enable:
            cpu.ram[REGISTERS['INTRQ0']] |= 0x10

    def bus_reset(self):
        self._enabled(endpoint=False)
        self.cpu.ram[REGISTERS['UDA']] &= 0x80
        self._event(REGISTERS['USTATUS1'], 0x02, 0x04)

    def bus_suspend(self):
        self._enabled(endpoint=False)
        self.cpu._usb_suspended = True
        self._event(REGISTERS['USTATUS1'], 0x01, 0x04)

    def bus_resume(self):
        self.cpu._usb_suspended = False
        self.cpu.ram[REGISTERS['USTATUS1']] &= ~0x01
        self.cpu.ram[REGISTERS['OSCM']] &= ~0x18

    def sof(self, frame):
        self._enabled(endpoint=False)
        if not 0 <= frame < 2048:
            raise ValueError('Expected an 11-bit USB frame number')
        self.cpu.ram[REGISTERS['UFRMNO_L']] = frame & 255
        self.cpu.ram[REGISTERS['UFRMNO_H']] = frame >> 8
        self._event(REGISTERS['USTATUS1'], 0x10, 0x20)

    def sendSETUP(self, request_type, request, value, index, length):
        self._enabled()
        cpu = self.cpu
        if cpu.FEP0SETUP:
            raise EndpointNAK
        # Fresh SETUP terminates the old control transfer and clears EP0 STALL.
        cpu.ram[0x500:0x508] = pack('<BBHHH', request_type, request, value, index, length)
        cpu.ram[REGISTERS['UE0R']] &= 0x80
        self._event(REGISTERS['USTATUS'], 0x04, 0x01)

    def _check(self, endpoint, direction):
        if endpoint != 0:
            if not 1 <= endpoint <= 6:
                raise ValueError('Expected USB endpoint 0..6')
            self._enabled(endpoint=False)
            cpu = self.cpu
            bit = 1 << (endpoint - 1)
            if cpu.UEPISO & bit:
                raise UnsupportedHardware('Isochronous endpoint transactions are not modeled')
            mode = cpu.read(0xd5 + 2 * endpoint)
            if not mode & 0x80 or bool(cpu.UEPDIR & bit) != (direction == 'out'):
                raise EndpointNAK
            if mode & 0x40:
                raise EndpointStall
            if not mode & 0x20:
                self._event(REGISTERS['EP_NAK'], bit, 0x08)
                raise EndpointNAK
            return
        self._enabled()
        cpu = self.cpu
        if cpu.UE0R & (0x40 | (0x08 if direction == 'in' else 0x10)):
            raise EndpointStall
        if not cpu.UE0R & 0x20 or cpu.FEP0SETUP:
            raise EndpointNAK

    def recv(self, endpoint):
        if endpoint:
            result = self.peek_in(endpoint)
            self.complete_in(endpoint, result)
            return result
        self._check(endpoint, 'in')
        cpu = self.cpu
        length = cpu.UE0R_C
        if length > self.max_packet_size:
            raise ValueError('EP0 count exceeds its 64-byte FIFO')
        result = bytes(cpu.read(0x500 + offset) for offset in range(length))
        cpu.ram[REGISTERS['UE0R']] &= ~0x20
        self._event(REGISTERS['USTATUS'], 0x02, 0x01)
        return result

    def send(self, endpoint, data):
        if endpoint:
            self._check(endpoint, 'out')
            start = self._fifo(endpoint, len(data))
            self.cpu.ram[start:start + len(data)] = data
            self.cpu.ram[0xd6 + 2 * endpoint] = len(data)
            self._ack(endpoint)
            return
        self._check(endpoint, 'out')
        if len(data) > self.max_packet_size:
            raise ValueError('OUT packet exceeds EP0 FIFO')
        cpu = self.cpu
        cpu.ram[0x500:0x500 + len(data)] = data
        cpu.ram[REGISTERS['UE0R_C']] = len(data)
        cpu.ram[REGISTERS['UE0R']] &= ~0x20
        self._event(REGISTERS['USTATUS'], 0x01, 0x01)

    def _fifo(self, endpoint, length):
        start = 0x540 if endpoint == 1 else 0x500 + self.cpu.read(0xe7 + endpoint)
        starts = [0x600, 0x540] + [
            0x500 + self.cpu.read(0xe7 + index) for index in range(2, 7)]
        end = min(address for address in starts if address > start)
        if not 0 <= length <= 64 or start < 0x540 or start + length > end:
            raise UnsupportedHardware('Endpoint packet exceeds its FIFO/full-speed bound')
        return start

    def peek_in(self, endpoint):
        """Snapshot a ready packet; do not ACK until the Linux transfer completes."""
        if not 1 <= endpoint <= 6:
            raise ValueError('Expected a nonzero endpoint 1..6')
        self._check(endpoint, 'in')
        length = self.cpu.read(0xd6 + 2 * endpoint)
        start = self._fifo(endpoint, length)
        unknown = [address for address in range(start, start + length)
                   if self.cpu.ram[address] is None]
        if unknown:
            raise UnsupportedHardware(
                'EP%i IN FIFO %#x..%#x includes %i uninitialized USB SRAM bytes '
                '(first %#x) at PC %#x; supply --usb-ram-initial-byte 0x00 '
                '(or another byte) only as an explicit power-on state assumption' %
                (endpoint, start, start + length - 1, len(unknown), unknown[0], self.cpu.pc))
        return bytes(self.cpu.read(start + offset) for offset in range(length))

    def complete_in(self, endpoint, expected):
        # A single outstanding transfer per endpoint is permitted by the bridge.
        if self.peek_in(endpoint) != expected:
            raise UnsupportedHardware('Firmware changed an outstanding endpoint packet')
        self._ack(endpoint)

    def _ack(self, endpoint):
        self.cpu.ram[0xd5 + 2 * endpoint] &= ~0x20
        bit = 1 << (endpoint - 1)
        self.cpu.ram[REGISTERS['UTOGGLE']] ^= bit
        self._event(REGISTERS['EP_ACK'], bit, 0x10)


class SN8F22E80B(SN8):
    """Bootloader-focused family target, not an exact package identification."""
    def __init__(self, flash_file, *, emulate_flash=False, high_clock_divider=None,
                 ignore_pwm_output=False,
                 usb_ram_initial_byte=None, hypothetical_j95_boot_flash=False):
        if hypothetical_j95_boot_flash and not emulate_flash:
            raise ValueError('Hypothetical boot flash requires emulate_flash=True')
        if usb_ram_initial_byte is not None and (
                not isinstance(usb_ram_initial_byte, int) or not 0 <= usb_ram_initial_byte <= 255):
            raise ValueError('Expected usb_ram_initial_byte 0..255 or None')
        self.usb_ram_initial_byte = usb_ram_initial_byte
        if high_clock_divider is not None and high_clock_divider not in (1, 2, 4, 8):
            raise ValueError('Expected high_clock_divider 1, 2, 4, 8 or None')
        # Manual 2.5.1: Fcpu = Fhosc / High_Fcpu code option. Its flash
        # encoding is not yet known; never infer it from a timer's desired rate.
        self.high_clock_divider = high_clock_divider
        self.ignore_pwm_output = ignore_pwm_output
        data = flash_file.read()
        if len(data) != 0x8000:
            raise ValueError('E80B requires a raw 32768-byte flash image')
        self.flash = list(unpack('<16384H', data))
        self.emulate_flash = emulate_flash
        self.hypothetical_j95_boot_flash = hypothetical_j95_boot_flash
        self.flash_operations = []
        self.ram = [None] * 0x600
        # Board inputs are unknown until explicitly driven or declared floating.
        # They belong to the environment, so survive CPU reset.
        self._gpio_inputs = {port: [0, 0, 0] for port in GPIO_PORTS}
        self.usb = EP0(self)
        self._initInstructions()
        # E80B 04xx/05xx are COM/COMM, not the old CPU's PUSH/POP.
        self._no_operand_instruction_dict.pop(0x0400)
        self._no_operand_instruction_dict.pop(0x0500)
        self._instruction_dict[0x0400] = lambda x: self.complement(self.bankify(x), False)
        self._instruction_dict[0x0500] = lambda x: self.complement(self.bankify(x), True)
        self.reset()

    def reset(self, source=None):
        if source is not None:
            raise UnsupportedHardware('Only explicit cold reset is modeled')
        self.cycle_count = 0
        self.run_time = 0
        self.watchdog_clears = 0
        self.A = None
        self.push_buf = (None, None)
        self._stkp_underflow = False
        self._stack_depth = 0
        self.last_instruction_pc = None
        self._irq_context = None
        self._tc1_phase = 0
        self._tc0_phase = 0
        self._tc2_phase = 0
        self._t1_phase = 0
        self._t0_phase = 0
        self._usb_suspended = False
        self._upid_history = []
        # Undefined RAM/working-register power-on values remain undefined.
        self.ram[:] = [None] * len(self.ram)
        if self.usb_ram_initial_byte is not None:
            # An explicit environment-provided initial state, NOT a hardware
            # reset-value claim or an on-read fallback. CPU RAM remains strict.
            self.ram[0x500:0x600] = [self.usb_ram_initial_byte] * 256
        for address in set(REGISTERS.values()):
            self.ram[address] = 0
        for address in range(0x80, 0x86):
            self.ram[address] = None
        for address in range(0x88, 0x90):
            self.ram[address] = None
        self.ram[REGISTERS['UCFG']] = 0x40
        self.ram[REGISTERS['STKP']] = 7
        self.pc = 0

    def __repr__(self):
        return '<SN8F22E80B pc=%04x cycles=%i>' % (self.pc, self.cycle_count)

    def disassemble_current(self):
        return self.disassemble_at(self.pc)

    def disassemble_at(self, address):
        return disassemble_e80(self.flash[address], rbank=self.RBANK)

    def _check_address(self, address):
        if not (0 <= address < 0x480 or 0x500 <= address < 0x600):
            raise UnsupportedHardware('Unmapped E80B RAM address %#x' % address)
        if 0x80 <= address < 0x100 and address not in REGISTERS.values() and address not in (0x90, 0x91):
            raise UnsupportedHardware('Unmodeled E80B register %#x (%s)' %
                                      (address, SFR_NAMES.get(address, 'reserved/unknown')))
        if 0x500 <= address < 0x600 and not self.UCFG & 1:
            raise UnsupportedHardware('USB RAM accessed while disabled')

    def _indirect(self, address):
        if address == 0x90:
            target = ((self.H & 7) << 8) | self.L
        else:
            target = ((self.Y & 7) << 8) | self.Z
        if target in (0x90, 0x91):
            raise UnsupportedHardware('Recursive indirect register access')
        return target

    def set_gpio_inputs(self, port, value, mask=0xff):
        """Explicit external digital drive, with no fabricated edge/IRQ events."""
        if port not in GPIO_PORTS or not 0 <= value <= 255 or not 0 <= mask <= 255:
            raise ValueError('Expected a GPIO port and byte value/mask')
        mask &= GPIO_PORTS[port][3]
        pins = self._gpio_inputs[port]
        pins[0] = (pins[0] & ~mask) | (value & mask)
        pins[1] |= mask
        pins[2] &= ~mask

    def set_gpio_floating(self, port, mask=0xff):
        """Declare no external drive; enabled pull-ups may then resolve inputs."""
        if port not in GPIO_PORTS or not 0 <= mask <= 255:
            raise ValueError('Expected a GPIO port and byte mask')
        mask &= GPIO_PORTS[port][3]
        pins = self._gpio_inputs[port]
        pins[1] &= ~mask
        pins[2] |= mask

    def _read_gpio(self, address, mask=0xff):
        port = GPIO_DATA_PORT[address]
        data, mode, pull, valid, _ = GPIO_PORTS[port]
        mask &= valid
        output = self.ram[mode]
        external, driven, floating = self._gpio_inputs[port]
        contention = mask & output & driven & (external ^ self.ram[data])
        if contention:
            pins = ", ".join(
                f"P{port}.{bit}"
                for bit in range(8)
                if contention & (1 << bit)
            )
            raise UnsupportedHardware(
                f"GPIO output contention on {pins} at PC {self.pc:#06x}; "
                f"contention={contention:#04x}, "
                f"direction={output:#04x}, "
                f"latch={self.ram[data]:#04x}, "
                f"external={external:#04x}, "
                f"driven={driven:#04x}"
            )
        inputs = mask & ~output
        known = driven | (floating & self.ram[pull])
        unknown = inputs & ~known
        if unknown:
            raise UnsupportedHardware(
                'GPIO P%i input mask %#04x is unspecified at PC %#04x; '
                'provide board inputs explicitly' % (port, unknown, self.pc))
        value = ((self.ram[data] & output)
                 | (external & driven & ~output)
                 | (floating & self.ram[pull] & ~output))
        return value & mask

    def setBit(self, address, bit):
        if address not in GPIO_DATA_PORT:
            return super().setBit(address, bit)
        # A port bit write changes only that output latch, including when the
        # pin is currently input. It must not sample unrelated input pins.
        self.pc += 1
        self.write(address, self.ram[address] | (1 << bit))
        self.tic()

    def clearBit(self, address, bit):
        if address not in GPIO_DATA_PORT:
            return super().clearBit(address, bit)
        self.pc += 1
        self.write(address, self.ram[address] & ~(1 << bit))
        self.tic()

    def testBitZero(self, address, bit):
        if address not in GPIO_DATA_PORT:
            return super().testBitZero(address, bit)
        self.pc += 1
        if not self._read_gpio(address, 1 << bit):
            self.pc += 1
            self.tic()
        self.tic()

    def testBitOne(self, address, bit):
        if address not in GPIO_DATA_PORT:
            return super().testBitOne(address, bit)
        self.pc += 1
        if self._read_gpio(address, 1 << bit):
            self.pc += 1
            self.tic()
        self.tic()

    def read(self, address):
        self._check_address(address)
        if address in GPIO_DATA_PORT:
            value = self._read_gpio(address)
        elif address in (0x90, 0x91):
            value = self.read(self._indirect(address))
        elif address in (REGISTERS['PECMD'], REGISTERS['WDTR'], REGISTERS['TC0R'],
                         REGISTERS['TC1R'], REGISTERS['TC2R']):
            raise UnsupportedHardware('Read from write-only register %#x' % address)
        else:
            value = self.ram[address]
        if value is None:
            raise ValueError('Uninitialized E80B RAM %#x at PC %#x' % (address, self.pc))
        if address in self._read_watcher_dict:
            self._read_watcher_dict[address](self, address, value)
        return value

    def write(self, address, value):
        self._check_address(address)
        if not 0 <= value <= 255:
            raise ValueError('Expected byte')
        if address in self._write_watcher_dict:
            self._write_watcher_dict[address](self, address, value)
        if address in (0x90, 0x91):
            self.write(self._indirect(address), value)
            return
        if address == REGISTERS['PECMD']:
            self._flashCommand(value)
            return
        if address in (REGISTERS['UFRMNO_L'], REGISTERS['UFRMNO_H']):
            raise UnsupportedHardware('Write to read-only USB frame register')
        if address == REGISTERS['UPID']:
            self.ram[address] = value
            self._upid_history.append(value)
            if value in (0x85, 0x02):
                self._usb_suspended = False
                self.ram[REGISTERS['USTATUS1']] &= ~0x01
            return
        if address == REGISTERS['USTATUS1'] and self._usb_suspended:
            value |= 0x01
        if address == REGISTERS['OSCM']:
            self.ram[address] = value & 0x1f
            return
        if address in (REGISTERS['T1M'], REGISTERS['T1C_L'], REGISTERS['T1C_H']):
            self._t1_phase = 0
        if address in (REGISTERS['T0M'], REGISTERS['T0C']):
            self._t0_phase = 0
            if address == REGISTERS['T0M']:
                value &= 0xf0
        if address == REGISTERS['TC0M']:
            if value & 0x80:
                if value & 1 and not self.ignore_pwm_output:
                    raise UnsupportedHardware('TC0 PWM output is not implemented')
                if value & 8:
                    raise UnsupportedHardware('TC0 clock source with CKS1 is not implemented')
                if value & 4 and self.high_clock_divider is None:
                    raise UnsupportedHardware('TC0 Fhosc clock requires an explicit high_clock_divider')
            self._tc0_phase = 0
        if address == REGISTERS['TC0C']:
            self._tc0_phase = 0
        if address == REGISTERS['TC2M']:
            value &= 0xf7
            if value & 0x80:
                if value & 1 and not self.ignore_pwm_output:
                    raise UnsupportedHardware('TC2 PWM output is not implemented')
                if value & 4 and self.high_clock_divider is None:
                    raise UnsupportedHardware('TC2 Fhosc clock requires an explicit high_clock_divider')
            self._tc2_phase = 0
        if address == REGISTERS['TC2C']:
            self._tc2_phase = 0
        if address == REGISTERS['TC1M']:
            # 8.5.2 and the section 2 bit map define CKS0 at bit 2.
            # The 8.5.3 detailed table erroneously prints "-" in that column.
            value &= 0xf7
            if value & 0x80:
                if value & 1 and not self.ignore_pwm_output:
                    raise UnsupportedHardware('TC1 PWM output is not implemented')
                if value & 4 and self.high_clock_divider is None:
                    raise UnsupportedHardware(
                        'TC1 Fhosc clock requires an explicit high_clock_divider '
                        '(CLI: --high-clock-divider 1|2|4|8); code-option decoding '
                        'is not implemented')
            # Functional cycle model: configuration/count writes start a fresh
            # prescaler interval. Subcycle write-edge timing is not established.
            self._tc1_phase = 0
        if address == REGISTERS['TC1C']:
            self._tc1_phase = 0
        if address == REGISTERS['WDTR']:
            if value != 0x5a:
                raise UnsupportedHardware('Unexpected watchdog write')
            self.watchdog_clears += 1
            return
        if address == REGISTERS['UPLL']:
            # Functional readiness only: no oscillator/PLL startup delay model.
            value &= 0x67
            if value & 0x40:
                value |= 0x10
            if value & 1 and value & (0x40 if value & 4 else 0x20):
                value |= 8
        masks = {0x86: 0xff, 0x87: 7, 0x94: 0x3f, 0x9c: 0xbf, 0xef: 0x87,
                 0xcf: 0x3f, 0xd0: 0x3f, 0xd1: 0x3f, 0xd5: 0xf8,
                 0xd6: 0x7f}
        self.ram[address] = value & GPIO_WRITE_MASKS.get(address, masks.get(address, 0xff))

    def _flashCommand(self, command):
        """Apply an in-memory flash operation; optional boot semantics are hypothetical.

        Timing, power loss and code-option protection are not modeled. First/
        last erase pages are blocked by default by SIMULATOR policy, not
        modeled as a verified hardware restriction. The explicit hypothetical
        J95 option assumes ordinary page effects for its observed command pairs.
        """
        if not self.emulate_flash:
            raise UnsupportedHardware(
                'Flash command %#x blocked; opt-in in-memory flash is disabled' % command)
        if command == 0:
            return  # Documented PECMD clear; no operation to log.
        if command not in (0x5a, 0xc3, 0xa5, 0x3c):
            raise UnsupportedHardware('Undocumented flash command %#x' % command)
        address = (self.Y << 8) | self.Z
        if address >= 0x4000:
            raise UnsupportedHardware('Flash address outside physical ROM: %#x' % address)
        if command in (0xa5, 0x3c) and not self.hypothetical_j95_boot_flash:
            raise UnsupportedHardware('Undocumented flash command %#x' % command)
        if not self.hypothetical_j95_boot_flash and (address < 0x100 or address >= 0x3f00):
            raise FlashPolicyError('Simulator policy reserves first/last flash pages')
        if self.hypothetical_j95_boot_flash:
            # Only the J95 helper's selected combinations are modeled. Other
            # combinations, including A5 at 2300, have unknown semantics.
            if (address >= 0x3f00) != (command in (0xa5, 0x3c)):
                raise UnsupportedHardware('Command/address combination not modeled')
        if command in (0xc3, 0x3c):
            if address & 0xff:
                raise UnsupportedHardware('Erase requires an aligned 256-word page')
            words = [0xffff] * 256
            operation = FlashOperation(command, address, 256, 256)
        else:
            requested = (self.H >> 3) + 1
            # Manual 13.3: hardware stops at the 32-word program-page boundary.
            count = min(requested, 32 - (address & 31))
            source = ((self.H & 7) << 8) | self.L
            payload = []
            for offset in range(count * 2):
                current = source + offset
                if not (0 <= current < 0x80 or 0x100 <= current < 0x480):
                    raise UnsupportedHardware('ISP source outside general RAM: %#x' % current)
                payload.append(self.read(current))
            words = [payload[i] | (payload[i + 1] << 8)
                     for i in range(0, len(payload), 2)]
            # Conservative guard: do not fabricate the result of programming
            # zero bits back to one without erasing. Validate ALL words first.
            if any((old & new) != new for old, new in
                   zip(self.flash[address:address + count], words)):
                raise FlashPolicyError('Program would set erased-zero bits to one; erase first')
            operation = FlashOperation(command, address, count, requested, source)
        self.flash[address:address + len(words)] = words
        self.flash_operations.append(operation)

    def _tick_tc0(self):
        """Basic TC0 up-counter model; PWM and CKS1 clock sources are unmodeled."""
        mode = self.ram[REGISTERS['TC0M']]
        if not mode & 0x80:
            return
        clocks = self.high_clock_divider if mode & 4 else 1
        divisor = 128 >> ((mode >> 4) & 7)
        ticks, self._tc0_phase = divmod(self._tc0_phase + clocks, divisor)
        for _ in range(ticks):
            count = self.ram[REGISTERS['TC0C']] + 1
            if count == 256:
                count = self.ram[REGISTERS['TC0R']]
                self.ram[REGISTERS['INTRQ1']] |= 2
            self.ram[REGISTERS['TC0C']] = count

    def _tick_tc1(self):
        """Manual 8.5: basic up timer, always-auto-reload, sticky TC1IRQ.

        One tic is one Fcpu cycle. No PWM pins, green mode or IRQ dispatch.
        TC1R writes affect the counter only at overflow, not immediately.
        """
        mode = self.ram[REGISTERS['TC1M']]
        if not mode & 0x80:
            return
        clocks = self.high_clock_divider if mode & 4 else 1
        divisor = 128 >> ((mode >> 4) & 7)
        ticks, self._tc1_phase = divmod(self._tc1_phase + clocks, divisor)
        for _ in range(ticks):
            count = self.ram[REGISTERS['TC1C']] + 1
            if count == 256:
                count = self.ram[REGISTERS['TC1R']]
                self.ram[REGISTERS['INTRQ1']] |= 4
            self.ram[REGISTERS['TC1C']] = count

    def _tick_tc2(self):
        """Basic TC2 up-counter; PWM output and clock-edge timing are unmodeled."""
        mode = self.ram[REGISTERS['TC2M']]
        if not mode & 0x80:
            return
        clocks = self.high_clock_divider if mode & 4 else 1
        divisor = 128 >> ((mode >> 4) & 7)
        ticks, self._tc2_phase = divmod(self._tc2_phase + clocks, divisor)
        for _ in range(ticks):
            count = self.ram[REGISTERS['TC2C']] + 1
            if count == 256:
                count = self.ram[REGISTERS['TC2R']]
                self.ram[REGISTERS['INTRQ1']] |= 8
            self.ram[REGISTERS['TC2C']] = count

    def _tick_t0(self):
        """Manual 8.2: Fcpu/256..2, 8-bit counter and sticky overflow IRQ."""
        mode = self.ram[REGISTERS['T0M']]
        if not mode & 0x80:
            return
        divisor = 256 >> ((mode >> 4) & 7)
        ticks, self._t0_phase = divmod(self._t0_phase + 1, divisor)
        if ticks:
            count = self.ram[REGISTERS['T0C']] + ticks
            if count >= 256:
                self.ram[REGISTERS['INTRQ0']] |= 0x80
            self.ram[REGISTERS['T0C']] = count & 0xff

    def _tick_t1(self):
        """16-bit up timer T1 (T1M/T1C_L/T1C_H) with sticky FT1IRQ on 0xFFFF->0x0000."""
        mode = self.ram[REGISTERS['T1M']]
        if not mode & 0x80:
            return
        divisor = 128 >> ((mode >> 4) & 7)
        ticks, self._t1_phase = divmod(self._t1_phase + 1, divisor)
        for _ in range(ticks):
            count = ((self.ram[REGISTERS['T1C_H']] << 8) | self.ram[REGISTERS['T1C_L']]) + 1
            if count >= 0x10000:
                count = 0
                self.ram[REGISTERS['INTRQ1']] |= 0x01
            self.ram[REGISTERS['T1C_L']] = count & 0xff
            self.ram[REGISTERS['T1C_H']] = (count >> 8) & 0xff

    def tic(self):
        self.cycle_count += 1
        # Nominal progress for diagnostics, not a validated chip clock model.
        self.run_time = self.cycle_count / 16000
        self._tick_tc0()
        self._tick_tc1()
        self._tick_tc2()
        self._tick_t0()
        self._tick_t1()

    def step(self):
        # Dispatch only between whole instructions, never inside a multi-tic
        # jump/call/return. The IRQ is acknowledged by firmware, not by entry.
        if self.FGIE and self.interrupt():
            return
        self.last_instruction_pc = self.pc
        instruction = self.flash[self.pc]
        if instruction & 0xff00 == 0x3800:
            self.multiply(self.bankify(instruction & 0xff))
            return
        if instruction & 0xff00 == 0x3f00:  # RETLW: RET plus literal into ACC.
            self.A = instruction & 0xff
            self.ret()
            return
        if instruction & 0xff00 in (0x3900, 0x3a00, 0x3b00, 0x3e00):
            address = self.bankify(instruction & 0xff)
            inplace = instruction & 0xff00 in (0x3a00, 0x3e00)
            delta = 1 if instruction & 0xff00 in (0x3900, 0x3a00) else -1
            self.pc += 1
            value = (self.read(address) + delta) & 0xff
            if inplace:
                self.write(address, value)
            else:
                self.A = value
            # Unlike INCMS/DECMS these instructions neither skip nor set flags.
            self.tic()
            return
        if 0x3800 <= instruction < 0x4000:
            raise UnsupportedHardware('E80B extended opcode %#04x at PC %#04x (%s)' %
                                      (instruction, self.pc, self.disassemble_current()))
        if instruction < 0x3000 and instruction not in self._no_operand_instruction_dict and instruction & 0xff00 not in self._instruction_dict:
            raise UnsupportedHardware('Opcode %#04x at PC %#04x' % (instruction, self.pc))
        super().step()

    def complement(self, address, inplace):
        self.pc += 1
        value = self.read(address) ^ 0xff
        if inplace:
            self.write(address, value)
        else:
            self.A = value
        self.FZ = value == 0
        self.tic()

    def multiply(self, address):
        """Manual instruction table: unsigned A*M -> R:A, Z from A, two cycles."""
        if self.A is None:
            raise ValueError('Uninitialized E80B accumulator at PC %#x' % self.pc)
        self.pc += 1
        product = self.A * self.read(address)
        self.A = product & 0xff
        self.R = product >> 8
        self.FZ = self.A == 0
        # C and DC are unchanged. IRQ dispatch remains at whole-instruction
        # boundaries even if a peripheral asserts its request during these tics.
        self.tic()
        self.tic()

    def _call(self, address):
        if self._stack_depth == 8:
            raise UnsupportedHardware('Hardware return stack overflow')
        self._stack_depth += 1
        super()._call(address)

    def ret(self):
        if not self._stack_depth:
            raise UnsupportedHardware('Hardware return stack underflow')
        self._stack_depth -= 1
        super().ret()

    def movc(self):
        address = (self.Y << 8) | self.Z
        if address >= len(self.flash):
            raise UnsupportedHardware(
                'MOVC outside physical ROM at %#x (PC %#x); '
                'out-of-range lookup behavior is not documented' % (address, self.pc))
        super().movc()

    def getState(self):
        raise UnsupportedHardware('E80B save states are not implemented')

    def setState(self, state):
        raise UnsupportedHardware('E80B save states are not implemented')

    def wake(self):
        raise UnsupportedHardware('E80B sleep/wake is not implemented')

    def interrupt(self):
        if not self.FGIE:
            return False
        pending0 = self.INTRQ0 & self.INTEN0
        pending1 = self.INTRQ1 & self.INTEN1
        if not (pending0 or pending1):
            return False
        if self._irq_context is not None:
            raise UnsupportedHardware('Nested E80B interrupts are not implemented')
        if pending0:
            vector = 8 + (pending0 & -pending0).bit_length() - 1
        elif pending1 & 0x7f:
            vector = 0x10 + (pending1 & -pending1).bit_length() - 1
        else:
            raise UnsupportedHardware('Reserved INTRQ1.7 interrupt')
        # Manual 2.2.2: ACC and 80..8f are hardware-saved. Preserve even
        # undefined values without reading them as initialized RAM.
        if self._stack_depth == 8:
            raise UnsupportedHardware('Hardware return stack overflow')
        self._irq_context = self.A, self.ram[0x80:0x90].copy()
        self.FGIE = 0
        self._call(vector)
        return True

    def reti(self):
        if self._irq_context is None:
            raise UnsupportedHardware('RETI without an active E80B interrupt')
        self.ret()
        self.A, working = self._irq_context
        self.ram[0x80:0x90] = working
        self._irq_context = None
        self.FGIE = 1

    def _reloadCodeOptions(self):
        raise UnsupportedHardware('E80B code-option clock decoding is not implemented')


class BootloaderHost:
    """Bounded, transaction-level host for a polling bootloader.

    This is not a physical USB driver. idle_pc must name the firmware's main
    polling-loop entry. Status handshakes and firmware processing are executed
    between requests; even an ACK is not interpreted as verified flash success.
    """
    def __init__(self, cpu, idle_pc=0x26, max_steps=100000):
        if max_steps <= 0:
            raise ValueError('max_steps must be positive')
        self.cpu = cpu
        self.idle_pc = idle_pc
        self.max_steps = max_steps
        self._remaining = max_steps

    def _step(self):
        if self._remaining <= 0:
            raise TimeoutError('USB transaction instruction limit at PC %#04x' % self.cpu.pc)
        self._remaining -= 1
        self.cpu.step()

    def _transaction(self, method, *args):
        while True:
            try:
                return method(*args)
            except EndpointNAK:
                self._step()

    def _finish(self):
        while self.cpu.pc != self.idle_pc or self.cpu.FUSBIRQ:
            self._step()

    def reset(self):
        self._remaining = self.max_steps
        self.cpu.usb.bus_reset()
        self._finish()

    def controlRead(self, request_type, request, value, index, length):
        if not 0 < length <= 0xffff:
            raise ValueError('Expected a positive USB control read length')
        self._remaining = self.max_steps
        self._transaction(self.cpu.usb.sendSETUP,
                          request_type | 0x80, request, value, index, length)
        result = bytearray()
        while len(result) < length:
            chunk = self._transaction(self.cpu.usb.recv, 0)
            result.extend(chunk)
            if len(result) > length:
                raise ValueError('Firmware returned more than requested')
            if len(chunk) < 64:
                break
        self._transaction(self.cpu.usb.send, 0, b'')
        self._finish()
        return bytes(result)

    def controlWrite(self, request_type, request, value, index, data, *, finish=True):
        """Write and ACK status; optionally omit draining to the polling loop.

        A reset command leaves that loop permanently after status. Its caller
        must take ownership of subsequent execution, not wait for idle_pc.
        """
        if len(data) > 0xffff:
            raise ValueError('USB control write too long')
        self._remaining = self.max_steps
        self._transaction(self.cpu.usb.sendSETUP,
                          request_type & 0x7f, request, value, index, len(data))
        for start in range(0, len(data), 64):
            self._transaction(self.cpu.usb.send, 0, data[start:start + 64])
        status = self._transaction(self.cpu.usb.recv, 0)
        if status:
            raise ValueError('Expected empty USB status packet')
        if finish:
            self._finish()


class ApplicationHost(BootloaderHost):
    """Interrupt-driven EP0 host, with no firmware-specific idle PC."""

    def _finish(self):
        while self.cpu.FUSBIRQ or self.cpu._irq_context is not None:
            self._step()

    def reset(self):
        self._remaining = self.max_steps
        self.cpu.usb.bus_reset()
        self._finish()
        while not self.cpu.UE0R & 0x80:
            self._step()


for _name, _address in REGISTERS.items():
    setattr(SN8F22E80B, _name, ByteProperty(_address))
for _name, (_address, _bit) in BITS.items():
    setattr(SN8F22E80B, _name, BitProperty(_address, _bit))
