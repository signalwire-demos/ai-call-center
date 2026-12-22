"""Client-safe error responses.

The frontend renders ``data.error`` verbatim in a toast, so a handler that
returns ``jsonify({'error': str(e)}), 500`` puts whatever a library happened
to put in the exception on screen: a SQLAlchemy error carries the failing
statement, a requests error carries the URL it called (which in this codebase
can carry basic-auth credentials), and an unexpected AttributeError just reads
as gibberish to an agent mid-call.

``safe_error`` splits the two audiences. The exception and its traceback go to
the log under a short reference; the caller gets a human sentence with that
reference appended. The reference is the part the raw string never
gives anyone: "it said Failed to start recording (ref 3f9a1c02)" is one grep
from the real error, whereas a truncated psycopg2 message in a toast is not.

The reference is appended to ``error`` rather than returned as a sibling field
because the frontend's interceptor only ever reads ``data.error``; a separate
``ref`` key would be correct and invisible.
"""
import logging
import uuid

from flask import jsonify

logger = logging.getLogger(__name__)


def safe_error(message: str, exc: BaseException = None, status: int = 500):
    """Log ``exc`` and return ``(response, status)`` carrying only ``message``.

    ``message`` is written for the person on the screen and must not embed the
    exception.
    """
    ref = uuid.uuid4().hex[:8]
    if exc is not None:
        # exc_info=exc rather than True: safe_error is occasionally called
        # outside an active except block, where True logs "NoneType: None"
        # and the traceback claim above would be a lie.
        logger.error('%s [ref=%s]: %s', message, ref, exc, exc_info=exc)
    else:
        logger.error('%s [ref=%s]', message, ref)
    return jsonify({'error': f'{message} (ref {ref})', 'ref': ref}), status


def operator_reason(exc, limit: int = 300) -> str:
    """Why one item of an admin action failed, for the operator's screen.

    ``exc`` is the exception, or an error reply's body. A Fabric sync or
    rehost reports per-resource failures the operator acts on ("SignalWire
    refused this URL"), so unlike :func:`safe_error` the reason itself is
    kept. Credentials are not: SignalWire's error can quote the signed
    callback URL we sent it, and a requests error names the URL it called.
    """
    from app.utils.request_logging import scrub_embedded_credentials
    text = scrub_embedded_credentials(str(exc or ''))
    if not text and isinstance(exc, BaseException):
        text = type(exc).__name__
    return text if len(text) <= limit else text[:limit] + '...'


def register_error_handlers(app):
    """Catch what the handlers did not.

    Registered on ``500`` rather than on ``Exception``. An ``Exception``
    handler is found before Flask applies ``PROPAGATE_EXCEPTIONS``, so it
    swallows the exception in TESTING and DEBUG too, turning a real test
    failure into a tidy 500 and hiding it. A 500 handler is bypassed in those
    modes, which is the documented behaviour worth keeping.

    ``HTTPException`` keeps its own status and its own headers. It is built
    from ``error.get_response()`` and only the body is replaced, so ``Allow``
    on a 405, ``Retry-After`` on a 429 and ``WWW-Authenticate`` on a 401
    survive. Rebuilding the response from scratch would drop them.
    """
    from werkzeug.exceptions import HTTPException

    @app.errorhandler(HTTPException)
    def _http_exception(error):
        response = error.get_response()
        response.data = jsonify({
            'error': error.description or error.name,
            'status': error.code,
        }).get_data()
        response.content_type = 'application/json'
        return response

    @app.errorhandler(500)
    def _unhandled(error):
        # Flask hands the 500 handler an InternalServerError wrapping the real
        # cause; the wrapper alone says nothing useful in a log.
        original = getattr(error, 'original_exception', None) or error
        return safe_error('Something went wrong on our end', original)
