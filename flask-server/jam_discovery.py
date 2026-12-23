"""Public-only Jam discovery. No host credentials or listening history."""
import logging
import time

import home_feed

logger = logging.getLogger(__name__)


def _jam_chart_items(raw_items):
    items = []
    for raw in raw_items or []:
        item = home_feed.normalize_track(raw)
        if not item:
            continue
        # These are public catalog tracks; account-writing actions remain off.
        item['capabilities'] = {
            'play': True,
            'like': False,
            'queue': False,
            'playlist': False,
        }
        items.append(item)
    return items[:24]


def _jam_public_home_items(raw_items):
    """Normalize anonymous YouTube Music Home items for the guest feed.

    Public Home is the fallback when regional Charts are unavailable. Cards
    retain their public album/artist/playlist targets, but no account-writing
    capability is exposed.
    """
    items = []
    for raw in raw_items or []:
        item = home_feed.normalize_home_item(raw)
        if not item or not (item.get('play') or {}).get('videoId') and not (item.get('play') or {}).get('playlistId'):
            continue
        item['capabilities'] = {
            'play': True,
            'like': False,
            'queue': False,
            'playlist': False,
        }
        items.append(item)
    return items[:24]


def build_india_home(public_client):
    """Build a public, anonymous, India-only discovery feed.

    This never calls the authenticated YTMusic client and never reads local
    history, likes, playlists, or any other host preference signal.
    """
    shelves = []
    try:
        charts = public_client().get_charts('IN') or {}
        for key, shelf_id, title, layout in (
                ('songs', 'india-top-songs', 'Top songs in India', 'cards'),
                ('videos', 'india-music-videos', 'Popular music videos in India', 'wide_cards')):
            section = charts.get(key) or {}
            items = _jam_chart_items(section.get('items') or [])
            if not items:
                continue
            shelves.append({
                'id': shelf_id,
                'title': title,
                'subtitle': 'Anonymous recommendations · India',
                'layout': layout,
                'source': 'public_india_charts',
                'actions': {'playAll': False, 'showAll': False},
                'filters': ['all'],
                'items': items,
            })
    except Exception:
        # A charts failure (e.g. YouTube blocking the anonymous request) must
        # not prevent the public-home fallback below from running.
        logger.warning('anonymous India jam charts failed, trying public home', exc_info=True)

    # Charts are occasionally empty from YouTube Music's anonymous endpoint.
    # Public Home remains anonymous and gives a Jam usable discovery shelves
    # instead of leaving the shared main UI with an empty-state screen.
    if not shelves:
        try:
            home_sections = public_client().get_home(limit=40) or []
        except Exception:
            logger.warning('anonymous public home failed for jam feed', exc_info=True)
            home_sections = []
        for index, section in enumerate(home_sections):
            items = _jam_public_home_items(section.get('contents') or [])
            if not items:
                continue
            shelves.append({
                'id': f'public-home-{index}',
                'title': str(section.get('title') or 'Popular on YouTube Music'),
                'subtitle': 'Public music discovery',
                'layout': 'cards',
                'source': 'public_youtube_home',
                'actions': {'playAll': False, 'showAll': False},
                'filters': ['all'],
                'items': items,
            })
    return {
        'schemaVersion': home_feed.SCHEMA_VERSION,
        'generatedAt': int(time.time()),
        'partial': False,
        'stale': False,
        'filters': [{'id': 'all', 'label': 'All'}],
        'shelves': shelves,
    }
