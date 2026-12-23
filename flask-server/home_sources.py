"""Provider calls for the personal Home page with public chart fallback."""
import asyncio
import logging

import home_feed

logger = logging.getLogger(__name__)


def _chart_shelves(charts):
    if not isinstance(charts, dict):
        return []
    shelves = []
    for key, title in (('songs', 'Top Songs'), ('daily', 'Daily Charts'),
                       ('weekly', 'Weekly Charts'), ('videos', 'Trending'), ('artists', 'Top Artists')):
        section = charts.get(key)
        items = section.get('items') if isinstance(section, dict) else section
        if isinstance(items, list) and items:
            shelves.append({'title': title, 'contents': items})
    return shelves


async def build_home(personal_home, public_client, country):
    try:
        rows = await asyncio.wait_for(asyncio.to_thread(personal_home),
                                      timeout=home_feed.SOURCE_TIMEOUTS['ytmusic_home'])
        feed = home_feed.assemble_home_feed({'ytm_home': rows})
        if feed.get('shelves'):
            return feed
    except Exception:
        logger.warning('Personal Home unavailable, trying charts', exc_info=True)

    for region in dict.fromkeys((country, 'ZZ')):
        try:
            charts = await asyncio.wait_for(
                asyncio.to_thread(lambda region=region: public_client().get_charts(region)), timeout=10)
            feed = home_feed.assemble_home_feed({'ytm_home': _chart_shelves(charts)})
            if feed.get('shelves'):
                feed['partial'] = True
                return feed
        except Exception:
            logger.warning('Charts unavailable for %s', region, exc_info=True)
    return None
