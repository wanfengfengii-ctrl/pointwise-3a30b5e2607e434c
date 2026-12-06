import json
import os

from workshop import WorkshopError

CUTOFF_OFFER = 'offer'
CUTOFF_PLAYOUT = 'playout'
CUTOFFS = (CUTOFF_OFFER, CUTOFF_PLAYOUT)

PHASE_REGISTERED = 'registered'
PHASE_PENDING = 'pending'
PHASE_READY = 'ready'
PHASE_CANCELLED = 'cancelled'
PHASE_FAILED = 'failed'
PHASE_ISSUED = 'issued'

CLAIM_CANCELLED = 'cancelled'


class PendingWorkshop(WorkshopError):
    """A request whose result still has to be confirmed with the peer (HTTP 202)."""

    def __init__(self, message, payload):
        super().__init__('pending_confirmation', message, 202)
        self.payload = payload or {}


def role():
    return os.environ.get('WORKSHOP_TRIAL_ROLE')


def peer_base():
    return os.environ.get('WORKSHOP_TRIAL_PEER')


def cutoff_policy():
    value = os.environ.get('WORKSHOP_TRIAL_CUTOFF', CUTOFF_OFFER)
    if value not in CUTOFFS:
        raise WorkshopError('invalid_cutoff', f'Unknown trial cutoff policy {value!r}', 500)
    return value


def positive_field(payload, name):
    """Structural validation of a positive integer request field."""
    value = payload.get(name)
    if type(value) is not int or value < 1:
        raise WorkshopError('invalid_request', f'{name} must be a positive integer', 400)
    return value


def text_field(payload, name):
    value = payload.get(name)
    if type(value) is not str or not value.strip():
        raise WorkshopError('invalid_request', f'{name} must be nonempty text', 400)
    return value


def load_json(value, default=None):
    if value is None:
        return default
    return json.loads(value)
