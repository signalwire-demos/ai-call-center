"""A caller's place in line (1 is the most urgent, 10 the least).

Every caller starts at their queue's default priority (Settings > Queues).
The AI's read of the urgency moves it two places when the caller's words made
it clear ('high' or 'low'; 'medium' is its "nothing stood out"), and a VIP
contact goes one place ahead. The AI does not set the number itself: it says
'medium' on nearly every call, so every caller would get 5, whatever the
queue's default.
"""

URGENCY_SHIFT = {'high': -2, 'low': 2}
VIP_SHIFT = -1


def call_priority(queue=None, urgency=None, contact=None):
    default = getattr(queue, 'default_priority', None)
    priority = default if default in range(1, 11) else 5
    priority += URGENCY_SHIFT.get(str(urgency or '').strip().lower(), 0)
    if contact is not None and getattr(contact, 'is_vip', False):
        priority += VIP_SHIFT
    return min(10, max(1, priority))
