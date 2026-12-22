"""Callback URLs as the AI agents hand them out: naming the call, with the
token the backend minted for it."""
from app.utils.url_utils import call_context_token


def for_call(path, call_id):
    return f"{path}?call_db_id={call_id}&ctk={call_context_token(str(call_id))}"
