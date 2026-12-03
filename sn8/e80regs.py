# SPDX-License-Identifier: GPL-2.0-or-later
"""E80B-family SFR names, manual section 2 register map.

Names are metadata, NOT an assertion that a register is emulated.
The sn8dis E84B table was used as a cross-check against the manual; its decoder
and source are not imported. Keep the implemented subset in simsn8e80 separate.
"""

SFR_NAMES = {
    0x80: 'L', 0x81: 'H', 0x82: 'R', 0x83: 'Z', 0x84: 'Y', 0x85: 'X',
    0x86: 'PFLAG', 0x87: 'RBANK',
    0x90: '@HL', 0x91: '@YZ', 0x92: 'UPLL', 0x93: 'PCL', 0x94: 'PCH',
    0x95: 'OSCM', 0x96: 'WDTR', 0x97: 'INTRQ0', 0x98: 'INTRQ1',
    0x99: 'INTEN0', 0x9a: 'INTEN1',
    0x9b: 'P0W', 0x9c: 'P1W', 0x9d: 'P0IE', 0x9e: 'P1IE', 0x9f: 'PEDGE',
    0xaf: 'PECMD', 0xb0: 'SIOM', 0xb1: 'SIOR', 0xb2: 'SIOB',
    0xb3: 'T0M', 0xb4: 'T0C', 0xb5: 'T1M', 0xb6: 'T1C_L', 0xb7: 'T1C_H',
    0xc4: 'PWCH', 0xc5: 'PWES', 0xc6: 'P2CON', 0xc7: 'P4CON',
    0xc8: 'ADM', 0xc9: 'ADB', 0xca: 'ADR', 0xcb: 'ADT', 0xcc: 'UDA',
    0xcd: 'USTATUS', 0xce: 'USTATUS1', 0xcf: 'USB_INT_EN',
    0xd0: 'EP_ACK', 0xd1: 'EP_NAK', 0xd2: 'UCFG', 0xd3: 'UEPDIR',
    0xd4: 'UEPISO', 0xe3: 'UPID', 0xe4: 'UFRMNO_L', 0xe5: 'UFRMNO_H',
    0xe6: 'PHYPRM', 0xe8: 'UTOGGLE', 0xee: 'PS2M', 0xef: 'STKP',
}
for index in range(8):
    SFR_NAMES[0x88 + index] = 'W%i' % index
    SFR_NAMES[0xfe - index * 2] = 'STK%iL' % index
    SFR_NAMES[0xff - index * 2] = 'STK%iH' % index
for index, port in enumerate((0, 1, 2, 4, 5)):
    for base, suffix in ((0xa0, 'M'), (0xa5, ''), (0xaa, 'UR')):
        SFR_NAMES[base + index] = 'P%i%s' % (port, suffix)
for index in range(3):
    for offset, suffix in enumerate(('M', 'C', 'R', 'D')):
        SFR_NAMES[0xb8 + index * 4 + offset] = 'TC%i%s' % (index, suffix)
for index in range(7):
    SFR_NAMES[0xd5 + index * 2] = 'UE%iR' % index
    SFR_NAMES[0xd6 + index * 2] = 'UE%iR_C' % index
for index in range(2, 7):
    SFR_NAMES[0xe7 + index] = 'EP%iFIFO_ADDR' % index
