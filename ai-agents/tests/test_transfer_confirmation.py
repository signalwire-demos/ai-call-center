"""transfer_to_human's confirmation step and destination telemetry.

A caller can ask for a person and then withdraw it ("actually, if the
automated one can answer now I'd rather not wait for a person") while the
model still calls transfer_to_human. The gate reports that shape as
AMBIGUOUS, and transfer_to_human turns it into a yes/no question it asks
itself (a FunctionResult response is spoken). The answer to a yes/no
question is narrow enough for a word list to read: a negation or naming the
machine declines, anything else confirms.

Every resolution also reports its destination to the backend, so a scenario
can assert where the caller went rather than which tool the model named.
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
import backend_link  # noqa: E402
import caller_speech  # noqa: E402

OFFER = (
    'Would you like to speak with someone on our sales team - that might '
    'mean a short wait - or would you like our automated assistant to start '
    'helping you right now?'
)


QUEUES = [
    {'slug': 'billing', 'display_name': 'Billing', 'description': 'Charges and invoices'},
    {'slug': 'sales', 'display_name': 'Sales', 'description': 'Buying and prices'},
    {'slug': 'support', 'display_name': 'Support', 'description': 'Help with products'},
]


class _FakeTriage:
    """The real router (_connect_caller) over recording destinations."""

    _connect_caller = main_agent.CallCenterTriageAgent._connect_caller
    _need_before_department = main_agent.CallCenterTriageAgent._need_before_department
    _department_for_exit = main_agent.CallCenterTriageAgent._department_for_exit
    _to_queue = main_agent.CallCenterTriageAgent._to_queue
    _to_assistant = main_agent.CallCenterTriageAgent._to_assistant
    _unclear_answer = main_agent.CallCenterTriageAgent._unclear_answer

    def __init__(self, queues=QUEUES):
        self.queues = list(queues)
        self.ai_calls = []
        self.ai_args = []
        self.queue_calls = []
        self.recorded = []

    def _require_caller_language(self, raw_data):
        return None

    def _intake_before_person(self, args, raw_data, evidence, slug=None):
        # These tests are about who the caller goes to; what they are asked
        # on the way to a person is test_reason_first's.
        return None

    def _live_queues(self, raw_data):
        return list(self.queues)

    def _send_to_ai_specialist(self, args, raw_data, *, evidence=None, tool=None, fell_through=False):
        self.ai_calls.append(evidence)
        self.ai_args.append(args)
        return 'AI'

    def _transfer_to_human_queue(self, **kwargs):
        self.queue_calls.append(kwargs)
        return 'QUEUE'


def _raw(said, *, pending=False, asked=None):
    # Pending means our yes/no question was put, so it is what the caller
    # answers, unless a test says what the model asked instead.
    asked = asked or (caller_speech.CONFIRM_QUESTION if pending else OFFER)
    return {
        'call_log': [
            {'role': 'assistant', 'content': asked},
            {'role': 'user', 'content': said},
        ],
        'global_data': {'human_confirm_pending': pending, 'call_db_id': 7},
    }


def _run(said, *, pending=False):
    fake = _FakeTriage()
    result = main_agent.CallCenterTriageAgent.transfer_to_human(
        fake, {'department': 'sales', 'reason': 'pricing'}, _raw(said, pending=pending),
    )
    return fake, result


def _global_updates(result):
    merged = {}
    for action in result.action:
        merged.update(action.get('set_global_data') or {})
    # Where the caller's words stood when a question was put: bookkeeping
    # for reading silence after it (test_caller_silence), not a decision.
    merged.pop('human_confirm_spoken', None)
    # The reason given with the call, kept for the next one
    # (test_the_reason_given_with_a_question_is_kept): not a decision either.
    if merged.get('reason') in ('pricing', 'crackling'):  # what these tests' calls pass
        del merged['reason']
    return merged


def test_a_plain_request_for_a_person_queues_them():
    fake, result = _run('Can I talk to a person please')
    assert result == 'QUEUE'
    assert fake.ai_calls == []
    assert fake.queue_calls[0]['evidence'] == 'CONFIRMED'


def test_a_fragment_naming_no_option_gets_a_person_not_another_question():
    """An answer to the choice that names neither option ("I would prefer",
    cut off) is not asked about again: a person is the default for a caller
    we could not read."""
    fake, result = _run('I would prefer')
    assert result == 'QUEUE' and fake.ai_calls == []
    assert fake.queue_calls[0]['evidence'] == 'UNCLEAR_DEFAULT'


@pytest.mark.parametrize('said', [
    "actually, if the automated one can answer now I'd rather not wait for a person",
    'I do not want a human, use the AI',
    "A human isn't what I want",
    # A "no" to the person, then the machine named.
    'No. I would prefer to stay with the automated system.',
    "I don't want to talk to a robot",
])
def test_a_correction_is_answered_with_a_question_not_a_queue(said):
    fake, result = _run(said)
    assert fake.ai_calls == [] and fake.queue_calls == [], 'must not route yet'
    assert isinstance(result, main_agent.FunctionResult)
    spoken = caller_speech.question_put(result).lower()
    assert 'wait for a person' in spoken and 'automated assistant' in spoken
    assert _global_updates(result) == {'human_confirm_pending': True, 'human_confirm_attempts': 1}


@pytest.mark.parametrize('said', [
    'no, the assistant',
    "No thanks, I don't want to wait",
    'the automated one is fine',
    'the second one please',            # the assistant is second in our question
    'no',
    # A negator right before the named option rejects it.
    'not a person',
    "the assistant, not a person",
    'No thanks, the automated one',
])
def test_declining_the_confirmation_routes_to_the_assistant(said):
    fake, result = _run(said, pending=True)
    assert result == 'AI'
    assert fake.ai_calls == ['CONFIRM_DECLINED']
    assert fake.queue_calls == []


@pytest.mark.parametrize('said', [
    'yes',
    'yes please, a person',
    'I want to wait for a person',
    'sure',
    # These carry a negator but are not declines: a named option wins over
    # polarity.
    'No, I want a human',
    'the first one',
    "a person, that's right",
    'no problem, a person',                  # "no problem," is an answer word, not a rejection
])
def test_accepting_the_confirmation_queues_them(said):
    fake, result = _run(said, pending=True)
    assert result == 'QUEUE'
    assert fake.ai_calls == []
    assert fake.queue_calls[0]['evidence'] == 'CONFIRMED_BY_ANSWER'


@pytest.mark.parametrize('said, goes_to', [
    # Nothing to read: a person, the default, and no second question.
    ('hmm', 'QUEUE'),
    # Unreadable too, but each speaks for the assistant or against a person:
    # not someone to put in a queue by default.
    ('a person or the assistant, whichever', 'AI'),
    ("I don't mind the assistant", 'AI'),
    ('I do not want a human', 'AI'),
])
def test_an_unreadable_answer_to_our_question_is_not_asked_again(said, goes_to):
    fake, result = _run(said, pending=True)
    assert result == goes_to
    if goes_to == 'QUEUE':
        assert fake.queue_calls[0]['evidence'] == 'UNCLEAR_DEFAULT' and fake.ai_calls == []
    else:
        assert fake.ai_calls == ['CONFIRM_UNRESOLVED'] and fake.queue_calls == []


@pytest.mark.parametrize('said, expected', [
    ('a person please', 'HUMAN'),
    ('the assistant', 'AI'),
    ('No, I want a human', 'HUMAN'),              # leading "no", option 4 words later
    ('a person, not the AI', 'HUMAN'),            # the AI is the rejected one
    ('not a person', 'AI'),
    ('I do not want a human', 'UNRESOLVED'),      # nearby, not attached: ask
    ("I don't mind the assistant", 'UNRESOLVED'), # not a request for a person
    ('no problem, a person', 'HUMAN'),            # "no problem" rejects nothing
    ('Sure. No problem.', 'HUMAN'),               # not a "no"
    ('No problem', 'HUMAN'),
    ('no thanks', 'AI'),
    ('not the assistant, a person', 'HUMAN'),
    ('a person or the assistant, whichever', 'UNRESOLVED'),
    ('the second one please', 'AI'),
    ('the first', 'HUMAN'),
    ('no', 'AI'),
    ('yes', 'HUMAN'),
    ('', 'UNRESOLVED'),
    ('Prefiero la IA', 'AI'),
    ('una persona por favor', 'HUMAN'),
    ('no quiero una persona', 'UNRESOLVED'),
    ('no una persona', 'AI'),                     # negator + article + option = attached
    # Rejecting one while half-rejecting the other is not a choice.
    ("not the assistant, but I don't want a person either", 'UNRESOLVED'),
    ("not a person, but I don't really want the assistant", 'UNRESOLVED'),
])
def test_read_confirmation_answer(said, expected):
    assert main_agent._read_confirmation_answer(said) == expected


# The model can read our question and then ask its own with yes meaning the
# opposite, so a bare "Yes" after it answers neither.
CALL_359_ASKED = (
    "Just to be sure I have this right, do you want to wait for a person? "
    "Say yes for a person or no for our automated assistant right now. "
    "Just to confirm, do you want the automated assistant right now?"
)


@pytest.mark.parametrize('said, asked, expected', [
    ('Yes. I would...', CALL_359_ASKED, 'UNRESOLVED'),
    ('yes', 'So you would like our automated assistant?', 'UNRESOLVED'),
    ('no', 'So you would like our automated assistant?', 'UNRESOLVED'),
    ('the assistant', 'So you would like our automated assistant?', 'AI'),  # named: decides
    ('yes', 'Is that a person or the assistant?', 'UNRESOLVED'),   # yes picks neither half
    ('yes', 'Which product is this about?', 'UNRESOLVED'),
    ('the first one', 'The assistant now, or a person?', 'AI'),    # in the order said
    ('the second one', 'The assistant now, or a person?', 'HUMAN'),
    ('the first one', 'Do you want to wait for a person?', 'UNRESOLVED'),  # one option said
    # The order is the list offered, not an earlier mention.
    ('the first one', 'Our automated assistant can help immediately. '
                      'Would you prefer a person or the assistant?', 'HUMAN'),
    ('the first one', CALL_359_ASKED, 'UNRESOLVED'),   # it ended on one option
    ('yes', caller_speech.CONFIRM_QUESTION, 'HUMAN'),
    ('no', caller_speech.CONFIRM_QUESTION, 'AI'),
    ('the second one please', caller_speech.CONFIRM_QUESTION, 'AI'),
    ('sí', caller_speech._CONFIRM_QUESTIONS['es'], 'HUMAN'),
    ('non', caller_speech._CONFIRM_QUESTIONS['fr'], 'AI'),
    ("Okay, I'll wait", 'Do you want our automated assistant right now?', 'HUMAN'),
])
def test_a_bare_answer_is_read_against_the_question_actually_asked(said, asked, expected):
    assert main_agent._read_confirmation_answer(said, asked) == expected


def test_the_question_answered_is_what_we_said_before_the_callers_newest_turn():
    log = [
        {'role': 'user', 'content': 'The product is broken.'},
        {'role': 'assistant', 'content': 'Do you want to wait for a person?'},
        {'role': 'assistant', 'content': 'Or the assistant right now?'},
        {'role': 'user', 'content': 'Yes.'},
        {'role': 'user', 'content': 'I would...'},          # one answer, split in two
        {'role': 'assistant', 'content': 'One moment.'},    # said after it
        {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 't1'}]},
    ]
    assert (main_agent._said_before_answer({'call_log': log})
            == 'Do you want to wait for a person? Or the assistant right now?')
    assert main_agent._said_before_answer({'call_log': [{'role': 'user', 'content': 'hi'}]}) is None
    assert main_agent._said_before_answer({}) is None


def test_a_yes_to_the_models_own_question_is_asked_again_not_queued():
    """The model's own question, end to end: asked once more in two words,
    then the caller's word decides."""
    fake = _FakeTriage()
    raw = _raw('Yes. I would...', pending=True, asked=CALL_359_ASKED)
    raw['global_data']['human_confirm_attempts'] = 1
    result = main_agent.CallCenterTriageAgent.transfer_to_ai_specialist(
        fake, {'department': 'support', 'reason': 'product not working'}, raw)
    assert fake.queue_calls == [] and fake.ai_calls == []
    assert isinstance(result, main_agent.FunctionResult)
    assert 'the word assistant' in caller_speech.question_put(result).lower()
    assert _global_updates(result) == {'human_confirm_pending': True, 'human_confirm_attempts': 2,
                                       'assistant_reask': True,
                                       # given with this call, kept for the next
                                       'reason': 'product not working'}

    fake = _FakeTriage()
    raw = _raw('The assistant.', pending=True, asked=caller_speech.CONFIRM_REASK)
    raw['global_data']['human_confirm_attempts'] = 2
    result = main_agent.CallCenterTriageAgent.transfer_to_ai_specialist(
        fake, {'department': 'support', 'reason': 'product not working'}, raw)
    assert result == 'AI'
    assert fake.ai_calls == ['CONFIRM_DECLINED']


def test_the_queue_helper_reports_its_destination(monkeypatch):
    """_transfer_to_human_queue tells the backend where the caller went."""
    posted = []

    class _Thread:
        def __init__(self, target=None, daemon=None):
            self._target = target

        def start(self):
            self._target()

    class _Requests:
        @staticmethod
        def post(url, json=None, auth=None, timeout=None):
            posted.append((url, json))

    monkeypatch.setattr(main_agent.threading, 'Thread', _Thread)
    monkeypatch.setitem(sys.modules, 'requests', _Requests)
    monkeypatch.setattr(backend_link, '_signed_webhook_url', lambda u: u)

    class _Agent(main_agent.CallCenterAgent):
        def __init__(self):  # skip AgentBase construction
            self._queue_ai_map = {'sales': '/sales-ai', 'support': '/support-ai'}

    raw = _raw('a person please')
    raw['global_data']['agent_base_url'] = 'http://agents.test'
    result = _Agent()._transfer_to_human_queue(
        department='sales', spoken_response='One moment.',
        context_data={'source_agent': 'call_center_triage'}, raw_data=raw,
        tool_name='transfer_to_human', evidence='CONFIRMED',
    )

    assert isinstance(result, main_agent.FunctionResult)
    assert len(posted) == 1
    url, body = posted[0]
    assert url.endswith('/api/internal/transfer-decision')
    assert body['call_db_id'] == 7
    assert body['tool'] == 'transfer_to_human'
    assert body['target'] == 'human_queue'
    assert body['department'] == 'sales'
    assert body['evidence'] == 'CONFIRMED'
    assert body['fell_through'] is False
    assert body['caller_turn'] == 'a person please'
    assert body['seq'] == 1, 'first decision on the call'
    updates = {}
    for action in result.action:
        updates.update(action.get('set_global_data') or {})
    assert updates['transfer_seq'] == 1, 'the counter must travel with the call'


def test_decision_sequence_continues_across_sessions(monkeypatch):
    """A specialist escalating after triage's transfer is decision 2, whatever
    order the two POSTs reach the backend in."""
    posted = []

    class _Thread:
        def __init__(self, target=None, daemon=None):
            self._target = target

        def start(self):
            self._target()

    class _Requests:
        @staticmethod
        def post(url, json=None, auth=None, timeout=None):
            posted.append(json)

    monkeypatch.setattr(main_agent.threading, 'Thread', _Thread)
    monkeypatch.setitem(sys.modules, 'requests', _Requests)

    class _Agent(main_agent.CallCenterAgent):
        def __init__(self):
            pass

    raw = {'global_data': {'call_db_id': 7, 'transfer_seq': 1}}
    seq = _Agent()._record_transfer_decision(
        raw, tool='escalate_to_human', target='human_queue', department='sales')
    assert seq == 2 and posted[0]['seq'] == 2


def test_no_call_id_means_nothing_is_posted(monkeypatch):
    started = []
    monkeypatch.setattr(main_agent.threading, 'Thread',
                        lambda **kw: started.append(kw) or type('T', (), {'start': lambda self: None})())

    class _Agent(main_agent.CallCenterAgent):
        def __init__(self):
            pass

    _Agent()._record_transfer_decision(
        {'global_data': {}}, tool='t', target='human_queue', department='sales',
    )
    assert started == []


def test_the_question_cannot_be_talked_over_and_says_no_transfer_was_made():
    """A caller who says "thank you" to the "one moment" before the question
    cut it off after a few words. All the model then had was a call to a
    tool named "transfer", and one time in three it told the caller they
    were being connected, turn after turn, without calling it again. So the
    result says outright that nobody was connected and the tool is to be
    called again, apart from the words to speak, and the question plays
    whole."""
    result = caller_speech._ask_the_caller({'call_log': []}, OFFER, 1)
    assert result.response['tool_result'] == caller_speech.NOT_CONNECTED_YET
    assert 'no transfer has been made' in result.response['tool_result']
    assert 'call transfer_to_human' in result.response['tool_result']
    assert OFFER in result.response['tool_prompt']
    assert caller_speech.question_put(result) == OFFER
    assert {'no_barge_next_response': True} in result.action


@pytest.mark.parametrize('said', ['Thank you.', 'Thanks!', 'Muchas gracias.', 'Merci'])
def test_thanks_for_the_one_moment_is_not_an_answer(said):
    """The thanks was for the "one moment"; held back while the question
    played, it arrives after it. The same question is put once more."""
    fake = _FakeTriage()
    raw = _raw(said)
    raw['global_data'].update({'human_confirm_pending': True, 'human_confirm_attempts': 1})
    result = main_agent.CallCenterTriageAgent.transfer_to_human(
        fake, {'department': 'sales', 'reason': 'pricing'}, raw)
    assert fake.queue_calls == [] and fake.ai_calls == []
    assert 'automated assistant' in caller_speech.question_put(result) and caller_speech.question_put(result).count('?') >= 1
    assert _global_updates(result)['human_confirm_attempts'] == 2


def test_thanks_a_second_time_gets_a_person():
    fake = _FakeTriage()
    raw = _raw('Thank you.')
    raw['global_data'].update({'human_confirm_pending': True, 'human_confirm_attempts': 2})
    result = main_agent.CallCenterTriageAgent.transfer_to_human(
        fake, {'department': 'sales', 'reason': 'pricing'}, raw)
    assert result == 'QUEUE'
    assert fake.queue_calls[0]['evidence'] == 'UNCLEAR_DEFAULT'


def test_okay_thanks_to_the_yes_or_no_question_is_not_a_yes():
    """"Okay" reads as agreement, and to "say yes for a person" that would
    queue a caller who was only acknowledging the "one moment"."""
    fake = _FakeTriage()
    raw = _raw('Okay, thanks.', pending=True)
    raw['global_data']['human_confirm_attempts'] = 1
    result = main_agent.CallCenterTriageAgent.transfer_to_human(
        fake, {'department': 'sales', 'reason': 'pricing'}, raw)
    assert fake.queue_calls == [] and fake.ai_calls == []
    assert _global_updates(result)['human_confirm_attempts'] == 2


def test_thanks_to_a_question_about_the_assistant_alone_keeps_its_own_reask():
    """The model may ask only "do you want the automated assistant right
    now?". Thanks to that is re-asked in two words with the assistant as the
    fallback (_unclear_answer), not replaced by the full offer."""
    fake = _FakeTriage()
    raw = _raw('Thank you.', pending=True,
               asked='Do you want the automated assistant right now?')
    raw['global_data']['human_confirm_attempts'] = 1
    result = main_agent.CallCenterTriageAgent.transfer_to_human(
        fake, {'department': 'sales', 'reason': 'pricing'}, raw)
    assert fake.queue_calls == []
    assert _global_updates(result).get('assistant_reask') is True


def _updates(result):
    merged = {}
    for action in result.action:
        merged.update(action.get('set_global_data') or {})
    return merged


def test_the_reason_given_with_a_question_is_kept():
    """The model gives the reason with the call that ends in our question and
    may leave it out of the next one; the caller was then asked "What do you
    need help with today?" having said it at the start."""
    fake = _FakeTriage()
    result = main_agent.CallCenterTriageAgent.transfer_to_human(
        fake, {'department': 'sales', 'reason': 'an order that never arrived'},
        {'call_log': [{'role': 'user', 'content': 'My order never arrived'}],
         'global_data': {'call_db_id': 7}})
    assert fake.queue_calls == []
    assert _updates(result)['reason'] == 'an order that never arrived'


def test_wanting_a_person_is_not_kept_as_a_reason():
    fake = _FakeTriage()
    result = main_agent.CallCenterTriageAgent.transfer_to_human(
        fake, {'department': 'sales', 'reason': 'wants to speak to someone'},
        {'call_log': [{'role': 'user', 'content': 'My order never arrived'}],
         'global_data': {'call_db_id': 7}})
    assert 'reason' not in _updates(result)


def test_the_kept_reason_reaches_whoever_picks_up():
    """The follow-up call answers our question and gives no reason: the one
    kept from the first call goes with the caller."""
    fake = _FakeTriage()
    raw = _raw('A person, please.')
    raw['global_data']['reason'] = 'an order that never arrived'
    main_agent.CallCenterTriageAgent.transfer_to_human(
        fake, {'department': 'sales', 'reason': ''}, raw)
    assert fake.queue_calls[0]['context_data']['reason'] == 'an order that never arrived'


def test_a_reason_given_only_in_english_is_kept():
    fake = _FakeTriage()
    result = main_agent.CallCenterTriageAgent.transfer_to_human(
        fake, {'department': 'sales', 'reason_english': 'an order that never arrived'},
        {'call_log': [{'role': 'user', 'content': 'Mi pedido no ha llegado'}],
         'global_data': {'call_db_id': 7}})
    assert _updates(result)['reason'] == 'an order that never arrived'

