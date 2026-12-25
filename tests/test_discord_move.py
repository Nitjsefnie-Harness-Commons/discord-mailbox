"""discord_mb `move` — attribution rendering and frame splitting.

Discord has no move primitive: `move` reposts each message as the bot and deletes
the original, so only the rendered body keeps its author and timestamp. These pin
that rendering and the chunking that carries it.
"""
import os
import unicodedata

import _util

try:
    MB = _util.load(os.path.join(_util.SCRIPTS, "discord_mb.py"))
except ImportError:
    MB = None  # discord.py missing — not applicable on this box


def test_body_carries_author_and_timestamp(tmp):
    if MB is None:
        return
    out = MB.moved_body('kotvas', '2026-08-04T12:30:14+00:00', 'hello there')
    assert out.startswith('**kotvas**'), out
    assert '2026-08-04 12:30:14' in out, out
    assert 'hello there' in out, out


def test_missing_pieces_do_not_crash_or_fabricate(tmp):
    if MB is None:
        return
    # no author -> a marker, never a blank attribution
    assert MB.moved_body(None, None, 'x').startswith('**?**')
    # empty content is legitimate (an attachment-only message)
    out = MB.moved_body('a', '2026-08-04T00:00:00', '')
    assert out.strip().endswith('00:00:00'), out
    assert MB.moved_body('a', None, None) == '**a**'


def test_unuploadable_attachments_survive_as_links(tmp):
    if MB is None:
        return
    out = MB.moved_body('a', '2026-08-04T00:00:00', 'see file',
                        ['https://cdn.example/x.zip'])
    assert '[attachment] https://cdn.example/x.zip' in out, out


def test_long_message_splits_and_keeps_attribution_on_frame_one(tmp):
    if MB is None:
        return
    frames = MB.moved_frames('a', '2026-08-04T00:00:00', 'word ' * 900)
    assert len(frames) > 1, len(frames)
    assert frames[0].startswith('**a**'), frames[0]
    assert all(len(f) <= MB.MAX_BODY for f in frames), [len(f) for f in frames]


def test_short_message_stays_one_frame(tmp):
    if MB is None:
        return
    assert len(MB.moved_frames('a', '2026-08-04T00:00:00', 'short')) == 1


# One user-perceived character each; repeated with no whitespace, a body splits only between them.
CLUSTERS = {
    'combining mark': (0x65, 0x301), 'spacing mark': (0x915, 0x93E), 'zero-width-joiner sequence': (0x1F468, 0x200D, 0x1F469, 0x200D, 0x1F467),
    'variation selector': (0x2764, 0xFE0F), 'emoji modifier': (0x1F44D, 0x1F3FD), 'regional-indicator pair': (0x1F1E8, 0x1F1FF),
    'Tamil pulli': (0xB95, 0xBCD), 'Burmese asat': (0x1014, 0x103A), 'virama after a spacing mark': (0x915, 0x93E, 0x94D),
    'Burmese stacked pair, joined from Unicode 17': (0x1000, 0x1039) + (0x1000,) * (unicodedata.unidata_version >= '17'),
    'conjunct with a spacing mark': (0x995, 0x9BE, 0x9CD, 0x995), 'conjunct with a joiner': (0x915, 0x94D, 0x200D, 0x937),
    'Hangul L L V V T T': (0x1100, 0x1100, 0x1161, 0x1161, 0x11A8, 0x11A8), 'Hangul L LV': (0x1100, 0xAC00), 'Hangul LV T': (0xAC00, 0x11A8),
    'Hangul L LVT T': (0x1100, 0xAC01, 0x11A8), 'Hangul LV V T': (0xAC00, 0x1161, 0x11A8),
    'Indic conjunct': (0x915, 0x94D, 0x937), 'prepended concatenation mark': (0x600, 0x61), 'Thai sara am': (0xE01, 0xE33),
    'emoji tag sequence': (0x1F3F4, 0xE0067, 0xE0062, 0xE0065, 0xE006E, 0xE0067, 0xE007F), 'prepended Kawi sign': (0x11F02, 0x61),
    'Sinhala al-lakuna and joiner': (0xD9A, 0xDCA, 0x200D), 'letter and joiner': (0x61, 0x200D),
    'emoji sequence with an Extend before the joiner': (0x1F468, 0x1F3FD, 0x200D, 0x1F467),
    'Zanabazar ra, Prepend before Unicode 17': (0x600, 0x11A3A) + (0x61,) * (unicodedata.unidata_version < '17'),
    **{f'mark after a boundary U+{c:04X}': (c, 0x1036) for c in (   # the spacing marks Unicode does not join
        0x102B, 0x102C, 0x1038, *range(0x1062, 0x1065), *range(0x1067, 0x106E), 0x1083, *range(0x1087, 0x108D),
        0x108F, *range(0x109A, 0x109D), 0x1A61, 0x1A63, 0x1A64, 0xAA7B, 0xAA7D, 0x11720, 0x11721)},
}


def test_a_hard_split_lands_on_the_last_cluster_boundary_in_the_window(tmp):
    if MB is None:
        return
    for family, cps in CLUSTERS.items():
        unit = ''.join(map(chr, cps))
        for lead in range(1, len(unit) + 1):   # every offset of the unit against the limit
            body = 'x' * lead + unit * (6000 // len(unit))
            chunks = MB.chunk_body(body, 2000)
            assert ''.join(chunks) == body, (family, lead)
            ends = [sum(map(len, chunks[:k + 1])) for k in range(len(chunks) - 1)]
            assert all((e - lead) % len(unit) == 0 for e in ends), (family, lead, ends)
            assert all(2000 - len(unit) < len(c) <= 2000 for c in chunks[:-1]), (family, lead, ends)
    # A window that is one cluster splits at the limit: every chunk is non-empty.
    assert [len(c) for c in MB.chunk_body('x' + chr(0x301) * 5000, 2000)] == [2000, 2000, 1001]
    assert [len(c) for c in MB.chunk_body('x' + chr(13) + chr(10) + chr(0x301) * 3000, 2000)] == [1, 2000, 1000]
    for text, limit, sizes in (('x\u200b\u0301\u0301', 3, [2, 2]), ('xx\u0600\u200b', 3, [3, 1]),   # a control joins nothing beside it,
                               ('x\r\n' + '\u0378' * 3000, 2000, [1, 2000, 1002])):   # save CR to LF and an unassigned code point
        assert [len(c) for c in MB.chunk_body(text, limit)] == sizes, ascii(text)
    assert [len(c) for c in MB.chunk_body(chr(9) * 2 + chr(0x301) * 3000, 2000)] == [2000, 1002]
    assert [len(c) for c in MB.chunk_body(chr(0x1000) + chr(0x102C) * 1999 + chr(0x1036), 2000)] == [1999, 2]
    for cps in ((0x915, 0x94D, 0x102C, 0x937), (0x915, 0x102C, 0x94D, 0x937), (0xD9A, 0xDCA, 0x200D, 0xDBB),
                (0x61, 0x61, 0x200D, 0x1F467), (0x61, 0x1F468, 0x200D, 0x61)):   # no join before the last
        assert [len(c) for c in MB.chunk_body('x' + ''.join(map(chr, cps)), 4)] == [4, 1], cps
    for ws in (chr(9), chr(0x3000), ' ', chr(10)):   # a window of whitespace is no chunk: the text after it survives and a blank body has none
        assert MB.chunk_body(ws * 5000, 2000) == [] and [c.strip() for c in MB.chunk_body(ws * 2001 + 'x', 2000)] == ['x'], ws
    for limit, body in ((0, ''), (0, 'abc'), (-3, 'abc')):   # a limit that holds no character is an error, never a hang
        try:
            MB.chunk_body(body, limit)
        except ValueError:
            continue
        raise AssertionError((body, limit))
    for lead in (0x600, 9, 0x200D):   # a first cut inside a cluster leaves the later cuts between flags
        chunks = MB.chunk_body(chr(lead) * 1899 + chr(0x1F1E8) * 6000, 1900)
        assert all(sum(map(len, chunks[:k])) % 2 for k in range(2, len(chunks))), (lead, [len(c) for c in chunks])
