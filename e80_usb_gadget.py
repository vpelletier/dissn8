#!/usr/bin/env python
"""Experimental J95 (SN8F22E84B) firmware -> FunctionFS -> dummy_hcd -> SPICE USB.

No physical USB access. Flash changes exist only in process memory.
Linux owns standard enumeration; class requests execute the supplied firmware.
"""
import argparse
import ctypes
import errno
import functools
import logging
from io import BytesIO
from pathlib import Path
import re
import select
import signal
from struct import pack, unpack_from

from boot_probe import load
from e80_bootloader import boot, enumerate_loader
from sn8.simsn8 import EndpointNAK, EndpointStall
from sn8.simsn8e80 import ApplicationHost, BootloaderHost, SN8F22E80B, UnsupportedHardware

LOG = logging.getLogger('e80-gadget')


def parse_gpio_input(text):
    """An explicit board-input assumption, not a firmware/register override."""
    match = re.fullmatch(r'P([01245])\.([0-7])=([01])', text)
    if not match:
        raise argparse.ArgumentTypeError('Expected P<port>.<pin>=0|1, e.g. P0.0=1')
    port, pin, value = map(int, match.groups())
    if port == 5 and pin == 7:
        raise argparse.ArgumentTypeError('P5.7 does not exist')
    return port, pin, value


def parse_usb_ram_initial_byte(text):
    try:
        value = int(text, 0)
    except ValueError:
        raise argparse.ArgumentTypeError('Expected a USB SRAM initial byte, e.g. 0x00 or 0xa5') from None
    if not 0 <= value <= 255:
        raise argparse.ArgumentTypeError('USB SRAM initial byte must be 0..255')
    return value


class LoaderSession:
    """One private flash instance; transport faults latch until reconnect."""

    def __init__(self, flash, *, emulate_flash=False, gpio_inputs=(), boot_mode='loader',
                 high_clock_divider=None, usb_ram_initial_byte=None, ignore_pwm_output=False):
        if boot_mode not in ('loader', 'normal'):
            raise ValueError('Expected boot_mode loader or normal')
        self.boot_mode = boot_mode
        if high_clock_divider is not None and high_clock_divider not in (1, 2, 4, 8):
            raise ValueError('Expected high_clock_divider 1, 2, 4, 8 or None')
        self.high_clock_divider = high_clock_divider
        self.ignore_pwm_output = ignore_pwm_output
        if ignore_pwm_output:
            LOG.warning('PWM output and pin effects are ignored; timer behavior is approximate')
        if usb_ram_initial_byte is not None and (
                not isinstance(usb_ram_initial_byte, int) or not 0 <= usb_ram_initial_byte <= 255):
            raise ValueError('Expected usb_ram_initial_byte 0..255 or None')
        self.usb_ram_initial_byte = usb_ram_initial_byte
        if usb_ram_initial_byte is not None:
            LOG.warning('Explicit simulated USB SRAM power-on byte 0x%02x '
                        '(not a measured hardware reset value)', usb_ram_initial_byte)
        if high_clock_divider is not None:
            LOG.warning('Explicit simulated High_Fcpu=Fhosc/%i '
                        '(code-option encoding not established)', high_clock_divider)
        self.initial_gpio_inputs = {}
        for port, pin, value in gpio_inputs:
            # Validate API callers as strictly as the CLI.
            parse_gpio_input('P%i.%i=%i' % (port, pin, value))
            key = port, pin
            if key in self.initial_gpio_inputs and self.initial_gpio_inputs[key] != value:
                raise ValueError('Conflicting GPIO inputs for P%i.%i' % key)
            self.initial_gpio_inputs[key] = value
        # Descriptor discovery uses a separate CPU: Linux subsequently serves
        # these descriptors, not the firmware's EP0 state machine.
        self.device = self.config = self.report = None
        self.reports = {}
        self.hid_descriptors = {}
        self.strings = {}
        self.configured = False
        self.usb_epoch = 0
        self.frame = 0
        if boot_mode == 'loader':
            _, self.device, self.config, self.report = enumerate_loader(flash)
        self.flash = flash.copy()
        if boot_mode == 'loader':
            self.flash[0x100] &= 0xff00
        self.emulate_flash = emulate_flash
        self.cpu = self.host = None
        self.failed = False
        self.restart_pending = False
        self.phase = 'loader' if boot_mode == 'loader' else 'normal-pending'

    def _apply_initial_inputs(self):
        for (port, pin), value in self.initial_gpio_inputs.items():
            self.cpu.set_gpio_inputs(port, value << pin, 1 << pin)
            LOG.warning('Explicit simulated board input P%i.%i=%i '
                        '(not established by USB capture)', port, pin, value)

    def boot_normal(self, max_steps=100000):
        """Cold-boot unmodified flash; a bad marker naturally selects recovery."""
        if self.boot_mode != 'normal' or self.cpu is not None:
            raise ValueError('Normal boot requires a fresh normal-mode session')
        self.cpu = SN8F22E80B(BytesIO(pack('<16384H', *self.flash)),
                             emulate_flash=self.emulate_flash,
                             high_clock_divider=self.high_clock_divider,
                             ignore_pwm_output=self.ignore_pwm_output,
                             usb_ram_initial_byte=self.usb_ram_initial_byte)
        self._apply_initial_inputs()
        LOG.info('Normal boot from reset vector; ROM 0100 marker %04x left unchanged',
                 self.flash[0x100])
        self._run_reset(max_steps)
        if self.phase == 'loader':
            self.boot_mode = 'loader'
            _, self.device, self.config, self.report = enumerate_loader(self.flash)
            LOG.info('Firmware selected recovery because its application marker is invalid')

    def cold_restart(self, max_steps=100000):
        """Preserve flash and execute a fresh reset, without clearing its marker.

        The loader uses a watchdog loop to reset after the status ACK. This is
        an explicit functional cold-reset handoff, not watchdog timing emulation.
        Never publish an application PID unless its firmware can initialize and
        provide descriptors through its bus-reset/interrupt handling.
        """
        if not self.restart_pending:
            raise ValueError('No acknowledged restart is pending')
        self.flash = self.cpu.flash.copy()
        board_inputs = {port: pins.copy() for port, pins in self.cpu._gpio_inputs.items()}
        self.restart_pending = False
        self.host = None
        self.cpu = SN8F22E80B(BytesIO(pack('<16384H', *self.flash)),
                             emulate_flash=self.emulate_flash,
                             high_clock_divider=self.high_clock_divider,
                             ignore_pwm_output=self.ignore_pwm_output,
                             usb_ram_initial_byte=self.usb_ram_initial_byte)
        self.cpu._gpio_inputs = board_inputs

        self._run_reset(max_steps)

    def _run_reset(self, max_steps):
        self.phase = 'reset'
        try:
            for _ in range(max_steps):
                if self.cpu.pc == 0x26 and self.phase != 'application-starting':
                    self.phase = 'loader'
                    self.failed = False
                    return
                if self.cpu.pc == 0x118:
                    self.phase = 'application-starting'
                if (self.phase == 'application-starting' and self.cpu.FUDE
                        and self.cpu.UCFG & 0x31 == 0x31 and self.cpu.UE0R & 0x80):
                    self._prepare_application()
                    return
                self.cpu.step()
            if (self.phase == 'application-starting' and self.cpu.FUDE
                    and self.cpu.UCFG & 0x31 == 0x31):
                self._prepare_application()
                return
            raise TimeoutError('Reset/startup instruction limit at PC %#04x' % self.cpu.pc)
        except (UnsupportedHardware, TimeoutError, ValueError, IndexError):
            self.failed = True
            instruction_pc = self.cpu.last_instruction_pc
            if instruction_pc is None:
                instruction_pc = self.cpu.pc
            LOG.exception('Reset/startup stopped in %s at PC %#04x '
                          '[last instruction %04x: %s]; '
                          'flash retained in memory; no synthetic PID published',
                          self.phase, self.cpu.pc, instruction_pc,
                          self.cpu.disassemble_at(instruction_pc))
            raise

    def _prepare_application(self):
        """Perform real firmware bus reset/enumeration before publishing Linux USB."""
        host = ApplicationHost(self.cpu)
        host.reset()
        device = host.controlRead(0x80, 6, 0x100, 0, 18)
        header = host.controlRead(0x80, 6, 0x200, 0, 9)
        if (len(device) != 18 or device[:2] != b'\x12\x01'
                or device[7] != 64 or device[17] != 1):
            raise UnsupportedHardware('Unsupported application device descriptor/EP0 size')
        if len(header) != 9 or header[:2] != b'\x09\x02':
            raise ValueError('Invalid application configuration header')
        config = host.controlRead(0x80, 6, 0x200, 0, int.from_bytes(header[2:4], 'little'))
        if len(config) != int.from_bytes(header[2:4], 'little'):
            raise ValueError('Short application configuration descriptor')
        if config[5:7] != b'\x01\x00':
            raise UnsupportedHardware('Only configuration 1 without a configuration string is supported')
        reports, hids, interfaces = {}, {}, set()
        endpoints = set()
        interface = None
        for descriptor in split_descriptors(config[9:]):
            if descriptor[1] == 4:
                if (len(descriptor) != 9 or descriptor[3] or descriptor[5] != 3
                        or descriptor[8]):
                    raise UnsupportedHardware('Only alternate-zero HID interfaces are supported')
                interface = descriptor[2]
                if interface != len(interfaces):
                    raise UnsupportedHardware('Application interfaces must be ordered and contiguous')
                interfaces.add(interface)
            elif descriptor[1] == 0x21:
                if interface is None or len(descriptor) != 9 or descriptor[5:7] != b'\x01\x22':
                    raise UnsupportedHardware('Unsupported HID descriptor layout')
                hids[interface] = descriptor
                length = int.from_bytes(descriptor[7:9], 'little')
                reports[interface] = host.controlRead(0x81, 6, 0x2200, interface, length)
                if len(reports[interface]) != length:
                    raise ValueError('Short application report descriptor')
            elif descriptor[1] == 5:
                # This bridge handles interrupt IN endpoints; don't silently
                # publish descriptors for an unsupported transfer direction/type.
                if (len(descriptor) != 7 or not 0x81 <= descriptor[2] <= 0x86
                        or descriptor[2] in endpoints or descriptor[3] != 3
                        or not 1 <= int.from_bytes(descriptor[4:6], 'little') <= 64
                        or not descriptor[6]):
                    raise UnsupportedHardware('Only application interrupt IN endpoints are supported')
                endpoints.add(descriptor[2])
        if interfaces != set(reports) or interfaces != set(range(config[4])):
            raise ValueError('Application interfaces/report descriptors do not match')
        strings = {}
        if any(device[14:17]):
            languages = host.controlRead(0x80, 6, 0x300, 0, 255)
            if languages != bytes.fromhex('04030904'):
                raise UnsupportedHardware('Only firmware English-US strings are supported')
            for index in set(device[14:17]) - {0}:
                raw = host.controlRead(0x80, 6, 0x300 | index, 0x409, 255)
                if len(raw) < 2 or raw[0] != len(raw) or raw[1] != 3:
                    raise ValueError('Invalid firmware string descriptor')
                strings[index] = raw[2:].decode('utf-16-le')
        self.device, self.config = device, config
        self.reports, self.hid_descriptors, self.strings = reports, hids, strings
        self.report = reports.get(0, b'')
        self.host = host
        self.boot_mode = 'normal'
        self.phase = 'application'
        self.failed = self.restart_pending = self.configured = False
        LOG.info('Firmware application descriptors obtained: %04x:%04x, %i HID interfaces',
                 *unpack_from('<HH', device, 8), len(reports))

    def enable(self):
        if self.boot_mode != 'loader':
            if self.phase != 'application':
                raise RuntimeError('Normal application USB is not ready for publication')
            if self.failed:
                raise UnsupportedHardware(
                    'Application CPU fault is latched; restart the process with the missing '
                    'board/peripheral configuration (reconfiguration cannot skip a failed instruction)')
            self.usb_epoch += 1
            self.host = ApplicationHost(self.cpu)
            self.host.reset()
            self.host.controlWrite(0, 5, 1, 0, b'')
            self.host.controlWrite(0, 9, self.config[5], 0, b'')
            self.configured = True
            self.failed = False
            return
        if self.restart_pending:
            raise RuntimeError('Cannot reconfigure while an acknowledged restart is pending')
        board_inputs = None
        if self.cpu is not None:
            self.flash = self.cpu.flash.copy()
            board_inputs = {port: pins.copy() for port, pins in self.cpu._gpio_inputs.items()}
        # Retain flash across reconnects, but always enter the loader. A real
        # application/restart lifecycle is deliberately NOT emulated here.
        self.flash[0x100] &= 0xff00
        self.cpu, _ = boot(self.flash, 0x26, emulate_flash=self.emulate_flash,
                           usb_ram_initial_byte=self.usb_ram_initial_byte)
        self.cpu.high_clock_divider = self.high_clock_divider
        self.cpu.ignore_pwm_output = self.ignore_pwm_output
        if board_inputs is not None:
            self.cpu._gpio_inputs = board_inputs
        else:
            self._apply_initial_inputs()
        self.host = BootloaderHost(self.cpu)
        self.host.reset()
        self.host.controlWrite(0, 5, 1, 0, b'')
        self.host.controlWrite(0, 9, self.config[5], 0, b'')
        self.failed = False

    def advance_frame(self, steps=512):
        """Functional host progress, not a clock-accurate 1 ms CPU budget."""
        if self.boot_mode == 'loader' or not self.configured or self.failed:
            return
        self.frame = (self.frame + 1) & 2047
        self.cpu.usb.sof(self.frame)
        try:
            for _ in range(steps):
                self.cpu.step()
        except (UnsupportedHardware, ValueError, IndexError):
            self.failed = True
            LOG.exception('Application runtime stopped at PC %04x [last instruction %04x: %s]',
                          self.cpu.pc, self.cpu.last_instruction_pc,
                          self.cpu.disassemble_at(self.cpu.last_instruction_pc))
            raise

    def request(self, request_type, request, value, index, length, data=b''):
        if getattr(self, 'boot_mode', 'loader') != 'loader':
            if self.failed or self.phase != 'application' or self.host is None:
                raise EndpointStall()
            # FunctionFS owns HID descriptors by interface, not just interface 0.
            if request_type == 0x81 and request == 6 and value in (0x2100, 0x2200):
                descriptors = self.reports if value == 0x2200 else self.hid_descriptors
                if index not in descriptors:
                    raise EndpointStall()
                return descriptors[index][:length]
            try:
                if request_type & 0x80:
                    return self.host.controlRead(request_type, request, value, index, length)
                if length != len(data):
                    raise EndpointStall()
                self.host.controlWrite(request_type, request, value, index, data)
                return None
            except (UnsupportedHardware, TimeoutError, ValueError, IndexError):
                self.failed = True
                LOG.exception('Application firmware fault; class requests disabled')
                raise EndpointStall() from None
        # Kernel serves device/config/string descriptors. HID/report descriptors
        # belong to FunctionFS and are served from actual firmware discovery.
        if request_type == 0x81 and request == 6 and index == 0:
            if value == 0x2200:
                return self.report[:length]
            if value == 0x2100:
                return self.config[18:27][:length]
        if self.failed or self.host is None:
            raise EndpointStall()
        if self.restart_pending:
            raise EndpointStall()
        set_idle = request_type == 0x21 and request == 0x0a and length == len(data) == 0
        if index != 0 or (value != 0x0307 and not set_idle):
            raise EndpointStall()
        if set_idle:
            # The actual J95 dumped loader ACKs this HID initialization request.
            # Execute it instead of substituting a bridge-generated success.
            method = lambda: self.host.controlWrite(request_type, request, value, index, data)
        elif request_type == 0xa1 and request == 1 and 0 < length <= 64:
            method = lambda: self.host.controlRead(request_type, request, value, index, length)
        elif request_type == 0x21 and request == 9 and length == len(data) == 64 and data[0] == 7:
            if data[1] & 7 == 0:
                def method():
                    self.host.controlWrite(request_type, request, value, index, data, finish=False)
                    self.restart_pending = True
                    LOG.info('Firmware ACKed restart; detach/reset handoff pending')
            else:
                method = lambda: self.host.controlWrite(request_type, request, value, index, data)
        else:
            raise EndpointStall()
        try:
            return method()
        except (UnsupportedHardware, TimeoutError, ValueError, IndexError):
            self.failed = True
            LOG.exception('Firmware fault; class requests disabled until reconnect')
            raise EndpointStall() from None


def validate_udc(name, root=Path('/sys/class/udc')):
    """Never select a physical gadget controller or auto-pick an arbitrary UDC."""
    if '/' in name or not name.startswith('dummy_udc.'):
        raise ValueError('Only an explicit dummy_udc.* controller is allowed')
    path = root / name
    if not path.is_dir():
        raise ValueError('UDC not found: %s; load dummy_hcd first' % path)
    driver = (path / 'device/driver').resolve()
    if driver.name != 'dummy_udc':
        raise ValueError('UDC is not backed by the dummy_udc driver: %s' % driver)


def handle_setup(session, ep0, request_type, request, value, index, length):
    """Decide no-data OUT requests before completing their status stage."""
    LOG.info('SETUP %02x %02x %04x %04x %i',
             request_type, request, value, index, length)
    try:
        try:
            is_in = bool(request_type & 0x80)
            # In FunctionFS read(0) ACKs a no-data OUT request. Doing it before
            # validation makes a subsequent halt fail with ESRCH.
            data = ep0.read(length) if not is_in and length else b''
            if not is_in:
                LOG.info('OUT %i bytes: %s', len(data), data.hex())
            reply = session.request(request_type, request, value, index, length, data)
            if is_in:
                LOG.info('IN %i bytes: %s', len(reply), reply.hex())
                ep0.write(reply)
            elif not length:
                ep0.read(0)
        except EndpointStall:
            LOG.warning('STALL')
            ep0.halt(request_type)
    except OSError as exc:
        # Host cancellation/replacement can race either data I/O or a stall.
        # FunctionFS ESRCH means there is no longer a pending setup request;
        # propagating it makes FunctionFS try to halt the same request again.
        if exc.errno != errno.ESRCH:
            raise
        LOG.info('EP0 request no longer pending (host cancellation/replacement)')


def split_descriptors(raw):
    while raw:
        if len(raw) < 2 or not 2 <= raw[0] <= len(raw):
            raise ValueError('Invalid firmware descriptor')
        size = raw[0]
        yield raw[:size]
        raw = raw[size:]


def descriptor_list(raw, functionfs):
    result = []
    for descriptor in split_descriptors(raw):
        size, kind = descriptor[:2]
        if kind == 4:
            cls = functionfs.ch9.USBInterfaceDescriptor
        elif kind == 5:
            cls = functionfs.ch9.USBEndpointDescriptorNoAudio
        elif kind == 0x21:
            # FunctionFS accepts class-specific descriptors as opaque bytes.
            class HIDDescriptor(functionfs.USBDescriptorHeader):
                _layout_ = 'ms'
                _pack_ = 1
                _fields_ = [('body', ctypes.c_uint8 * (size - 2))]
            cls = HIDDescriptor
        else:
            raise ValueError('Unsupported descriptor type %#x' % kind)
        if ctypes.sizeof(cls) != size:
            raise ValueError('Unexpected descriptor size')
        result.append(cls.from_buffer_copy(descriptor))
    return result


def configure_full_speed(function_path):
    """Set gadget speed before FunctionFS starts and before the UDC is bound."""
    gadget_path = Path(function_path).parent.parent
    if gadget_path.name != 'sn8-e80-lab' or Path(function_path).parent.name != 'functions':
        raise ValueError('Unexpected gadget function path')
    (gadget_path / 'max_speed').write_text('full-speed')


def make_gadget(session, udc, *, firmware_identity=True):
    # Optional dependency: offline tests and --probe need only the emulator.
    import functionfs
    import functionfs.ch9
    import functionfs.gadget

    class LoaderFunction(functionfs.Function):
        def getEndpointClass(self, is_in, descriptor):
            if session.boot_mode == 'loader' or not is_in:
                return super().getEndpointClass(is_in, descriptor)
            number = descriptor.bEndpointAddress & 15

            class FirmwareIN(functionfs.EndpointINFile):
                pending = False

                def onComplete(self, buffer_list, user_data, status):
                    self.pending = False
                    if status < 0:
                        LOG.info('EP%i IN cancelled/error: %i (not ACKed in firmware)', number, status)
                        return False
                    if status != len(user_data):
                        raise ValueError('Short Linux interrupt IN completion')
                    if (not session.configured
                            or self.pending_epoch != session.usb_epoch):
                        LOG.info('EP%i completion superseded by USB disable/reset (not ACKed)', number)
                        return False
                    session.cpu.usb.complete_in(number, user_data)
                    LOG.info('EP%i IN ACK %i bytes: %s', number, status, user_data.hex())
                    return False

                def onSubmitEAGAIN(self, buffer_list, user_data):
                    self.pending = False  # Keep the firmware packet ready for retry.

            return FirmwareIN

        def onEnable(self):
            if session.restart_pending:
                return  # A reset supersedes any queued reconfiguration.
            super().onEnable()
            session.enable()
            LOG.info('Configured; firmware %s class-request session ready', session.phase)

        def onDisable(self):
            session.configured = False
            session.usb_epoch += 1
            session.host = None
            super().onDisable()

        def onSetup(self, request_type, request, value, index, length):
            handle_setup(session, self.ep0, request_type, request, value, index, length)

        def pump(self):
            if not session.configured or session.failed or session.boot_mode == 'loader':
                return
            session.advance_frame()
            for descriptor in split_descriptors(session.config[9:]):
                if descriptor[1] != 5:
                    continue
                address = descriptor[2]
                endpoint = self.getEndpointByAddress(address)
                if endpoint.pending:
                    continue
                try:
                    packet = session.cpu.usb.peek_in(address & 15)
                except EndpointNAK:
                    continue
                except EndpointStall:
                    raise UnsupportedHardware('Firmware interrupt endpoint STALL needs Linux halt support')
                except (UnsupportedHardware, ValueError, IndexError):
                    session.failed = True
                    LOG.exception('Interrupt EP%i snapshot failed; application CPU fault latched',
                                  address & 15)
                    raise
                endpoint.pending = True
                endpoint.pending_epoch = session.usb_epoch
                try:
                    endpoint.submit([bytearray(packet)], user_data=packet)
                except Exception:
                    endpoint.pending = False
                    raise
                LOG.info('EP%i IN %s %i bytes: %s', address & 15,
                         'queued' if endpoint.pending else 'deferred', len(packet), packet.hex())

    class FullSpeedFunctionFS(functionfs.gadget.ConfigFunctionFFS):
        def start(self, path):
            # The library has no max_speed argument. This hook runs after
            # gadget creation but before its single function/UDC is enabled.
            configure_full_speed(path)
            super().start(path)

    descriptors = descriptor_list(session.config[9:], functionfs)
    device = session.device
    if firmware_identity:
        # Configfs creates manufacturer/product/serial string IDs in this order.
        # Reject other layouts instead of silently renumbering firmware strings.
        if any(index not in (0, expected) for index, expected in zip(device[14:17], (1, 2, 3))):
            raise UnsupportedHardware('Firmware device string indices cannot be represented by configfs')
        lang_dict = {0x409: {
            name: session.strings[index]
            for name, index in zip(('manufacturer', 'product', 'serialnumber'), device[14:17])
            if index
        }} if any(device[14:17]) else {}
    else:
        lang_dict = {0x409: {'manufacturer': 'A4Tech Co., Ltd.', 'product': 'USB Device'}}
    return functionfs.gadget.Gadget(
        name='sn8-e80-lab',
        udc=udc,
        bcdUSB=unpack_from('<H', device, 2)[0],
        bDeviceClass=device[4], bDeviceSubClass=device[5], bDeviceProtocol=device[6],
        idVendor=unpack_from('<H', device, 8)[0],
        idProduct=unpack_from('<H', device, 10)[0],
        bcdDevice=unpack_from('<H', device, 12)[0],
        lang_dict=lang_dict,
        config_list=[{
            'bmAttributes': session.config[7],
            # Configfs units are mA, USB descriptor units are 2mA.
            'MaxPower': session.config[8] * 2,
            'function_list': [FullSpeedFunctionFS(
                name='e80',
                getFunction=functools.partial(
                    LoaderFunction, fs_list=descriptors,
                    all_ctrl_recip=True,
                ),
            )],
        }],
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dump', type=Path)
    parser.add_argument('--udc', help='Explicit dummy_udc.* name (required to publish)')
    parser.add_argument('--emulate-flash', action='store_true',
                        help='Allow documented ISP commands in private RAM flash only')
    parser.add_argument('--probe', action='store_true',
                        help='Offline descriptors/startup probe; no root/FunctionFS needed')
    parser.add_argument('--boot-mode', choices=('loader', 'normal'), default='loader',
                        help='Force recovery in private flash, or boot unmodified flash normally')
    parser.add_argument('--high-clock-divider', type=int, choices=(1, 2, 4, 8),
                        help='Explicit High_Fcpu=Fhosc/N assumption; required for Fhosc timers')
    parser.add_argument('--usb-ram-initial-byte', type=parse_usb_ram_initial_byte, metavar='0x00',
                        help='Explicit USB SRAM power-on byte (default: unknown); not a hardware reset value')
    parser.add_argument('--ignore-pwm-output', action='store_true',
                        help='Experimental: run PWM timers without modeling output pins or their effects')
    parser.add_argument('--gpio-input', action='append', type=parse_gpio_input, default=[],
                        metavar='P0.0=1',
                        help='Explicit static external GPIO drive (repeatable; unverified board assumption)')
    identity = parser.add_mutually_exclusive_group()
    identity.add_argument('--firmware-identity', dest='firmware_identity',
                          action='store_true', default=True,
                          help='Match dumped loader string indices (default; required for observed detection)')
    identity.add_argument('--named-identity', dest='firmware_identity', action='store_false',
                          help='Experimental A4Tech naming override; prevents observed Bloody detection')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    try:
        session = LoaderSession(load(args.dump), emulate_flash=args.emulate_flash,
                                gpio_inputs=args.gpio_input, boot_mode=args.boot_mode,
                                high_clock_divider=args.high_clock_divider,
                                usb_ram_initial_byte=args.usb_ram_initial_byte,
                                ignore_pwm_output=args.ignore_pwm_output)
    except ValueError as exc:
        parser.error(str(exc))
    if args.boot_mode == 'normal':
        try:
            session.boot_normal()
        except (UnsupportedHardware, TimeoutError, ValueError, IndexError):
            parser.exit(1, 'Normal firmware startup stopped before usable application USB. '
                        'See the named instruction/register above; no gadget was published.\n')
    vid, pid = unpack_from('<HH', session.device, 8)
    print('Firmware %s %04x:%04x; flash is private/in-memory only' %
          (session.phase, vid, pid),
          flush=True)
    if args.probe:
        print('Device:', session.device.hex())
        print('Config:', session.config.hex())
        if session.boot_mode == 'loader':
            print('Report:', session.report.hex())
        else:
            for interface, report in sorted(session.reports.items()):
                print('Report interface %i:' % interface, report.hex())
            for index, string in sorted(session.strings.items()):
                print('String %i:' % index, repr(string))
        return
    if not args.udc:
        parser.error('--udc dummy_udc.N is required (no automatic UDC selection)')
    validate_udc(args.udc)
    if not Path('/sys/kernel/config/usb_gadget').is_dir():
        parser.error('Mount configfs and load libcomposite; see E80B-USB.md')
    if Path('/sys/kernel/config/usb_gadget/sn8-e80-lab').exists():
        parser.error('sn8-e80-lab already exists; stop its owner/inspect stale state first')
    stopping = False

    def stop(_signal, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while not stopping:
        vid, pid = unpack_from('<HH', session.device, 8)
        with make_gadget(session, args.udc, firmware_identity=args.firmware_identity) as gadget:
            with select.epoll() as poller:
                handlers = {}
                functions = []
                for config_function in gadget._iterFunctions():
                    function = config_function.function
                    fd = function.eventfd.fileno()
                    poller.register(fd, select.EPOLLIN)
                    handlers[fd] = function.processEvents
                    functions.append(function)
                LOG.info('Published firmware %s (%04x:%04x) on %s; '
                          'match its dummy_hcd bus/device before SPICE redirection',
                          session.phase, vid, pid, args.udc)
                LOG.info('Full-speed only; string identity: %s',
                          'firmware' if args.firmware_identity else 'named override')
                while not stopping and not session.restart_pending:
                    for fd, _ in poller.poll(0.25 if session.boot_mode == 'loader' else 0.001):
                        handlers[fd]()
                        if session.restart_pending:
                            break
                    if not session.restart_pending:
                        for function in functions:
                            function.pump()
        # Context exit unbinds UDC and closes FunctionFS before CPU reset.
        if stopping or not session.restart_pending:
            break
        LOG.info('Virtual USB detached; cold-resetting preserved programmed flash')
        try:
            session.cold_restart()
        except (UnsupportedHardware, TimeoutError, ValueError, IndexError):
            parser.exit(1, 'Application reset/enumeration failed; '
                        'see the logged PC/peripheral. No synthetic descriptors were published.\n')
    LOG.info('Gadget detached and cleaned up; private flash discarded')


if __name__ == '__main__':
    main()
