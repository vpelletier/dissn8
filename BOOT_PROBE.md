# Minimal E80B boot-path probe

This is a deliberately small first milestone on branch `adapt`. It is a
**standalone instruction-subset interpreter**, not yet an E80B port of
`sn8/simsn8.py`. Existing SN8F2288 tools are unchanged.

## Run

From this checkout, using Python 3 with no extra dependencies:

```sh
python boot_probe.py ../a4tech-bloody-secret/memdumps/J90S_memdump.txt
python -m unittest -v test_boot_probe
```

Raw 32768-byte flash binaries are also accepted. Text dump addresses are ROM
word addresses; bytes are little endian. Containers with compiler headers
are not accepted. Nothing is written to the input file or connected hardware.

Expected result with the supplied J90S dump:

```text
PASS original: marker=a4a4, entry=0118, 394 instructions
PASS invalid marker: marker=a400, entry=001e, 394 instructions
PASS only low byte A4: marker=00a4, entry=0118, 394 instructions
```

Each case executes the actual image's reset instructions, including the call
to its high-flash RAM-clearing routine, MOVC and conditional skip. Only the
marker word is changed in a private copy for the second and third cases.
Execution stops **before** the instruction at application/recovery entry.
It neither runs application startup nor enumerates USB.

## What this establishes

For this image and the audited instruction subset, reset control flow takes
the application path whenever the low marker byte is A4. The high byte is
irrelevant to that decision. The tests exercise all 256 low-byte values and
all 256 high-byte values, using a synthetic instruction fixture.

The original dump's raw SHA256 during initial investigation:
`f8fddb05fe17bad2f3fb1944c319cd3a50d6dc616da61bf1bb44b52af4c9331e`.
The probe does not require this exact hash.

## Deliberate limitations

- Only instructions on this reset path are supported. Other opcodes raise
  errors; PECMD writes are explicitly not supported.
- UCFG's initial write is recorded, without peripheral side effects.
- RAM uses a simplified addressable array; general banking, register aliases,
  flags, hardware stack limits and reset values are not fully modeled.
- Flags unused by this path are not implemented. CMPRS implements the
  equality skip, not general arithmetic flags.
- Instruction counts are not clock cycles. No USB, clocks, watchdog,
  interrupts, electrical pin behavior or flash programming is simulated.
- A successful result is not a flashing-safety or recovery guarantee.

Next useful step: an actual E80B target in the existing simulator, initially
limited to bootloader USB enumeration, with unsupported hardware behavior
failing explicitly.

**Update:** that next milestone is now available as `e80_bootloader.py` using
`sn8/simsn8e80.py`. See [E80B.md](E80B.md) for its supported subset, test commands
and important limitations. The small probe above remains as an independent
reset-path cross-check.
