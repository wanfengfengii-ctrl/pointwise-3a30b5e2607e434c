import json
from dataclasses import dataclass

from editing.audition import resolve_audition
from release.receipt import get_first_receipt
from trials.common import (
    CLAIM_CANCELLED,
    PHASE_CANCELLED,
    PHASE_FAILED,
    PHASE_ISSUED,
    PHASE_PENDING,
    PHASE_READY,
    PHASE_REGISTERED,
    PendingWorkshop,
    cutoff_policy,
    load_json,
    positive_field,
    text_field,
)
from trials.ledger import ledged, init_request_ledger
from trials.peer import PeerUnavailable, peer_post
from workshop import WorkshopError, identifier


@dataclass(frozen=True)
class FilmTrial:
    id: int
    audition_id: int
    station_id: int
    phase: str
    cutoff: str
    start: int
    stop: int
    samples: tuple[int, ...]
    evidence: dict | None
    receipt: dict | None


def init_film_trials(db):
    init_request_ledger(db)
    db.execute('''
        CREATE TABLE IF NOT EXISTS film_trials (
            id INTEGER PRIMARY KEY,
            audition_id INTEGER NOT NULL UNIQUE,
            station_id INTEGER NOT NULL,
            phase TEXT NOT NULL CHECK (phase IN (
                'registered', 'pending', 'ready', 'cancelled', 'failed', 'issued'
            )),
            cutoff TEXT NOT NULL,
            start INTEGER NOT NULL,
            stop INTEGER NOT NULL,
            samples TEXT NOT NULL,
            evidence TEXT,
            receipt_film_id INTEGER
        )
    ''')


def _row_to_view(db, row):
    evidence = load_json(row['evidence'])
    receipt = None
    if row['receipt_film_id'] is not None:
        receipt = get_first_receipt(db, row['receipt_film_id'])
    return FilmTrial(
        id=row['id'], audition_id=row['audition_id'], station_id=row['station_id'],
        phase=row['phase'], cutoff=row['cutoff'], start=row['start'], stop=row['stop'],
        samples=tuple(json.loads(row['samples'])), evidence=evidence,
        receipt=None if receipt is None else {
            'id': receipt.id, 'request_id': receipt.request_id, 'film_id': receipt.film_id,
            'audition_id': receipt.audition_id, 'shift': receipt.shift,
        },
    )


def get_film_trial(db, trial_id):
    identifier(trial_id, 'trial_id')
    row = db.execute('SELECT * FROM film_trials WHERE id = ?', (trial_id,)).fetchone()
    if row is None:
        raise WorkshopError('trial_not_found', 'Film trial not found', 404)
    return _row_to_view(db, row)


def _find_by_audition(db, audition_id):
    return db.execute('SELECT * FROM film_trials WHERE audition_id = ?',
                      (audition_id,)).fetchone()


def register_trial(db, request_id, audition_id, station_id):
    audition = resolve_audition(db, audition_id)
    if audition.samples is None:
        raise WorkshopError('audition_undetermined',
                            'Only a determinate audition can be registered for trial', 409,
                            audition_id=audition.id,
                            uncertain_positions=list(audition.uncertain_positions))
    already_issued = db.execute(
        'SELECT 1 FROM films WHERE audition_id = ?', (audition_id,),
    ).fetchone() is not None
    if already_issued:
        raise WorkshopError('audition_already_issued',
                            'A signed audition cannot open another film trial', 409)
    duplicate = _find_by_audition(db, audition_id)
    if duplicate is not None:
        raise WorkshopError('trial_already_registered',
                            'Each audition registers at most one film trial', 409,
                            trial_id=duplicate['id'])
    cursor = db.execute('''
        INSERT INTO film_trials
            (audition_id, station_id, phase, cutoff, start, stop, samples)
        VALUES (?, ?, 'registered', ?, ?, ?, ?)
    ''', (audition_id, station_id, cutoff_policy(), audition.start, audition.stop,
          json.dumps(list(audition.samples))))
    return get_film_trial(db, cursor.lastrowid)


def _set_phase(db, trial_id, phase):
    db.execute('UPDATE film_trials SET phase = ? WHERE id = ?', (phase, trial_id))


def offer_trial(db, request_id, trial_id):
    trial = get_film_trial(db, trial_id)
    if trial.phase == PHASE_CANCELLED:
        raise WorkshopError('trial_cancelled',
                            'A cancelled trial can no longer be offered', 409)
    if trial.phase in (PHASE_READY, PHASE_FAILED, PHASE_ISSUED):
        return trial
    payload = {
        'request_id': request_id,
        'trial_id': trial.id,
        'audition_id': trial.audition_id,
        'station_id': trial.station_id,
        'start': trial.start,
        'stop': trial.stop,
        'samples': list(trial.samples),
    }
    _set_phase(db, trial.id, PHASE_PENDING)
    try:
        peer_post('/internal/trial-claims', payload)
    except PeerUnavailable as exc:
        # The pending phase itself is the durable result while confirmation is outstanding.
        db.commit()
        raise PendingWorkshop(
            'The recording station has not confirmed the claim yet',
            _trial_public_fields(get_film_trial(db, trial.id))) from exc
    except WorkshopError:
        db.rollback()
        raise
    _set_phase(db, trial.id, PHASE_READY)
    return get_film_trial(db, trial.id)


def cancel_trial(db, request_id, trial_id):
    trial = get_film_trial(db, trial_id)
    if trial.phase == PHASE_CANCELLED:
        return trial
    if trial.phase in (PHASE_FAILED, PHASE_ISSUED):
        raise WorkshopError('trial_not_cancellable',
                            'A failed or issued trial cannot be cancelled', 409)
    if trial.phase == PHASE_REGISTERED:
        _set_phase(db, trial.id, PHASE_CANCELLED)
        return get_film_trial(db, trial.id)
    if trial.cutoff == 'offer':
        # An accepted claim is the published cutoff: a claim cannot be withdrawn.
        raise WorkshopError('cancel_cutoff_passed',
                            'The claim is already signed out and the cutoff policy is offer', 409)
    payload = {'request_id': request_id, 'trial_id': trial.id}
    _set_phase(db, trial.id, PHASE_PENDING)
    try:
        result = peer_post('/internal/trial-cancellations', payload)
    except PeerUnavailable as exc:
        db.commit()
        raise PendingWorkshop(
            'The recording station has not confirmed the cancellation yet',
            _trial_public_fields(get_film_trial(db, trial.id))) from exc
    except WorkshopError:
        db.rollback()
        raise
    if result.get('state') == CLAIM_CANCELLED:
        _set_phase(db, trial.id, PHASE_CANCELLED)
        return get_film_trial(db, trial.id)
    raise WorkshopError('cancel_cutoff_passed',
                        'The first playout already happened, so the trial cannot be cancelled', 409)


def verify_trial_evidence(db, trial):
    """Fetch and verify the named whole-span seal from the recording station."""
    try:
        report = peer_post('/internal/trial-evidence', {'trial_id': trial.id})
    except PeerUnavailable as exc:
        raise PendingWorkshop(
            'The recording station has not confirmed the named trial evidence yet',
            _trial_public_fields(trial)) from exc
    except WorkshopError as exc:
        if exc.code == 'trial_not_found':
            raise PendingWorkshop(
                'The recording station has not claimed this trial yet',
                _trial_public_fields(trial)) from exc
        raise
    expected_length = trial.stop - trial.start
    claim = report.get('claim') or {}
    run = report.get('run') or {}
    readback = report.get('readback') or {}
    seal = report.get('seal')
    if claim.get('state') == CLAIM_CANCELLED:
        raise WorkshopError('trial_cancelled', 'The recording station holds a cancelled claim', 409)
    if seal is None:
        raise PendingWorkshop(
            'The named trial has no complete sealed evidence yet',
            _trial_public_fields(trial))
    provenance = seal.get('provenance') or {}
    meter = seal.get('meter')
    actual = seal.get('actual')
    # The sealed actual is authoritative; a still-present temporary readback must match it
    # (the readback may have been retired normally after sealing).
    readback_matches = not readback or readback.get('samples') == actual
    checks = (
        claim.get('trial_id') == trial.id
        and claim.get('audition_id') == trial.audition_id
        and provenance.get('trial_id') == trial.id
        and provenance.get('audition_id') == trial.audition_id
        and provenance.get('station_id') == trial.station_id
        and run.get('station_id') == trial.station_id
        and seal.get('start') == trial.start and seal.get('stop') == trial.stop
        and run.get('start') == trial.start and run.get('stop') == trial.stop
        and (not readback or (readback.get('start') == trial.start
                              and readback.get('stop') == trial.stop))
        and isinstance(meter, list) and len(meter) == expected_length
        and isinstance(actual, list) and len(actual) == expected_length
        and readback_matches
    )
    if not checks:
        raise WorkshopError('trial_evidence_mismatch',
                            'The named seal does not cover the original trial interval', 409)
    evidence = {
        'trial_id': trial.id,
        'audition_id': trial.audition_id,
        'station_id': trial.station_id,
        'run_id': provenance['run_id'],
        'seal_id': seal['id'],
        'start': trial.start,
        'stop': trial.stop,
        'actual': list(actual),
        'meter': list(meter),
    }
    saturated = any(value <= -10 or value >= 10 for value in meter)
    return evidence, saturated


def _trial_public_fields(trial):
    return {
        'trial_id': trial.id,
        'audition_id': trial.audition_id,
        'station_id': trial.station_id,
        'phase': trial.phase,
        'cutoff': trial.cutoff,
        'start': trial.start,
        'stop': trial.stop,
        'samples': list(trial.samples),
        'evidence': trial.evidence,
        'receipt': trial.receipt,
    }


def store_evidence(db, trial_id, evidence, saturated):
    db.execute('UPDATE film_trials SET evidence = ?, phase = ? WHERE id = ?',
               (json.dumps(evidence), PHASE_FAILED if saturated else PHASE_READY, trial_id))


def mark_issued(db, trial_id, film_id):
    db.execute('UPDATE film_trials SET phase = ?, receipt_film_id = ? WHERE id = ?',
               (PHASE_ISSUED, film_id, trial_id))


def find_trial_for_audition(db, audition_id):
    row = _find_by_audition(db, audition_id)
    return None if row is None else _row_to_view(db, row)


def trial_for_film(db, film):
    row = db.execute('SELECT * FROM film_trials WHERE receipt_film_id = ?', (film.id,)).fetchone()
    if row is None:
        return None
    return _row_to_view(db, row)


def parse_register_payload(payload):
    return {
        'request_id': text_field(payload, 'request_id'),
        'audition_id': positive_field(payload, 'audition_id'),
        'station_id': positive_field(payload, 'station_id'),
    }


def parse_trial_payload(payload):
    return {
        'request_id': text_field(payload, 'request_id'),
        'trial_id': positive_field(payload, 'trial_id'),
    }


def _replay_trial(db, stored):
    return get_film_trial(db, stored['id'])


register_trial = ledged('POST /film-trials', register_trial, replay=_replay_trial)
offer_trial = ledged('POST /film-trials/offer', offer_trial, replay=_replay_trial)
cancel_trial = ledged('POST /film-trials/cancel', cancel_trial, replay=_replay_trial)
