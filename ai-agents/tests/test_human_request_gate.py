"""The human-vs-AI routing gate.

Asked "a human specialist or the AI assistant?", a caller can answer with a
fragment that names no option yet ("I would prefer"). Committing an
irreversible queue transfer on that can leave them on hold for a choice they
never made.

The gate answers one question: did the caller's turn name an option at all?
It does not decide which option they picked. Keyword-and-polarity parsing
gets that wrong in more ways than a word list can cover: comparisons ("the
AI over a human"), corrections ("I wanted a human before, but use the AI
now"), post-target negation ("a human isn't what I want"), explanations
naming the rejected option ("get me a person, the bot is useless"), and
unenumerated phrasings across three languages. A wrong answer there produces
the expensive misroute the gate exists to prevent.

So a turn naming a person is left to the model. A turn naming nothing gets
the documented default: the AI assistant, recoverable via escalate_to_human,
rather than a queue, which is not. A turn that names a person and the machine
or a negation is reported as AMBIGUOUS; the gate still does not say which way
it points, and transfer_to_human asks a yes/no question instead and reads
that answer. See test_transfer_confirmation.py for the tool-level flow.

If enforcing an explicit choice ever matters, the answer is a structured one
(a DTMF digit, or an enum the tool validates), not more parsing.
"""

import os
import sys

import pytest

AGENTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if AGENTS_DIR not in sys.path:
    sys.path.insert(0, AGENTS_DIR)

main_agent = pytest.importorskip(
    'main_agent',
    reason='needs the signalwire SDK; runs in the agents image',
)
import caller_speech  # noqa: E402


def call_log(*turns):
    """A call_log in the platform's shape: [{'role': ..., 'content': ...}]."""
    return {'call_log': [
        {'role': role, 'content': content} for role, content in turns
    ]}


OFFER = (
    'Would you like to speak with a human specialist or the AI assistant '
    'who can answer your question right away?'
)


# ---------------------------------------------------------------------------
# The case the gate exists for: no option named.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('said', [
    'I would prefer',            # a fragment that names nothing yet
    'I would',
    'yes',
    'okay sure',
    'um',
    'whatever is fastest',
    'I just need pricing',
])
def test_a_turn_that_names_no_option_gets_the_documented_default(said):
    raw = call_log(('assistant', OFFER), ('user', said))

    assert caller_speech._human_request_evidence(raw) == 'ABSENT', said


@pytest.mark.parametrize('said', [
    'The AI is fine',
    'the assistant please',
    'Prefiero la IA',
])
def test_naming_only_the_machine_reads_as_choosing_it(said):
    """No negator anywhere in the turn, so there is nothing to weigh."""
    raw = call_log(('assistant', OFFER), ('user', said))

    assert caller_speech._human_request_evidence(raw) == 'ABSENT', said


# ---------------------------------------------------------------------------
# The case the gate stays out of: a person was named.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('said', [
    # Plain requests.
    'I would prefer to speak to a human',
    'Can I talk to a person please',
    'Put me through to an agent',
    'Is there someone I can speak with',
    'operator',
    # Spanish and French: the agent answers in all three languages.
    'Quiero hablar con una persona',
    'Prefiero un agente humano',
    'Me puede pasar con alguien por favor',
    'Je prefere un conseiller humain',
    "Je veux parler a l'agent",
    "Passez-moi quelqu'un s'il vous plait",
])
def test_a_turn_that_names_a_person_is_left_to_the_model(said):
    raw = call_log(('assistant', OFFER), ('user', said))

    assert caller_speech._human_request_evidence(raw) == 'CONFIRMED', said


@pytest.mark.parametrize('said', [
    # Phrasings a word-list parser gets wrong. The gate does not rule on
    # them, but it doesn't wave them through either. Each names a person and
    # the machine or a negation, which is the shape of a correction: a caller
    # who withdraws the request in these words must not be queued because
    # "person" is in the sentence. transfer_to_human turns AMBIGUOUS into a
    # yes/no question the caller answers.
    "A human isn't what I want",
    "The human option doesn't work for me",
    'Get me a person because the bot is useless',
    'I prefer the AI over a human',
    'I wanted a human before, but use the AI now',
    'I do not want a human, use the AI',
    "actually, if the automated one can answer now I'd rather not wait for a person",
])
def test_a_correction_shaped_turn_is_ambiguous(said):
    raw = call_log(('assistant', OFFER), ('user', said))

    assert caller_speech._human_request_evidence(raw) == 'AMBIGUOUS', said


@pytest.mark.parametrize('said', [
    "I don't want to talk to a robot",
    'not the AI please',
    'No quiero la IA',
    "Je ne veux pas de l'IA",
    # ...and the mirror image, which reads identically to a word list: a "no"
    # to the person that then names the machine. Read as a rejection of the
    # machine, it would let the model's transfer_to_human stand and queue a
    # caller who had just declined a person. Both shapes get the question
    # rather than a guess.
    'No. I would prefer to stay with the automated system.',
    "No thanks, the automated one is fine",
])
def test_a_negated_machine_is_ambiguous_and_gets_the_question(said):
    """A negator next to the machine may reject the machine ("not the AI")
    or accept it while declining the person ("no, the AI is fine"). Telling
    those apart is the judgement this gate stopped making. Deferring to the
    model was tried and let a misroute through, so it asks instead."""
    raw = call_log(('assistant', OFFER), ('user', said))

    assert caller_speech._human_request_evidence(raw) == 'AMBIGUOUS', said


# ---------------------------------------------------------------------------
# Reading the right turn, and failing safe.
# ---------------------------------------------------------------------------

def test_only_the_callers_words_count_not_the_agents():
    """The offer itself contains 'human specialist'. Reading the wrong role
    would make every caller look like they named a person: the gate would go
    quiet exactly when it needs to fire."""
    raw = call_log(('assistant', OFFER), ('user', 'I would prefer'))

    assert main_agent._last_caller_utterance(raw) == 'I would prefer'
    assert caller_speech._human_request_evidence(raw) == 'ABSENT'


def test_the_most_recent_caller_turn_wins():
    raw = call_log(
        ('user', 'I have a question about pricing'),
        ('assistant', OFFER),
        ('user', 'Actually put me through to a person'),
    )

    assert caller_speech._human_request_evidence(raw) == 'CONFIRMED'


@pytest.mark.parametrize('raw', [
    {},
    {'call_log': []},
    {'call_log': 'not-a-list'},
    {'call_log': [{'role': 'assistant', 'content': OFFER}]},
    None,
])
def test_a_missing_conversation_defers_to_the_model(raw):
    """UNAVAILABLE, never ABSENT. If swaig_post_conversation isn't honoured on
    some deployment, the gate must go quiet rather than reroute every single
    request for a human."""
    assert caller_speech._human_request_evidence(raw) == 'UNAVAILABLE'


def test_raw_call_log_is_accepted_as_a_fallback():
    """call_log can shrink after consolidation; raw_call_log is preserved."""
    raw = {'raw_call_log': [
        {'role': 'assistant', 'content': OFFER},
        {'role': 'user', 'content': 'get me a human'},
    ]}

    assert caller_speech._human_request_evidence(raw) == 'CONFIRMED'


def test_folding_still_handles_elision_and_contractions():
    """French elision must split (l'agent becomes l agent) while English
    contractions must fuse (don't becomes dont), or the vocabulary matches nothing
    in one language or the negator list misses in the other."""
    assert 'agent' in main_agent._fold("l'agent").split()
    assert 'dont' in main_agent._fold("I don't").split()
    assert 'quelquun' in main_agent._fold("quelqu'un").split()


# ---------------------------------------------------------------------------
# The presence vocabulary has to match the labels the offer uses,
# and must not treat adjectives as people.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('said', [
    'The specialist, please',      # the exact label the offer uses
    'the human specialist',
    'quiero un especialista',
    'le specialiste',
])
def test_the_offered_label_counts_as_naming_an_option(said):
    """The offer says "a human sales SPECIALIST, or our AI assistant". A
    caller echoing that back named an option; reading it as naming nobody
    overrode an explicit choice with an AI transfer."""
    raw = call_log(('assistant', OFFER), ('user', said))

    assert caller_speech._human_request_evidence(raw) == 'CONFIRMED', said


@pytest.mark.parametrize('said', [
    'Can you check live availability?',
    'the actual price please',
    'is that the real price',
])
def test_bare_adjectives_are_not_people(said):
    """'live', 'actual' and 'real' standing alone turned ordinary product
    questions into option-naming turns."""
    raw = call_log(('assistant', OFFER), ('user', said))

    assert caller_speech._human_request_evidence(raw) == 'ABSENT', said


@pytest.mark.parametrize('said', ['a real person please', 'an actual human'])
def test_those_adjectives_still_work_with_their_noun(said):
    raw = call_log(('assistant', OFFER), ('user', said))

    assert caller_speech._human_request_evidence(raw) == 'CONFIRMED', said
