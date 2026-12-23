"""Run production Jam routes and authorization hooks without booting providers."""
import ast
import json
import contextvars
import hashlib
import hmac
import secrets
import threading
from pathlib import Path
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from flask import Flask, Response, request, session, jsonify, render_template

import test_jam_rooms as room_tests
from jam_rooms import JamConflict
from playback_output import PlaybackOutput


class JamRouteTests(unittest.TestCase):
    songs = staticmethod(room_tests.JamRoomsTests.songs)

    def setUp(self):
        room_tests.JamRoomsTests.setUp(self)
        with self.database() as db:
            db.execute('ALTER TABLE jam_tokens ADD COLUMN invite TEXT')
            db.execute('UPDATE jam_tokens SET created_at=?',(time.time(),));db.commit()
        root=Path(__file__).resolve().parents[1]
        app=Flask(__name__,template_folder=str(root/'templates'),static_folder=str(root/'templates'/'static'))
        app.secret_key='isolated-jam-tests'
        app.config['TESTING']=True
        self.app=app
        cache={'room':{'created_at':time.time(),'user_id':'host'}}
        identity=contextvars.ContextVar('identity',default='owner')
        layer=SimpleNamespace(alexa_identity=SimpleNamespace(skill_namespace=lambda _:''),
            alexa_access=SimpleNamespace(enabled=lambda _:True))
        self.ns=dict(hashlib=hashlib,hmac=hmac,_jam_prepare=lambda *args,**kwargs:None,_jam_drive=lambda token:None,json=json,app=app,Response=Response,request=request,session=session,jsonify=jsonify,render_template=render_template,
            _now_playing={},_np_lock=threading.RLock(),time=time,secrets=secrets,get_db=self.database,_jam_members=self.members,_jam_rooms=self.rooms,JamConflict=JamConflict,
            _jam_cache=lambda:cache,JAM_MAX_AGE=86400,
            _mu_web_identity=lambda:dict(id=request.headers['Test-User'],username=request.headers['Test-User'],role='user') if request.headers.get('Test-User') else None,
            _logged_in=lambda:bool(request.headers.get('Test-User')),
            _valid_key_supplied=lambda:request.headers.get('X-Api-Key')=='secret',
            _no_store=lambda response:response,_JAM_ENDED_HTML='<h1>Jam ended</h1>',
            PUBLIC_BASE_URL='https://example.test',_jam_device_serial=lambda claim:'mobile:host-phone',
            _multiuser_layer=layer,_PLAYER_IDENTITY=identity,
            _player_identity_for_user_id=lambda user,role=None:'user:'+str(user),
            _ensure_db=lambda:None,_is_spa_document_path=lambda _:False,
            _PUBLIC_PATHS=(),_PUBLIC_PREFIXES=('/j/','/jam/','/jam-invite/'),
            _is_web_session_path=lambda path:path.startswith(('/api/','/alexa/')),
            _is_api_path=lambda path:path.startswith(('/api/','/alexa/')),
            password_change_allowed=lambda *_:True,API_KEY='secret',
            _remote_login_enabled=lambda:True,_alexa_auth_error=Mock(),
            _client_ip=lambda:'192.0.2.1',_rate_limiter=Mock(),logger=Mock())
        self.ns['_playback_output'] = PlaybackOutput()
        self.ns['_notify_sse'] = lambda: None
        self.ns['_rate_limiter'].check.return_value=(True,0)
        self.ns['_valid_video_id']=lambda video:isinstance(video,str) and len(video)==11
        self.ns['_serve_youtube_stream']=lambda video:Response(b'fixture audio',mimetype='audio/wav')
        names={'_jam_open','_jam_url','_clear_stale_jam_cookie','_jam_membership','_jam_identity_id',
               '_jam_token_valid','_jam_purge_token','_jam_active_token','_jam_guest','_jam_prune_records',
               '_jam_request_allowed','_bind_player_identity','require_api_key','_jam_access_token',
               '_jam_close_all','_rate_limit_group','_check_rate_limit','_jam_detach_account_output'}
        tree=ast.parse((root/'server.py').read_text())
        nodes=[]
        for node in tree.body:
            if isinstance(node,ast.Assign) and any(isinstance(t,ast.Name) and t.id in ('_JAM_PATHS','_JAM_PUBLIC_GET_PREFIXES','_RATE_LIMITS') for t in node.targets):nodes.append(node)
            if isinstance(node,ast.FunctionDef) and node.name in names:
                node.decorator_list=[];nodes.append(node)
        exec(compile(ast.Module(body=nodes,type_ignores=[]),str(root/'server.py'),'exec'),self.ns)
        app.before_request(self.ns['_bind_player_identity'])
        app.before_request(self.ns['require_api_key'])
        app.before_request(self.ns['_check_rate_limit'])
        from jam_routes import register_jam_routes
        register_jam_routes(
            app,
            jam_members=self.ns['_jam_members'],
            rooms=self.ns['_jam_rooms'],
            cache=self.ns['_jam_cache'],
            membership=self.ns['_jam_membership'],
            identity_id=self.ns['_jam_identity_id'],
            access_token=self.ns['_jam_access_token'],
            token_valid=self.ns['_jam_token_valid'],
            active_token=self.ns['_jam_active_token'],
            url=self.ns['_jam_url'],
            open_room=lambda *a, **kw: self.ns['_jam_open'](*a, **kw),
            close_all=self.ns['_jam_close_all'],
            prune_records=self.ns['_jam_prune_records'],
            purge_token=self.ns['_jam_purge_token'],
            clear_stale_jam_cookie=self.ns['_clear_stale_jam_cookie'],
            logged_in=self.ns['_logged_in'],
            valid_key_supplied=self.ns['_valid_key_supplied'],
            mu_web_identity=self.ns['_mu_web_identity'],
            player_identity_for_user_id=self.ns['_player_identity_for_user_id'],
            player_identity=self.ns['_PLAYER_IDENTITY'],
            no_store=self.ns['_no_store'],
            valid_video_id=self.ns['_valid_video_id'],
            error_response=self.ns.get('error_response', Mock()),
            device_serial=self.ns['_jam_device_serial'],
            drive=self.ns['_jam_drive'],
            prepare=self.ns['_jam_prepare'],
            safe_now_playing=self.ns.get('_jam_safe_now_playing', Mock()),
            np_lock=self.ns['_np_lock'],
            np_snapshot=lambda *a, **kw: self.ns['_np_snapshot'](*a, **kw),
            jam_now_playing=self.ns['_now_playing'],
            mobile_devices=self.ns.get('_mobile_devices', Mock()),
            playback_output=self.ns['_playback_output'],
            reset_progress=self.ns.get('_reset_progress', Mock()),
            bump_playback_generation=self.ns.get('_bump_playback_generation', Mock()),
            notify_sse=self.ns['_notify_sse'],
            serve_youtube_stream=lambda *a, **kw: self.ns['_serve_youtube_stream'](*a, **kw),
            build_jam_india_home=self.ns.get('_build_jam_india_home', Mock()),
        )
        app.add_url_rule('/alexa/like/','like',lambda:jsonify(identity=identity.get()),methods=['POST'])
        app.add_url_rule('/api/library/playlists/mine/tracks','playlist',lambda:jsonify(identity=identity.get()),methods=['POST'])
        app.add_url_rule('/alexa/now_playing/','legacy',lambda:jsonify(identity=identity.get()))
        self.host=app.test_client();self.alice=app.test_client();self.guest=app.test_client()

    def tearDown(self):self.temp.cleanup()

    def join(self,client,user=None,device='phone'):
        return client.post('/j/room',json={'device_id':device},headers={'Test-User':user} if user else {})

    def test_concurrent_start_never_displaces_an_active_room(self):
        before = self.rooms.transact('room')
        with self.assertRaises(JamConflict):
            self.ns['_jam_open']('host')
        self.assertEqual(before['queue'], self.rooms.transact('room')['queue'])
        self.assertEqual(self.members.invite('room'), 'room')

    def test_rotating_link_keeps_room_and_rejects_old_and_concurrent_invites(self):
        self.assertEqual(self.join(self.guest).status_code, 200)
        before = self.rooms.transact('room')
        def rotate(user):
            return self.host.post('/alexa/jam/start/', json={'replace_invite':'room'}, headers={'Test-User':user})
        self.assertEqual(rotate('other').status_code, 409)
        response = rotate('host')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(rotate('host').status_code, 409)
        self.assertEqual(self.join(self.alice, 'alice').status_code, 410)
        with self.assertRaises(PermissionError):
            self.members.join('room', 'late', 'Late', invite='room')
        self.assertEqual(self.guest.get('/api/jam/state/').status_code, 200)
        self.assertEqual(self.alice.post(response.json['url'], json={'display_name':'Rae'}).status_code, 200)
        self.assertIn('Rae', [m['name'] for m in self.members.list('room')])
        after = self.rooms.transact('room')
        for field in ('queue', 'entry_id', 'selected', 'queue_version', 'transport_revision'):
            self.assertEqual(before[field], after[field])

    def test_start_filters_invalid_rows_without_losing_second_occurrence(self):
        self.ns['_jam_open'] = lambda user: 'room'
        a,b,c = self.songs()
        self.ns['_np_snapshot'] = lambda serial: dict(queue=[a, {}, b, a, c], queue_index=3,
                                                    video_id=a['video_id'], playing=False)
        response = self.host.post('/alexa/jam/start/', json={}, headers={'Test-User':'host'})
        self.assertEqual(response.status_code, 200)
        state = self.rooms.transact('room')
        self.assertEqual(state['queue_index'], 2)
        self.assertEqual(state['queue'][3]['video_id'], c['video_id'])
        self.assertFalse(state['playing'])

    def test_explicit_phone_join_selects_guest_without_changing_host_playback(self):
        before = self.rooms.transact('room')
        response = self.alice.post('/j/room', json={'device_id':'alice-phone', 'listen':True, 'name':'Tablet'}, headers={'Test-User':'alice'})
        self.assertEqual(response.status_code, 200)
        after = self.rooms.transact('room')
        self.assertEqual(after['selected'], ['host-phone', 'alice-phone'])
        self.assertEqual(after['mode'], 'multiple')
        for field in ('entry_id', 'queue', 'position_ms', 'transport_revision', 'seek_revision'):
            self.assertEqual(after[field], before[field], field)

    def test_phone_join_retry_after_cookie_renewal(self):
        payload = {'device_id': 'alice-phone', 'listen': True, 'name': 'Phone'}
        for attempt in range(3):
            client = self.app.test_client()
            response = client.post('/j/room', json=payload, headers={'Test-User': 'alice'})
            self.assertEqual(response.status_code, 200)
            response = client.post('/api/jam/presence/', json={'device_id': 'alice-phone', 'name': 'Phone'}, headers={'Test-User': 'alice'})
            self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.members.list('room')), 1)

    def test_host_ending_room_preserves_host_playback_and_revokes_participant(self):
        self.join(self.alice, 'alice')
        first = self.rooms.transact('room')
        final = self.rooms.transact('room', 'next', {'revision': first['revision'], 'command_id': 'next'})
        self.ns['_now_playing'].update(playing=True, video_id=final['video_id'],
                                       _jam_driver_room='room', _jam_driver_entry=final['entry_id'])
        reply = self.host.post('/alexa/jam/stop/', json={}, headers={'Test-User':'host'})
        self.assertEqual(reply.status_code, 200)
        self.assertTrue(reply.json['keep_playing'])
        self.assertTrue(self.ns['_now_playing']['playing'])
        self.assertEqual(self.ns['_now_playing']['queue_index'], 1)
        self.assertEqual(self.ns['_now_playing']['queue'], final['queue'])
        self.assertNotIn('_jam_driver_room', self.ns['_now_playing'])
        self.assertEqual(self.ns['_now_playing']['_jam_keep_playing_room'], 'room')
        self.assertFalse(self.alice.get('/api/jam/state/', headers={'Test-User':'alice'}).json['active'])

    def test_participant_cannot_end_room_but_can_leave_without_pausing_host(self):
        self.join(self.alice, 'alice')
        self.ns['_now_playing'].update(playing=True)
        denied = self.alice.post('/alexa/jam/stop/', json={}, headers={'Test-User':'alice'})
        self.assertEqual(denied.status_code, 403)
        left = self.alice.post('/api/jam/leave/', json={}, headers={'Test-User':'alice'})
        self.assertEqual(left.status_code, 200)
        self.assertTrue(self.ns['_now_playing']['playing'])
        self.assertTrue(self.host.get('/api/jam/state/', headers={'Test-User':'host'}).json['active'])

    def test_invitation_get_shows_consent_without_joining(self):
        response=self.alice.get('/j/room',headers={'Test-User':'alice'})
        self.assertEqual(response.status_code,200)
        self.assertIn(b'Join Jam',response.data)
        with self.alice.session_transaction() as cookie:self.assertNotIn('jam',cookie)

    def test_signed_in_join_preserves_personal_identity_for_likes_and_playlists(self):
        self.assertEqual(self.join(self.alice,'alice').status_code,200)
        for path in ('/alexa/like/','/api/library/playlists/mine/tracks'):
            response=self.alice.post(path,json={'video_id':'aaaaaaaaaaa'},headers={'Test-User':'alice'})
            self.assertEqual(response.get_json()['identity'],'user:alice')

    def test_guest_cannot_call_private_account_actions_or_legacy_host_playback(self):
        self.join(self.guest)
        for path in ('/alexa/like/','/api/library/playlists/mine/tracks'):
            self.assertEqual(self.guest.post(path,json={}).status_code,401)
        self.assertEqual(self.guest.get('/alexa/now_playing/').status_code,401)

    def test_host_opening_own_invite_does_not_become_member(self):
        self.assertTrue(self.join(self.host,'host').get_json()['host'])
        with self.host.session_transaction() as cookie:self.assertNotIn('jam',cookie)

    def test_invalid_or_ended_invite_is_gone(self):
        self.assertEqual(self.guest.get('/j/missing').status_code,410)

    def test_guest_sees_shared_queue_but_not_member_credentials(self):
        self.join(self.guest)
        data=self.guest.get('/api/jam/state/').get_json()
        self.assertTrue(data['active']);self.assertFalse(data['host'])
        self.assertEqual(data['members'],[])
        self.assertEqual(data['playback']['video_id'],'aaaaaaaaaaa')

    def test_member_can_choose_outputs_but_cannot_remove_users(self):
        self.join(self.alice,'alice')
        headers={'Test-User':'alice'}
        self.assertEqual(self.alice.post('/alexa/jam/remove/',json={'member_id':'x'},headers=headers).status_code,403)
        self.assertEqual(self.alice.post('/api/jam/control/',json={'action':'configure','mode':'single','selected':[],'revision':1,'command_id':'configure'},headers=headers).status_code,200)

    def test_removed_member_cannot_control_and_cannot_rejoin(self):
        self.join(self.alice,'alice')
        data=self.host.get('/api/jam/state/',headers={'Test-User':'host'}).get_json()
        member=data['members'][0]['id']
        self.assertEqual(self.host.post('/alexa/jam/remove/',json={'member_id':member},headers={'Test-User':'host'}).status_code,200)
        self.assertEqual(self.alice.post('/api/jam/control/',json={'action':'pause','command_id':'x'},headers={'Test-User':'alice'}).status_code,403)
        self.assertEqual(self.join(self.alice,'alice').status_code,403)

    def test_json_csrf_fence_rejects_cross_site_form_join_and_commands(self):
        self.assertEqual(self.guest.post('/j/room',data={'device_id':'phone'}).status_code,415)
        self.join(self.guest)
        self.assertEqual(self.guest.post('/api/jam/control/',data={'action':'pause'}).status_code,401)

    def test_malformed_json_object_is_rejected(self):
        self.assertEqual(self.guest.post('/j/room',json=['bad']).status_code,400)
        self.join(self.guest)
        self.assertEqual(self.guest.post('/api/jam/control/',json=['bad']).status_code,400)

    def test_member_cannot_register_a_different_users_device(self):
        self.join(self.alice,'alice',device='alice-phone')
        response=self.alice.post('/api/jam/presence/',json={'device_id':'host-phone'},headers={'Test-User':'alice'})
        self.assertEqual(response.status_code,403)

    def test_host_can_choose_multiple_registered_outputs(self):
        self.join(self.alice,'alice',device='alice-phone')
        self.alice.post('/api/jam/presence/',json={'device_id':'alice-phone','name':'Alice phone'},headers={'Test-User':'alice'})
        self.host.post('/api/jam/presence/',json={'device_id':'host-phone','name':'Host phone'},headers={'Test-User':'host'})
        state=self.host.get('/api/jam/state/',headers={'Test-User':'host'}).get_json()['playback']
        response=self.host.post('/api/jam/control/',json={'action':'configure','mode':'multiple','selected':['host-phone','alice-phone'],'command_id':'mode','revision':state['revision']},headers={'Test-User':'host'})
        self.assertEqual(response.status_code,200)
        self.assertTrue(self.alice.get('/api/jam/state/?device_id=alice-phone',headers={'Test-User':'alice'}).get_json()['listen'])

    def test_revoked_signed_in_member_keeps_personal_account_access(self):
        self.join(self.alice,'alice')
        with self.alice.session_transaction() as cookie:member=cookie['jam_member']
        self.members.remove('room',member)
        self.assertEqual(self.alice.post('/alexa/like/',json={},headers={'Test-User':'alice'}).status_code,200)
        self.assertTrue(self.alice.get('/api/jam/state/',headers={'Test-User':'alice'}).get_json()['revoked'])

    def test_removed_anonymous_guest_can_observe_revocation_and_clear_cookie(self):
        self.join(self.guest)
        with self.guest.session_transaction() as cookie:member=cookie['jam_member']
        self.members.remove('room',member)
        data=self.guest.get('/api/jam/state/').get_json()
        self.assertFalse(data['active']);self.assertTrue(data['revoked'])
        self.assertEqual(self.guest.post('/api/jam/leave/',json={}).status_code,200)
        with self.guest.session_transaction() as cookie:self.assertNotIn('jam',cookie)

    def test_other_workers_token_revocation_is_seen_without_cache_restart(self):
        self.join(self.alice,'alice')
        with self.database() as db:
            db.execute("DELETE FROM jam_tokens WHERE token='room'");db.commit()
        data=self.alice.get('/api/jam/state/',headers={'Test-User':'alice'}).get_json()
        self.assertFalse(data['active']);self.assertTrue(data['revoked'])

    def test_expired_invitation_cannot_be_joined(self):
        with self.database() as db:
            db.execute('UPDATE jam_tokens SET created_at=?',(time.time()-90000,));db.commit()
        self.assertEqual(self.join(self.alice,'alice').status_code,410)

    def test_removed_guest_cannot_bypass_removal_by_clicking_leave_then_reopening_invite(self):
        self.join(self.guest)
        with self.guest.session_transaction() as cookie:member=cookie['jam_member']
        self.members.remove('room',member)
        self.guest.post('/api/jam/leave/',json={})
        self.assertEqual(self.join(self.guest).status_code,403)

    def test_stable_queue_is_omitted_only_when_the_room_epoch_and_version_match(self):
        self.join(self.alice,'alice')
        headers={'Test-User':'alice'}
        first=self.alice.get('/api/jam/state/',headers=headers).get_json()['playback']
        query=f"?queue_epoch={first['queue_epoch']}&queue_version={first['queue_version']}"
        slim=self.alice.get('/api/jam/state/'+query,headers=headers).get_json()['playback']
        self.assertNotIn('queue',slim)
        self.assertEqual(slim['video_id'],first['video_id'])
        other=self.alice.get('/api/jam/state/?queue_epoch=old-room&queue_version=1',headers=headers).get_json()['playback']
        self.assertIn('queue',other)

    def test_room_presence_budget_is_separate_from_personal_api_and_other_nat_participants(self):
        self.join(self.alice,'alice')
        self.alice.get('/api/jam/state/',headers={'Test-User':'alice'})
        first=self.ns['_rate_limiter'].check.call_args.args
        self.assertEqual(first[1],'jam_sync')
        self.alice.post('/alexa/like/',json={},headers={'Test-User':'alice'})
        self.assertEqual(self.ns['_rate_limiter'].check.call_args.args[1],'api')
        self.join(self.guest)
        self.guest.get('/api/jam/state/')
        second=self.ns['_rate_limiter'].check.call_args.args
        self.assertEqual(second[1],'jam_sync')
        self.assertNotEqual(first[0],second[0])

    def test_logout_detaches_only_the_acting_accounts_phone_output(self):
        close=Mock()
        state={'playing':True}
        self.ns.update(_playback_output=SimpleNamespace(snapshot=lambda:dict(playback_output='phone',output_owner='alice-phone'),close_phone=close),
            _np_lock=threading.Lock(),_now_playing=state,_reset_progress=Mock(),_computed_position_ms=lambda:5000,_notify_sse=Mock())
        self.ns['_jam_detach_account_output']()
        close.assert_called_once_with('alice-phone')
        self.assertFalse(state['playing'])

    def test_browser_audio_is_limited_to_room_tracks_and_live_membership(self):
        self.join(self.guest)
        self.assertEqual(self.guest.get('/api/jam/audio/aaaaaaaaaaa').status_code,200)
        self.assertEqual(self.guest.get('/api/jam/audio/zzzzzzzzzzz').status_code,403)
        with self.guest.session_transaction() as cookie:member=cookie['jam_member']
        self.members.remove('room',member)
        self.assertNotEqual(self.guest.get('/api/jam/audio/aaaaaaaaaaa').status_code,200)

    def test_public_app_association_uses_expected_package_and_certificate(self):
        data=self.guest.get('/.well-known/assetlinks.json').get_json()[0]['target']
        self.assertEqual(data['package_name'],'in.synthora.musicbox')
        self.assertEqual(len(data['sha256_cert_fingerprints'][0].split(':')),32)


    def test_offline_outputs_are_hidden_and_cannot_be_selected(self):
        headers={'Test-User':'host'}
        self.host.post('/api/jam/presence/',json={'device_id':'host-phone','devices':[
            {'id':'phone','name':'Phone','kind':'phone','online':True},
            {'id':'alexa:offline','name':'Offline Echo','kind':'alexa','online':False}]},headers=headers)
        data=self.host.get('/api/jam/state/',headers=headers).get_json()
        self.assertEqual([o['device'] for o in data['outputs']],['host-phone'])
        response=self.host.post('/api/jam/control/',json={'action':'configure','mode':'single',
            'selected':['host-phone'],'targets':{'host-phone':'alexa:offline'},
            'revision':data['playback']['revision'],'command_id':'offline'},headers=headers)
        self.assertEqual(response.status_code,400)
        with self.database() as db:
            db.execute("UPDATE jam_outputs SET seen=0 WHERE device='host-phone'");db.commit()
        self.assertEqual(self.host.get('/api/jam/state/',headers=headers).get_json()['outputs'],[])

    def test_selected_member_can_stream_in_single_and_multiple_modes_but_anonymous_request_cannot(self):
        headers={'Test-User':'alice'}
        self.join(self.alice,'alice',device='alice-phone')
        self.alice.post('/api/jam/presence/',json={'device_id':'alice-phone'},headers=headers)
        self.host.post('/api/jam/presence/',json={'device_id':'host-phone'},headers={'Test-User':'host'})
        for mode,selected in [('single',['alice-phone']),('multiple',['alice-phone','host-phone'])]:
            state=self.host.get('/api/jam/state/',headers={'Test-User':'host'}).get_json()['playback']
            response=self.host.post('/api/jam/control/',json={'action':'configure','mode':mode,'selected':selected,
                'revision':state['revision'],'command_id':mode},headers={'Test-User':'host'})
            self.assertEqual(response.status_code,200)
            self.assertTrue(self.alice.get('/api/jam/state/?device_id=alice-phone',headers=headers).get_json()['listen'])
            video=state['queue'][0]['video_id']
            self.assertEqual(self.alice.get('/api/jam/audio/'+video,headers=headers).status_code,200)
            self.assertEqual(self.app.test_client().get('/api/jam/audio/'+video).status_code,401)

    def test_local_sync_key_is_shared_only_by_current_room_participants(self):
        self.join(self.alice,'alice',device='alice-phone')
        host=self.host.get('/api/jam/state/',headers={'Test-User':'host'}).get_json()
        guest=self.alice.get('/api/jam/state/',headers={'Test-User':'alice'}).get_json()
        self.assertEqual(host['local_sync_key'],guest['local_sync_key'])
        self.assertEqual(len(host['local_sync_key']),64)
        self.assertNotIn('local_sync_key',self.app.test_client().get('/api/jam/state/').get_json())
        with self.alice.session_transaction() as cookie:member=cookie['jam_member']
        self.members.remove('room',member)
        self.assertNotIn('local_sync_key',self.alice.get('/api/jam/state/',headers={'Test-User':'alice'}).get_json())
        self.assertNotEqual(host['local_sync_key'],self.host.get('/api/jam/state/',headers={'Test-User':'host'}).get_json()['local_sync_key'])

    def test_participant_sheet_can_show_names_without_exposing_guest_membership_ids(self):
        self.join(self.alice,'alice',device='alice-phone')
        self.host.post('/api/jam/presence/',json={'device_id':'host-phone'},headers={'Test-User':'host'})
        host=self.host.get('/api/jam/state/',headers={'Test-User':'host'}).get_json()
        guest=self.alice.get('/api/jam/state/',headers={'Test-User':'alice'}).get_json()
        self.assertEqual(host['host_name'],'host')
        self.assertEqual(guest['host_name'],'host')
        self.assertEqual(guest['participants'][0]['name'],'alice')
        self.assertNotEqual(host['participants'][0]['id'],guest['participants'][0]['id'])
        self.assertEqual(guest['members'],[])


if __name__ == '__main__':unittest.main()
