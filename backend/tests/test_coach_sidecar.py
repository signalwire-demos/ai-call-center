"""AI Coach sidecar: attach parameters, attach state, and the events webhook.

Written against SignalWire's ai_sidecar reference and the engine source
(sidecar.c):
- lookup_kb goes out as ``description``/``parameters``, which the sidecar
  reads; under any other names the model sees a tool with no arguments.
- A mode switch stops the running sidecar first, or the new attach fails.
- Tool results, errors and the end-of-call summary reach the agent, and an
  answer pairs with its question by ask id, the sidecar's own ids included.
"""
import json
from types import SimpleNamespace

import pytest

from app.models import Call
from app.services import coach

from test_caller_language import _auth_header, _call, lang_app  # noqa: F401  (fixture)


AGENT = SimpleNamespace(id=7, name='Dana', email='dana@example.com', coach_intensity='standard')
CALL = SimpleNamespace(id=5, signalwire_call_sid='sid-1')


class FakeRedis:
    def __init__(self):
        self.kv = {}
        self.lists = {}

    def get(self, key):
        return self.kv.get(key)

    def set(self, key, value, ex=None, nx=False, **_kwargs):
        if nx and key in self.kv:
            return None
        self.kv[key] = value
        return True

    def getset(self, key, value):
        previous = self.kv.get(key)
        self.kv[key] = value
        return previous

    def delete(self, *keys):
        for key in keys:
            self.kv.pop(key, None)
            self.lists.pop(key, None)

    def scan_iter(self, match='*', **_kwargs):
        import fnmatch
        return [k for k in [*self.kv, *self.lists] if fnmatch.fnmatchcase(k, match)]

    def rpush(self, key, value):
        self.lists.setdefault(key, []).append(value)

    def lpush(self, key, value):
        self.lists.setdefault(key, []).insert(0, value)

    def lpop(self, key):
        items = self.lists.get(key) or []
        return items.pop(0) if items else None

    def ltrim(self, *_args):
        pass

    def eval(self, script, _numkeys, key, arg):
        # Python stand-ins for the coach's Lua; the real scripts run against
        # Redis in test_the_clear_script_on_redis and
        # test_the_lock_release_script_on_redis.
        if script == coach._RELEASE_LOCK_LUA:
            if self.kv.get(key) == arg:
                self.kv.pop(key, None)
                return 1
            return 0
        generation = arg
        raw = self.kv.get(key)
        if raw is None:
            return 0
        try:
            record = json.loads(raw)
        except ValueError:
            return 0
        if isinstance(record, dict) and (record.get('generation') or '') == generation:
            self.kv.pop(key, None)
            return 1
        return 0

    def expire(self, *_args):
        pass


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.fail_start = False
        self.fail_stop = False

    def stop_transcription(self, sid):
        self.calls.append(('stop_transcription', sid))

    def start_ai_sidecar(self, sid, params):
        if self.fail_start:
            raise RuntimeError('there is already a sidecar attached to this call')
        self.calls.append(('start_ai_sidecar', sid, params))

    def stop_ai_sidecar(self, sid):
        if self.fail_stop:
            raise RuntimeError('stop failed')
        self.calls.append(('stop_ai_sidecar', sid))

    def start_transcription(self, sid, url, lang=None):
        self.calls.append(('start_transcription', sid))


@pytest.fixture()
def fakes(monkeypatch):
    redis = FakeRedis()
    api = FakeAPI()
    from app.services import redis_service
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: redis)
    import app.services.signalwire_api as sw
    monkeypatch.setattr(sw, 'SignalWireAPI', lambda: api)
    import app.utils.url_utils as url_utils
    monkeypatch.setattr(url_utils, 'signed_webhook_url', lambda url, **_k: url)
    monkeypatch.setattr(url_utils, 'get_base_url', lambda **_k: 'https://host.example')
    import app.services.call_language as call_language
    monkeypatch.setattr(call_language, 'derive_call_language', lambda call: 'en-US')
    for name in ('COACH_MODEL', 'COACH_IDLE_TIMEOUT_MS', 'COACH_MIN_INTERVAL_MS', 'COACH_MAX_ITERS_PER_TICK',
                 'TRANSCRIBE_VAD_SILENCE_MS'):
        monkeypatch.delenv(name, raising=False)
    return redis, api


def _params(mode='auto'):
    return coach.build_sidecar_start_params(
        AGENT, call=CALL, mode=mode, queue_slug='support', base_url='https://host.example',
    )


# ------------------------------------------------------------------ attach params

def test_the_sidecar_hears_the_call_in_its_language(fakes, monkeypatch):
    # Not always en-US: a Spanish call must not be transcribed, and coached,
    # as English.
    import app.services.call_language as call_language
    monkeypatch.setattr(call_language, 'derive_call_language', lambda call: 'es-ES')
    assert _params()['lang'] == 'es-ES'


def test_lookup_kb_uses_the_field_names_the_sidecar_reads(fakes):
    fn = _params()['SWAIG']['functions'][0]
    assert fn['function'] == 'lookup_kb'
    assert fn['description']
    assert 'purpose' not in fn and 'argument' not in fn
    assert fn['parameters']['required'] == ['query']
    # The sidecar accepts only these keys on a property.
    for prop in fn['parameters']['properties'].values():
        assert set(prop) <= {'type', 'description', 'enum', 'default'}


def test_model_and_pacing_defaults(fakes):
    params = _params()
    assert params['model'] == 'gpt-4.1-mini'
    # Counted after the transcriber's own 1200 ms end-of-line silence.
    assert params['params']['idle_timeout_ms'] == 1500
    # The sidecar's own transcriber: the platform default (300 ms) splits
    # sentences and makes each fragment a new input.
    assert params['params']['vad_silence_ms'] == 1200
    assert params['params']['min_interval_ms'] == 1000
    assert params['params']['max_iters_per_tick'] == 5
    # The sidecar holds the transcriber, so it must ask for the wrap-up summary.
    assert params['params']['ai_summary'] is True
    assert params['params']['live_events'] is True


def test_model_and_pacing_follow_the_environment(fakes, monkeypatch):
    monkeypatch.setenv('COACH_MODEL', 'gpt-4o-mini')
    monkeypatch.setenv('COACH_MIN_INTERVAL_MS', '2500')
    monkeypatch.setenv('COACH_IDLE_TIMEOUT_MS', 'not-a-number')
    params = _params()
    assert params['model'] == 'gpt-4o-mini'
    assert params['params']['min_interval_ms'] == 2500
    assert params['params']['idle_timeout_ms'] == 1500     # bad value: the default


def test_auto_prompt_asks_for_suggestions_on_real_triggers(fakes):
    prompt = _params('auto')['prompt']
    assert 'lookup_kb first' in prompt
    assert 'at most one suggestion per ~30 seconds' not in prompt
    assert 'STAY SILENT' in _params('on_request')['prompt']


def test_the_agent_is_the_team_the_customer_reached(fakes):
    # A KB article written for agents ("escalate rather than promising...")
    # must not become "tell the customer to contact support" when the agent
    # is support.
    prompt = _params('auto')['prompt']
    assert 'Never suggest the customer contact support' in prompt
    assert 'written for agents' in prompt
    assert 'CONTEXT: The agent, Dana, is on the Support team' in prompt
    assert 'repeats a question the agent has not answered yet' in prompt


def test_agent_requests_are_always_answered_and_tagged(fakes):
    for mode in ('auto', 'on_request'):
        prompt = _params(mode)['prompt']
        assert 'never call sidecar_skip for it' in prompt
        assert 'Start that answer with the tag' in prompt
    # On request stays silent except for agent requests, which arrive as
    # pokes, not only as ask events.
    assert '[AGENT REQUEST ...]' in _params('on_request')['prompt']
    assert coach.agent_request_text('  What should I say next? ', 'r4k2x9') == \
        '[AGENT REQUEST r4k2x9] What should I say next?'
    assert coach.split_answer_tag('[r4k2x9] Offer overnight shipping.') == ('r4k2x9', 'Offer overnight shipping.')
    assert coach.split_answer_tag('Offer overnight shipping.') == (None, 'Offer overnight shipping.')
    assert coach.REQUEST_TAG_RE.match('r4k2x9') and not coach.REQUEST_TAG_RE.match('R4K2X9 ')


def test_poke_sends_the_sidecar_poke_command(monkeypatch):
    """Suggest next uses calling.ai_sidecar.poke. The ask command is picked
    up on a live call and never answered."""
    import app.services.signalwire_api as sw
    sent = {}

    class _Resp:
        status_code = 200
        text = '{}'

        def json(self):
            return {}

    def fake_post(url, json=None, headers=None, **_kwargs):
        sent.update(url=url, body=json)
        return _Resp()

    monkeypatch.setattr(sw.requests, 'post', fake_post)
    api = sw.SignalWireAPI.__new__(sw.SignalWireAPI)
    api.api_url = 'https://space.example/api/calling/calls'
    api.auth_header = 'Basic x'
    api.poke_ai_sidecar('call-1', '[AGENT REQUEST] What should I say or do next?')
    assert sent['body'] == {
        'id': 'call-1',
        'command': 'calling.ai_sidecar.poke',
        'params': {'text': '[AGENT REQUEST] What should I say or do next?'},
    }


# ------------------------------------------------------------------ attach state

@pytest.mark.parametrize('status, stopped', [(200, True), (400, True), (404, True),
                                             (429, False), (500, False), (503, False)])
def test_a_sidecar_stop_the_platform_did_not_do_raises(monkeypatch, status, stopped):
    """A refusal (no sidecar attached, the call gone) is nothing left to stop;
    a 5xx or 429 may leave it attached, so it raises and callers keep the
    record instead of forgetting a sidecar still on the call."""
    from types import SimpleNamespace
    from flask import Flask
    import app.services.signalwire_api as signalwire_api
    monkeypatch.setattr(signalwire_api, '_post', lambda *a, **k: SimpleNamespace(
        status_code=status, text='', json=lambda: {}))
    app = Flask(__name__)
    app.config.update(SIGNALWIRE_SPACE='space.example.test', SIGNALWIRE_PROJECT_ID='p',
                      SIGNALWIRE_API_TOKEN='t', SIGNALWIRE_FROM_NUMBER='+15550009999')
    with app.app_context():
        api = signalwire_api.SignalWireAPI()
        if stopped:
            assert api.stop_ai_sidecar('leg-1') == {}
        else:
            with pytest.raises(RuntimeError):
                api.stop_ai_sidecar('leg-1')


def test_first_attach_frees_the_transcriber_then_records_the_mode(fakes):
    _redis, api = fakes
    coach.attach_sidecar_to_call(call=CALL, agent=AGENT, mode='auto', base_url='https://host.example')
    assert [c[0] for c in api.calls] == ['stop_transcription', 'start_ai_sidecar']
    assert coach.get_attached_state('sid-1')['mode'] == 'auto'


def test_attaching_the_mode_already_on_does_nothing(fakes):
    _redis, api = fakes
    coach.attach_sidecar_to_call(call=CALL, agent=AGENT, mode='auto', base_url='https://host.example')
    api.calls.clear()
    coach.attach_sidecar_to_call(call=CALL, agent=AGENT, mode='auto', base_url='https://host.example')
    assert api.calls == []


def test_mode_switch_stops_the_old_sidecar_before_starting_the_new(fakes):
    _redis, api = fakes
    coach.attach_sidecar_to_call(call=CALL, agent=AGENT, mode='auto', base_url='https://host.example')
    api.calls.clear()
    coach.attach_sidecar_to_call(call=CALL, agent=AGENT, mode='on_request', base_url='https://host.example')
    assert [c[0] for c in api.calls] == ['stop_ai_sidecar', 'start_ai_sidecar']
    assert 'STAY SILENT' in api.calls[1][2]['prompt']
    assert coach.get_attached_state('sid-1')['mode'] == 'on_request'


def test_a_failed_attach_records_nothing_and_restores_transcription(fakes):
    _redis, api = fakes
    api.fail_start = True
    with pytest.raises(RuntimeError):
        coach.attach_sidecar_to_call(call=CALL, agent=AGENT, mode='auto', base_url='https://host.example')
    assert coach.get_attached_state('sid-1') is None
    # live_transcribe was stopped to free the slot and the sidecar never
    # took it: without the restart the transcript would stay dark all call.
    assert [c[0] for c in api.calls] == ['stop_transcription', 'start_transcription']


def test_a_failed_replacement_restores_transcription_and_clears_the_record(fakes):
    _redis, api = fakes
    coach.attach_sidecar_to_call(call=CALL, agent=AGENT, mode='auto', base_url='https://host.example')
    api.calls.clear()
    api.fail_start = True
    with pytest.raises(RuntimeError):
        coach.attach_sidecar_to_call(call=CALL, agent=AGENT, mode='on_request', base_url='https://host.example')
    # Old sidecar stopped, new one failed: nothing holds the leg, so the
    # transcript comes back and the panel must show Off.
    assert [c[0] for c in api.calls] == ['stop_ai_sidecar', 'start_transcription']
    assert coach.get_attached_state('sid-1') is None


def test_a_failed_stop_leaves_the_old_sidecar_on_record(fakes):
    _redis, api = fakes
    coach.attach_sidecar_to_call(call=CALL, agent=AGENT, mode='auto', base_url='https://host.example')
    api.calls.clear()
    api.fail_stop = True
    api.fail_start = True       # the platform refuses: one is still attached
    with pytest.raises(RuntimeError):
        coach.attach_sidecar_to_call(call=CALL, agent=AGENT, mode='on_request', base_url='https://host.example')
    assert api.calls == []
    assert coach.get_attached_state('sid-1')['mode'] == 'auto'


def test_each_attach_carries_its_generation(fakes):
    _redis, api = fakes
    coach.attach_sidecar_to_call(call=CALL, agent=AGENT, mode='auto', base_url='https://host.example')
    sent = api.calls[-1][2]['global_data']['coach_generation']
    assert sent and coach.get_attached_state('sid-1')['generation'] == sent


def test_detach_clears_the_record_and_restores_transcription(fakes):
    _redis, api = fakes
    coach.attach_sidecar_to_call(call=CALL, agent=AGENT, mode='auto', base_url='https://host.example')
    api.calls.clear()
    coach.detach_sidecar_from_call(CALL)
    assert [c[0] for c in api.calls] == ['stop_ai_sidecar', 'start_transcription']
    assert coach.get_attached_state('sid-1') is None


def test_a_sidecar_that_would_not_stop_keeps_its_record(fakes):
    """Kept, so the next attach replaces it, stopping it first. Cleared, the
    next attach would take the first-attach path against the still-taken slot
    and fail."""
    _redis, api = fakes
    coach.attach_sidecar_to_call(call=CALL, agent=AGENT, mode='auto', base_url='https://host.example')
    api.fail_stop = True
    with pytest.raises(RuntimeError):
        coach.detach_sidecar_from_call(CALL)
    assert coach.get_attached_state('sid-1')['mode'] == 'auto'

    api.fail_stop = False
    api.calls.clear()
    coach.attach_sidecar_to_call(call=CALL, agent=AGENT, mode='on_request', base_url='https://host.example')
    assert [c[0] for c in api.calls] == ['stop_ai_sidecar', 'start_ai_sidecar']
    assert coach.get_attached_state('sid-1')['mode'] == 'on_request'


# ------------------------------------------------------------------ events webhook

class _Recorder:
    def __init__(self):
        self.emits = []

    def emit(self, event, payload, room=None, **_kwargs):
        self.emits.append((event, payload, room))

    def suggestions(self, room=None):
        # Each event goes to the call's room AND the agent's room; pass the
        # call sid to count it once.
        return [p for e, p, r in self.emits
                if e == 'coaching_suggestion' and (room is None or r == room)]


@pytest.fixture()
def hook(lang_app, fakes, monkeypatch):
    flask_app, ws, _wso, user, _contact = lang_app
    recorder = _Recorder()
    import app.api.webhooks as webhooks_mod
    monkeypatch.setattr(webhooks_mod, 'socketio', recorder)

    def post(payload):
        resp = flask_app.test_client().post(
            '/api/webhooks/sidecar/events', data=json.dumps(payload),
            content_type='application/json', headers=_auth_header(),
        )
        assert resp.status_code == 200
        return resp.get_json()

    return SimpleNamespace(post=post, recorder=recorder, ws=ws, user=user, redis=fakes[0])


def _event(sid, **sidecar_event):
    return {'call_info': {'call_id': sid}, 'sidecar_event': sidecar_event}


def test_insight_reaches_the_agent(hook):
    call = _call(hook.ws, hook.user, sid='sid-insight', assigned_agent_id=hook.user.id)
    hook.post(_event(call.signalwire_call_sid, type='insight', raw='Offer overnight shipping.', iter=1))
    [s] = hook.recorder.suggestions()[:1]
    assert s['kind'] == 'insight' and s['text'] == 'Offer overnight shipping.'


def test_a_tagged_answer_is_paired_and_the_tag_hidden(hook):
    """In Auto, an insight already under way can land right after the agent
    asks; only advice carrying the request's tag is the answer."""
    _call(hook.ws, hook.user, sid='sid-tag', assigned_agent_id=hook.user.id)
    hook.post(_event('sid-tag', type='insight', raw='Acknowledge the frustration first.'))
    hook.post(_event('sid-tag', type='insight', raw='[r4k2x9] Offer overnight shipping so it arrives Thursday.'))
    first, second = [s for s in hook.recorder.suggestions('sid-tag') if s['kind'] == 'insight']
    assert first['request_id'] is None and first['text'] == 'Acknowledge the frustration first.'
    assert second['request_id'] == 'r4k2x9'
    assert second['text'] == 'Offer overnight shipping so it arrives Thursday.'


def test_an_answer_pairs_with_its_question_through_the_sidecar_ask_id(hook):
    call = _call(hook.ws, hook.user, sid='sid-ask', assigned_agent_id=hook.user.id)
    key = 'coach_pending_asks:sid-ask'
    hook.redis.rpush(key, json.dumps({'ask_id': 'ours-1', 'question': 'Refund past 30 days?'}))
    hook.redis.rpush(key, json.dumps({'ask_id': 'ours-2', 'question': 'Shipping options?'}))

    hook.post(_event('sid-ask', type='ask_request', ask_id='sw-A', question='Refund past 30 days?'))
    hook.post(_event('sid-ask', type='ask_answer', ask_id='sw-A', raw='Offer store credit.'))

    answer = [s for s in hook.recorder.suggestions() if s['kind'] == 'ask_answer'][-1]
    assert answer['ask_id'] == 'ours-1'
    assert answer['matched_question'] == 'Refund past 30 days?'
    assert answer['text'] == 'Offer store credit.'
    # The second question is still waiting for its own answer.
    assert json.loads(hook.redis.lists[key][0])['ask_id'] == 'ours-2'
    assert call.id


def test_an_answer_without_an_ask_request_falls_back_to_the_oldest_question(hook):
    _call(hook.ws, hook.user, sid='sid-ask2', assigned_agent_id=hook.user.id)
    hook.redis.rpush('coach_pending_asks:sid-ask2', json.dumps({'ask_id': 'ours-9', 'question': 'Q?'}))
    hook.post(_event('sid-ask2', type='ask_answer', ask_id='sw-Z', raw='A.'))
    answer = [s for s in hook.recorder.suggestions() if s['kind'] == 'ask_answer'][-1]
    assert answer['ask_id'] == 'ours-9' and answer['matched_question'] == 'Q?'


# The tool_result shape as captured from a real call: the sidecar reports
# the tool's raw HTTP reply as a JSON string.
LIVE_KB_RESULT = json.dumps({'response': (
    'Top 2 knowledge-base facts for "wireless over ear headphones return policy":\n'
    '- [Firmware updates, factory reset, and when to stop troubleshooting] A factory reset '
    'is the last step before treating something as a hardware fault.\n'
    '- [Returns and replacements] Defective items within 30 days ship a free replacement.'
)})


def test_a_lookup_reaches_the_agent_as_a_card_not_raw_output(hook):
    _call(hook.ws, hook.user, sid='sid-tool', assigned_agent_id=hook.user.id)
    hook.post(_event('sid-tool', type='tool_result', name='lookup_kb', response=LIVE_KB_RESULT))
    [card] = [s for s in hook.recorder.suggestions('sid-tool') if s['kind'] == 'tool_result']
    assert card['tool_label'] == 'Knowledge base'
    assert card['tool_query'] == 'wireless over ear headphones return policy'
    assert card['tool_facts'] == [
        {'source': 'Firmware updates, factory reset, and when to stop troubleshooting',
         'text': 'A factory reset is the last step before treating something as a hardware fault.'},
        {'source': 'Returns and replacements',
         'text': 'Defective items within 30 days ship a free replacement.'},
    ]
    shown = json.dumps({k: card[k] for k in ('text', 'tool_label', 'tool_query', 'tool_facts')})
    assert 'lookup_kb' not in shown and '\\"response\\"' not in shown and '- [' not in shown


def test_a_lookup_with_no_facts_shows_its_plain_answer(hook):
    _call(hook.ws, hook.user, sid='sid-tool2', assigned_agent_id=hook.user.id)
    hook.post(_event('sid-tool2', type='tool_result', name='lookup_kb', response=json.dumps(
        {'response': 'No matching facts in the knowledge base for "warp drive".'})))
    [card] = [s for s in hook.recorder.suggestions('sid-tool2') if s['kind'] == 'tool_result']
    assert card['text'] == 'No matching facts in the knowledge base for "warp drive".'
    assert card['tool_facts'] == []


def test_the_sidecars_own_skip_tool_is_never_shown(hook):
    _call(hook.ws, hook.user, sid='sid-skip', assigned_agent_id=hook.user.id)
    hook.post(_event('sid-skip', type='tool_result', name='sidecar_skip', response='{"response":"ok"}'))
    hook.post(_event('sid-skip', type='skip', reason='nothing new'))
    assert hook.recorder.suggestions() == []


def test_errors_reach_the_agent_in_plain_words(hook):
    _call(hook.ws, hook.user, sid='sid-err', assigned_agent_id=hook.user.id)
    hook.post(_event('sid-err', type='error', error_reason='tool_loop'))
    hook.post(_event('sid-err', type='error', error_reason='something_new'))
    texts = [s['text'] for s in hook.recorder.suggestions('sid-err') if s['kind'] == 'error']
    assert texts == [
        'Assist got stuck looking things up and skipped this turn.',
        'Assist ran into a problem and skipped this turn.',
    ]


def test_stop_clears_the_attach_record(hook):
    hook.redis.set('coach:sidecar:sid-stop', json.dumps({'mode': 'auto'}))
    hook.post(_event('sid-stop', type='stop', stop_reason='hangup'))
    assert coach.get_attached_state('sid-stop') is None


def test_a_late_stop_from_a_replaced_sidecar_keeps_the_new_record(hook):
    import app.services.signalwire_api as sw
    api = sw.SignalWireAPI()
    coach.attach_sidecar_to_call(call=CALL, agent=AGENT, mode='auto', base_url='https://host.example')
    old_gen = api.calls[-1][2]['global_data']['coach_generation']
    coach.attach_sidecar_to_call(call=CALL, agent=AGENT, mode='on_request', base_url='https://host.example')
    new_gen = api.calls[-1][2]['global_data']['coach_generation']
    assert old_gen != new_gen

    stop = _event('sid-1', type='stop', stop_reason='stopped')
    stop['sidecar_event']['global_data'] = {'coach_generation': old_gen}
    hook.post(stop)
    assert coach.get_attached_state('sid-1')['mode'] == 'on_request'

    stop['sidecar_event']['global_data'] = {'coach_generation': new_gen}
    hook.post(stop)
    assert coach.get_attached_state('sid-1') is None


def test_the_end_of_call_summary_goes_to_the_wrap_up(hook):
    call = _call(hook.ws, hook.user, sid='sid-sum', assigned_agent_id=hook.user.id)
    hook.post({
        'call_info': {'call_id': 'sid-sum'},
        'channel_data': {'call_id': 'sid-sum', 'call_end_date': 1793000000},
        'conversation_summary': 'Customer wanted a replacement before a trip; replacement sent overnight.',
    })
    from app import db
    refreshed = db.session.get(Call, call.id)
    assert 'replacement sent overnight' in (refreshed.agent_notes or '')
    assert refreshed.wrap_up_source == 'ai'


def test_the_clear_script_on_redis():
    """The compare-and-delete Lua against a real Redis, when one is reachable
    (it is inside the compose stack)."""
    import os
    import redis as redis_lib
    try:
        client = redis_lib.Redis.from_url(os.environ.get('REDIS_URL', 'redis://redis:6379/0'),
                                          socket_connect_timeout=1, decode_responses=True)
        client.ping()
    except Exception:
        pytest.skip('no Redis reachable')
    key = 'coach:sidecar:test-clear-script'
    cases = [
        (json.dumps({'mode': 'auto', 'generation': 'B'}), 'B', True),
        (json.dumps({'mode': 'auto', 'generation': 'B'}), 'A', False),
        (json.dumps({'mode': 'auto'}), '', True),
        (json.dumps({'mode': 'auto'}), 'A', False),
        ('not json', '', False),
    ]
    try:
        for record, generation, cleared in cases:
            client.set(key, record)
            client.eval(coach._CLEAR_IF_GENERATION_LUA, 1, key, generation)
            assert (client.get(key) is None) is cleared, (record, generation)
    finally:
        client.delete(key)


def test_the_lock_release_script_on_redis():
    """The lock's compare-and-delete against a real Redis: only the holder's
    token releases it."""
    import os
    import redis as redis_lib
    try:
        client = redis_lib.Redis.from_url(os.environ.get('REDIS_URL', 'redis://redis:6379/0'),
                                          socket_connect_timeout=1, decode_responses=True)
        client.ping()
    except Exception:
        pytest.skip('no Redis reachable')
    key = 'coach:lock:test-release-script'
    try:
        client.set(key, 'holder')
        client.eval(coach._RELEASE_LOCK_LUA, 1, key, 'someone-else')
        assert client.get(key) == 'holder'
        client.eval(coach._RELEASE_LOCK_LUA, 1, key, 'holder')
        assert client.get(key) is None
    finally:
        client.delete(key)


def test_one_coach_change_at_a_time(fakes):
    with coach.mode_change_lock('sid-1') as first:
        assert first
        with coach.mode_change_lock('sid-1') as second:
            assert not second
        with coach.mode_change_lock('sid-2') as other_call:
            assert other_call
    # Released on the way out.
    with coach.mode_change_lock('sid-1') as again:
        assert again


def test_every_calling_api_request_has_a_deadline(monkeypatch):
    # A hung request would hold a worker thread and the coach's lock; the
    # lock outlasts three of these.
    import app.services.signalwire_api as sw
    seen = {}

    def fake_post(url, json=None, headers=None, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(ok=True, status_code=200, text='{}', json=lambda: {})

    monkeypatch.setattr(sw.requests, 'post', fake_post)
    api = sw.SignalWireAPI.__new__(sw.SignalWireAPI)
    api.api_url = 'https://space.example/api/calling/calls'
    api.auth_header = 'Basic x'
    api.poke_ai_sidecar('sid-1', 'hello')
    assert seen.get('timeout') == sw.REQUEST_TIMEOUT_SECONDS
    assert coach._MODE_LOCK_TTL_SECONDS > 3 * sw.REQUEST_TIMEOUT_SECONDS


# ----------------------------------------------------- auto speaks first
def _pokes(monkeypatch):
    sent = []
    import app.services.signalwire_api as sw
    monkeypatch.setattr(sw, 'get_signalwire_api',
                        lambda: SimpleNamespace(poke_ai_sidecar=lambda sid, text: sent.append((sid, text))))
    return sent


def _started(sid, mode, agent_id, generation='g1', attached=True):
    """A sidecar's start callback; by default for the sidecar on record."""
    if attached:
        coach._set_attached_state(sid, mode, agent_id, generation)
    event = _event(sid, type='start')
    event['sidecar_event']['global_data'] = {'call_sid': sid, 'coach_mode': mode,
                                             'agent_user_id': agent_id, 'coach_generation': generation}
    return event


def _known_call(hook, sid):
    from app import db
    call = _call(hook.ws, hook.user, sid=sid, assigned_agent_id=hook.user.id)
    call.ai_context = json.dumps({'customer_name': 'Megan Brooks', 'reason': 'charged twice for one order'})
    db.session.commit()
    return call


def test_in_auto_the_coach_is_asked_to_open_as_the_agent_joins(hook, monkeypatch):
    """Someone who chose "volunteer help" must not start the call looking
    at an empty panel until the customer happens to finish a sentence."""
    sent = _pokes(monkeypatch)
    _known_call(hook, 'sid-open')
    hook.post(_started('sid-open', 'auto', hook.user.id))
    assert sent == [('sid-open', coach.OPENING_REQUEST)]
    # Once: a change of mode and back starts a new sidecar, not a new call.
    hook.post(_started('sid-open', 'auto', hook.user.id))
    assert len(sent) == 1
    assert '[CALL START]' in coach._build_prompt('auto', 'standard')


def test_on_request_stays_silent_at_the_start(hook, monkeypatch):
    sent = _pokes(monkeypatch)
    _known_call(hook, 'sid-quiet')
    hook.post(_started('sid-quiet', 'on_request', hook.user.id))
    assert sent == []


def test_with_nothing_known_about_the_call_there_is_no_opening(hook, monkeypatch):
    """All it could say is "greet them and ask how you can help"."""
    sent = _pokes(monkeypatch)
    _call(hook.ws, hook.user, sid='sid-blank', assigned_agent_id=hook.user.id)
    hook.post(_started('sid-blank', 'auto', hook.user.id))
    assert sent == []


def test_an_opening_that_cannot_be_sent_does_not_fail_the_webhook(hook, monkeypatch):
    import app.services.signalwire_api as sw

    def broken():
        raise RuntimeError('platform unreachable')
    monkeypatch.setattr(sw, 'get_signalwire_api', broken)
    _known_call(hook, 'sid-broken')
    assert hook.post(_started('sid-broken', 'auto', hook.user.id))['kind'] == 'start'


def test_auto_is_told_to_speak_after_every_customer_turn():
    prompt = coach._build_prompt('auto', 'standard')
    assert 'after every customer turn give a suggestion' in prompt
    assert 'STAY SILENT' not in prompt
    assert 'STAY SILENT' in coach._build_prompt('on_request', 'standard')


def test_a_start_callback_from_a_replaced_sidecar_asks_nothing(hook, monkeypatch):
    """The request goes to whatever is on the call now: a late callback from
    an Auto sidecar must not make its On request replacement volunteer."""
    sent = _pokes(monkeypatch)
    _known_call(hook, 'sid-late')
    coach._set_attached_state('sid-late', 'on_request', hook.user.id, 'g2')
    hook.post(_started('sid-late', 'auto', hook.user.id, generation='g1', attached=False))
    assert sent == []
    # And one whose sidecar is already gone, with nothing attaching.
    coach.clear_attached_state('sid-late')
    hook.post(_started('sid-late', 'auto', hook.user.id, generation='g1', attached=False))
    assert sent == []


def test_an_opening_that_was_not_sent_can_be_asked_for_again(hook, monkeypatch):
    import app.services.signalwire_api as sw

    def broken():
        raise RuntimeError('platform said no')
    monkeypatch.setattr(sw, 'get_signalwire_api', broken)
    _known_call(hook, 'sid-retry')
    hook.post(_started('sid-retry', 'auto', hook.user.id))
    sent = _pokes(monkeypatch)
    hook.post(_started('sid-retry', 'auto', hook.user.id))
    assert len(sent) == 1


def test_turning_auto_on_well_into_a_call_is_not_a_pickup(hook, monkeypatch):
    from app import db
    from app.models import Transcription
    sent = _pokes(monkeypatch)
    call = _known_call(hook, 'sid-mid')
    db.session.add_all([Transcription(workspace_id=call.workspace_id, call_id=call.id, speaker='agent',
                                      transcript=f'agent line {i}', is_final=True) for i in range(4)])
    db.session.commit()
    hook.post(_started('sid-mid', 'auto', hook.user.id))
    assert sent == []
