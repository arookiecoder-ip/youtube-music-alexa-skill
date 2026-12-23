"""Build an idle-player mix from an account’s recent listens or public charts."""
import asyncio
import itertools
import logging
import random

logger = logging.getLogger(__name__)


# Well-known, durable YouTube Music videos used purely as radio *seeds* for the
# cold-start fallback (only reached when there's no history AND charts failed).
# Diverse mix of timeless global hits so at least some seeds work regardless of
# region changes or takedowns. get_radio_queue() (get_watch_playlist) is the same
# stable call used for real playback everywhere else in this app.
#   - dQw4w9WgXcQ  Rick Astley - Never Gonna Give You Up (global evergreen)
#   - kXYiU_JCYtU  Nirvana - Smells Like Teen Spirit
#   - fJ9rUzIMcZQ  Queen - Bohemian Rhapsody
#   - OPf0YbXqDm0  Mark Ronson - Uptown Funk
#   - 60ItHLz5WEA  Adele - Rolling in the Deep
#   - JGwWNGJdvx8  Ed Sheeran - Shape of You
#   - rhwO7C6jea8  Tones and I - Dance Monkey (global #1 in 56 countries)
_FALLBACK_SEED_IDS = [
    'dQw4w9WgXcQ', 'kXYiU_JCYtU', 'fJ9rUzIMcZQ',
    'OPf0YbXqDm0', '60ItHLz5WEA', 'JGwWNGJdvx8',
    'rhwO7C6jea8',
]


async def _get_fallback_queue(provider, exclude_ids):
    for seed in _FALLBACK_SEED_IDS:
        queue = await provider.get_radio_queue(seed)
        if queue:
            return [item for item in queue if item.get('video_id') not in exclude_ids]
    return []


async def build_mix(provider, history_client, valid_video_id):
    history = []
    if history_client:
        try:
            rows = await asyncio.to_thread(lambda: history_client().get_history())
            history = [{'video_id': row['videoId']} for row in rows[:50]
                       if isinstance(row, dict) and valid_video_id(row.get('videoId'))]
        except Exception:
            logger.info('History unavailable for recommendations, using charts')
    seen_ids = {e['video_id'] for e in history if e.get('video_id')}

    if not history:
        charts = await provider.get_charts_queue()
        pool = list(charts) if charts else await _get_fallback_queue(provider, seen_ids)
        random.shuffle(pool)
        return pool[:40]

    # Seed radios from *several* randomly chosen history tracks so the mix is
    # firmly grounded in what the user actually listens to (e.g. Indian music),
    # and yields enough tracks to fill the grid without falling through to the
    # generic fallback. More seeds also means a different mix each refresh.
    pool = [e['video_id'] for e in history if e.get('video_id')]
    random.shuffle(pool)
    # Bias toward recent history (first ~8), but pull up to 5 seeds total.
    recent = [e['video_id'] for e in history[:8] if e.get('video_id')]
    random.shuffle(recent)
    seeds = list(dict.fromkeys(recent[:3] + pool))[:5]

    # return_exceptions so one failed/raising seed radio doesn't abort the whole
    # build (which would return the stale cache — possibly a generic fallback).
    radios = await asyncio.gather(
        *[provider.get_radio_queue(s) for s in seeds], return_exceptions=True)
    radios = [r if isinstance(r, list) else None for r in radios]

    mixed, out_ids = [], set()
    # Interleave the radios so the list reads as one mixed feed rather than
    # seed-1's whole radio then seed-2's. zip_longest so a shorter/failed radio
    # on one side doesn't discard the others' results.
    for group in itertools.zip_longest(*[r or [] for r in radios]):
        for item in group:
            if not isinstance(item, dict):
                continue
            vid = item.get('video_id')
            if vid and vid not in out_ids:
                out_ids.add(vid)
                mixed.append(item)

    # Prefer genuinely new tracks (not already in history), then fill with
    # familiar ones from the same (user-grounded) radios.
    fresh = [i for i in mixed if i['video_id'] not in seen_ids]
    familiar = [i for i in mixed if i['video_id'] in seen_ids]
    random.shuffle(fresh)
    result = (fresh + familiar)[:40]

    # Only reach for the generic Western fallback when the user's own radios
    # produced almost nothing (e.g. every seed's radio failed) — never just to
    # top up an already-decent list, since that pollutes an Indian feed with
    # unrelated tracks.
    if len(result) < 6:
        topoff = await provider.get_charts_queue() or await _get_fallback_queue(provider, out_ids | seen_ids)
        for item in topoff:
            vid = item.get('video_id')
            if vid and vid not in out_ids and vid not in seen_ids:
                out_ids.add(vid)
                result.append(item)
            if len(result) >= 40:
                break
    return result
