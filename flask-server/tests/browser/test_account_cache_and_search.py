from pathlib import Path
from playwright.sync_api import sync_playwright

JS = Path(__file__).resolve().parents[2] / 'templates/static/js'


def test_account_switch_clear_remove_and_late_suggestion():
    suggestions = (JS / 'search.js').read_text().split('/* ---- search suggestions ---- */')[1].split('window.runSearch = runSearch')[0]
    with sync_playwright() as driver:
        browser = driver.chromium.launch()
        page = browser.new_page()
        page.route('**/*', lambda route: route.fulfill(content_type='text/html', body=
            '<input id=query><button id=query-clear></button><ul hidden id=suggest-list></ul>'))
        for scope in ('alice', 'bob'):
            page.goto('https://musicbox.test/' + scope)
            page.evaluate('''scope => {
                window.BROWSER_SCOPE = scope;
                window.api = () => new Promise(resolve => window.respond = resolve);
                window.syncUiState = () => {};
                window.isYoutubeLinkLike = value => value.startsWith('https://');
            }''', scope)
            page.add_script_tag(path=str(JS / 'cache.js'))
            page.add_script_tag(content=suggestions)
            page.focus('#query')
            assert page.locator('#suggest-list').is_hidden()
            assert not page.evaluate("JSON.stringify(localStorage).includes('Alice sample')")
            page.evaluate("() => { _recordSearchHistory('remove me'); _suggestHistory(); }")
            page.locator('.suggest-item-remove').click()
            assert page.evaluate("localStorage.getItem(SEARCH_HISTORY_KEY)") == '[]'
            if scope == 'alice':
                page.evaluate("_recordSearchHistory('Alice sample')")
        for value in ('cater', '', 'https://youtu.be/abcdefghijk'):
            assert page.evaluate('''async value => {
                const input = document.querySelector('#query');
                input.value = 'cat';
                const previous = fetchSuggestions('cat');
                input.value = value;
                input.dispatchEvent(new Event('input'));
                respond({suggestions:['stale']});
                await previous;
                return document.querySelector('#suggest-list').hidden;
            }''', value)
        assert page.evaluate('''async () => {
            await caches.open('mb-pages-version');
            await caches.open('mb-static-version');
            await clearPrivateBrowserState();
            _recordSearchHistory('after logout');
            return [Object.keys(localStorage), await caches.keys()];
        }''') == [[], ['mb-static-version']]
        browser.close()


def test_stale_likes_cannot_overwrite_a_newer_mutation():
    with sync_playwright() as driver:
        browser = driver.chromium.launch()
        page = browser.new_page()
        page.evaluate('''() => {
            window.IS_AUTHENTICATED = true;
            window.api = path => path.includes('liked_songs')
                ? new Promise(resolve => window.respond = resolve) : Promise.resolve({ok:true});
        }''')
        page.add_script_tag(path=str(JS / 'like.js'))
        assert page.evaluate('''async () => {
            const old = loadLikedSongs();
            await toggleLike({video_id:'track'});
            respond({liked_songs:[]});
            await old;
            return _playlistsData.liked_songs;
        }''') == ['track']
        browser.close()


def test_home_replaces_stale_shelves_and_keeps_them_if_refresh_fails():
    with sync_playwright() as driver:
        browser = driver.chromium.launch()
        for fail in (False, True):
            page = browser.new_page()
            page.set_content('<section id="home-section"><div id="home-status"></div><div id="home-rows"></div></section>')
            page.evaluate('''fail => {
                window.__appState = {_loggedIn: true};
                window.getRoute = () => '#home';
                window.HomeRenderers = {
                    filterShelves: data => data.shelves,
                    renderShelf: shelf => shelf.title
                };
                window.api = async () => {
                    const first = !window.started;
                    window.started = true;
                    if (!first && fail) throw new Error('offline');
                    return {schemaVersion: 2, stale: first,
                        shelves: [{id: 'a', title: first ? 'Older' : 'Fresh', items: []}]};
                };
                window.setTimeout = callback => { window.continueRefresh = callback; };
            }''', fail)
            page.add_script_tag(path=str(JS / 'home.js'))
            page.evaluate('() => { window.result = loadHomeFeed(); }')
            assert page.locator('#home-rows').text_content() == 'Older'
            page.evaluate('() => { continueRefresh(); return result; }')
            assert page.locator('#home-rows').text_content() == ('Older' if fail else 'Fresh')
            assert page.locator('#home-status').is_visible() == fail
            page.close()
        browser.close()
