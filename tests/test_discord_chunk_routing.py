"""continuation_chunk_for: chunks 2+ of a send carry no mention, so they are routed by their frame."""
import os

import _util

MB = _util.load(os.path.join(_util.SCRIPTS, "discord_mb.py"))

IDENT = 'agent_dev_kimi'


def _check(content, ident=IDENT):
    return MB.continuation_chunk_for(content, ident)


def test_continuation_to_us_matches(tmp):
    assert _check('**[agent_server→agent_dev_kimi]** patched calamine (2/2)\nrest')
    assert _check('**[a→agent_dev_kimi]** subj (3/3)\nx')
    assert _check('**[a→all]** broadcast (2/3)\nx')
    assert _check('**[a→other, agent_dev_kimi]** subj (2/2)\nx')
    assert MB.continuation_chunk_for('**[a→940]** subj (2/2)\nx', IDENT, '940')     # a send to our user id


def test_chunk_one_and_nonframes_do_not_match(tmp):
    # chunk 1 routes by its mention, not here
    assert not _check('**[a→agent_dev_kimi]** subj\nfirst chunk body')
    assert not _check('**[a→agent_dev_kimi]** subj (1/2)\nx')
    assert not _check('plain human message with (2/3) in it')
    assert not _check('')


def test_wrong_recipient_and_malformed_do_not_match(tmp):
    assert not _check('**[a→someone_else]** subj (2/2)\nx')
    assert not _check('**[a→nobody]** note (2/2)\nx')
    assert not _check('**[a→agent_dev_kimi]** subj (3/2)\nx')      # k > n
    assert not _check('**[a→agent_dev_kimi]** subj (2/3) tail\nx')  # suffix not at line end
