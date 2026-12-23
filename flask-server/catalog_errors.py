"""Shared catalog identifier validation and provider error classification."""

def _upstream_status(error):
    """Best-effort HTTP status extraction from ytmusicapi/http clients."""
    response = getattr(error, 'response', None)
    for candidate in (
            getattr(error, 'status_code', None),
            getattr(error, 'status', None),
            getattr(response, 'status_code', None),
            getattr(response, 'status', None),
            getattr(error, 'code', None)):
        try:
            if candidate is not None:
                return int(candidate)
        except (TypeError, ValueError):
            continue
    return None


def _is_missing_entity(error, needles):
    """Recognize an upstream miss without exposing provider error text."""
    if _upstream_status(error) in (400, 404):
        return True
    lowered = str(error or '').lower()
    return any(needle in lowered for needle in needles)


def _is_auth_error(error):
    """Recognize ytmusicapi / YouTube auth-shaped upstream errors.

    Must run BEFORE the missing-entity classifier everywhere: an auth message
    has to surface as 401 (triggering the SPA's auth gate), never as a 404
    that would send the client into its not-found fallback loop.
    """
    if _upstream_status(error) == 401:
        return True
    message = str(error or '').lower()
    return any(needle in message for needle in (
        '401', 'unauthorized', 'authentication required',
        'invalid credentials', 'please sign in'))


def _detail_id_has_known_shape(entity, value):
    """Reject clearly wrong detail IDs after the API request reaches Flask.

    Playlist IDs from YouTube Music are not limited to one prefix: custom
    playlists may be opaque IDs, while browse payloads may include VL-wrapped
    IDs. Keep this guard strict only for the entity types whose IDs are
    unambiguous; let playlist IDs reach ytmusicapi so normal playlists keep
    working and provider responses decide whether they are missing.
    """
    value = (value or '').strip().upper()
    prefixes = {
        'album': ('MPRE', 'OLAK'),
        'artist': ('UC',),
    }
    if entity == 'playlist':
        return bool(value)
    return bool(value) and value.startswith(prefixes.get(entity, ()))
