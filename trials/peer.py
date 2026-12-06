import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from workshop import WorkshopError


class PeerUnavailable(Exception):
    """Raised when the other workshop node cannot be reached over HTTP."""


def peer_post(path, payload):
    """POST JSON to the peer node.

    Returns the decoded JSON body on a 2xx response. Raises ``PeerUnavailable``
    when the connection fails and ``WorkshopError`` for a delivered error body.
    """
    from trials.common import peer_base

    base = peer_base()
    if not base:
        raise PeerUnavailable('peer address is not configured')
    request = Request(
        base + path,
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
    )
    try:
        with urlopen(request, timeout=8) as response:
            return json.load(response)
    except HTTPError as error:
        with error:
            body = json.load(error)
        problem = body.get('error', {}) if isinstance(body, dict) else {}
        if isinstance(problem, str):
            # The loopback relay reports offline upstreams with a plain string.
            raise PeerUnavailable(problem)
        raise WorkshopError(problem.get('code', 'peer_error'),
                            problem.get('message', 'The peer node refused the request'),
                            error.code, **{k: v for k, v in problem.items()
                                           if k not in ('code', 'message')})
    except (URLError, OSError, ValueError, json.JSONDecodeError) as exc:
        raise PeerUnavailable(str(exc)) from exc
