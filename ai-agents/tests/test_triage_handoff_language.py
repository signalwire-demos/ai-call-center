"""A caller who asks for a person gets one, in their language.

- An earlier request for a person that the model quotes still counts while
  our own yes/no question is pending, so an unreadable answer to it ("A real
  a") doesn't send the caller to the assistant.
- "Está bien, espero" ("OK, I'll wait") answers "do you want to wait for a
  person?" with yes.
- A specialist serving another team (billing's AI is the support specialist)
  escalates to that team, not its own.
- The specialist the caller reaches greets them and carries on in the
  call's language, and the offer is read in the language it was asked in.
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

from test_transfer_routing import OFFER, _call, _log  # noqa: E402


def _queued(fake):
    return len(fake.queue_calls) == 1 and fake.ai_calls == []


# ------------------------------------------------- reading our question's answer

@pytest.mark.parametrize('answer', [
    'Está bien, espero.', "OK, I'll wait.", 'I can wait.', 'Claro.', 'Vale, sí.', "D'accord.",
    "J'attends.", 'De acuerdo.',
])
def test_agreement_and_waiting_answer_yes(answer):
    assert main_agent._read_confirmation_answer(answer) == 'HUMAN'


@pytest.mark.parametrize('answer', [
    'Wait, can I ask something first', 'Wait, what?', 'Is it a long wait?',
    "This is the first time I've called about it",
])
def test_an_interjection_a_question_back_or_a_passing_ordinal_is_no_answer(answer):
    assert main_agent._read_confirmation_answer(answer) == 'UNRESOLVED'


@pytest.mark.parametrize('answer', ["No, I don't want to wait.", 'No está bien.', "I can't wait."])
def test_declining_to_wait_is_still_a_no(answer):
    assert main_agent._read_confirmation_answer(answer) == 'AI'


def test_espero_to_our_question_queues_the_caller():
    raw = _log(('ai', OFFER), ('caller', 'Está bien, espero.'), pending=1)
    fake, _ = _call('transfer_to_ai_specialist', raw)
    assert _queued(fake)


# ------------------------------------- an earlier request outlasts an unreadable answer

CALL_235 = (
    ('caller', 'A real person, please.'),
    ('ai', "Can I have your name?"),
    ('caller', 'my name is Lee Park.'),
    ('caller', 'I need help with a billing problem, and I want to talk to a real person.'),
    ('caller', 'A real'),
    ('caller', 'a real person, please.'),
    ('ai', OFFER),
    ('caller', 'A real...'),
)


def test_an_unreadable_answer_does_not_unsay_an_earlier_request():
    raw = _log(*CALL_235, ('caller', 'A real a'), pending=2)
    fake, _ = _call('transfer_to_human', raw, caller_words='a real person, please.')
    assert _queued(fake)
    assert fake.queue_calls[0]['evidence'] == 'EARLIER_REQUEST'


def test_a_choice_answered_with_nothing_is_not_asked_again_after_a_request():
    """A caller who has already said is not asked again."""
    fake, _ = _call('transfer_to_human', _log(*CALL_235), caller_words='a real person, please.')
    assert _queued(fake)


def test_a_request_taken_back_since_does_not_count():
    raw = _log(('caller', 'A real person, please.'),
               ('caller', 'Actually the assistant is fine.'),
               ('ai', OFFER), ('caller', 'A real a'), pending=2)
    fake, _ = _call('transfer_to_human', raw, caller_words='A real person, please.')
    assert fake.queue_calls == []


def test_without_a_quote_an_unreadable_answer_gets_a_person():
    raw = _log(('ai', OFFER), ('caller', 'hmm'), pending=2)
    fake, _ = _call('transfer_to_human', raw)
    assert fake.queue_calls[0]['evidence'] == 'UNCLEAR_DEFAULT' and fake.ai_calls == []


# ------------------------------------------ the choice, asked in another language

OFFER_ES = ("¿Te gustaría hablar con alguien de nuestro equipo de ventas, lo que podría "
            "significar una espera corta, o prefieres que nuestro asistente automático "
            "comience a ayudarte ahora mismo?")
OFFER_FR = ("Souhaitez-vous parler à un membre de notre équipe commerciale, avec une courte "
            "attente, ou préférez-vous que notre assistant automatique vous aide tout de suite ?")


def test_a_spanish_answer_to_the_spanish_offer_is_read():
    """An offer asked in Spanish counts as asked, so the router reads the
    answer instead of putting its own question."""
    raw = _log(('caller', 'Me interesan sus auriculares.'), ('ai', OFFER_ES),
               ('caller', 'El asistencia automático, por favor.'))
    fake, _ = _call('transfer_to_ai_specialist', raw)
    assert fake.ai_calls == ['NAMED_ASSISTANT'] and fake.queue_calls == []


@pytest.mark.parametrize('offer,answer', [
    (OFFER_ES, 'Una persona, por favor.'),
    (OFFER_FR, "Une personne, s'il vous plaît."),
])
def test_asking_for_a_person_in_answer_to_a_translated_offer_queues(offer, answer):
    raw = _log(('caller', 'I need help.'), ('ai', offer), ('caller', answer))
    fake, _ = _call('transfer_to_human', raw)
    assert _queued(fake)


@pytest.mark.parametrize('text,is_offer', [
    (OFFER_ES, True),
    (OFFER_FR, True),
    ("Would you like to speak with someone on our sales team, or our automated assistant?", True),
    # Naming both is not enough without a question.
    ("Soy el asistente automático; una persona te llamará mañana.", False),
    ("¿En qué puedo ayudarte hoy?", False),
])
def test_what_counts_as_putting_the_choice(text, is_offer):
    assert caller_speech._puts_the_choice(text) is is_offer


# -------------------------------------------------- the specialist's escalation

class _FakeSpecialist:
    _escalation_department = main_agent.CallCenterAgent._escalation_department
    _hand_to_person = main_agent.CallCenterAgent._hand_to_person

    def __init__(self, queues):
        self.queues = queues
        self.queue_calls = []

    def _live_queue_map(self, raw_data):
        return {slug: '/support-ai' for slug in self.queues}

    def _transfer_to_human_queue(self, **kwargs):
        self.queue_calls.append(kwargs)
        return 'QUEUE'


def _escalate(agent_class, global_data, queues=('sales', 'support', 'billing')):
    fake = _FakeSpecialist(queues)
    agent_class.escalate_to_human(fake, {'reason': 'wants a person', 'work_summary': 'tried'},
                                  {'global_data': global_data})
    return fake.queue_calls[0]


def test_a_specialist_serving_another_team_escalates_to_that_team():
    sent = _escalate(main_agent.SupportAISpecialist, {'routed_department': 'billing', 'department': 'billing'})
    assert sent['department'] == 'billing'
    assert 'billing team' in sent['spoken_response']


def test_a_specialist_on_its_own_team_escalates_as_before():
    sent = _escalate(main_agent.SalesAISpecialist, {'routed_department': 'sales'})
    assert sent['department'] == 'sales'
    assert sent['spoken_response'].startswith("I'll connect you with a sales representative")


def test_a_routed_team_that_is_not_a_live_queue_falls_back_to_the_specialists_own():
    sent = _escalate(main_agent.SupportAISpecialist, {'routed_department': 'ventas'})
    assert sent['department'] == 'support'


# ------------------------------------------------- the specialist's language

class _FakeAgent:
    def __init__(self, triage=False):
        self._is_triage = triage
        self._languages = [
            {'name': 'English', 'code': 'en-US', 'voice': 'rime.spore'},
            {'name': 'Spanish', 'code': 'es-ES', 'voice': 'openai.alloy'},
            {'name': 'French', 'code': 'fr-FR', 'voice': 'openai.alloy'},
        ]
        self.sections = {}

    def prompt_add_section(self, title, body=None, **_kwargs):
        self.sections[title] = body


def test_a_specialist_carries_on_in_the_language_of_the_call():
    agent = _FakeAgent()

    assert main_agent._carry_call_language(agent, 'es-ES') == 'Spanish'

    assert agent._languages[0]['code'] == 'es-ES'
    assert 'Speak Spanish from your first word' in agent.sections["Caller's Language"]


@pytest.mark.parametrize('code', ['en-US', None, ''])
def test_english_or_no_language_yet_changes_nothing(code):
    agent = _FakeAgent()
    assert main_agent._carry_call_language(agent, code) is None
    assert agent._languages[0]['code'] == 'en-US' and agent.sections == {}


def test_triage_decides_the_language_itself():
    agent = _FakeAgent(triage=True)
    assert main_agent._carry_call_language(agent, 'es-ES') is None
    assert agent._languages[0]['code'] == 'en-US'


# Where the call's language is read from. The specialist's render carries
# triage's global_data (in vars.ai_agents_global_data); the
# call-context copy is cached for 30 s and can predate set_caller_language.

def test_the_language_carried_with_the_call_beats_a_stale_call_context():
    body = {'vars': {'ai_agents_global_data': {'caller_language': 'es-ES'}}}
    assert main_agent._language_on_the_call(body, {'caller_language': None}) == 'es-ES'


def test_a_swaig_request_carries_it_in_global_data():
    assert main_agent._language_on_the_call({'global_data': {'caller_language': 'fr-FR'}}, None) == 'fr-FR'


@pytest.mark.parametrize('body,ctx,expected', [
    ({}, {'caller_language': 'es-ES'}, 'es-ES'),
    ({'vars': 'not a dict'}, None, None),
    (None, None, None),
    ({'vars': {'ai_agents_global_data': {}}}, {}, None),
])
def test_without_a_carried_copy_call_context_decides(body, ctx, expected):
    assert main_agent._language_on_the_call(body, ctx) == expected


def test_english_on_this_call_outranks_a_language_from_past_calls():
    """A returning caller documented as Spanish who speaks English on this
    call must not be switched to Spanish by the specialist."""
    agent = _FakeAgent()
    assert main_agent._settle_call_language(agent, 'en-US') is False
    assert agent._languages[0]['code'] == 'en-US'


@pytest.mark.parametrize('triage,code,may_open', [
    (False, None, True),      # nothing on the call yet: history may choose
    (False, 'es-ES', False),  # the call's own language already chose
    (True, 'es-ES', True),    # triage opens from history
])
def test_when_the_documented_language_may_choose_the_opening(triage, code, may_open):
    assert main_agent._settle_call_language(_FakeAgent(triage=triage), code) is may_open


@pytest.mark.parametrize('agent_class', ['SalesAISpecialist', 'SupportAISpecialist', 'GenericAISpecialist'])
def test_the_specialists_speak_spanish_and_french(agent_class):
    agent = getattr(main_agent, agent_class)()
    codes = [lang.get('code') for lang in agent._languages]
    assert 'es-ES' in codes and 'fr-FR' in codes


# ------------------------------------------------------------- fillers
# A filler is said word for word, not voiced by the model: an English-only
# one reaches a Spanish caller in English.

LANGS = {'en-US', 'es-ES', 'fr-FR'}


@pytest.mark.parametrize('agent_class', [
    'CallCenterTriageAgent', 'SalesAISpecialist', 'SupportAISpecialist', 'GenericAISpecialist',
])
def test_every_tool_filler_is_said_in_each_language_the_agent_speaks(agent_class):
    agent = getattr(main_agent, agent_class)()
    with_fillers = {name: fn.fillers for name, fn in agent._tool_registry._swaig_functions.items()
                    if getattr(fn, 'fillers', None)}
    assert with_fillers
    for name, fillers in with_fillers.items():
        assert isinstance(fillers, dict) and set(fillers) == LANGS, name


def test_triage_step_and_context_fillers_are_said_in_each_language():
    agent = main_agent.CallCenterTriageAgent()
    for function in ('next_step', 'change_context'):
        assert set(agent._internal_fillers[function]) == LANGS


def test_a_specialist_filler_does_not_name_a_team_it_may_not_be_sending_to():
    for agent_class in (main_agent.SalesAISpecialist, main_agent.SupportAISpecialist):
        fillers = agent_class()._tool_registry._swaig_functions['escalate_to_human'].fillers
        said = ' '.join(phrase for phrases in fillers.values() for phrase in phrases).lower()
        assert 'sales' not in said and 'support' not in said
