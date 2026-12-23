"""Real Chromium exercises consent, host management and small-screen layout."""
from pathlib import Path
import os
import threading
import time
import io
import wave
from flask import redirect, render_template, request, send_file, session
import unittest
from werkzeug.serving import make_server
from playwright.sync_api import sync_playwright, expect
import test_jam_routes as route_tests


class JamBrowserTests(unittest.TestCase):
    def setUp(self):
        self.case=route_tests.JamRouteTests('test_invitation_get_shows_consent_without_joining')
        self.case.setUp()
        self.case.ns['redirect'] = redirect
        # Keep the fixture queue paused; audio providers are outside UI tests.
        self.case.rooms.transact('room','pause',{'command_id':'fixture-pause'})
        self.case.rooms.clock=time.time
        audio=io.BytesIO()
        with wave.open(audio,'wb') as fixture:
            fixture.setnchannels(1);fixture.setsampwidth(2);fixture.setframerate(8000)
            fixture.writeframes(b'\0\0'*80000)
        self.case.ns['_serve_youtube_stream']=lambda video:send_file(io.BytesIO(audio.getvalue()),mimetype='audio/wav',conditional=True,download_name='fixture.wav')
        revision=self.case.rooms.transact('room')['revision']
        self.case.rooms.transact('room','configure',{'command_id':'fixture-output','revision':revision,'mode':'single','selected':[]})
        self.case.app.add_template_global(lambda asset: '/static/' + asset, 'asset_url')

        @self.case.app.get('/')
        def web_player():
            guest = self.case.ns['_jam_guest']()
            return render_template(
                'remote.html', asset_v='jam-test', jam_guest=guest,
                remote_username=request.headers.get('Test-User', 'Jam guest'),
                jam_invite_path='/j/' + session.get('jam', 'room'),
                is_authenticated=not guest, alexa_access_enabled=False,
            )

        self.server=make_server('127.0.0.1',0,self.case.app,threaded=True)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()
        self.origin='http://127.0.0.1:'+str(self.server.server_port)
        self.playwright=sync_playwright().start()
        self.browser=self.playwright.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        self.context=self.browser.new_context(extra_http_headers={'Test-User':'host'},viewport={'width':390,'height':844})
        self.page=self.context.new_page()
        self.errors=[]
        self.page.on('pageerror',lambda error:self.errors.append(str(error)))
        self.artifacts=Path(os.environ.get('JAM_SCREENSHOTS','/tmp/jam-screenshots'))
        self.artifacts.mkdir(parents=True,exist_ok=True)

    def tearDown(self):
        self.browser.close();self.playwright.stop()
        self.server.shutdown();self.thread.join(timeout=5);self.case.tearDown()

    def test_host_switches_modes_selects_outputs_and_removes_member(self):
        self.case.join(self.case.alice,'alice','alice-phone')
        self.case.alice.post('/api/jam/presence/',json={'device_id':'alice-phone','name':'Alice phone'},headers={'Test-User':'alice'})
        self.page.goto(self.origin+'/jam-room/')
        expect(self.page.locator('#jam-session-output-title')).to_be_visible()
        expect(self.page.locator('#jam-session-outputs')).to_contain_text('Alice phone')
        self.page.locator('#jam-session-multiple').check()
        expect(self.page.locator('#jam-session-multiple')).to_be_checked()
        alice = self.page.locator('#jam-session-outputs label').filter(has_text='Alice phone').locator('input')
        with self.page.expect_response(lambda response: '/api/jam/control/' in response.url):
            alice.check()
        state=self.case.rooms.transact('room')
        self.assertIn('alice-phone',state['selected'])
        self.page.screenshot(path=str(self.artifacts/'host-phone.png'),full_page=True)
        self.page.on('dialog',lambda dialog:dialog.accept())
        self.page.locator('#jam-session-members').get_by_role('button',name='Remove').click()
        expect(self.page.locator('#jam-session-members')).not_to_contain_text('alice')
        self.assertEqual(self.case.rooms.transact('room')['selected'],[])
        self.assertFalse(self.errors,self.errors)

    def test_replacing_invite_keeps_joined_guest_and_queue(self):
        self.case.join(self.case.alice, 'alice', 'alice-phone')
        self.page.goto(self.origin + '/jam-room/')
        link = self.page.locator('#jam-link')
        expect(link).to_have_value('https://example.test/j/room')
        before = self.case.rooms.transact('room')
        self.page.locator('#jam-refresh-btn').click()
        self.page.locator('#jam-refresh-dialog button[value=cancel]').click()
        expect(link).to_have_value('https://example.test/j/room')
        self.page.locator('#jam-refresh-btn').click()
        with self.page.expect_response(lambda r: '/alexa/jam/start/' in r.url) as changed:
            self.page.locator('#jam-refresh-dialog button[value=replace]').click()
        self.assertEqual(changed.value.status, 200)
        expect(link).to_have_value(changed.value.json()['url'])
        self.assertNotEqual(link.input_value(), 'https://example.test/j/room')
        self.assertEqual(self.case.guest.get('/j/room').status_code, 410)
        guest = self.case.alice.get('/api/jam/state/', headers={'Test-User': 'alice'}).json
        self.assertTrue(guest['active'])
        for field in ('entry_id', 'queue', 'position_ms', 'queue_version', 'seek_revision'):
            self.assertEqual(guest['playback'][field], before[field])
        self.assertFalse(self.errors, self.errors)

    def test_guest_must_confirm_join_and_cannot_see_host_management(self):
        guest=self.browser.new_context(viewport={'width':375,'height':812})
        page=guest.new_page();errors=[]
        page.on('pageerror',lambda error:errors.append(str(error)))
        page.goto(self.origin+'/j/room')
        expect(page.get_by_role('button',name='Join Jam')).to_be_visible()
        page.get_by_role('button',name='Join Jam').click()
        expect(page.locator('#jam-modal')).to_be_visible()
        self.assertNotIn('/jam-room/', page.url)
        expect(page.locator('#jam-session-outputs')).to_be_hidden()
        expect(page.locator('#jam-session-multiple')).to_be_hidden()
        expect(page.locator('#jam-modal').get_by_role('heading', name='Participants')).to_be_visible()
        page.get_by_role('button', name='Close Jam').click()
        expect(page.locator('#np-title')).to_have_text('First')
        page.screenshot(path=str(self.artifacts/'guest-phone.png'),full_page=True)
        for width in (320,375,768):
            page.set_viewport_size({'width':width,'height':900})
            self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'),f'Guest overflow at {width}')
        self.assertFalse(errors,errors)
        guest.close()

    def test_two_selected_browser_outputs_follow_shared_play_pause_and_seek(self):
        member=self.browser.new_context(extra_http_headers={'Test-User':'alice'})
        friend=member.new_page()
        friend.goto(self.origin+'/j/room')
        friend.get_by_role('button',name='Join Jam').click()
        expect(friend.locator('#jam-modal')).to_be_visible()
        friend.get_by_role('button', name='Close Jam').click()
        expect(friend.locator('#np-title')).to_have_text('First')
        self.page.goto(self.origin+'/jam-room/')
        current = self.case.rooms.transact('room')
        self.case.rooms.transact('room', 'configure', {
            'command_id': 'clear-for-selection', 'revision': current['revision'],
            'mode': 'single', 'selected': [],
        })
        expect(self.page.locator('#jam-session-outputs input')).to_have_count(2)
        expect(self.page.locator('#jam-session-outputs input:checked')).to_have_count(0)
        self.page.locator('#jam-session-multiple').check()
        expect(self.page.locator('#jam-session-multiple')).to_be_checked()
        self.page.locator('#jam-session-outputs input').nth(0).check()
        self.page.wait_for_function("document.querySelectorAll('#jam-session-outputs input:checked').length === 1")
        self.page.locator('#jam-session-outputs input').nth(1).check()
        self.page.wait_for_function("document.querySelectorAll('#jam-session-outputs input:checked').length === 2")
        self.page.get_by_role('button', name='Close Jam').click()
        self.page.set_viewport_size({'width': 1280, 'height': 850})
        self.page.locator('#pp-btn').click()
        self.page.wait_for_function("!document.querySelector('#jam-session-audio').paused")
        friend.wait_for_function("!document.querySelector('#jam-session-audio').paused")
        expect(friend.locator('#pp-btn')).to_have_attribute('title', 'Pause')
        friend.locator('#pp-btn').click()
        self.page.wait_for_function("document.querySelector('#jam-session-audio').paused")
        friend.wait_for_function("document.querySelector('#jam-session-audio').paused")
        expect(friend.locator('#progress-track')).to_be_visible()
        with friend.expect_response(lambda response: '/api/jam/control/' in response.url and response.request.post_data_json.get('action') == 'seek'):
            friend.locator('#progress-track').press('ArrowRight')
        expected=self.case.rooms.transact('room')
        self.assertGreaterEqual(expected['position_ms'], 5000)
        position = expected['position_ms'] / 1000
        try:
            self.page.wait_for_function("position => Math.abs(document.querySelector('#jam-session-audio').currentTime-position)<0.4",arg=position,timeout=7000)
            friend.wait_for_function("position => Math.abs(document.querySelector('#jam-session-audio').currentTime-position)<0.4",arg=position,timeout=7000)
        except Exception:
            print('ROOM SEEK:',{key:expected[key] for key in ('position_ms','playing','seek_revision')},flush=True)
            for name,page in [('host',self.page),('member',friend)]:
                print(name,page.evaluate("()=>{const a=document.querySelector('#jam-session-audio');return {position:a.currentTime,duration:a.duration,ready:a.readyState,paused:a.paused,seekable:Array.from({length:a.seekable.length},(_,i)=>[a.seekable.start(i),a.seekable.end(i)]),error:a.error?.message,uiError:document.querySelector('#jam-session-error').textContent};}"),flush=True)
                page.screenshot(path=str(self.artifacts/(name+'-seek-failure.png')),full_page=True)
            raise
        member.close()
        self.assertFalse(self.errors,self.errors)

    def test_single_remote_output_retains_a_player_volume_control(self):
        self.case.join(self.case.alice,'alice','alice-phone')
        self.case.alice.post('/api/jam/presence/',json={'device_id':'alice-phone','name':'Alice phone','status':{'volume':37}},headers={'Test-User':'alice'})
        revision=self.case.rooms.transact('room')['revision']
        self.case.rooms.transact('room','configure',{'command_id':'single-remote','revision':revision,'mode':'single','selected':['alice-phone']})
        self.page.goto(self.origin+'/jam-room/')
        expect(self.page.locator('#jam-session-volumes input[type=range]')).to_have_count(1)
        expect(self.page.locator('#jam-session-volumes input[type=range]')).to_have_attribute('aria-label','Volume: Alice phone')
        self.assertFalse(self.errors,self.errors)

    def test_participants_are_dismissible_and_do_not_change_playback(self):
        self.page.goto(self.origin+'/jam-room/')
        expect(self.page.locator('#jam-session-people')).to_contain_text('1 person in the Jam')
        before=self.case.rooms.transact('room')
        expect(self.page.locator('#jam-session-members')).to_contain_text('Host')
        self.page.screenshot(path=str(self.artifacts/'participants-phone.png'),full_page=True)
        self.page.keyboard.press('Escape')
        expect(self.page.locator('#jam-modal')).to_be_hidden()
        after=self.case.rooms.transact('room')
        self.assertEqual(before['entry_id'],after['entry_id'])
        self.assertEqual(before['playing'],after['playing'])
        self.assertFalse(self.errors,self.errors)

    def test_management_and_queue_fit_phone_tablet_and_desktop(self):
        self.page.goto(self.origin+'/jam-room/')
        expect(self.page.locator('#jam-session-output-title')).to_be_visible()
        for width in (320,390,768,1280):
            self.page.set_viewport_size({'width':width,'height':900})
            self.assertTrue(self.page.evaluate('document.documentElement.scrollWidth <= innerWidth'),f'Horizontal overflow at {width}')
            self.page.screenshot(path=str(self.artifacts/f'host-{width}.png'),full_page=True)
        self.assertFalse(self.errors,self.errors)


if __name__ == '__main__':unittest.main()
