import functools
import inspect
import json

from workshop import WorkshopError


def init_request_ledger(db):
    db.execute('''
        CREATE TABLE IF NOT EXISTS trial_request_ledger (
            endpoint TEXT NOT NULL,
            request_id TEXT NOT NULL,
            params TEXT NOT NULL,
            response TEXT NOT NULL,
            PRIMARY KEY (endpoint, request_id)
        )
    ''')


def ledged(endpoint, fn, replay=None):
    """Wrap a write handler with request-id idempotency.

    A successful (HTTP 200) response is stored keyed by ``(endpoint, request_id)``.
    The same id with the same parameters replays the stored response after a lost
    answer or a restart; the same id with different parameters conflicts. Pending
    (202) and error responses are not stored, so the business flow can continue.

    ``replay`` optionally rebuilds the handler's native return value from the
    stored JSON body and the database connection.
    """
    parameter_names = [name for name in inspect.signature(fn).parameters
                       if name != 'db']

    @functools.wraps(fn)
    def wrapper(db, *args, **kwargs):
        bound = dict(kwargs)
        for name, value in zip(parameter_names, args):
            bound[name] = value
        request_id = bound['request_id']
        encoded = json.dumps(bound, sort_keys=True, default=_json_default)
        row = db.execute(
            'SELECT params, response FROM trial_request_ledger WHERE endpoint = ? AND request_id = ?',
            (endpoint, request_id),
        ).fetchone()
        if row is not None:
            if row['params'] != encoded:
                raise WorkshopError('request_conflict',
                                    'The request id was already accepted with different parameters',
                                    409)
            stored = json.loads(row['response'])
            return stored if replay is None else replay(db, stored)
        result = fn(db, **bound)
        db.execute(
            'INSERT INTO trial_request_ledger (endpoint, request_id, params, response) VALUES (?, ?, ?, ?)',
            (endpoint, request_id, encoded, json.dumps(result, default=_json_default)),
        )
        return result

    return wrapper


def _json_default(value):
    from dataclasses import asdict, is_dataclass

    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, tuple):
        return list(value)
    raise TypeError(f'Cannot serialize {type(value).__name__}')
