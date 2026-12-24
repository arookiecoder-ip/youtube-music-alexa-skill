"""Exercise the app-style browser shell against isolated backend fixtures."""
import io
import os
import threading
import wave
from pathlib import Path

import pytest
from flask import Flask, jsonify, render_template, request, Response
from werkzeug.serving import make_server
from playwright.sync_api import sync_playwright, expect

ROOT=Path(__file__).resolve().parents[2]


@pytest.fixture(scope='module')
def app_origin():
    app=Flask(__name__,template_folder=str(ROOT/'templates'),static_folder=str(ROOT/'templates/static'))
    state={'timer':0,'requests':[]}
    @app.route('/alexa/<path:path>',methods=['GET','POST'])
    def alexa(path):
        if path.rstrip('/')=='init': return jsonify(status={'configured':True,'logged_in':True},logged_in=True,authenticated=True,devices=[{'serial':'echo','name':'Living room','online':True}],serial='echo')
        if path.rstrip('/')=='status': return jsonify(configured=True,logged_in=True)
        if path.rstrip('/')=='devices': return jsonify(devices=[{'serial':'echo','name':'Living room','online':True}])
        if path.rstrip('/')=='now_playing': return jsonify(video_id='AAAAAAAAAAA',title='Night drive',artist='The test band',playing=False,queue=[],position_ms=2000,duration_ms=200000,playback_confirmed=True)
        return jsonify(ok=True,devices=[])
    @app.route('/api/<path:path>',methods=['GET','POST','DELETE'])
    def api(path):
        state['requests'].append((path,request.get_json(silent=True)))
        if path.rstrip('/')=='app/sleep-timer':
            if request.method=='POST': state['timer']=(request.get_json() or {}).get('minutes',0)
            return jsonify(remaining_ms=state['timer']*60000,playback_output='alexa',output_owner='')
        if path.endswith('/lyrics'): return jsonify(available=True,text='First line\nNext line',lines=[{'text':'First line','start_ms':0},{'text':'Next line','start_ms':1000}])
        if path.rstrip('/')=='app/devices': return jsonify(playback_output='alexa',output_serial='echo',output_token='epoch',devices=[])
        if path.rstrip('/')=='home': return jsonify(schemaVersion=2,shelves=[])
        if path.rstrip('/')=='library': return jsonify(playlists=[{'playlistId':'PLfixture','title':'My playlist','count':4}],albums=[{'browseId':'MPREfixture','title':'Saved album'}])
        if path.rstrip('/')=='liked_songs': return jsonify(liked_songs=[])
        if path.rstrip('/')=='profile_status': return jsonify(authenticated=True,alexa_logged_in=True,alexa_access_enabled=True,amazon_connected=True)
        return jsonify(ok=True,artists=[],tracks=[],songs=[],results=[],playlists=[])
    @app.get('/audio/')
    def audio():
        if request.args.get('audio_tracks'):return jsonify(audio_tracks=[{'id':'en','display_name':'English'}],selected='en')
        data=io.BytesIO()
        with wave.open(data,'wb') as sound:
            sound.setnchannels(1);sound.setsampwidth(2);sound.setframerate(8000);sound.writeframes(b'\0\0'*8000)
        return Response(data.getvalue(),mimetype='audio/wav')
    @app.get('/<path:path>')
    @app.get('/')
    def page(path=''):
        if path.endswith('stream') or path.endswith('events'):return Response('',mimetype='text/event-stream')
        return render_template('remote.html',asset_v='parity',remote_username='Listener',is_authenticated=True,account_available=True,alexa_access_enabled=True)
    server=make_server('127.0.0.1',0,app,threaded=True)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    yield f'http://127.0.0.1:{server.server_port}',state
    server.shutdown();thread.join()


@pytest.mark.parametrize('width',[390,820,1440])
def test_optional_language_menu(app_origin,width):
    origin,_=app_origin
    with sync_playwright() as driver:
        browser=driver.chromium.launch()
        page=browser.new_page(viewport={'width':width,'height':900})
        errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
        page.goto(origin+'/home')
        page.wait_for_function("typeof window.navigateTo === 'function'")
        assert page.locator('#np-menu-like, [data-app-action="devices"], [data-app-action="lyrics"], [data-app-action="timer"], [data-app-action="download"]').count()==0
        if width >= 900:
            page.evaluate("""() => {
                __appState._currentTrack={video_id:'AAAAAAAAAAA',title:'Night drive'};
                __appState._hasTrack=true; __appState._currentVideoId='AAAAAAAAAAA';
                dispatchEvent(new CustomEvent('musicbox:track'));
                openNowPlayingOverlay();
                document.getElementById('progress-track').setAttribute('aria-valuenow','2');
                window.progress.livePosition=()=>2000;
            }""")
            lyrics=page.locator('#np-tab-lyrics')
            expect(lyrics).to_be_enabled()
            lyrics.click()
            expect(page.locator('#np-lyrics-panel')).to_be_visible()
            expect(page.locator('.np-lyric-line.current')).to_have_text('Next line')
            page.evaluate("""() => {
                window.lyricSeeks=[];
                window.progress.seekTo=async ms=>{lyricSeeks.push(ms);window.progress.livePosition=()=>ms;};
            }""")
            page.locator('#np-lyrics-lines button').filter(has_text='First line').click()
            assert page.evaluate('lyricSeeks')==[0]
            expect(page.locator('.np-lyric-line.current')).to_have_text('First line')
            page.locator('#np-lyrics-lines button').filter(has_text='Next line').focus()
            page.keyboard.press('Enter')
            assert page.evaluate('lyricSeeks')==[0,1000]
            expect(page.locator('.np-lyric-line.current')).to_have_text('Next line')
            expect(page.locator('#np-lyrics-lines')).not_to_contain_text('0:01')
            page.locator('#np-tab-queue').click()
            expect(page.locator('#np-lyrics-panel')).not_to_be_visible()
        language=page.locator('[data-app-action="language"]')
        expect(language).to_have_attribute('hidden','')
        page.evaluate("""() => {
            browserPlayback.owns=()=>true;
            __appState._currentTrack={video_id:'AAAAAAAAAAA'};
            dispatchEvent(new CustomEvent('musicbox:track'));
        }""")
        page.wait_for_timeout(200)
        expect(language).to_have_attribute('hidden','')
        page.route('**/api/track/BBBBBBBBBBB/lyrics',lambda route:route.fulfill(json={'available':False,'text':'','lines':[]}))
        page.route('**/audio/?**',lambda route:route.fulfill(json={'audio_tracks':[{'id':'en','display_name':'English'},{'id':'hi','display_name':'Hindi'}],'selected':'en'}))
        page.evaluate("""() => {
            // A late now-playing poll for fixture track A would close the
            // language dialog just as it should on a real track change.
            window.stopSSE();
            __appState._currentTrack={video_id:'BBBBBBBBBBB'};
            dispatchEvent(new CustomEvent('musicbox:track'));
        }""")
        expect(page.locator('#np-tab-lyrics')).to_be_disabled()
        expect(language).not_to_have_attribute('hidden','')
        language.evaluate('el=>el.click()')
        expect(page.get_by_role('dialog',name='Audio language')).to_be_visible()
        expect(page.locator('#app-language-list button')).to_have_count(2)
        page.get_by_role('button',name='Close audio language').click()
        page.evaluate("""() => {
            browserPlayback.owns=()=>false;
            dispatchEvent(new CustomEvent('musicbox:track'));
        }""")
        expect(language).to_have_attribute('hidden','')
        assert not errors,errors
        browser.close()


def test_idle_device_dropdown_click(app_origin):
    origin,_=app_origin
    with sync_playwright() as driver:
        browser=driver.chromium.launch()
        page=browser.new_page(viewport={'width':1440,'height':900})
        output={'playback_output':'alexa','output_serial':'echo','output_owner':'','output_token':'initial','devices':[]}
        changes=[]; errors=[]
        page.on('pageerror',lambda error:errors.append(str(error)))
        def devices(route):
            body=route.request.post_data_json if route.request.method=='POST' else None
            if body and body.get('action')=='online':
                output['devices']=[{'id':body['device_id'],'name':'Browser player'}]
            if body and body.get('action')=='transfer':
                changes.append(body)
                output.update(playback_output='phone',output_owner=body['target_id'],output_token='selected')
            route.fulfill(json=output)
        page.route('**/api/app/devices/',devices)
        page.route('**/alexa/init/**',lambda route:route.fulfill(json={'status':{'configured':True,'logged_in':True},'devices':[{'serial':'echo','name':"Jit's Echo Dot",'online':True}],'serial':'echo'}))
        page.route('**/alexa/now_playing/**',lambda route:route.fulfill(json={**output,'playing':False,'queue':[],'video_id':''}))
        page.goto(origin+'/home')
        page.wait_for_function("document.querySelector('#device option[value^=\"mobile:\"]')")
        page.locator('#device-trigger').click()
        page.locator('#device-menu .custom-select-option').filter(has_text='This browser').click()
        page.wait_for_timeout(500)
        assert changes, 'Click should submit the device transfer'
        assert not errors, errors
        expect(page.locator('#device-trigger')).to_contain_text('This browser')
        page.wait_for_timeout(2500)
        expect(page.locator('#device-trigger')).to_contain_text('This browser')
        browser.close()


def test_lyrics_scroll_and_romanize_preserves_timing(app_origin):
    origin,_=app_origin
    with sync_playwright() as driver:
        browser=driver.chromium.launch()
        page=browser.new_page(viewport={'width':1440,'height':900})
        errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
        page.route('**/api/track/AAAAAAAAAAA/lyrics',lambda route:route.fulfill(json={
            'available':True,'text':'नमस्ते दुनिया','source':'Fixture',
            'lines':[{'text':'नमस्ते दुनिया '+str(i),'start_ms':i*1000} for i in range(40)]}))
        page.goto(origin+'/home')
        page.wait_for_function("typeof window.navigateTo === 'function'")
        page.evaluate("""() => {
            __appState._currentTrack={video_id:'AAAAAAAAAAA',title:'Test'};
            __appState._hasTrack=true;__appState._currentVideoId='AAAAAAAAAAA';
            dispatchEvent(new CustomEvent('musicbox:track')); openNowPlayingOverlay();
            window.progress.livePosition=()=>0;
            window.lyricSeeks=[];
            window.progress.seekTo=async ms=>{lyricSeeks.push(ms);window.progress.livePosition=()=>ms;};
        }""")
        page.locator('#np-tab-lyrics').click()
        panel=page.locator('#np-lyrics-panel')
        panel.hover();page.mouse.wheel(0,650)
        page.wait_for_function("document.getElementById('np-lyrics-panel').scrollTop > 100")
        before=panel.evaluate('el=>el.scrollTop')
        page.get_by_role('button',name='Show lyrics in English letters').click()
        expect(page.locator('#np-romanize')).to_have_attribute('aria-pressed','true')
        first=page.locator('.np-lyric-line').first
        assert 'नमस्ते' not in first.inner_text()
        assert 'namaste' in first.inner_text().lower()
        assert panel.evaluate('el=>el.scrollTop') >= before-50
        page.locator('.np-lyric-line').nth(20).click()
        assert page.evaluate('lyricSeeks')==[20000]
        expect(page.locator('.np-lyric-line.current')).to_have_text(page.locator('.np-lyric-line').nth(20).inner_text())
        page.get_by_role('button',name='Show original lyrics').click()
        expect(first).to_have_text('नमस्ते दुनिया 0')
        page.get_by_role('button', name='Enter fullscreen').click()
        fullscreen_toggle = page.locator('#np-romanize')
        expect(fullscreen_toggle).to_be_visible()
        fullscreen_toggle.click()
        expect(page.locator('.np-fullscreen-current')).to_contain_text('namaste')
        assert page.evaluate("document.fonts.check('600 24px Montserrat')")
        page.get_by_role('button', name='Exit fullscreen').click()
        assert fullscreen_toggle.evaluate("el => !!el.closest('#np-lyrics-panel')")
        page.screenshot(path='/tmp/musicbox-lyrics-updated.png',animations='disabled')
        assert not errors,errors
        browser.close()


def test_lyrics_uses_real_playback_clock_seek_and_loading_icon(app_origin):
    origin,_=app_origin
    with sync_playwright() as driver:
        browser=driver.chromium.launch()
        page=browser.new_page(viewport={'width':1440,'height':900})
        seeks=[]; errors=[]
        page.on('pageerror',lambda error:errors.append(str(error)))
        page.route('**/api/track/AAAAAAAAAAA/lyrics',lambda route:route.fulfill(json={
            'available':True,'text':'नमस्ते दुनिया','lines':[
                {'text':'नमस्ते दुनिया','start_ms':0},{'text':'मेरी जान','start_ms':1000,'words':[{'text':'मेरी ','start_ms':1000},{'text':'जान','start_ms':1100}]}]}))
        def seek(route):
            seeks.append(route.request.post_data_json)
            route.fulfill(json={'ok':True,'paused':True})
        page.route('**/alexa/seek/',seek)
        echo={'serial':'echo','name':'Echo','online':True}
        page.route('**/alexa/init/**',lambda route:route.fulfill(json={'status':{'configured':True,'logged_in':True},'devices':[echo],'serial':'echo'}))
        page.route('**/alexa/devices/**',lambda route:route.fulfill(json={'devices':[echo]}))
        # Serve the actual vendor file while exercising its lazy loading path.
        page.route('**/vendor/sanscript-1.3.3.js?*',lambda route:route.fulfill(
            body=(ROOT/'templates/static/vendor/sanscript-1.3.3.js').read_text(),content_type='text/javascript'))
        page.goto(origin+'/home')
        page.wait_for_function("typeof window.navigateTo === 'function' && document.querySelector('#device option[value=echo]')")
        page.evaluate("""() => {
            __appState._currentTrack={video_id:'AAAAAAAAAAA',title:'Test'};
            __appState._hasTrack=true;__appState._currentVideoId='AAAAAAAAAAA';
            dispatchEvent(new CustomEvent('musicbox:track')); openNowPlayingOverlay();
            _applyDevices([{serial:'echo',name:'Echo',online:true}], 'echo');
            progress.resetPending('AAAAAAAAAAA');
            __appState.isPlaying=true;
            progress.update({video_id:'AAAAAAAAAAA',title:'Test',playing:true,playback_confirmed:true,
                playback_processing:false,position_ms:0,duration_ms:200000,started_at:Date.now()/1000});
        }""")
        page.locator('#np-tab-lyrics').click()
        expect(page.locator('.np-lyric-line.current')).to_have_text('मेरी जान',timeout=5000)
        expect(page.locator('.np-lyric-line.current .current-word')).to_have_text('जान')
        with page.expect_response('**/alexa/seek/'):
            page.locator('.np-lyric-line').first.click()
        page.wait_for_function('progress.livePosition() < 1000')
        assert seeks and seeks[-1]['position_ms']==0
        assert seeks[-1]['video_id']=='AAAAAAAAAAA'
        toggle=page.get_by_role('button',name='Show lyrics in English letters')
        assert toggle.inner_text()==''
        assert toggle.evaluate('el=>getComputedStyle(el).borderRadius')=='50%'
        assert toggle.evaluate("el=>!!el.closest('#np-lyrics-panel')")
        toggle.click()
        expect(toggle).to_have_attribute('aria-busy','true')
        expect(toggle.locator('.romanize-spinner')).to_be_visible()
        expect(page.locator('#np-romanize')).not_to_have_attribute('aria-busy','true')
        expect(page.locator('#np-romanize')).to_have_attribute('aria-pressed','true')
        with page.expect_response('**/alexa/seek/'):
            page.locator('.np-lyric-line').nth(1).click()
        page.wait_for_function('progress.livePosition() >= 1000')
        assert seeks[-1]['position_ms']==1000
        assert not errors, errors
        browser.close()


def test_web_lyrics_and_timer_share_a_monotonic_alexa_correction(app_origin):
    origin, _ = app_origin
    with sync_playwright() as driver:
        browser = driver.chromium.launch()
        page = browser.new_page(viewport={'width': 1440, 'height': 900})
        page.route('**/api/track/AAAAAAAAAAA/lyrics', lambda route: route.fulfill(json={
            'available': True, 'text': 'Before correction\nCorrected line',
            'lines': [{'text': 'Before correction', 'start_ms': 0},
                      {'text': 'Corrected line', 'start_ms': 6500}]}))
        page.goto(origin + '/home')
        page.wait_for_function("typeof window.progress?.livePosition === 'function'")
        page.evaluate("""() => {
            __appState._currentTrack = {video_id: 'AAAAAAAAAAA', title: 'Test'};
            __appState._hasTrack = true;
            __appState._currentVideoId = 'AAAAAAAAAAA';
            dispatchEvent(new CustomEvent('musicbox:track'));
            openNowPlayingOverlay();
        }""")
        page.locator('#np-tab-lyrics').click()
        page.evaluate("""() => {
            window.stopSSE(); // The test supplies its own clock and snapshots.
            window.testPlaybackTime = 10000;
            Object.defineProperty(performance, 'now', {value: () => window.testPlaybackTime});
            const originalWallTime = Date.now();
            progress.resetPending('AAAAAAAAAAA');
            progress.update({video_id:'AAAAAAAAAAA', title:'Test', playback_output:'alexa',
                playing:true, playback_confirmed:true, playback_processing:false,
                position_ms:5000, duration_ms:200000, started_at:originalWallTime / 1000,
                clock_adjustment_ms:-800, clock_adjustment_duration_ms:4000});
            Date.now = () => originalWallTime + 3600000;
            window.testPlaybackTime += 1600;
        }""")
        assert page.evaluate('progress.livePosition()') == 6280
        expect(page.locator('.np-lyric-line.current')).to_have_text('Before correction')
        page.evaluate('window.testPlaybackTime += 500')
        assert page.evaluate('progress.livePosition()') == 6680
        expect(page.locator('.np-lyric-line.current')).to_have_text('Corrected line')
        browser.close()


def test_desktop_now_playing_fullscreen(app_origin):
    origin, _ = app_origin
    with sync_playwright() as driver:
        browser = driver.chromium.launch()
        page = browser.new_page(viewport={'width': 1440, 'height': 900})
        page.route('**/api/track/BBBBBBBBBBB/lyrics', lambda route: route.fulfill(
            json={'available': True, 'text': 'Unsynced verse', 'lines': []}
        ))
        page.route('**/api/track/AAAAAAAAAAA/lyrics', lambda route: route.fulfill(
            json={'available': True, 'lines': [{'text': 'First line', 'start_ms': 0},
                                               {'text': 'Next line', 'start_ms': 1000}]}
        ))
        page.goto(origin + '/home')
        page.wait_for_function("typeof window.openNowPlayingOverlay === 'function' && window.progress && typeof window.warmNextTrack === 'function'")
        page.evaluate("""() => {
            window.stopSSE(); // Keep fixture polling from replacing the simulated next track.
            __appState._currentTrack = {video_id: 'AAAAAAAAAAA', title: 'Night drive'};
            __appState._hasTrack = true;
            __appState._currentVideoId = 'AAAAAAAAAAA';
            dispatchEvent(new CustomEvent('musicbox:track'));
            openNowPlayingOverlay();
            window.lyricPosition = 200;
            window.progress.livePosition = () => window.lyricPosition;
        }""")
        expect(page.locator('#np-tab-lyrics')).to_be_enabled()
        art = page.locator('#np-page-art')
        regular_width = art.bounding_box()['width']
        shell_width = page.evaluate('document.documentElement.getBoundingClientRect().width')
        fullscreen = page.locator('#now-playing-section')
        page.get_by_role('button', name='Enter fullscreen').click()
        page.wait_for_function('document.fullscreenElement === document.documentElement')
        expect(page.locator('#np-fullscreen-toggle')).to_have_accessible_name('Exit fullscreen')
        page.wait_for_function("!document.querySelector('.np-resizing')")
        assert art.bounding_box()['width'] > regular_width

        expect(page.locator('#np-page-artist')).to_be_hidden()
        colors = page.locator('.np-cover-glow canvas')
        expect(colors).to_have_count(3)
        assert colors.evaluate_all('els => els.every(el => el.width === 1 && el.getAnimations().length === 1)')
        page.mouse.move(50, 50)
        expect(page.locator('body')).to_have_css('cursor', 'none')
        page.mouse.move(60, 50)
        expect(page.locator('body')).not_to_have_css('cursor', 'none')
        lyrics = page.locator('#np-fullscreen-lyrics')
        assert lyrics.bounding_box()["x"] >= art.bounding_box()["x"] + art.bounding_box()["width"]
        current = lyrics.locator('.np-fullscreen-current')
        upcoming = lyrics.locator('.np-fullscreen-after')
        expect(current).to_have_text('First line')
        expect(upcoming).to_be_hidden()
        # Check the faded state without relying on headless fullscreen transition timing.
        page.emulate_media(reduced_motion='reduce')
        lyrics.hover(position={'x': 42, 'y': 42})
        expect(upcoming).to_be_visible()
        expect(upcoming).to_have_css('opacity', '0.42')
        page.mouse.move(10, 10)
        expect(upcoming).to_be_hidden()
        page.emulate_media(reduced_motion='no-preference')
        page.evaluate('window.lyricPosition = 1400')
        expect(current).to_have_text('Next line')
        expect(current.locator('div')).to_have_css('animation-name', 'np-fullscreen-line')

        page.evaluate("""() => {
            __appState._currentTrack = {video_id: 'BBBBBBBBBBB'};
            dispatchEvent(new CustomEvent('musicbox:track'));
        }""")
        expect(lyrics).to_be_hidden()
        expect(page.locator('#np-tab-lyrics')).to_be_enabled()
        expect(page.locator('#np-lyrics-lines')).to_have_text('Unsynced verse')
        page.wait_for_function("!document.querySelector('.np-resizing')")
        # A new track can also trigger the existing CSS transform transition.
        # Sample the final position once both animation paths have settled.
        page.wait_for_function("""() => {
            const art = document.getElementById('np-page-art');
            return !art.getAnimations().some(animation =>
                animation.playState === 'running' && animation.effect.getKeyframes().some(frame => 'transform' in frame)
            ) && getComputedStyle(art).transform === 'none';
        }""", timeout=3000)
        box = art.bounding_box()
        assert abs(box['x'] + box['width'] / 2 - page.evaluate('innerWidth / 2')) < 2
        assert fullscreen.bounding_box()['width'] == page.evaluate('innerWidth')
        page.evaluate('document.exitFullscreen()')
        expect(page.get_by_role('button', name='Enter fullscreen')).to_be_focused()
        expect(page.locator('#np-queue-list')).to_be_visible()
        assert page.evaluate('document.documentElement.getBoundingClientRect().width') == shell_width

        page.evaluate('document.documentElement.requestFullscreen = undefined')
        page.get_by_role('button', name='Enter fullscreen').click()
        expect(page.get_by_role('button', name='Exit fullscreen')).to_be_visible()
        assert fullscreen.bounding_box()['width'] == page.evaluate('innerWidth')
        page.keyboard.press('Escape')
        expect(page.get_by_role('button', name='Enter fullscreen')).to_be_visible()
        assert page.evaluate('document.documentElement.getBoundingClientRect().width') == shell_width
        page.set_viewport_size({'width': 390, 'height': 844})
        expect(page.locator('#np-fullscreen-toggle')).to_be_hidden()
        browser.close()


def test_lyrics_preference_warmup_and_clock_relay(app_origin):
    with sync_playwright() as driver:
        browser = driver.chromium.launch()
        page = browser.new_page(viewport={'width': 1440, 'height': 900})
        page.goto(app_origin[0] + '/home')
        page.wait_for_function("typeof window.warmNextTrack === 'function'")
        page.evaluate("""() => {
          window.changeTrack = id => {
            __appState._currentTrack = {video_id:id, title:'Test'};
            __appState._hasTrack = true;
            __appState._currentVideoId = id;
            dispatchEvent(new CustomEvent('musicbox:track'));
          };
          changeTrack('AAAAAAAAAAA');
          openNowPlayingOverlay();
        }""")
        page.locator('#np-tab-lyrics').click()
        page.evaluate("""() => {
          window.stopSSE();
          window.calls = [];
          window.preloadNowPlayingArtwork = item => { if (item.video_id !== 'AAAAAAAAAAA') calls.push(item.video_id); };
          const original = window.api;
          window.api = (path, ...args) => {
            if (!path.endsWith('/lyrics')) return original(path,...args);
            calls.push(path);
            return new Promise(resolve => window.finishLyrics = text => resolve({
              lines: text ? [{text, start_ms:0}] : []}));
          };
          const items = ['AAAAAAAAAAA','BBBBBBBBBBB'].map(video_id => ({video_id}));
          const snapshot = {video_id:'AAAAAAAAAAA', title:'Test', queue:items, queue_index:0,
            playing:false,playback_confirmed:true, duration_ms:90000};
          handleNpUpdate(snapshot,true);
          handleNpUpdate(snapshot,true);
        }""")
        page.wait_for_function('window.calls.includes("/api/track/BBBBBBBBBBB/lyrics")', timeout=5000)
        assert page.evaluate('calls') == ['BBBBBBBBBBB', '/api/track/BBBBBBBBBBB/lyrics']
        page.evaluate("changeTrack('BBBBBBBBBBB')")
        expect(page.locator('#np-lyrics-panel')).to_be_visible()
        page.evaluate("finishLyrics('Warm')")
        expect(page.locator('#np-lyrics-lines')).to_have_text('Warm')
        assert page.evaluate('calls') == ['BBBBBBBBBBB', '/api/track/BBBBBBBBBBB/lyrics']
        page.evaluate("changeTrack('CCCCCCCCCCC'); finishLyrics('')")
        expect(page.locator('#np-tab-lyrics')).to_have_attribute('aria-selected','true')
        expect(page.locator('#np-lyrics-panel')).to_be_visible()
        expect(page.locator('#np-lyrics-lines')).to_contain_text('Lyrics unavailable')
        page.evaluate("changeTrack('DDDDDDDDDDD'); finishLyrics('Restored')")
        expect(page.locator('#np-lyrics-panel')).to_be_visible()
        page.evaluate("changeTrack('EEEEEEEEEEE'); window.oldReply = finishLyrics; changeTrack('FFFFFFFFFFF')")
        page.locator('#np-tab-queue').click()
        page.evaluate("finishLyrics('Latest'); oldReply('Stale')")
        expect(page.locator('#np-lyrics-panel')).to_be_hidden()
        expect(page.locator('#np-lyrics-lines')).to_have_text('Latest')
        positions = page.evaluate("""() => {
          let now=10000;
          Object.defineProperty(performance,'now',{value:()=>now});
          const snap={video_id:'FFFFFFFFFFF',title:'Song',playing:true,playback_confirmed:true,
            playback_output:'alexa',duration_ms:90000};
          progress.resetPending(snap.video_id);
          progress.update({...snap,started_at:1,position_ms:6000});
          now+=1000;
          const before=progress.livePosition();
          progress.update({...snap,started_at:2,position_ms:6400,clock_adjustment_ms:-300,
            clock_adjustment_duration_ms:1000});
          const after=progress.livePosition();
          now+=3000;
          const settled=progress.livePosition();
          progress.update({...snap,started_at:3,position_ms:21000});
          return [before,after,settled,progress.livePosition()];
        }""")
        assert positions == [7000,7000,9100,21000]
        browser.close()


@pytest.mark.parametrize('width', [320, 390, 899, 900, 1024, 1440])
def test_header_equalizer_fits(app_origin, width):
    with sync_playwright() as driver:
        browser = driver.chromium.launch()
        page = browser.new_page(viewport={'width':width,'height':800})
        page.goto(app_origin[0] + '/home')
        assert page.locator('#header-brand-home').evaluate("""brand => {
          const rect=brand.getBoundingClientRect();
          return [...brand.querySelectorAll('.eq-icon span, h1')].every(el=>{
            const r=el.getBoundingClientRect();
            return r.width>0 && r.left>=rect.left-1 && r.right<=Math.min(innerWidth,rect.right+1)
              && r.top>=rect.top-1 && r.bottom<=rect.bottom+1;
          });
        }""")
        browser.close()


def test_buffered_lyrics_bridge_until_alexa_started(app_origin):
    with sync_playwright() as driver:
        browser = driver.chromium.launch()
        page = browser.new_page()
        page.route('**/api/track/BBBBBBBBBBB/lyrics',lambda r:r.fulfill(json={
            'lines':[{'text':'Opening','start_ms':0},{'text':'Next verse','start_ms':5000}]}))
        page.goto(app_origin[0]+'/home')
        page.wait_for_function("typeof window.syncLyricsBoundary === 'function'")
        page.evaluate("""() => {
          stopSSE();
          const queue=['AAAAAAAAAAA','BBBBBBBBBBB'].map(video_id=>({video_id,title:video_id}));
          window.report = (i,extra={}) => handleNpUpdate({...queue[i],queue,queue_index:i,
            playback_output:'alexa',playing:true,playback_confirmed:true,
            duration_ms:90000,position_ms:i ? 1500 : 89000,started_at:i+1,...extra},true);
        }""")
        with page.expect_response('**/api/track/BBBBBBBBBBB/lyrics',timeout=5000):
            page.evaluate('report(0); openNowPlayingOverlay()')
        page.locator('#np-tab-lyrics').click()
        current=page.locator('.np-lyric-line.current')
        expect(current).to_have_text('Next line')
        page.evaluate("report(0,{playing:false})")
        expect(current).to_have_text('Next line')
        page.evaluate("""() => {
          window.finished = {playing:false,buffered_next_video:'BBBBBBBBBBB',boundary_elapsed_ms:250};
          report(0,finished);
        }""")
        expect(current).to_have_text('Opening')
        assert page.evaluate('__appState._currentVideoId')=='AAAAAAAAAAA'
        page.evaluate('report(0,{playing:false})')
        expect(current).to_have_text('Next line')
        page.evaluate('report(0,finished)')
        expect(current).to_have_text('Opening')
        page.evaluate('report(1)')
        expect(current).to_have_text('Opening')
        assert page.evaluate('__appState._currentVideoId')=='BBBBBBBBBBB'
        expect(page.locator('#np-tab-lyrics')).to_have_attribute('aria-selected','true')
        browser.close()
