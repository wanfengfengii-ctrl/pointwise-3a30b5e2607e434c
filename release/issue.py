import json
from dataclasses import dataclass

from editing.audition import resolve_audition
from release.receipt import find_receipt_by_request, store_first_receipt
from trials.common import (
    PHASE_CANCELLED,
    PHASE_FAILED,
    PHASE_ISSUED,
    PHASE_READY,
)
from workshop import WorkshopError, identifier


@dataclass(frozen=True)
class IssuedFilm:
    id: int
    audition_id: int
    seal_id: int
    program_id: int
    shift: str
    start: int
    stop: int
    samples: tuple[int, ...]


def init_films(db):
    db.execute('''
        CREATE TABLE IF NOT EXISTS films (
            id INTEGER PRIMARY KEY,
            audition_id INTEGER NOT NULL REFERENCES auditions(id),
            seal_id INTEGER NOT NULL REFERENCES seals(id),
            program_id INTEGER NOT NULL REFERENCES programs(id),
            shift TEXT NOT NULL REFERENCES shifts(name),
            start INTEGER NOT NULL,
            stop INTEGER NOT NULL CHECK (stop > start),
            samples TEXT NOT NULL
        )
    ''')


def issue_film(db, request_id, audition_id):
    identifier(audition_id, 'audition_id')
    audition = resolve_audition(db, audition_id)
    if audition.samples is None:
        raise WorkshopError('mix_undetermined', 'The whole excerpt cannot be determined', 409,
                            audition_id=audition.id, uncertain_positions=audition.uncertain_positions)
    trial = _resolve_trial(db, audition_id)
    existing = find_receipt_by_request(db, request_id)
    if existing is not None:
        if existing.audition_id != audition_id:
            raise WorkshopError('request_conflict', 'Request already signed a different audition', 409)
        return get_issued_film(db, existing.film_id), existing
    # A registered trial governs every request id for this audition, including the
    # once-only first signing, so its guard runs before creating any new film.
    if trial is not None:
        _guard_trial(db, trial)
    cursor = db.execute('''
        INSERT INTO films (audition_id, seal_id, program_id, shift, start, stop, samples)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', (audition.id, audition.seal_id, audition.program_id, audition.shift,
          audition.start, audition.stop, json.dumps(audition.samples)))
    film = get_issued_film(db, cursor.lastrowid)
    receipt = store_first_receipt(db, request_id, film.id, audition.id, audition.shift)
    if trial is not None:
        from trials.desk import mark_issued

        mark_issued(db, trial.id, film.id)
    return film, receipt


def _resolve_trial(db, audition_id):
    try:
        from trials.desk import find_trial_for_audition
    except ImportError:
        return None
    return find_trial_for_audition(db, audition_id)


def _guard_trial(db, trial):
    if trial.phase == PHASE_CANCELLED:
        raise WorkshopError('trial_cancelled',
                            'A cancelled film trial can never be issued', 409, trial_id=trial.id)
    if trial.phase == PHASE_FAILED:
        raise WorkshopError('trial_saturated',
                            'The named seal contains a -10 or 10 meter sample', 409,
                            trial_id=trial.id)
    if trial.phase == PHASE_ISSUED:
        raise WorkshopError('trial_already_issued',
                            'The registered audition already has its one first signing', 409,
                            trial_id=trial.id)
    if trial.evidence is None:
        from trials.desk import store_evidence, verify_trial_evidence

        evidence, saturated = verify_trial_evidence(db, trial)
        store_evidence(db, trial.id, evidence, saturated)
        if saturated:
            # The failure conclusion itself is the durable result of this request;
            # commit it before returning the 409 so later queries show the verdict.
            db.commit()
            raise WorkshopError('trial_saturated',
                                'The named seal contains a -10 or 10 meter sample', 409,
                                trial_id=trial.id)


def get_issued_film(db, film_id):
    identifier(film_id, 'film_id')
    row = db.execute('SELECT * FROM films WHERE id = ?', (film_id,)).fetchone()
    if row is None:
        raise WorkshopError('film_not_found', 'Issued film not found', 404)
    fields = dict(row)
    fields['samples'] = tuple(json.loads(fields['samples']))
    return IssuedFilm(**fields)
