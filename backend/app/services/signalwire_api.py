"""SignalWire REST API client for making calls."""
import os
import logging
import requests
import base64
import json
import uuid
from flask import current_app
from app.services.call_language import transcribe_vad_silence_ms
from app.utils.request_logging import scrub_embedded_credentials

logger = logging.getLogger(__name__)

# Every call to the Calling API has a deadline. One that hangs would hold a
# worker thread, and the coach's per-call lock, indefinitely; the lock's TTL
# (services/coach.py) is sized from this.
REQUEST_TIMEOUT_SECONDS = 10


# How long a stop of a summarizing transcription is given to answer.
TRANSCRIPTION_STOP_TIMEOUT_SECONDS = 45


def _post(*args, **kwargs):
    kwargs.setdefault('timeout', REQUEST_TIMEOUT_SECONDS)
    return requests.post(*args, **kwargs)



def _without_prompts(value):
    """A copy of a request body for logging, with every ``prompt`` text
    replaced by its length."""
    if isinstance(value, dict):
        return {key: (f'<{len(item)} characters, not logged>' if key == 'prompt' and isinstance(item, str)
                      else _without_prompts(item))
                for key, item in value.items()}
    if isinstance(value, list):
        return [_without_prompts(item) for item in value]
    return value

class SignalWireAPI:
    """SignalWire REST API client."""

    def __init__(self):
        """Initialize SignalWire API client."""
        self.space = current_app.config.get('SIGNALWIRE_SPACE') or os.environ.get('SIGNALWIRE_SPACE')
        self.project_id = current_app.config.get('SIGNALWIRE_PROJECT_ID') or os.environ.get('SIGNALWIRE_PROJECT_ID')
        self.api_token = current_app.config.get('SIGNALWIRE_API_TOKEN') or os.environ.get('SIGNALWIRE_API_TOKEN')
        # No hardcoded fallback: a cloned deployment must never silently dial
        # out from someone else's DID. Outbound methods fail via _outbound_from().
        self.from_number = current_app.config.get('SIGNALWIRE_FROM_NUMBER') or os.environ.get('SIGNALWIRE_FROM_NUMBER')

        if not all([self.space, self.project_id, self.api_token]):
            raise ValueError("SignalWire credentials not properly configured")

        # Create auth header
        auth_string = f"{self.project_id}:{self.api_token}"
        self.auth_header = f"Basic {base64.b64encode(auth_string.encode()).decode()}"

        # API endpoint
        self.api_url = f"https://{self.space}/api/calling/calls"

    def _outbound_from(self):
        """Caller ID for outbound dials: required, no default."""
        if not self.from_number:
            raise ValueError(
                "SIGNALWIRE_FROM_NUMBER is not configured. Set it in .env to a "
                "phone number owned by this SignalWire space before placing "
                "outbound calls."
            )
        return self.from_number

    def create_call(self, to, swml_url, status_callback=None):
        """Create an outbound call using SignalWire API."""
        try:
            headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'Authorization': self.auth_header
            }

            # Build the call parameters
            params = {
                "from": self._outbound_from(),
                "to": to,
                "url": swml_url
            }

            # Call state callbacks. The dial command names them status_url /
            # status_events; call_state_url is the SWML connect verb's field,
            # which dial doesn't take, and no state comes back with it.
            if status_callback:
                params["status_events"] = ["created", "ringing", "answered", "ended"]
                params["status_url"] = status_callback

            data = {
                "command": "dial",
                "params": params
            }

            # Log the outgoing request
            logger.info("="*50)
            logger.info(f"SIGNALWIRE API REQUEST: POST {self.api_url}")
            logger.info(f"Headers: {json.dumps({k: v if k != 'Authorization' else 'Bearer ***' for k, v in headers.items()}, indent=2)}")
            logger.info(f"JSON BODY: {json.dumps(scrub_embedded_credentials(data), indent=2)}")
            logger.info("="*50)

            response = _post(
                self.api_url,
                json=data,
                headers=headers
            )

            # Log the response
            logger.info(f"SIGNALWIRE API RESPONSE: Status {response.status_code}")
            if response.text:
                try:
                    logger.info(f"JSON RESPONSE: {json.dumps(scrub_embedded_credentials(response.json()), indent=2)}")
                except:
                    logger.info(f"RAW RESPONSE: {scrub_embedded_credentials(response.text)}")
            logger.info("="*50)

            if response.status_code >= 200 and response.status_code < 300:
                result = response.json()
                call_id = result.get('call_id', result.get('id'))
                logger.info(f"Call created successfully: {call_id} to {to}")

                # A small Call-like object (sid, to, from_, status) for callers
                return type('Call', (), {
                    'sid': call_id,
                    'to': to,
                    'from_': self.from_number,
                    'status': 'initiated',
                    'raw_response': result
                })()
            else:
                logger.error(f"Failed to create call: {response.status_code} - {scrub_embedded_credentials(response.text)}")
                raise Exception(f"Failed to create call: {response.status_code}")

        except Exception as e:
            logger.error(f"Failed to create call: {str(e)}")
            raise

    def live_transcribe_start(self, call_id, start_params):
        """Issue ``calling.live_transcribe`` start with caller-built params.

        The raw sender: callers own the ``action.start`` dict so param
        policy lives in one place per leg type (the AI-leg shape is built by
        services/call_language.ai_leg_transcribe_start_params; the manual
        agent-desktop shape by :meth:`start_transcription` below).
        """
        try:
            headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'Authorization': self.auth_header
            }

            data = {
                "id": call_id,
                "command": "calling.live_transcribe",
                "params": {
                    "action": {
                        "start": start_params
                    }
                }
            }

            # Log the outgoing request
            logger.info("="*50)
            logger.info(f"SIGNALWIRE API REQUEST: POST {self.api_url}")
            logger.info(f"Headers: {json.dumps({k: v if k != 'Authorization' else 'Bearer ***' for k, v in headers.items()}, indent=2)}")
            logger.info(f"JSON BODY: {json.dumps(scrub_embedded_credentials(data), indent=2)}")
            logger.info("="*50)

            response = _post(
                self.api_url,
                json=data,
                headers=headers
            )

            # Log the response
            logger.info(f"SIGNALWIRE API RESPONSE: Status {response.status_code}")
            if response.text:
                try:
                    logger.info(f"JSON RESPONSE: {json.dumps(scrub_embedded_credentials(response.json()), indent=2)}")
                except:
                    logger.info(f"RAW RESPONSE: {scrub_embedded_credentials(response.text)}")
            logger.info("="*50)

            if response.status_code >= 200 and response.status_code < 300:
                logger.info(f"Transcription started successfully for call: {call_id}")
                return response.json()
            else:
                logger.error(f"Failed to start transcription: {response.status_code} - {scrub_embedded_credentials(response.text)}")
                raise Exception(f"Failed to start transcription: {response.status_code}")

        except Exception as e:
            logger.error(f"Failed to start transcription: {str(e)}")
            raise

    def start_transcription(self, call_id, webhook_url, lang="en-US"):
        """Start live transcription on a call (manual / agent-desktop shape).

        ``lang`` should come from call_language.derive_call_language: a
        Spanish caller manually transcribed as en-US stores phonetic garbage.
        """
        return self.live_transcribe_start(call_id, {
            "webhook": webhook_url,
            "lang": lang,
            "live_events": True,
            "ai_summary": True,
            # Steer the end-of-session summary toward a factual CRM
            # wrap-up, as the SWML paths do: with ai_summary on and
            # no prompt, the summary invents follow-ups (and adds a
            # second "After handoff" paragraph alongside the
            # conference-leg summary). Keep this prompt in sync
            # with the canonical copy in services/queue_dispatch.py.
            "ai_summary_prompt": (
                "Summarize this call for an agent's CRM wrap-up in 2-4 "
                "sentences of plain prose (no headings or lists). Cover ONLY "
                "what actually happened: why the caller reached out, what was "
                "discussed or done, and how the call ended. Do NOT invent or "
                "assume outcomes, next steps, follow-ups, or appointments that "
                "were not explicitly stated in the conversation. If the call "
                "was brief, unresolved, or the caller was unclear, say so "
                "plainly rather than inferring a resolution."
            ),
            "direction": ["remote-caller"],
            # Raise VAD silence from the 300ms default to reduce
            # mid-sentence utterance splitting (matches swml.py).
            "vad_silence_ms": transcribe_vad_silence_ms()
        })

    def stop_transcription(self, call_id, timeout=None):
        """Stop live transcription on a call. ``timeout``: seconds to wait
        for SignalWire's answer, when the usual is not enough (a session
        started with ai_summary is summarized before the stop is answered)."""
        try:
            headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'Authorization': self.auth_header
            }

            data = {
                "id": call_id,
                "command": "calling.live_transcribe",
                "params": {
                    "action": "stop"
                }
            }

            # Log the outgoing request
            logger.info("="*50)
            logger.info(f"SIGNALWIRE API REQUEST: POST {self.api_url}")
            logger.info(f"Headers: {json.dumps({k: v if k != 'Authorization' else 'Bearer ***' for k, v in headers.items()}, indent=2)}")
            logger.info(f"JSON BODY: {json.dumps(scrub_embedded_credentials(data), indent=2)}")
            logger.info("="*50)

            response = _post(
                self.api_url,
                json=data,
                headers=headers,
                **({'timeout': timeout} if timeout else {})
            )

            # Log the response
            logger.info(f"SIGNALWIRE API RESPONSE: Status {response.status_code}")
            if response.text:
                try:
                    logger.info(f"JSON RESPONSE: {json.dumps(scrub_embedded_credentials(response.json()), indent=2)}")
                except:
                    logger.info(f"RAW RESPONSE: {scrub_embedded_credentials(response.text)}")
            logger.info("="*50)

            if response.status_code >= 200 and response.status_code < 300:
                logger.info(f"Transcription stopped successfully for call: {call_id}")
                return response.json()
            else:
                logger.error(f"Failed to stop transcription: {response.status_code} - {scrub_embedded_credentials(response.text)}")
                raise Exception(f"Failed to stop transcription: {response.status_code}")

        except Exception as e:
            logger.error(f"Failed to stop transcription: {str(e)}")
            raise

    def summarize_call(self, call_id, webhook_url, prompt=None):
        """Request AI summary of call transcription."""
        try:
            headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'Authorization': self.auth_header
            }

            data = {
                "id": call_id,
                "command": "calling.live_transcribe",
                "params": {
                    "action": {
                        "summarize": {
                            "webhook": webhook_url,
                            "prompt": prompt or "Summarize the key points of this conversation."
                        }
                    }
                }
            }

            # Log the outgoing request
            logger.info("="*50)
            logger.info(f"SIGNALWIRE API REQUEST: POST {self.api_url}")
            logger.info(f"Headers: {json.dumps({k: v if k != 'Authorization' else 'Bearer ***' for k, v in headers.items()}, indent=2)}")
            logger.info(f"JSON BODY: {json.dumps(scrub_embedded_credentials(data), indent=2)}")
            logger.info("="*50)

            response = _post(
                self.api_url,
                json=data,
                headers=headers
            )

            # Log the response
            logger.info(f"SIGNALWIRE API RESPONSE: Status {response.status_code}")
            if response.text:
                try:
                    logger.info(f"JSON RESPONSE: {json.dumps(scrub_embedded_credentials(response.json()), indent=2)}")
                except:
                    logger.info(f"RAW RESPONSE: {scrub_embedded_credentials(response.text)}")
            logger.info("="*50)

            if response.status_code >= 200 and response.status_code < 300:
                logger.info(f"Summary request sent successfully for call: {call_id}")
                return response.json()
            else:
                logger.error(f"Failed to request summary: {response.status_code} - {scrub_embedded_credentials(response.text)}")
                raise Exception(f"Failed to request summary: {response.status_code}")

        except Exception as e:
            logger.error(f"Failed to request summary: {str(e)}")
            raise

    def start_ai_sidecar(self, call_id, params):
        """Attach an AI sidecar (coach) to an active call.

        Issues the bare ``calling.ai_sidecar`` REST command, which is the
        attach. The params are flat (no ``action.start`` wrapper) and
        pre-built by ``app.services.coach.build_sidecar_start_params``, so
        prompt composition, global_data, and webhook routing stay in one
        place.

        Args:
            call_id: SignalWire call_id (the caller's leg).
            params: the full, flat ``params`` dict.

        Raises:
            Exception on non-2xx, carrying SignalWire's reason;
            ``coach.attach_sidecar_to_call`` lets it reach the attach
            endpoint, which reports it to the agent.
        """
        try:
            headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'Authorization': self.auth_header,
            }

            data = {
                "id": call_id,
                "command": "calling.ai_sidecar",
                "params": params,
            }

            logger.info("=" * 50)
            logger.info(f"SIGNALWIRE API REQUEST: POST {self.api_url}")
            logger.info(
                "Headers: "
                + json.dumps(
                    {
                        k: v if k != 'Authorization' else 'Bearer ***'
                        for k, v in headers.items()
                    },
                    indent=2,
                )
            )
            # Without the prompt: it carries the caller's name, what they
            # called about and lines of the conversation, which belong on
            # the call and not in the application log.
            logger.info(f"JSON BODY: {json.dumps(scrub_embedded_credentials(_without_prompts(data)), indent=2)}")
            logger.info("=" * 50)

            response = _post(self.api_url, json=data, headers=headers)

            logger.info(f"SIGNALWIRE API RESPONSE: Status {response.status_code}")
            if response.text:
                try:
                    logger.info(f"JSON RESPONSE: {json.dumps(scrub_embedded_credentials(response.json()), indent=2)}")
                except Exception:
                    logger.info(f"RAW RESPONSE: {scrub_embedded_credentials(response.text)}")
            logger.info("=" * 50)

            if 200 <= response.status_code < 300:
                logger.info(f"AI sidecar attached for call: {call_id}")
                return response.json() if response.text else {}
            else:
                # Carry SignalWire's reason into the exception so the
                # /coach/attach endpoint's 502 detail field actually tells
                # the agent why, instead of just "502 Bad Gateway". The
                # common case ("there is already a transcriber attached
                # to this call") is unactionable noise unless surfaced.
                err_text = response.text or ''
                try:
                    err_json = response.json()
                    err_msg = (
                        err_json.get('errors', [{}])[0].get('message')
                        or err_json.get('message')
                        or err_json.get('error')
                        or err_text
                    )
                except Exception:
                    err_msg = err_text
                logger.error(
                    f"Failed to start AI sidecar: {response.status_code} - {err_text}"
                )
                raise Exception(
                    f"Failed to start AI sidecar ({response.status_code}): {err_msg.strip()}"
                )
        except Exception as e:
            logger.error(f"Failed to start AI sidecar: {str(e)}")
            raise

    def ask_ai_sidecar(self, call_id, text, ask_id=None):
        """Ask the attached AI sidecar a specific question.

        Translates to the ``ai-sidecar <uuid> ask <text>`` FreeSWITCH API at
        the SignalWire layer. The answer is delivered asynchronously to our
        sidecar webhook. SignalWire returns its own ask_id, which the
        ask_answer event echoes; our ``ask_id`` is not sent.

        Args:
            call_id: SignalWire call_id with an attached sidecar.
            text: the agent's question. Whitespace-trimmed by the caller.
            ask_id: the caller's local correlation token (its FIFO
                matching); accepted but not sent.
        """
        try:
            headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'Authorization': self.auth_header,
            }

            # Ask is its own command per the dev spec (calling.ai_sidecar.ask),
            # not an action on the attach verb. Params are just {text};
            # SignalWire returns an ask_id that the eventual ask_answer event
            # echoes back, so we don't send our local ask_id (kept only for the
            # FIFO correlation shim in coach_ask).
            data = {
                "id": call_id,
                "command": "calling.ai_sidecar.ask",
                "params": {"text": text},
            }

            logger.info("=" * 50)
            logger.info(f"SIGNALWIRE API REQUEST: POST {self.api_url}")
            logger.info(f"JSON BODY: {json.dumps(scrub_embedded_credentials(data), indent=2)}")
            logger.info("=" * 50)

            response = _post(self.api_url, json=data, headers=headers)

            logger.info(
                f"SIGNALWIRE API RESPONSE: Status {response.status_code}"
            )
            if response.text:
                try:
                    logger.info(
                        f"JSON RESPONSE: {json.dumps(scrub_embedded_credentials(response.json()), indent=2)}"
                    )
                except Exception:
                    logger.info(f"RAW RESPONSE: {scrub_embedded_credentials(response.text)}")

            if 200 <= response.status_code < 300:
                return response.json() if response.text else {}
            raise Exception(
                f"Failed to ask sidecar: {response.status_code} - {scrub_embedded_credentials(response.text)}"
            )
        except Exception as e:
            logger.error(f"Failed to ask sidecar: {str(e)}")
            raise

    def stop_ai_sidecar(self, call_id):
        """Detach the AI sidecar from a call.

        Idempotent: if no sidecar is attached, SignalWire refuses with a
        4xx, which is logged and treated as done. A 5xx, 408 or 429 raises,
        since the sidecar may still be attached; callers decide whether
        that can break their own flow.
        """
        try:
            headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'Authorization': self.auth_header,
            }

            data = {
                "id": call_id,
                # Detach is its own command per the dev spec, not an action on
                # the attach verb: the bare ``calling.ai_sidecar`` is the
                # attach, so a {"action":"stop"} sent to it reads as a
                # re-attach ("already a sidecar attached"). params is empty;
                # the sidecar tears down the transcriber it started on attach.
                "command": "calling.ai_sidecar.stop",
                "params": {},
            }

            response = _post(self.api_url, json=data, headers=headers)
            logger.info(
                f"AI sidecar stop for call {call_id}: status={response.status_code}"
            )
            if 200 <= response.status_code < 300:
                return response.json() if response.text else {}
            if response.status_code >= 500 or response.status_code in (408, 429):
                # Not stopped, and not "nothing attached": the sidecar may
                # still be on the call. Swallowed, the callers (coach,
                # call_handoff) would forget it and the next attach would
                # fail against it.
                raise RuntimeError(
                    f"AI sidecar stop returned {response.status_code} - "
                    f"{scrub_embedded_credentials(response.text)}"
                )
            # A refusal: no sidecar attached, or the call is gone.
            logger.warning(
                f"AI sidecar stop returned {response.status_code} - "
                f"{scrub_embedded_credentials(response.text)} (call may not have had a sidecar)"
            )
            return {}
        except Exception as e:
            logger.error(f"Failed to stop AI sidecar: {str(e)}")
            raise

    def poke_ai_sidecar(self, call_id, text):
        """Give the attached sidecar a message and make it evaluate now.

        ``calling.ai_sidecar.poke``: the engine appends ``text`` to the
        sidecar's conversation as a user message and forces a tick, so the
        reply is an ordinary ``insight`` (or a skip; the coach prompt rules
        that out for agent requests). Used for "Suggest next" instead of
        ``calling.ai_sidecar.ask``, which goes unanswered (an ask_request
        event, then no ask_answer and no error event).
        """
        headers = {
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'Authorization': self.auth_header,
        }
        data = {
            "id": call_id,
            "command": "calling.ai_sidecar.poke",
            "params": {"text": text},
        }
        response = _post(self.api_url, json=data, headers=headers)
        logger.info(f"AI sidecar poke for call {call_id}: status={response.status_code}")
        if 200 <= response.status_code < 300:
            return response.json() if response.text else {}
        raise Exception(f"Failed to poke sidecar: {response.status_code} - {scrub_embedded_credentials(response.text)}")

    def send_ai_message(self, call_id, message_text, role="system"):
        """Send a system message to an active AI agent during a call.

        Args:
            call_id: The SignalWire call ID
            message_text: The message content to send to the AI
            role: Message role - typically "system" for interventions, can also be "user" or "assistant"
        """
        try:
            headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'Authorization': self.auth_header
            }

            data = {
                "id": call_id,
                "command": "calling.ai_message",
                "params": {
                    "role": role,
                    "message_text": message_text
                }
            }

            # Log the outgoing request
            logger.info("="*50)
            logger.info(f"SIGNALWIRE AI MESSAGE REQUEST: POST {self.api_url}")
            logger.info(f"Call ID: {call_id}")
            logger.info(f"Role: {role}")
            logger.info(f"Message: {message_text}")
            logger.info(f"JSON BODY: {json.dumps(scrub_embedded_credentials(data), indent=2)}")
            logger.info("="*50)

            response = _post(
                self.api_url,
                json=data,
                headers=headers
            )

            # Log the response
            logger.info(f"SIGNALWIRE API RESPONSE: Status {response.status_code}")
            if response.text:
                try:
                    logger.info(f"JSON RESPONSE: {json.dumps(scrub_embedded_credentials(response.json()), indent=2)}")
                except:
                    logger.info(f"RAW RESPONSE: {scrub_embedded_credentials(response.text)}")
            logger.info("="*50)

            if response.status_code >= 200 and response.status_code < 300:
                logger.info(f"AI message sent successfully to call: {call_id}")
                return response.json()
            else:
                logger.error(f"Failed to send AI message: {response.status_code} - {scrub_embedded_credentials(response.text)}")
                raise Exception(f"Failed to send AI message: {response.status_code}")

        except Exception as e:
            logger.error(f"Failed to send AI message: {str(e)}")
            raise

    def end_call(self, call_id):
        """End an active call."""
        try:
            headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'Authorization': self.auth_header
            }

            data = {
                "id": call_id,
                "command": "calling.end",
                "params": {
                    "reason": "hangup"
                }
            }

            # Log the outgoing request
            logger.info("="*50)
            logger.info(f"SIGNALWIRE API REQUEST: POST {self.api_url}")
            logger.info(f"Headers: {json.dumps({k: v if k != 'Authorization' else 'Bearer ***' for k, v in headers.items()}, indent=2)}")
            logger.info(f"JSON BODY: {json.dumps(scrub_embedded_credentials(data), indent=2)}")
            logger.info("="*50)

            response = _post(
                self.api_url,
                json=data,
                headers=headers
            )

            # Log the response
            logger.info(f"SIGNALWIRE API RESPONSE: Status {response.status_code}")
            if response.text:
                try:
                    logger.info(f"JSON RESPONSE: {json.dumps(scrub_embedded_credentials(response.json()), indent=2)}")
                except:
                    logger.info(f"RAW RESPONSE: {scrub_embedded_credentials(response.text)}")
            logger.info("="*50)

            if response.status_code >= 200 and response.status_code < 300:
                logger.info(f"Call ended successfully: {call_id}")
                return response.json()
            else:
                logger.error(f"Failed to end call: {response.status_code} - {scrub_embedded_credentials(response.text)}")
                raise Exception(f"Failed to end call: {response.status_code}")

        except Exception as e:
            logger.error(f"Failed to end call: {str(e)}")
            raise

    # ==================== Conference Management Methods ====================

    def add_participant_to_conference(self, conference_name, call_id):
        """Add a call to a conference.

        Uses the calling.conference command to add an existing call to a conference.
        """
        try:
            headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'Authorization': self.auth_header
            }

            data = {
                "id": call_id,
                "command": "calling.conference",
                "params": {
                    "name": conference_name,
                    "join": True
                }
            }

            logger.info("="*50)
            logger.info(f"SIGNALWIRE API: Adding call {call_id} to conference {conference_name}")
            logger.info(f"JSON BODY: {json.dumps(scrub_embedded_credentials(data), indent=2)}")
            logger.info("="*50)

            response = _post(
                self.api_url,
                json=data,
                headers=headers
            )

            logger.info(f"SIGNALWIRE API RESPONSE: Status {response.status_code}")
            if response.text:
                try:
                    logger.info(f"JSON RESPONSE: {json.dumps(scrub_embedded_credentials(response.json()), indent=2)}")
                except:
                    logger.info(f"RAW RESPONSE: {scrub_embedded_credentials(response.text)}")

            if response.status_code >= 200 and response.status_code < 300:
                logger.info(f"Call {call_id} added to conference {conference_name}")
                return response.json()
            else:
                logger.error(f"Failed to add to conference: {response.status_code} - {scrub_embedded_credentials(response.text)}")
                raise Exception(f"Failed to add to conference: {response.status_code}")

        except Exception as e:
            logger.error(f"Failed to add to conference: {str(e)}")
            raise

    def remove_participant_from_conference(self, conference_name, call_id):
        """Remove a participant from a conference.

        Uses the calling.conference command with leave=True.
        """
        try:
            headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'Authorization': self.auth_header
            }

            data = {
                "id": call_id,
                "command": "calling.conference",
                "params": {
                    "name": conference_name,
                    "leave": True
                }
            }

            logger.info("="*50)
            logger.info(f"SIGNALWIRE API: Removing call {call_id} from conference {conference_name}")
            logger.info(f"JSON BODY: {json.dumps(scrub_embedded_credentials(data), indent=2)}")
            logger.info("="*50)

            response = _post(
                self.api_url,
                json=data,
                headers=headers
            )

            logger.info(f"SIGNALWIRE API RESPONSE: Status {response.status_code}")
            if response.text:
                try:
                    logger.info(f"JSON RESPONSE: {json.dumps(scrub_embedded_credentials(response.json()), indent=2)}")
                except:
                    logger.info(f"RAW RESPONSE: {scrub_embedded_credentials(response.text)}")

            if response.status_code >= 200 and response.status_code < 300:
                logger.info(f"Call {call_id} removed from conference {conference_name}")
                return response.json()
            else:
                logger.error(f"Failed to remove from conference: {response.status_code} - {scrub_embedded_credentials(response.text)}")
                raise Exception(f"Failed to remove from conference: {response.status_code}")

        except Exception as e:
            logger.error(f"Failed to remove from conference: {str(e)}")
            raise

    def mute_participant(self, conference_name, call_id, muted=True, deaf=None):
        """Mute / unmute (optionally deafen) a conference participant.

        `mute` blocks this member's audio from reaching the conference
        (agent to caller). `deaf`, when provided, also blocks the conference
        from reaching this member (caller to agent). Pair both for a proper
        two-way hold-style cut.
        """
        try:
            headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'Authorization': self.auth_header
            }

            params = {
                "name": conference_name,
                "mute": muted,
            }
            if deaf is not None:
                params["deaf"] = deaf

            data = {
                "id": call_id,
                "command": "calling.conference",
                "params": params,
            }

            action = "Muting" if muted else "Unmuting"
            logger.info("="*50)
            logger.info(f"SIGNALWIRE API: {action} call {call_id} in conference {conference_name}")
            logger.info(f"JSON BODY: {json.dumps(scrub_embedded_credentials(data), indent=2)}")
            logger.info("="*50)

            response = _post(
                self.api_url,
                json=data,
                headers=headers
            )

            logger.info(f"SIGNALWIRE API RESPONSE: Status {response.status_code}")
            if response.text:
                try:
                    logger.info(f"JSON RESPONSE: {json.dumps(scrub_embedded_credentials(response.json()), indent=2)}")
                except:
                    logger.info(f"RAW RESPONSE: {scrub_embedded_credentials(response.text)}")

            if response.status_code >= 200 and response.status_code < 300:
                logger.info(f"Call {call_id} {'muted' if muted else 'unmuted'} in conference {conference_name}")
                return response.json()
            else:
                logger.error(f"Failed to mute participant: {response.status_code} - {scrub_embedded_credentials(response.text)}")
                raise Exception(f"Failed to mute participant: {response.status_code}")

        except Exception as e:
            logger.error(f"Failed to mute participant: {str(e)}")
            raise

    def end_conference(self, conference_name):
        """Note a request to end a conference. Nothing is sent to SignalWire
        and nobody is disconnected: a SignalWire conference ends by itself
        when all participants leave, so this only logs the request.
        """
        try:
            # For now, log that we're attempting to end the conference
            # The actual implementation may need to iterate through participants
            logger.info(f"Request to end conference: {conference_name}")
            logger.info("Note: Conference will end when all participants leave")

            # Return success - the conference endpoints will handle actual cleanup
            return {"status": "conference_ending", "conference_name": conference_name}

        except Exception as e:
            logger.error(f"Failed to end conference: {str(e)}")
            raise

    def move_participant(self, from_conference, to_conference, call_id):
        """Move a participant from one conference to another.

        This is a convenience method that removes from one conference
        and adds to another.
        """
        try:
            logger.info(f"Moving call {call_id} from {from_conference} to {to_conference}")

            # First remove from source conference
            self.remove_participant_from_conference(from_conference, call_id)

            # Then add to destination conference
            result = self.add_participant_to_conference(to_conference, call_id)

            logger.info(f"Successfully moved call {call_id} to {to_conference}")
            return result

        except Exception as e:
            logger.error(f"Failed to move participant: {str(e)}")
            raise


    # ==================== Real-Time Call Control Methods ====================

    def _call_command(self, call_id, command, params=None):
        """Generic helper for issuing a call control command.

        All call control commands share the same pattern: POST to api_url
        with {id, command, params}.
        """
        try:
            headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'Authorization': self.auth_header
            }

            data = {
                "id": call_id,
                "command": command,
                "params": params or {}
            }

            logger.info("=" * 50)
            logger.info(f"SIGNALWIRE CALL CONTROL: {command} on call {call_id}")
            logger.info(f"JSON BODY: {json.dumps(scrub_embedded_credentials(data), indent=2)}")
            logger.info("=" * 50)

            response = _post(
                self.api_url,
                json=data,
                headers=headers
            )

            logger.info(f"SIGNALWIRE API RESPONSE: Status {response.status_code}")
            if response.text:
                try:
                    logger.info(f"JSON RESPONSE: {json.dumps(scrub_embedded_credentials(response.json()), indent=2)}")
                except Exception:
                    logger.info(f"RAW RESPONSE: {scrub_embedded_credentials(response.text)}")

            if 200 <= response.status_code < 300:
                logger.info(f"{command} succeeded on call {call_id}")
                return response.json()
            else:
                logger.error(f"{command} failed: {response.status_code} - {scrub_embedded_credentials(response.text)}")
                raise Exception(f"{command} failed: {response.status_code}")

        except Exception as e:
            logger.error(f"{command} failed: {str(e)}")
            raise

    def transfer_call(self, call_id, dest):
        """Move a live leg to another SWML document (``calling.transfer``):
        ``dest`` is a URL (preferred: its fetch is the proof the move
        happened) or an inline document. It moves a caller out of whatever
        it is running (AI, a play, a conference)."""
        return self._call_command(call_id, 'calling.transfer', {'dest': dest})

    # There is no hold command for a call leg: the documented list has only
    # calling.ai_hold / ai_unhold, for AI calls, and calling.hold is
    # answered 200 and ignored. Hold is music played to the caller
    # (call_hold.py).

    def play_hold(self, call_id, *, control_id, prompt, music_url, music_repeats=3, status_url=None):
        """Loop ``prompt`` then ``music_url`` (``music_repeats`` times) to this
        leg's party until ``stop_play`` with the same ``control_id``
        (``loop: 0`` repeats the whole list forever)."""
        params = {
            'control_id': control_id,
            'play': [{'type': 'tts', 'params': {'text': prompt}}]
                    + [{'type': 'audio', 'params': {'url': music_url}}] * music_repeats,
            'volume': 0,
            'direction': 'listen',
            'loop': 0,
        }
        if status_url:
            params['status_url'] = status_url
        return self._call_command(call_id, 'calling.play', params)

    def stop_play(self, call_id, control_id):
        """Stop a ``calling.play`` by its ``control_id``."""
        return self._call_command(call_id, 'calling.play.stop', {'control_id': control_id})

    def play_tts(self, call_id, text, *, control_id, direction='listen', status_url=None, voice=None):
        """Speak ``text`` into a live call leg (``calling.play``).

        With a ``control_id`` the play runs on a live leg, conference calls
        included: the status webhooks report ``playing`` then ``finished``
        and the words appear in the leg's live transcript. ``control_id`` is
        required: without it nothing plays, and /api/calling/calls still
        answers 200 (for any command on a live call, 200 means "the call
        exists", not "the command ran"), so the missing field fails
        silently. Hence ``status_url``: it is the only proof a play ran. ``direction='listen'`` plays to this leg's party; ``'speak'``
        injects it as if they said it. ``voice`` is a SignalWire voice id
        (e.g. ``amazon.Lucia:standard:es-ES``); omitted, the default voice.
        """
        tts = {'text': text}
        if voice:
            tts['voice'] = voice
        params = {
            'control_id': control_id,
            'play': [{'type': 'tts', 'params': tts}],
            'volume': 0,
            'direction': direction,
            'loop': 1,
        }
        if status_url:
            params['status_url'] = status_url
        return self._call_command(call_id, 'calling.play', params)

    def start_recording(self, call_id, *, control_id, status_url=None, stereo=True, direction='both'):
        """Record a live call leg until ``stop_recording`` with the same
        ``control_id`` (``calling.record``).

        The documented shape (REST call-commands): ``control_id`` is
        required and the settings sit under ``record.audio``; a record
        command without them is answered 200 and never runs, as with
        ``calling.play``. The audio defaults suit a voicemail, not a call (stop 0.5 s after speech
        ends, or 4 s before any, or on ``#``), so all three are switched off
        (0 disables a timeout, an empty string the terminators). The
        ``status_url`` webhook (``finished`` carries the file's URL) is the
        only proof it ran.
        """
        params = {
            'control_id': control_id,
            'record': {'audio': {
                'format': 'mp3',
                'stereo': stereo,
                'direction': direction,
                'beep': False,
                'initial_timeout': 0,
                'end_silence_timeout': 0,
                'terminators': '',
            }},
        }
        if status_url:
            params['status_url'] = status_url
        return self._call_command(call_id, 'calling.record', params)

    def stop_recording(self, call_id, control_id):
        """Stop a ``start_recording`` by its ``control_id``
        (``calling.record.stop``; ``calling.stop_record`` is not a
        documented command)."""
        return self._call_command(call_id, 'calling.record.stop', {'control_id': control_id})


    def tap_call(self, call_id, ws_uri, *, control_id, direction="both", codec="PCMU"):
        """Start a media tap on an active call, streaming audio to a WebSocket.

        Args:
            call_id: The SignalWire call ID
            ws_uri: WebSocket URI to stream audio to (wss://...)
            control_id: the tap's id, which is what stops it (``stop_tap``).
                The caller keeps it: the reply is the call record, with no
                tap id in it.
            direction: 'speak' (caller), 'listen' (agent/AI), or 'both'
            codec: Audio codec - 'PCMU' or 'PCMA'. Unset, the stream is the
                call's negotiated codec; the tap relay and the page decode
                PCMU.
        """
        return self._call_command(call_id, "calling.tap", {
            "control_id": control_id,
            "tap": {
                "type": "audio",
                "params": {
                    "direction": direction
                }
            },
            "device": {
                "type": "ws",
                "params": {
                    "uri": ws_uri,
                    "codec": codec,
                }
            }
        })

    def stop_tap(self, call_id, control_id):
        """Stop a ``tap_call`` by its ``control_id`` (``calling.tap.stop``;
        ``calling.stop_tap`` is not a documented command)."""
        return self._call_command(call_id, "calling.tap.stop", {"control_id": control_id})

    # ==================== Live Translate ====================

    def translate_in_place_of_transcription(self, call_id, from_lang, to_lang, webhook,
                                            restore_lang=None):
        """Start translation on a leg that is being transcribed.

        The leg's live transcription holds the one transcriber it can have
        (the coach swaps it out for the same reason, services/coach.py), and
        a translation started beside it is accepted and never runs: the
        parties hear each other untranslated while the transcript carries
        on. So the transcription is stopped first, and the translation is
        given the transcription's webhook: its utterances keep the
        transcript going (in the agent's language) and its end-of-session
        summary feeds the wrap-up, as the transcription's would.

        If the translation cannot be started, transcription is put back in
        the language it was running in (``restore_lang``), so a failed start
        does not also cost the call its transcript.

        A stop SignalWire answered with an error means nothing was running
        to stop. One that never got an answer (a timeout, a dropped
        connection) proves nothing: the transcriber may still hold the leg,
        and a translation started then would be accepted, never run, and be
        reported as running. That one is raised."""
        import requests
        try:
            # Slow: the conference's transcription carries ai_summary, and
            # SignalWire writes that summary before it answers the stop.
            # With the usual 10 s, the stop can time out and then go through
            # anyway, leaving the caller with neither a transcript nor a
            # translation.
            self.stop_transcription(call_id, timeout=TRANSCRIPTION_STOP_TIMEOUT_SECONDS)
        except requests.RequestException:
            raise
        except Exception as e:
            logger.info(f"translate: no transcription to stop on {call_id}: {e}")
        try:
            # The caller's own line: they speak from_lang, the agent hears to_lang.
            return self.translate_speaker(call_id, speaks=from_lang, heard_as=to_lang,
                                          webhook=webhook, summary=True)
        except Exception:
            self.resume_transcription(call_id, webhook, restore_lang or from_lang)
            raise

    def translate_speaker(self, leg_id, *, speaks, heard_as, webhook=None, summary=False):
        """Translate the person on this leg: they speak ``speaks`` and
        everyone else hears them in ``heard_as``.

        One side only, and the leg's own ("remote-caller": the audio
        SignalWire receives from that person). A session with a single side
        listed takes that side to speak ``to_lang`` and plays it to the
        others in ``from_lang`` (docs: live_translate, "direction").

        Each party is translated on their own leg because that is where
        their voice arrives clean. One session on the caller's leg doing
        both sides hears the agent through the conference's mix, as
        "local-caller", which does not go quiet between sentences: the
        caller's utterances are picked up a fraction of a second after they
        stop, the agent's many seconds after."""
        start = {
            "from_lang": heard_as,
            "to_lang": speaks,
            "direction": ["remote-caller"],
            "speech_engine": "deepgram",
        }
        if webhook:
            start.update({"webhook": webhook, "live_events": True})
            if summary:
                start["ai_summary"] = True
        return self._call_command(leg_id, "calling.live_translate", {
            "action": {"start": start}
        })

    def resume_transcription(self, call_id, webhook, lang):
        """Transcribe the leg again once nothing else holds its transcriber:
        a translation that was stopped, or one that would not start. Best
        effort: the call goes on without a transcript if it fails."""
        try:
            self.start_transcription(call_id, webhook, lang=lang)
            return True
        except Exception as e:
            logger.warning(f"could not resume transcription on {call_id}: {e}")
            return False

    def start_live_translate(self, call_id, from_lang, to_lang,
                             direction=("local-caller", "remote-caller"),
                             speech_engine="deepgram", webhook=None):
        """Start bidirectional real-time speech translation on a call leg.

        Translates audio in both directions: caller speech (`from_lang`) gets
        rendered to the other party in `to_lang`, and vice versa.

        Args:
            call_id: SignalWire call_id of the leg to attach translation to
            from_lang: BCP-47 code of the remote caller's language (e.g. 'es-ES')
            to_lang: BCP-47 code of the local agent's language (e.g. 'en-US')
            direction: The sides to translate, in order: SignalWire takes the
                first listed to speak ``to_lang`` and the second ``from_lang``
                (docs: live_translate, "direction"). The caller (remote-caller)
                speaks ``from_lang``, so they go second. Listed first, the
                caller's Spanish is recognised as English and the agent's
                English as Spanish (the session's own ``translate_data``
                shows remote-caller ``from_language: en-US``).
            speech_engine: 'deepgram' or 'google'. Deepgram has lower latency.
        """
        start = {
            "from_lang": from_lang,
            "to_lang": to_lang,
            "direction": list(direction),
            "speech_engine": speech_engine,
        }
        if webhook:
            # Each translated utterance, and a summary when the session ends.
            start.update({"webhook": webhook, "live_events": True, "ai_summary": True})
        return self._call_command(call_id, "calling.live_translate", {
            "action": {"start": start}
        })

    def stop_live_translate(self, call_id):
        """Stop an active live_translate session on a call leg."""
        return self._call_command(call_id, "calling.live_translate", {
            "action": "stop"
        })

    # live_translate does not have an `update` action per the SWML docs
    # (only start, stop, summarize, inject). To change languages mid-call,
    # callers should stop_live_translate then start_live_translate with the
    # new pair. See app/api/call_control.py:start_translate for the pattern.

    # ==================== Conference Dialing ====================

    def dial_to_conference(self, to_address, conference_name, swml_url, status_callback=None):
        """Dial an address (agent, phone, etc.) and connect them to a conference.

        This is used to dial an agent into an interaction conference.
        The swml_url should point to an endpoint that returns SWML/CXML
        joining the caller to the specified conference.

        Args:
            to_address: The address to dial (e.g., /private/agent-4, +1234567890)
            conference_name: The conference they'll join (for tracking)
            swml_url: URL that returns SWML to join the conference
            status_callback: Optional callback for call state events

        Returns:
            Call object with sid and status
        """
        try:
            headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'Authorization': self.auth_header
            }

            params = {
                "from": self._outbound_from(),
                "to": to_address,
                "url": swml_url
            }

            if status_callback:
                params["status_events"] = ["created", "ringing", "answered", "ended"]
                params["status_url"] = status_callback

            data = {
                "command": "dial",
                "params": params
            }

            logger.info("="*50)
            logger.info(f"SIGNALWIRE API: Dialing {to_address} to conference {conference_name}")
            logger.info(f"SWML URL: {swml_url}")
            logger.info(f"JSON BODY: {json.dumps(scrub_embedded_credentials(data), indent=2)}")
            logger.info("="*50)

            response = _post(
                self.api_url,
                json=data,
                headers=headers
            )

            logger.info(f"SIGNALWIRE API RESPONSE: Status {response.status_code}")
            if response.text:
                try:
                    logger.info(f"JSON RESPONSE: {json.dumps(scrub_embedded_credentials(response.json()), indent=2)}")
                except:
                    logger.info(f"RAW RESPONSE: {scrub_embedded_credentials(response.text)}")

            if response.status_code >= 200 and response.status_code < 300:
                result = response.json()
                call_id = result.get('call_id', result.get('id'))
                logger.info(f"Dial to conference successful: {call_id} -> {conference_name}")

                return type('Call', (), {
                    'sid': call_id,
                    'to': to_address,
                    'from_': self.from_number,
                    'status': 'initiated',
                    'conference_name': conference_name,
                    'raw_response': result
                })()
            else:
                logger.error(f"Failed to dial to conference: {response.status_code} - {scrub_embedded_credentials(response.text)}")
                raise Exception(f"Failed to dial to conference: {response.status_code}")

        except Exception as e:
            logger.error(f"Failed to dial to conference: {str(e)}")
            raise


# Singleton instance
_signalwire_api = None


def get_signalwire_api():
    """Get or create SignalWire API instance."""
    global _signalwire_api
    if _signalwire_api is None:
        _signalwire_api = SignalWireAPI()
    return _signalwire_api