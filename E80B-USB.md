# Virtual J95 firmware for virt-manager USB redirection

**Experimental integration scaffold, not a working end-to-end Bloody updater.**
`e80_usb_gadget.py` exposes the loader or application as a Linux virtual USB device.
It does not open `/dev/bus/usb`, access a physical mouse, or save firmware.

The bridge target is now **J95_memdump.txt**, with **SN8F22E84B** hardware
identification supplied by the owner. It uses the existing E80B-family CPU
model; selecting this dump does not enable unimplemented chip peripherals.
The J95 raw 32768-byte flash SHA256 is
`b1e380232e141b566acdfafb2aa693c9040ddc182c69f0068a067ea63867065f`.
This is the dumped J95 loader, not automatically the older loader from the
2018 J95 capture or a local firmware package.

```text
Windows Bloody -> SPICE usbredir -> virt-manager client's libusb
  -> dummy_hcd virtual host -> dummy_udc -> FunctionFS -> SN8 firmware
```

Run this on the **machine running virt-manager/virt-viewer**. SPICE USB
redirection sources devices from that client, even if KVM is on another host.
This is not libvirt “Add Hardware -> USB Host Device”; do not configure both.

## Current boundaries

- Device/config/HID/report descriptors come from an offline firmware session.
  Linux serves standard enumeration, assigns the real USB address, and may
  rewrite interface/endpoint/string indices. This is not wire-accurate SIE testing.
- Actual class GET_REPORT/SET_REPORT requests execute firmware.
  HID SET_IDLE also executes firmware: the J95 dump ACKs it. It must not be
  rejected merely because its value is not feature-report ID 7.
- Defaults to **no flash programming**. `--emulate-flash` enables only the
  existing documented erase/program model, in private memory.
- Unsupported behavior stalls and logs a traceback; that session's class
  requests remain disabled until reconfiguration/reconnection. No fabricated
  replies, ROM wrapping, or undocumented ISP commands.
- **GET_REPORT is sequence-dependent:** J95 SET_REPORT programming followed by
  GET_REPORT succeeds in the offline bridge session. An unsolicited GET_REPORT
  after descriptor enumeration still encounters uninitialized RAM. The earlier
  out-of-range MOVC observation was from J90S, not established for this dump.
  Descriptor discovery/readback alone is not proof of a complete Bloody flow.
- Restart commands now execute firmware through the status ACK, then schedule
  gadget teardown and a functional cold reset with the **programmed flash and
  marker preserved**. This is not watchdog-timing emulation. Invalid markers
  re-enter recovery; valid markers enter the application.
  GPIO latches, direction/pull-up controls and P0W/P1W wake-enable storage
  are now supported. Application startup passes GPIO initialization and stops
  at an **unspecified external input P0.0**, before EP0 initialization completes:
  diagnostic PC **0x1B6F** in the original J95 dump, **0x1BBE** after replaying
  the supplied Workshop update. The bit-test instruction increments PC before
  sampling, so these are one word after the failing instructions.
  No board input levels, peripheral responses or wake events are invented.
  Repeatable **`--gpio-input P0.0=1`** options explicitly supply static external
  pin levels for an experimental board configuration. They are logged as
  unverified assumptions and survive cold reset/reconfiguration. Conflicting
  assignments and nonexistent pins are rejected.
  With the explicit clock/GPIO options below, the application now receives a
  virtual bus reset, handles USB interrupts and provides descriptors for
  **09da:1d45**, three HID interfaces and its actual strings. The detached
  gadget is recreated with those firmware-derived descriptors, including after
  programming. No PID is synthesized and no flash is lost across the handoff.
  Interrupt IN forwarding uses asynchronous Linux completion before firmware
  ACK; packets are not invented. Sensor/motion behavior and live Windows
  re-enumeration have not been validated.
  The gadget now explicitly sets configfs `max_speed` to `full-speed` before
  UDC binding and supplies only full-speed descriptors, matching the USB 1.1
  loader rather than introducing a synthetic high-speed mode.
- Flash persists across reconfiguration within the process; loader-mode sessions
  invalidate the private marker to force recovery. Application reconfiguration
  never invalidates it. Exit discards everything. The input dump is never modified.
- Default identity matches the firmware: the **loader** has no
  manufacturer/product/serial string indices; the **application** supplies
  `COMPANY ` and `USB Device ` (including trailing spaces).
  `--firmware-identity` explicitly selects this default.
  VID:PID is firmware-derived (`09da:d022` for this J95 dump). The UI may still
  display **A4Tech Co., Ltd. USB Device** from its USB ID database.
  `--named-identity` restores the experimental A4Tech manufacturer / USB Device
  product overrides. The owner observed Bloody detection only **without** those
  overrides; do not use them for the working configuration.
- Only an explicit `dummy_udc.*` with driver identity `dummy_udc` is accepted.
  No physical gadget controller is selected automatically.

## 1. Offline check (unprivileged)

From this checkout:

```sh
python e80_usb_gadget.py ../a4tech-bloody-secret/memdumps/J95_memdump.txt --probe
```

This needs no FunctionFS package, kernel changes or VM. It should print the
firmware descriptors and `09da:d022`.
Its HID report descriptor is
`0622ff0ae002a101850709a6150026ff007508953fb102c0`.

### Select normal/application boot without an update

`--boot-mode loader` is the default: it invalidates the marker only in a private
copy to force recovery. `--boot-mode normal` **does not change the marker** and
executes reset from ROM 0000 in the supplied image. If the marker is invalid,
the real reset code naturally selects recovery instead.

To debug normal startup offline, without root or a mounted gadget:

```sh
python e80_usb_gadget.py ../a4tech-bloody-secret/memdumps/J95_memdump.txt \
  --boot-mode normal --probe --high-clock-divider 4 \
  --gpio-input P0.0=1 --gpio-input P0.3=1 --gpio-input P2.0=1 \
  --gpio-input P5.4=1 --gpio-input P5.5=1
```

The GPIO levels and High_Fcpu=Fhosc/4 are **explicit lab assumptions, not measured
hardware or decoded code options**. This executes past TC1 timer setup, issues
USB bus reset and obtains the application's device/configuration, three report
descriptors and strings through its interrupt handler. Without GPIO assumptions it stops
on unknown board inputs; without a clock divider it stops when enabling the
Fhosc timer. `--emulate-flash` is not necessary for this startup test.

The probe succeeds offline. Replace `--probe` with `--udc dummy_udc.0` and run
with sudo to publish the application directly. Publication after loader restart
uses the same firmware-backed path. This is not yet a validated working mouse.
This mode runs the application already in the supplied dump; an update made
by a previous process was private memory and was not saved back to that dump.

### SOF-driven application processing (additional explicit lab inputs)

Unlike the descriptor-only probe, the live bridge delivers functional USB SOF
events and runs the application's main loop. The five startup inputs alone are
insufficient: the original dump then samples unspecified **P5.2** (PC 1DCF).
An all-high **experimental** configuration tested for 100 offline functional
frames adds:

```sh
--gpio-input P5.2=1 --gpio-input P5.3=1 --gpio-input P1.4=1 \
--gpio-input P1.0=1 --gpio-input P1.1=1 --gpio-input P1.2=1 --gpio-input P1.5=1
```

Supply these **in addition** to the five inputs and `--high-clock-divider 4`
above for live application processing or a loader-to-application handoff.
They are not measured button/sensor levels. Unknown pins, contention and
unsupported peripherals still fail explicitly; a faulted application CPU must
be restarted rather than skipping its failed instruction on reconfiguration.
The bridge uses functional instruction budgets, not real-time chip timing.
Suspend/wake and an attached motion sensor are not implemented.

### Unwritten USB FIFO tail during application-mode programming

The captured updated firmware writes only **16 bytes at 0550..055F**, but
arms EP3 with a **64-byte** count. Its remaining 48 bytes, 0560..058F, were
never initialized. Full application replay reproduces the live failure at
**PC 021B**, after captured frame 2843 (the last control request printed live
can differ because of scheduling). A USB power-on SRAM value is not established
by the manual or by the recorded control replies.

To provide an explicit deterministic lab initial state, append:

```sh
--usb-ram-initial-byte 0x00
```

This seeds **only USB SRAM 0500..05FF at simulated CPU cold reset**. It is
logged as an assumption, preserved as configuration across the flash/reset
handoff, and can be any byte, e.g. `0xa5`. Firmware/host writes replace that
initial state normally; USB bus reset and RAM-enable toggles do not reseed it.
General RAM remains strict. This is not a silicon reset-value claim, an on-read
fallback, packet truncation or response-specific padding. Packet length remains
the firmware's 64 bytes, and interrupt ACK still requires Linux completion.

Without the option the SRAM remains unknown; the bridge now identifies the
endpoint/range, suggests the explicit option and latches the fault rather than
silently filling bytes. Full offline application replay with the option matches
all **506 recorded controls/replies** and **235 application program reports**,
including the settings/profile data written after loader programming.
Two internal settings commits at 3E00 are checked for erase/program shape and
erased tail; their eight data words are not independently supplied by PCAP.
Interrupt padding and live SPICE/Windows behavior remain unvalidated.

## 2. Prepare Linux (explicit administrator actions)

Required: a kernel with `CONFIG_USB_DUMMY_HCD`, `CONFIG_USB_CONFIGFS`, and
`CONFIG_USB_CONFIGFS_F_FS`; Python, `libaio`, and `functionfs==0.9.2`.
On Arch the native AIO library is supplied by `libaio`. Use your normal package
manager if it is absent.

Create a local venv as your ordinary user, before using sudo:

```sh
uv venv .venv-gadget
uv pip install --python .venv-gadget/bin/python 'functionfs==0.9.2'
```

Do not add this environment to version control. The following commands load
virtual USB support; they do not unload/rebind physical USB host drivers:

```sh
sudo modprobe libcomposite
sudo modprobe dummy_hcd
```

Inspect `/sys/kernel/config`: if configfs is not already mounted there, mount it:

```sh
sudo mount -t configfs none /sys/kernel/config
```

Do not mount over an existing configfs mount. List `/sys/class/udc/` and select
the explicit dummy controller (typically `dummy_udc.0`). If there is no dummy
controller, stop and resolve kernel/module availability; do not substitute a
physical controller.

## 3. Publish

Start with programming disabled:

```sh
sudo .venv-gadget/bin/python e80_usb_gadget.py \
  ../a4tech-bloody-secret/memdumps/J95_memdump.txt --udc dummy_udc.0
```

For a later **in-memory programming** experiment, add `--emulate-flash`.
The observed software starts programming automatically after three successful
probe exchanges. Without this option the first erase is intentionally blocked.
For that experiment, restart with:

```sh
sudo .venv-gadget/bin/python e80_usb_gadget.py \
  ../a4tech-bloody-secret/memdumps/J95_memdump.txt --udc dummy_udc.0 \
  --firmware-identity --emulate-flash
```

Do not confuse simulated success with real hardware recovery. The final
restart now detaches and runs reset, but application startup still encounters
the board-input blocker above; it does not yet return as a usable application device.
Keep the terminal open for SETUP, STALL and firmware-fault logs. Each OUT report
and IN response is logged as its **complete hex payload**, with byte count.
OUT bytes are logged before firmware execution, including the report that
caused a fault; this is not merely a setup-header trace.
Only the named configfs gadget `sn8-e80-lab` is created. Existing gadgets are
not removed; an existing gadget with that name causes startup to fail.

On the client, `lsusb -d 09da:d022` should show the virtual device. Its name and
IDs can now match a physical device: **identify it by the dummy_hcd USB bus
and port topology**, not by name or VID:PID alone. Use `lsusb -t` and the
corresponding `/sys/bus/usb/devices/` ancestry to distinguish the dummy controller
from physical USB controllers before selecting its bus/device in SPICE.
The name shown by `lsusb`/SPICE may come from a USB ID database or cached host
metadata, not directly from USB string descriptors.

## 4. Redirect from virt-manager

The Windows VM needs a **SPICE display** plus **USB redirection** devices/channels
(usually “Add Hardware -> USB Redirection”, type SPICEVMC), and a USB controller.
Use your existing VM setup or add these yourself; this tool does not edit VMs.
The Linux SPICE client needs usbredir support and permission to open this
virtual USB device (typically distribution usbredir/polkit integration).

1. Open the VM console.
2. Choose **Virtual Machine -> Redirect USB device** (wording varies).
3. Select **A4Tech Co., Ltd. USB Device** only after matching its bus/device
   to the **dummy_hcd** controller on Linux. Never select the real Bloody mouse.
4. Check Windows Device Manager for the redirected HID and `VID_09DA&PID_D022`.
5. Start Bloody and retain the gadget terminal log for the first failed request.

No automatic redirection rules or global permission changes are installed.
If the device is absent/greyed out, check SPICE USB channels, client libusb
permissions, and any existing USB/HID redirection filters. Do not broadly
allow all HID devices or run virt-manager as root just to bypass a restriction.
Selection may work while Bloody detection fails; that is useful experimental
evidence, not a successful protocol/update test.

After changing identity, stop/restart the gadget and reconnect it in SPICE so
Windows sees the new descriptors. Its VID/PID and HID usages remain those in
the J95 dump; no application PID is spoofed.

If a real forwarded loader with the same VID/PID works but this does not, use
the firmware identity baseline to remove the synthetic strings as a variable:

```sh
sudo .venv-gadget/bin/python e80_usb_gadget.py \
  ../a4tech-bloody-secret/memdumps/J95_memdump.txt --udc dummy_udc.0 \
  --firmware-identity
```

This also uses the corrected firmware-backed SET_IDLE and full-speed-only mode.
If detection still fails, compare Windows Device Manager device status and USB
device/configuration/HID/report descriptors for the **working forwarded loader**
and virtual loader (USBView or USB Device Tree Viewer exports). VID/PID equality
does not establish equality of HID usages, interface paths, descriptors or driver
state. A report-descriptor request of 88 bytes does not mean the device must
return 88 bytes: it returns its actual 24-byte report descriptor as a short read.

### Get past the unspecified GPIO input (experimental)

Use the offline replay first. Append these options to its `--restart-probe` command:

```sh
--gpio-input P0.0=1 --gpio-input P0.3=1 --gpio-input P2.0=1 \
--gpio-input P5.4=1 --gpio-input P5.5=1 --high-clock-divider 4
```

These are **declared lab inputs/clock configuration, not measured hardware**.
They get the captured updated image past GPIO/TC1 startup and through application
USB reset/enumeration. SOF-driven runtime additionally needs the explicit
inputs listed above. Without overrides, unknown inputs
remain errors rather than silently becoming high or low.

The same options are accepted by `e80_usb_gadget.py` alongside
`--udc dummy_udc.0 --emulate-flash`. Do not repeat live flashing merely to
rediscover board-input/peripheral blockers: offline replay is sufficient for the next work.
For hardware-faithful pin values we need board routing/pull-resistor evidence or
electrical measurements, not another USB capture.

## Stop / cleanup

Uncheck the device in the redirection dialog, then press Ctrl-C in the gadget
terminal (SIGTERM is also handled). The FunctionFS library detaches this gadget,
closes endpoints, unmounts its FunctionFS mounts, and removes its configfs nodes.
It leaves shared configfs and kernel modules loaded intentionally.

After an unclean SIGKILL/crash, inspect `/sys/kernel/config/usb_gadget/sn8-e80-lab`
and outstanding FunctionFS mounts/processes before manual cleanup. Do not
recursively delete configfs or unload shared modules. Startup refuses an
existing gadget rather than destroying possibly live state.

## Validation status

No-data OUT requests are validated before the FunctionFS status ACK. SET_IDLE
is now forwarded to and ACKed by the dumped firmware, not silently synthesized.
Other unsupported requests still stall. A cancelled/replaced EP0 request (`ESRCH`)
is logged rather than retried or treated as an emulator fault.

Offline J95 descriptor discovery and the session's private flash
write/GET_REPORT/reconnect regression pass. Unit tests cover routing, descriptor caching, request limits,
restart ACK/reset handoff, fault latching, and physical-controller rejection.
The supplied real-hardware Workshop capture's 15 bootloader descriptor responses
and all three initial probe replies match the J95 dump byte-for-byte. All 977
captured application writes also replay successfully with in-memory flash
enabled; see `../RE_BATCHES/20261130-workshop-bootloader/README.md`.
Real FunctionFS 0.9.2 descriptor serialization and Gadget/Function construction
were also checked without mounting or publishing a device.
Run the full tests with J95 for the bridge and J90S for its existing CPU/USB
integration regressions (these are separate inputs, not a renamed fixture):

```sh
# SN8_E80B_DUMP=../a4tech-bloody-secret/memdumps/J90S_memdump.txt \
SN8_USB_DUMP=../a4tech-bloody-secret/memdumps/J95_memdump.txt \
  uv run --no-project --with ply --with functionfs==0.9.2 python -m unittest discover
```

**Operator-observed:** publication, redirection and Bloody feature-report probing
work with firmware identity, reaching the first flash erase. With programming
disabled, that erase predictably faults and latches the session. Full live
programming and application restart are not established.
The agent's development session did not load modules, mount filesystems, access
a physical USB device, or change VM configuration. Offline replay does not
establish exact FunctionFS on-wire descriptor equality.
