"""UAX #29 grapheme cluster boundaries from general category and tables (Unicode 16.0 and 17.0).

A pair with an unassigned code point is no boundary; the cut moves earlier.
"""
import sys
import unicodedata
from itertools import chain


def _cps(*spans: tuple[int, int]) -> frozenset[int]:
    return frozenset(chain.from_iterable(range(lo, hi + 1) for lo, hi in spans))


# _JOINERS: Extend, ZWJ, SpacingMark not in Mn/Mc/Me; _APART: Mc in neither.
_JOINERS = _cps((0x0E33, 0x0E33), (0x0EB3, 0x0EB3), (0x200C, 0x200D), (0xFF9E, 0xFF9F),
                (0x1F3FB, 0x1F3FF), (0xE0020, 0xE007F))
_APART = _cps((0x102B, 0x102C), (0x1038, 0x1038), (0x1062, 0x1064), (0x1067, 0x106D), (0x1083, 0x1083),
              (0x1087, 0x108C), (0x108F, 0x108F), (0x109A, 0x109C), (0x1A61, 0x1A61), (0x1A63, 0x1A64),
              (0xAA7B, 0xAA7B), (0xAA7D, 0xAA7D), (0x11720, 0x11721))
_PREPEND = _cps((0x0600, 0x0605), (0x06DD, 0x06DD), (0x070F, 0x070F), (0x0890, 0x0891),
                (0x08E2, 0x08E2), (0x0D4E, 0x0D4E), (0x110BD, 0x110BD), (0x110CD, 0x110CD),
                (0x111C2, 0x111C3), (0x113D1, 0x113D1), (0x1193F, 0x1193F), (0x11941, 0x11941),
                (0x11A84, 0x11A89), (0x11D46, 0x11D46), (0x11F02, 0x11F02))
if unicodedata.unidata_version < '17':
    _PREPEND |= {0x11A3A}
_JAMO = ((0x1100, 0x115F, 'L'), (0xA960, 0xA97C, 'L'), (0x1160, 0x11A7, 'V'), (0xD7B0, 0xD7C6, 'V'),
         (0x16D63, 0x16D63, 'V'), (0x16D67, 0x16D6A, 'V'), (0x11A8, 0x11FF, 'T'), (0xD7CB, 0xD7FB, 'T'))
_JAMO_JOINS = {('L', 'L'), ('L', 'V'), ('L', 'LV'), ('L', 'LVT'), ('LV', 'V'), ('LV', 'T'),
               ('V', 'V'), ('V', 'T'), ('LVT', 'T'), ('T', 'T')}
_RIS = ''.join(map(chr, range(0x1F1E6, 0x1F200)))


def _joins(c: str) -> bool:
    return ord(c) in _JOINERS or (ord(c) not in _APART and unicodedata.category(c) in ('Mn', 'Mc', 'Me', 'Cn'))


if sys.version_info >= (3, 15):
    _incb = unicodedata.indic_conjunct_break
else:   # Unicode 16.0 InCB; Extend is also every other Mn and Me, and _JOINERS but three
    _LINKERS = _cps((0x94D, 0x94D), (0x9CD, 0x9CD), (0xACD, 0xACD), (0xB4D, 0xB4D), (0xC4D, 0xC4D), (0xD4D, 0xD4D))
    _CONSONANTS = _cps((0x915, 0x939), (0x958, 0x95F), (0x978, 0x97F), (0x995, 0x9A8), (0x9AA, 0x9B0), (0x9B2, 0x9B2),
                       (0x9B6, 0x9B9), (0x9DC, 0x9DD), (0x9DF, 0x9DF), (0x9F0, 0x9F1), (0xA95, 0xAA8), (0xAAA, 0xAB0),
                       (0xAB2, 0xAB3), (0xAB5, 0xAB9), (0xAF9, 0xAF9), (0xB15, 0xB28), (0xB2A, 0xB30), (0xB32, 0xB33),
                       (0xB35, 0xB39), (0xB5C, 0xB5D), (0xB5F, 0xB5F), (0xB71, 0xB71), (0xC15, 0xC28), (0xC2A, 0xC39),
                       (0xC58, 0xC5A), (0xD15, 0xD3A))
    _EXTEND = _JOINERS - {0x0E33, 0x0EB3, 0x200C} | _cps(   # plus the Mc ones
        (0x9BE, 0x9BE), (0x9D7, 0x9D7), (0xB3E, 0xB3E), (0xB57, 0xB57), (0xBBE, 0xBBE), (0xBD7, 0xBD7), (0xCC0, 0xCC0),
        (0xCC2, 0xCC2), (0xCC7, 0xCC8), (0xCCA, 0xCCB), (0xCD5, 0xCD6), (0xD3E, 0xD3E), (0xD57, 0xD57), (0xDCF, 0xDCF),
        (0xDDF, 0xDDF), (0x1715, 0x1715), (0x1734, 0x1734), (0x1B35, 0x1B35), (0x1B3B, 0x1B3B), (0x1B3D, 0x1B3D),
        (0x1B43, 0x1B44), (0x1BAA, 0x1BAA), (0x1BF2, 0x1BF3), (0x302E, 0x302F), (0xA953, 0xA953), (0xA9C0, 0xA9C0),
        (0x111C0, 0x111C0), (0x11235, 0x11235), (0x1133E, 0x1133E), (0x1134D, 0x1134D), (0x11357, 0x11357),
        (0x113B8, 0x113B8), (0x113C2, 0x113C2), (0x113C5, 0x113C5), (0x113C7, 0x113C9), (0x113CF, 0x113CF),
        (0x114B0, 0x114B0), (0x114BD, 0x114BD), (0x115AF, 0x115AF), (0x116B6, 0x116B6), (0x11930, 0x11930),
        (0x1193D, 0x1193D), (0x11F41, 0x11F41), (0x16FF0, 0x16FF1), (0x1D165, 0x1D166), (0x1D16D, 0x1D172))

    def _incb(c: str) -> str:
        o = ord(c)
        if o in _LINKERS:
            return 'Linker'
        if o in _CONSONANTS:
            return 'Consonant'
        return 'Extend' if o in _EXTEND or unicodedata.category(c) in ('Mn', 'Me') else 'None'


def _jamo(c: str) -> str:
    o = ord(c)
    if 0xAC00 <= o <= 0xD7A3:
        return 'LVT' if (o - 0xAC00) % 28 else 'LV'
    return next((kind for lo, hi, kind in _JAMO if lo <= o <= hi), '')


def _boundary(s: str, i: int) -> bool:
    a, b = s[i - 1], s[i]
    if a == '\r' and b == '\n':
        return False
    if _joins(b) or ord(a) == 0x200D or ord(a) in _PREPEND or unicodedata.category(a) == 'Cn':
        return False
    if (_jamo(a), _jamo(b)) in _JAMO_JOINS:
        return False
    if a in _RIS and b in _RIS:
        return (i - len(s[:i].rstrip(_RIS))) % 2 == 0
    if _incb(b) != 'Consonant':
        return True
    j, linked = i - 1, False   # GB9c: Consonant, then Extend/Linker with a Linker, joins a Consonant
    while j >= 0 and (kind := _incb(s[j])) in ('Extend', 'Linker'):
        linked = linked or kind == 'Linker'
        j -= 1
    return not (linked and j >= 0 and _incb(s[j]) == 'Consonant')


def hard_cut(text: str, start: int, limit: int) -> int:
    """Last boundary of text in start+1..start+limit past leading space, as an offset from start, else limit."""
    first = limit - len(text[start:start + limit].lstrip())
    return next((i for i in range(limit, first, -1) if _boundary(text, start + i)), limit)
