"""Normalize provider thumbnails and artist credits for catalog and playback."""

def _thumbnail_url(thumbnail):
    if isinstance(thumbnail, dict):
        return thumbnail.get('url', '')
    if isinstance(thumbnail, str):
        return thumbnail
    return ''


def _thumbnail_metadata(thumbnail):
    if isinstance(thumbnail, dict):
        return thumbnail
    url = _thumbnail_url(thumbnail)
    if not url:
        return None
    return {'url': url, 'width': 0, 'height': 0}


_GENERIC_ARTIST_LABELS = frozenset({
    'release', 'releases', 'album', 'song', 'music', 'video',
})


def _clean_artist_credit(value):
    """Return a real artist credit, not a generic YouTube metadata label."""
    artist = str(value or '').strip()
    # Check the suffix without its leading space: stripping the whole string
    # first (as a previous version did) eats that leading space off an artist
    # name that is *only* "- Topic" (e.g. a channel literally named " - Topic"),
    # so `artist.endswith(' - Topic')` would miss it after the strip. Slicing
    # off the space-less "- Topic" always matches regardless of what preceded it.
    if artist.endswith('- Topic'):
        artist = artist[:-len('- Topic')].strip()
    return '' if artist.casefold() in _GENERIC_ARTIST_LABELS else artist


def _artist_credit_from_list(artists, fallback=''):
    """Join a ytmusicapi 'artists' list into a display credit, dropping any
    entry that's a "- Topic" channel name or generic label (see
    _clean_artist_credit) instead of a real artist name. Search/radio/chart
    results can carry these -- most commonly on 'videos'-filter hits, where
    the parsed artist is really the uploading channel -- and joining them
    unfiltered is what shows the wrong artist for those tracks."""
    names = [cleaned for a in (artists or [])
             if isinstance(a, dict) and (cleaned := _clean_artist_credit(a.get('name')))]
    return " and ".join(names) if names else fallback


def _artist_entries_from_item(item, fallback_artist=''):
    """Return cleaned structured credits from a browser/catalog track item.

    Different YT Music responses call the channel identifier ``id``,
    ``browseId`` or ``channelId``. Keep all of those at the queue boundary so
    the now-playing page never has to guess an artist from display text.
    """
    raw_artists = item.get('artists') if isinstance(item, dict) else []
    entries = []
    fallback_id = str((item or {}).get('artist_id') or
                      (item or {}).get('artistId') or
                      (item or {}).get('channelId') or
                      (item or {}).get('channel_id') or '').strip()
    for raw in raw_artists or []:
        if isinstance(raw, str):
            name, artist_id = _clean_artist_credit(raw), ''
        elif isinstance(raw, dict):
            name = _clean_artist_credit(raw.get('name'))
            artist_id = str(raw.get('id') or raw.get('browseId') or
                             raw.get('channelId') or raw.get('channel_id') or '').strip()
        else:
            continue
        if name:
            entries.append({'name': name, 'id': artist_id})
    if entries and fallback_id and not any(entry['id'] for entry in entries):
        entries[0]['id'] = fallback_id
    if not entries:
        artist_id = fallback_id
        fallback = _clean_artist_credit(fallback_artist or (item or {}).get('artist'))
        if fallback:
            entries.append({'name': fallback, 'id': artist_id})
    return entries


def _track_artist_fields(item):
    """Normalize display + structured artist fields for queue snapshots."""
    item = item if isinstance(item, dict) else {}
    fallback = str(item.get('artist') or '').strip()
    entries = _artist_entries_from_item(item, fallback)
    artist = _artist_credit_from_list(entries, fallback=fallback)
    return artist, entries
