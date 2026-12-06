import json
from dataclasses import asdict, dataclass

from monitor.playout import get_monitor_run, init_playouts
from monitor.readback import init_readbacks, read_actual, save_readback
from monitor.station import get_station
from program.alignment import Excerpt
from seal.lookup import get_seal_for_take
from trials.common import (
    CLAIM_CANCELLED,
    positive_field,
    text_field,
)
from trials.ledger import init_request_ledger, ledged
from workshop import WorkshopError, identifier


@dataclass(frozen=True)
class TrialClaim:
    trial_id: int
    audition_id: int
    station_id: int
    start: int
    stop: int
    samples: tuple[int, ...]
    state: str
    run_id: int | None


def init_trial_claims(db):
    init_request_ledger(db)
    init_playouts(db)
    init_readbacks(db)
    db.execute('''
        CREATE TABLE IF NOT EXISTS trial_claims (
            trial_id INTEGER PRIMARY KEY,
            audition_id INTEGER NOT NULL,
            station_id INTEGER NOT NULL,
            start INTEGER NOT NULL,
            stop INTEGER NOT NULL CHECK (stop > start),
            samples TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('claimed', 'cancelled')),
            run_id INTEGER UNIQUE REFERENCES monitor_runs(id)
        )
    ''')


def _row_to_claim(row):
    if row is None:
        return None
    return TrialClaim(
        trial_id=row['trial_id'], audition_id=row['audition_id'],
        station_id=row['station_id'], start=row['start'], stop=row['stop'],
        samples=tuple(json.loads(row['samples'])), state=row['state'],
        run_id=row['run_id'],
    )


def get_trial_claim(db, trial_id):
    identifier(trial_id, 'trial_id')
    row = db.execute('SELECT * FROM trial_claims WHERE trial_id = ?', (trial_id,)).fetchone()
    if row is None:
        raise WorkshopError('trial_not_found',
                            'The recording station has never seen this trial', 404)
    return _row_to_claim(row)


def claim_for_run(db, run_id):
    row = db.execute('SELECT * FROM trial_claims WHERE run_id = ?', (run_id,)).fetchone()
    return _row_to_claim(row)


def accept_claim(db, request_id, trial_id, audition_id, station_id, start, stop, samples):
    get_station(db, station_id)
    if type(start) is not int or type(stop) is not int or stop <= start:
        raise WorkshopError('invalid_request', 'start and stop must form a nonempty integer interval', 400)
    if (not isinstance(samples, list) or not samples
            or any(type(value) is not int for value in samples)
            or len(samples) != stop - start):
        raise WorkshopError('invalid_request',
                            'samples must be an integer array matching the trial interval', 400)
    existing = db.execute('SELECT * FROM trial_claims WHERE trial_id = ?',
                          (trial_id,)).fetchone()
    if existing is not None:
        if existing['state'] == CLAIM_CANCELLED:
            raise WorkshopError('trial_cancelled',
                                'A cancelled trial can never be claimed again', 409)
        if (existing['audition_id'] != audition_id
                or existing['station_id'] != station_id
                or existing['start'] != start or existing['stop'] != stop
                or json.loads(existing['samples']) != samples):
            raise WorkshopError('request_conflict',
                                'The trial was already claimed with different parameters', 409)
        return _row_to_claim(existing)
    db.execute('''
        INSERT INTO trial_claims
            (trial_id, audition_id, station_id, start, stop, samples, state, run_id)
        VALUES (?, ?, ?, ?, ?, ?, 'claimed', NULL)
    ''', (trial_id, audition_id, station_id, start, stop, json.dumps(samples)))
    return get_trial_claim(db, trial_id)


def accept_cancellation(db, request_id, trial_id):
    claim = get_trial_claim(db, trial_id)
    if claim.run_id is not None:
        return {'trial_id': trial_id, 'state': 'played'}
    db.execute("UPDATE trial_claims SET state = 'cancelled' WHERE trial_id = ?", (trial_id,))
    return {'trial_id': trial_id, 'state': CLAIM_CANCELLED}


def _hidden_program(db, claim):
    """Create a draft/frozen program holding the audition samples inside this node."""
    name = f'film-trial-{claim.trial_id}'
    cursor = db.execute(
        'INSERT INTO drafts (name, revision, start, stop, samples) VALUES (?, 1, ?, ?, ?)',
        (name, claim.start, claim.stop, json.dumps(list(claim.samples))),
    )
    draft_id = cursor.lastrowid
    cursor = db.execute('''
        INSERT INTO programs (draft_id, revision, start, stop, samples)
        VALUES (?, 1, ?, ?, ?)
    ''', (draft_id, claim.start, claim.stop, json.dumps(list(claim.samples))))
    return cursor.lastrowid


def play_trial_run(db, request_id, trial_id):
    claim = get_trial_claim(db, trial_id)
    if claim.state == CLAIM_CANCELLED:
        raise WorkshopError('trial_cancelled',
                            'A cancelled trial must never produce a playout', 409)
    if claim.run_id is not None:
        raise WorkshopError('trial_run_exists',
                            'Each named trial produces exactly one playout attempt', 409,
                            run_id=claim.run_id)
    program_id = _hidden_program(db, claim)
    cursor = db.execute('''
        INSERT INTO monitor_runs (station_id, program_id, start, stop, planned_offset)
        VALUES (?, ?, ?, ?, ?)
    ''', (claim.station_id, program_id, claim.start, claim.stop, json.dumps(0)))
    run_id = cursor.lastrowid
    # Zero effective offset: send the audition's own samples with no shift.
    readback = save_readback(db, run_id, Excerpt(claim.start, claim.stop, claim.samples))
    db.execute('UPDATE trial_claims SET run_id = ? WHERE trial_id = ?', (run_id, trial_id))
    run = get_monitor_run(db, run_id)
    return {
        'trial_id': trial_id,
        'audition_id': claim.audition_id,
        'run': {
            'id': run.id, 'station_id': run.station_id, 'start': run.start, 'stop': run.stop,
        },
        'readback': {
            'run_id': readback.run_id, 'start': readback.start, 'stop': readback.stop,
            'samples': list(readback.samples),
        },
    }


def trial_evidence(db, trial_id):
    claim = get_trial_claim(db, trial_id)
    body = {
        'claim': {
            'trial_id': claim.trial_id, 'audition_id': claim.audition_id,
            'station_id': claim.station_id, 'state': claim.state,
            'start': claim.start, 'stop': claim.stop,
        },
        'run': None,
        'readback': None,
        'seal': None,
    }
    if claim.run_id is None:
        return body
    run = get_monitor_run(db, claim.run_id)
    body['run'] = {
        'id': run.id, 'station_id': run.station_id, 'start': run.start, 'stop': run.stop,
    }
    try:
        readback = read_actual(db, claim.run_id)
    except WorkshopError as exc:
        if exc.code != 'readback_not_found':
            raise
    else:
        body['readback'] = {
            'run_id': readback.run_id, 'start': readback.start, 'stop': readback.stop,
            'samples': list(readback.samples),
        }
    take_row = db.execute('SELECT id FROM takes WHERE run_id = ?',
                          (claim.run_id,)).fetchone()
    if take_row is not None:
        seal = get_seal_for_take(db, take_row['id'])
        if seal is not None:
            body['seal'] = {
                'id': seal.id,
                'start': seal.start,
                'stop': seal.stop,
                'meter': list(seal.meter),
                'actual': list(seal.actual),
                'provenance': asdict(seal.provenance),
            }
    return body


def parse_claim_payload(payload):
    return {
        'request_id': text_field(payload, 'request_id'),
        'trial_id': positive_field(payload, 'trial_id'),
        'audition_id': positive_field(payload, 'audition_id'),
        'station_id': positive_field(payload, 'station_id'),
        'start': _integer(payload, 'start'),
        'stop': _integer(payload, 'stop'),
        'samples': _integer_array(payload, 'samples'),
    }


def parse_trial_payload(payload):
    return {
        'request_id': text_field(payload, 'request_id'),
        'trial_id': positive_field(payload, 'trial_id'),
    }


def _integer(payload, name):
    value = payload.get(name)
    if type(value) is not int:
        raise WorkshopError('invalid_request', f'{name} must be an integer', 400)
    return value


def _integer_array(payload, name):
    value = payload.get(name)
    if not isinstance(value, list) or any(type(item) is not int for item in value):
        raise WorkshopError('invalid_request', f'{name} must be an integer array', 400)
    return value


def _replay_claim(db, stored):
    return get_trial_claim(db, stored['trial_id'])


def _replay_cancel(db, stored):
    return {'trial_id': stored['trial_id'], 'state': stored['state']}


def _replay_playout(db, stored):
    claim = get_trial_claim(db, stored['trial_id'])
    run = get_monitor_run(db, claim.run_id)
    try:
        readback = read_actual(db, claim.run_id)
        readback_body = {
            'run_id': readback.run_id, 'start': readback.start, 'stop': readback.stop,
            'samples': list(readback.samples),
        }
    except WorkshopError as exc:
        if exc.code != 'readback_not_found':
            raise
        readback_body = stored['readback']
    return {
        'trial_id': claim.trial_id,
        'audition_id': claim.audition_id,
        'run': {
            'id': run.id, 'station_id': run.station_id, 'start': run.start, 'stop': run.stop,
        },
        'readback': readback_body,
    }


accept_claim = ledged('POST /internal/trial-claims', accept_claim, replay=_replay_claim)
accept_cancellation = ledged('POST /internal/trial-cancellations', accept_cancellation,
                             replay=_replay_cancel)
play_trial_run = ledged('POST /trial-runs', play_trial_run, replay=_replay_playout)
