"""Department intake: the questions triage asks before it hands a caller on,
and working out which of them the caller has already answered.
"""
import re

from signalwire.core.function_result import FunctionResult

from caller_speech import (
    _AI_TERMS,
    _DEVICE_TERMS,
    _HUMAN_TERMS,
    _NEGATORS,
    _caller_turns,
    _callers_language,
    _fold,
    _names_only_a_helper,
)


# Department intake, asked through the SDK's native gather_info system rather
# than as hand-rolled prompt questions. gather_info presents one question at a
# time via step-instruction re-injection and writes typed answers into
# global_data, producing no tool_call/tool_result entries in LLM-visible
# history, so it beats asking through tools when intake is more than one
# field.
#
# Two questions per department, deliberately. Pre-queue intake is where call
# centers lose callers, so this asks only what triage does not already know:
# name, language, department and a free-text reason are captured upstream and
# are not asked again.
#
# Keyed by queue slug with a generic fallback, so a deployment that invents its
# own queue still gets sane intake. Making these editable per queue in the
# admin UI needs a backend field to read them from.
#
# 'given' names what route_to_department can already hold for a question: the
# caller's own words for the product ('product') or for what is wrong
# ('problem'), quoted by the model and found in the transcript. A question the
# caller has answered that way is not asked (_intake_entry).
_DEPARTMENT_INTAKE = {
    'sales': [
        {'key': 'interest',
         'question': "What product or service are you interested in?",
         'given': 'product'},
        {'key': 'existing_customer',
         'question': "Are you already a customer with us?",
         'type': 'boolean'},
    ],
    'support': [
        {'key': 'product',
         'question': "Which product or service is this about?",
         'given': 'product'},
        {'key': 'issue_summary',
         'question': "In one sentence, what is happening?",
         'given': 'problem'},
    ],
    'billing': [
        # confirm=True makes the model read the answer back and get explicit
        # agreement before submitting. Worth the extra turn on an identifier:
        # long digit strings are exactly what ASR gets wrong, and a wrong
        # account number sends the agent to the wrong record.
        {'key': 'account_ref',
         'question': "What is the order, account or invoice number, if you have it to hand?",
         'confirm': True},
        {'key': 'billing_issue',
         'question': "In one sentence, what is the billing question?",
         'given': 'problem'},
    ],
}

_DEFAULT_INTAKE = [
    {'key': 'details', 'question': "Briefly, what do you need help with?",
     'given': 'problem'},
]

# Unlocked on every intake question, and the most important line here.
# gather mode deactivates all of the step's other functions (change_context
# and next_step included), so a caller who says "just get me a person"
# mid-intake cannot be given one unless the transfer tools are named per
# question. The runtime enforces this, so no prompt wording gets around it.
# transfer_to_ai_specialist is deliberately not here: unlocked on every
# intake question, it gives the model a way out of intake that bypasses
# offer_transfer, and the model takes it, sending an engaged caller straight
# to the specialist without offering the choice. The only skip from intake
# is skip_intake, which lands on offer_transfer so the caller is always
# asked. transfer_to_human stays, because a caller who explicitly asks for a
# person should get one at once. So does schedule_callback: a caller who has to
# go now can't finish the questions first.
_INTAKE_ESCAPES = ["transfer_to_human", "skip_intake", "schedule_callback"]

# Appended to every intake question. Intake is a convenience for whoever picks
# up, never a precondition for being helped, but the model does not infer
# that: a caller who can't find their account number can be told "I won't be
# able to assist with your charge issue", pointed at customer service, and
# given an invented phone number.
#
# It goes here, in the per-question prompt, and not in the gather preamble:
# the model ignores a submit-'not provided' rule in the preamble and acts on
# the instruction injected alongside each question.
_INTAKE_OPTIONAL_NOTE = (
    "This answer is OPTIONAL and you may ask for it at most TWICE. If you do "
    "not have a usable answer after the second ask, do ONE of these two things "
    "immediately - never ask a third time:\n"
    "  (a) call skip_intake, which drops the rest of the questions and takes\n"
    "      the caller straight to choosing who they speak to, or\n"
    "  (a2) submit 'not provided' as the answer and move on, or\n"
    "  (b) if the caller has not given a usable answer to anything on this "
    "call, call skip_intake as well - it drops the remaining questions and "
    "takes them to the choice of who to speak to.\n"
    "Both exits are available to you at every question. Never tell the caller "
    "you cannot help without this, and never send them anywhere else - you are "
    "already the place that helps them. A caller answering only 'yeah' and "
    "'what?' must not be asked for an account number over and over.\n"
    "If the caller asks for a person, do not ask this again: call "
    "transfer_to_human at once, with caller_words - what they said, exactly. "
    "It decides what happens next. A caller who says 'a real person, "
    "please' must never be asked the same question again."
)

# What triage needs before it hands a caller on: which team, who they are if
# they will say, and why they are calling. That is all of it, and each is
# asked for at most once. A fixed list of questions, entered before the
# caller has finished speaking, cannot notice that it has been answered: a
# caller who has just said "an order was marked delivered, but I never got
# it" would be asked "In one sentence, what is happening with your order?".
# So the reason is not a list question: the model says what the caller needs
# when it routes or transfers them, and only when it cannot is the caller
# asked (_reason_first), once.
_REASON_QUESTIONS = {
    'en': "What do you need help with today?",
    'es': "¿Con qué necesita ayuda hoy?",
    'fr': "Avec quoi avez-vous besoin d'aide aujourd'hui ?",
}

# Words that say a caller wants to be helped or put through, and nothing
# about what with.
_NEED_FILLER = frozenset({
    'help', 'need', 'needs', 'want', 'wants', 'like', 'please', 'call', 'calling',
    'caller', 'question', 'questions', 'issue', 'problem', 'team', 'department',
    'speak', 'talk', 'connect', 'connected', 'transfer', 'transferred', 'put',
    'through', 'get', 'reach', 'wait', 'would', 'can', 'could', 'have', 'has',
    'about', 'something', 'someone', 'somebody', 'not', 'stated', 'yet', 'unknown',
    'real', 'actual', 'live', 'general', 'inquiry', 'enquiry', 'assistance',
    'ayuda', 'necesita', 'necesito', 'quiere', 'quiero', 'hablar', 'con', 'equipo',
    'aide', 'besoin', 'veux', 'veut', 'parler', 'avec', 'equipe', 'service',
})


def _states_a_need(text, queues=()) -> bool:
    """Whether ``text`` says what a call is about, beyond who the caller
    wants and which team: "an order that never arrived" does, "wants to be
    connected to support" and "a billing question" do not."""
    names = set()
    for q in queues or ():
        names.update(_fold(q.get('slug') or '').split())
        names.update(_fold(q.get('display_name') or '').split())
    # Who they want to help them is not a reason; a machine they are calling
    # about is ("help with a computer").
    helpers = _HUMAN_TERMS | (_AI_TERMS - _DEVICE_TERMS)
    left = [w for w in _fold(text or '').split()
            if w not in _QUOTE_GLUE and w not in _NEED_FILLER and w not in names
            and w not in helpers]
    return bool(left)


def _reason_known(args, global_data, queues=()) -> str:
    """Why the caller is calling, as the model has it now or had it before.
    The model's reading is taken: working out what someone meant is its
    job, and holding it to the caller's exact words gets a caller who has
    said it asked again."""
    # The summary first: the quote is often a fragment ("never got it").
    for candidate in ((args or {}).get('reason'), (args or {}).get('reason_english'),
                      (args or {}).get('problem'), (global_data or {}).get('reason')):
        text = ' '.join(str(candidate or '').split())
        if text and _states_a_need(text, queues):
            return text[:300]
    return ''


def _reason_first(args, raw_data, tool, queues=()):
    """The question to ask before ``tool`` goes ahead, or None.

    A caller is handed on with why they are calling, for whoever picks up.
    If the model has it (_reason_known), nothing is asked. If it has been
    asked for already on this call, nothing is asked: a caller who would not
    say, or only wants to be put through, goes through. Else the caller is
    asked, once.
    """
    global_data = (raw_data or {}).get('global_data', {}) or {}
    if _reason_known(args, global_data, queues):
        return None
    if global_data.get('reason_asked') or global_data.get('need_asked'):
        return None
    question = _REASON_QUESTIONS[_callers_language(global_data)]
    print(f"{tool}: no reason for the call yet - asking once", flush=True)
    result = FunctionResult(
        "Not done yet: you have not said why they are calling. If the caller "
        f"has ALREADY told you what they need, do not ask - call {tool} again "
        "right now with it as the reason. Otherwise ask them once, in the "
        f"language of the call: \"{question}\" Then call {tool} again with "
        "what they say as the reason. If they will not say, or just want to "
        f"be put through, call {tool} again with an empty reason. Never ask "
        "this a second time."
    )
    result.update_global_data({'reason_asked': True})
    return result


def _reason_key(slug):
    """The intake key the reason is also filed under for whoever picks up,
    or None: sales has none, and its product key is for the product."""
    return next((q['key'] for q in _intake_for(slug) if q.get('given') == 'problem'), None)


# A question the caller has already answered is not put to them, and code
# decides which those are. The gather preamble says to submit an answer the
# caller gave earlier instead of asking, and the model asks anyway: a caller
# who opens with "the wireless headphones I bought last week stopped
# charging" still hears "Which product or service is this about?".
# gather_info cannot skip a question, so a department also carries a shorter
# intake for each set of questions that can be left to ask, and
# route_to_department enters the one that fits.

def _intake_for(slug):
    """The intake questions of the department ``slug``."""
    return _DEPARTMENT_INTAKE.get(slug, _DEFAULT_INTAKE)


def _intake_suffix(questions):
    return '__'.join(q['key'] for q in questions)


_NO_INTAKE_NOTES = 'nothing'


def _intake_notes(slug, global_data) -> str:
    """What the caller answered in the department's intake, as one line for
    the AI specialist's prompt: each question with its answer. A specialist
    handed only the reason for the call asks again for an order number the
    caller already read out in intake."""
    answers = {}
    for key in ('intake_given', 'intake'):
        if isinstance(global_data.get(key), dict):
            answers.update(global_data[key])
    notes = []
    for q in _intake_for(slug):
        answer = answers.get(q['key'])
        if isinstance(answer, bool):
            answer = 'yes' if answer else 'no'
        answer = ' '.join(str(answer if answer is not None else '').split())[:200]
        if answer:
            notes.append(f"{q['question']} {answer}")
    return ' | '.join(notes) or _NO_INTAKE_NOTES


def _intake_entry(intake, given):
    """The step route_to_department enters a department at, given the intake
    answers ``given`` (key -> the caller's words) it already holds: the
    gather of what is left to ask ('intake' for all of it), or
    'offer_transfer' when nothing is."""
    left = [q for q in intake if q['key'] not in given]
    if len(left) == len(intake):
        return 'intake'
    if not left:
        return 'offer_transfer'
    return f"intake_{_intake_suffix(left)}"


def _shorter_intakes(intake):
    """Each question list _intake_entry can leave to ask, short of the whole
    intake and of none: the intake less any combination of the questions a
    caller can have answered already."""
    import itertools
    answerable = [q['key'] for q in intake if q.get('given')]
    shorter = []
    for n in range(1, len(answerable) + 1):
        for answered in itertools.combinations(answerable, n):
            left = [q for q in intake if q['key'] not in answered]
            if left and left not in shorter:
                shorter.append(left)
    return shorter


# Words that carry no content of their own, so a quote may move them about.
_QUOTE_GLUE = frozenset({
    'a', 'an', 'the', 'of', 'to', 'for', 'on', 'in', 'at', 'with', 'and', 'or',
    'my', 'our', 'your', 'i', 'it', 'its', 'is', 'are', 'was', 'be', 'that',
    'this', 'them', 'they', 'me', 'one', 'some',
    'el', 'la', 'los', 'las', 'de', 'del', 'mi', 'mis', 'un', 'una', 'y', 'en',
    'le', 'les', 'des', 'du', 'et', 'mon', 'ma', 'mes', 'une', 'au',
})


def _stem(word: str) -> str:
    """Enough to see "refunded" and "refund", "charges" and "charging" as
    the same word."""
    for ending in ('ing', 'ed', 'es', 's'):
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            return word[:-len(ending)]
    return word


# How a caller says they want something done. The model restates this part
# freely, so it is not held to the transcript: "I would like to return a pair
# of earbuds" comes back quoted as "want to return", and "want" is not in the
# transcript. What they want done is the word that has to be theirs.
_WANTING = frozenset({
    'want', 'wants', 'wanted', 'wanting', 'would', 'like', 'need', 'needs',
    'needed', 'id', 'im', 'looking', 'trying', 'hoping', 'wish',
    'quiero', 'quisiera', 'necesito', 'gustaria',
    'veux', 'voudrais', 'aimerais', 'besoin',
})
# No account of what is wanted: "I need to ask a question" names nothing.
_SAYS_TOO_LITTLE = frozenset({
    'help', 'assistance', 'support', 'question', 'issue', 'problem',
    'something', 'anything', 'talk', 'speak', 'ask', 'know', 'call', 'check',
    'ayuda', 'pregunta', 'problema', 'aide',
})


_WANTED_AFTER = frozenset({'needed', 'wanted', 'required'})


def _wanted(word_stem, said, sentence) -> bool:
    """Whether ``said`` has the caller wanting ``word_stem``, done or given:
    "would like to return", "need a replacement", "a replacement is needed".
    The wanting is in the same sentence, just before it or just after, with
    only small words between ("need help with the charging" does not want
    charging, nor does "...stopped charging. I need...")."""
    for i, word in enumerate(said):
        if _stem(word) != word_stem:
            continue
        # After it, only the passive counts: in "stopped charging, and I'd
        # like them replaced" the wanting that follows is for something else.
        for around, wanting in (
                (range(i - 1, max(-1, i - 5), -1), _WANTING),
                (range(i + 1, min(len(said), i + 4)), _WANTED_AFTER)):
            for k in around:
                if sentence[k] != sentence[i]:
                    break
                if said[k] in wanting:
                    return True
                if said[k] not in _QUOTE_GLUE:
                    break
    return False


def _quoted_by_caller(words, raw_data, min_words=1, request=False) -> str:
    """``words`` if the caller said them, else ''. The model proposes the
    quote, the transcript decides: it counts if one thing the caller said
    holds it word for word, or holds every one of its words in another order
    or form ("refund one of the charges" for "one of the charges
    refunded"). A quote with no negation of its own does not count from a
    sentence that has one: "charging properly" from "it is not, however,
    charging properly" reverses it, and where the negation's reach is
    unclear, asking is the safe side. A "No," that is a clause of its own
    negates nothing that follows ("No, my headphones stopped charging").
    With ``request``, the quote may be a thing the caller wants done: the
    wanting is glue ("want to return" for "would like to return"), and one
    word is enough when the caller said they want it ("return", "refund"), where
    one word of description ("broken") or a topic ("charging") is not. The
    model quotes the same sentence either way from one call to the next.
    Anything not taken is asked."""
    folded = _fold(words or '').split()
    glue = _QUOTE_GLUE | _WANTING if request else _QUOTE_GLUE
    content = {_stem(w) for w in folded if w not in glue}
    if request and len(content) == 1 and not content <= {
            _stem(w) for w in _SAYS_TOO_LITTLE}:
        (wanted,) = content
        if any(_wanted(wanted, said, sentence)
               for said, sentence, _ in map(_sentence_words, _caller_turns(raw_data))):
            min_words = 1
    # A number names something, it doesn't describe it: "invoice 4417" is
    # not what is wrong with the charge.
    described = {w for w in content if any(c.isalpha() for c in w)}
    if len(described) < min_words or not any(len(w) >= 3 for w in folded):
        return ''
    negated = bool(set(folded) & _NEGATORS)
    for said, sentence, negates in (_sentence_words(t) for t in _caller_turns(raw_data)):
        def reverses(held):
            return not negated and any(
                n and s in held for n, s in zip(negates, sentence))

        for start in range(len(said) - len(folded) + 1):
            if (said[start:start + len(folded)] == folded
                    and not reverses(set(sentence[start:start + len(folded)]))):
                return words.strip()
        stems = [_stem(w) for w in said]
        if content <= set(stems) and not reverses(
                {s for stem, s in zip(stems, sentence) if stem in content}):
            return words.strip()
    return ''


_SENTENCE_END = re.compile(r"[.;!?¿¡]")


def _sentence_words(text):
    """``text`` folded into words, with the sentence each word is in and
    whether it negates that sentence: every negator does except a "No," that
    is a clause of its own. Folding drops the punctuation that says so."""
    said, sentence, negates = [], [], []
    for i, part in enumerate(_SENTENCE_END.split(text)):
        for clause in part.split(','):
            words = _fold(clause).split()
            alone = all(w in _NEGATORS for w in words)
            for word in words:
                said.append(word)
                sentence.append(i)
                negates.append(word in _NEGATORS and not alone)
    return said, sentence, negates


def _intake_given(intake, args, raw_data) -> dict:
    """The intake answers route_to_department's ``product`` and ``problem``
    hold for these questions: key -> the caller's words. A request for
    someone to talk to answers nothing."""
    quoted = {
        'product': _quoted_by_caller(args.get('product'), raw_data),
        # "broken" alone says too little about what is wrong.
        'problem': _quoted_by_caller(args.get('problem'), raw_data, min_words=2,
                                     request=True),
    }
    return {q['key']: quoted[q['given']] for q in intake
            if quoted.get(q.get('given')) and not _names_only_a_helper(quoted[q['given']])}

# The triage greeting and route_department steps, where the caller may not
# have said which department yet. transfer_to_human works out the team itself
# (_department_for_exit), so the model never has to ask it.
_ASKED_FOR_A_PERSON = (
    "Being asked for a person outranks everything else here, including "
    "their name and which department. Call transfer_to_human at once, with "
    "caller_words: what they said, exactly. Give a department only if they "
    "named one or described a need that clearly belongs to one; otherwise "
    "leave it empty, and the tool asks them which team itself - once - and "
    "connects them whatever they answer. Do not ask which department "
    "yourself once they have asked for a person. A caller who keeps saying "
    "'a real person, please' must not keep hearing 'billing, sales, or "
    "support?' in reply."
)
