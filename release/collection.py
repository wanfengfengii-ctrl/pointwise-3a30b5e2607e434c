from release.issue import get_issued_film
from release.receipt import get_first_receipt


def collect_film(db, film_id):
    film = get_issued_film(db, film_id)
    receipt = get_first_receipt(db, film.id)
    try:
        from trials.desk import trial_for_film
    except ImportError:
        trial = None
    else:
        trial = trial_for_film(db, film)
    result = {'film': film, 'receipt': receipt}
    if trial is not None and trial.evidence is not None:
        result['evidence'] = trial.evidence
    return result
