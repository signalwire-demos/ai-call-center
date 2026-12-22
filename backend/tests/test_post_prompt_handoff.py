"""The post-prompt close branch trusts the platform's tool log, not the model's label.

When the receptionist hands the caller to the AI specialist, its summary's
outcome may not say 'transferred_to_ai'. Closing the call on that label
would leave the specialist's later escalation to a human hitting /route on
a terminal call, which answers with hangup SWML.
"""
import json

from app.api.webhooks import _session_handed_call_on
from app.models import Call
from call_tokens import for_call

from test_caller_language import _auth_header, _call, lang_app  # noqa: F401  (fixture)


def _transfer_entry(dest='https://host.example/support-ai?call_db_id=5', delayed=False, flag=True):
    action = {'SWML': {'version': '1.0.0', 'sections': {'main': [{'transfer': {'dest': dest}}]}}}
    if flag:
        action['transfer'] = 'true'
    response = {'response': "I'll connect you now.",
                'action': [{'set_global_data': {'transfer_seq': 1}}, action]}
    entry = {'command_name': 'transfer_to_ai_specialist', 'command_arg': '{}', 'epoch_time': 1}
    entry['delayed_post_response' if delayed else 'post_response'] = response
    return entry


def _plain_entry(name='transfer_to_human', text='Just to be sure: a person, or the assistant?'):
    return {'command_name': name, 'command_arg': '{}', 'epoch_time': 2,
            'post_response': {'response': text, 'action': [{'set_global_data': {'human_confirm_pending': True}}]}}


# ------------------------------------------------------------------ the detector

def test_detects_a_transfer_in_either_response_field():
    assert _session_handed_call_on({'swaig_log': [_transfer_entry()]}) is True
    assert _session_handed_call_on({'swaig_log': [_transfer_entry(delayed=True)]}) is True
    assert _session_handed_call_on({'swaig_log': [_transfer_entry(flag=False)]}) is True     # SWML step alone


def test_detects_a_transfer_in_a_json_string_response():
    entry = _transfer_entry()
    entry['post_response'] = json.dumps(entry['post_response'])
    assert _session_handed_call_on({'swaig_log': [entry]}) is True


def test_a_tool_that_did_not_transfer_does_not_count():
    assert _session_handed_call_on({'swaig_log': [_plain_entry()]}) is False
    assert _session_handed_call_on({'swaig_log': [{'command_name': 'next_step', 'native': True}]}) is False
    assert _session_handed_call_on({'swaig_log': []}) is False
    assert _session_handed_call_on({}) is False
    assert _session_handed_call_on({'swaig_log': ['junk', {'post_response': 'not json'}, None]}) is False


# ------------------------------------------------------------------ the handler

def _quiet(monkeypatch):
    """No Redis in a bare test app: the tool-log path's live-emit dedupe
    would block on a connection attempt."""
    import app.api.webhooks as wh
    from app.services import redis_service
    monkeypatch.setattr(wh, '_tool_call_already_emitted', lambda *a, **k: True)
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: None)


def _post(flask_app, call, *, outcome, swaig_log):
    payload = {
        'call_id': call.signalwire_call_sid, 'app_name': 'swml app', 'ai_session_id': 'sess-1',
        'global_data': {}, 'swaig_log': swaig_log,
        'post_prompt_data': {'raw': 'summary', 'parsed': [{'outcome': outcome}] if outcome else []},
    }
    return flask_app.test_client().post(for_call('/api/webhooks/post-prompt', call.id), data=json.dumps(payload),
                                        content_type='application/json', headers=_auth_header())


def test_handoff_with_a_mislabelled_outcome_keeps_the_call_live(lang_app, monkeypatch):
    flask_app, ws, _wso, user, _contact = lang_app
    _quiet(monkeypatch)
    call = _call(ws, user, sid='call-handoff-1')
    resp = _post(flask_app, call, outcome='abandoned', swaig_log=[_plain_entry(), _transfer_entry()])
    assert resp.status_code == 200
    assert Call.query.get(call.id).status == 'ai_active'       # not closed


def test_no_handoff_still_closes_the_call(lang_app, monkeypatch):
    flask_app, ws, _wso, user, _contact = lang_app
    _quiet(monkeypatch)
    call = _call(ws, user, sid='call-handoff-2')
    from app import db
    from app.models import CallLeg
    leg = CallLeg(call_id=call.id, leg_type='ai_agent', status='active')
    db.session.add(leg)
    db.session.commit()
    resp = _post(flask_app, call, outcome='resolved', swaig_log=[_plain_entry()])
    assert resp.status_code == 200
    assert Call.query.get(call.id).status == 'ended'           # hung up after a refused transfer: closed as before
    assert CallLeg.query.get(leg.id).status not in ('active', 'connecting')   # and the AI's leg with it


def test_a_post_prompt_without_the_calls_token_changes_nothing(lang_app):
    """The URL's signature covers the path alone, so a holder of any
    post-prompt URL could otherwise rewrite or end a call it can name."""
    flask_app, ws, _wso, user, _contact = lang_app
    call = _call(ws, user)
    before = (call.status, call.ai_context)
    payload = {'call_id': call.signalwire_call_sid, 'app_name': 'x', 'global_data': {'k': 'v'},
               'post_prompt_data': {'raw': 'theirs', 'parsed': [{'outcome': 'resolved'}]}}
    client = flask_app.test_client()
    for url in ('/api/webhooks/post-prompt',
                for_call('/api/webhooks/post-prompt', call.id + 1)):
        resp = client.post(url, data=json.dumps(payload),
                           content_type='application/json', headers=_auth_header())
        assert resp.status_code == 403
    from app import db
    db.session.expire_all()
    assert (call.status, call.ai_context) == before
