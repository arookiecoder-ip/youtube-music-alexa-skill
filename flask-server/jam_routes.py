"""Host and participant HTTP routes for shared playback."""
import hashlib
import hmac
import json
import logging
import secrets
import time

from flask import Response, jsonify, redirect, render_template, request, session

import alexa_remote
import home_feed
from feed_cache import FeedCache
from jam_rooms import JamConflict
from playback_output import OutputConflict

logger = logging.getLogger(__name__)


_JAM_ENDED_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Jam ended</title>
<style>
  body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
         background:#0a0a0a; color:#eee; font-family:system-ui,-apple-system,sans-serif; }
  .card { text-align:center; padding:32px; }
  .card h1 { font-size:1.3rem; margin:0 0 8px; }
  .card p { color:#999; font-size:.9rem; margin:0; }
</style></head>
<body><div class="card"><h1>This jam has ended</h1>
<p>The link is no longer active. Ask the host for a new one.</p></div></body></html>"""


def register_jam_routes(
        app, *,
        jam_members, rooms, cache, membership, identity_id, access_token, token_valid,
        active_token, url, open_room, close_all, prune_records, purge_token,
        clear_stale_jam_cookie,
        logged_in, valid_key_supplied, mu_web_identity, player_identity_for_user_id,
        player_identity, no_store, valid_video_id, error_response,
        device_serial, drive, prepare, safe_now_playing, np_lock, np_snapshot,
        jam_now_playing, mobile_devices, playback_output, reset_progress,
        bump_playback_generation, notify_sse, serve_youtube_stream, build_jam_india_home,
):
    """Bind room services and account-aware playback proxies once per app."""
    @app.route("/alexa/jam/start/", methods=["POST"])
    def jam_start():
        """Owner-only (session or API key — guests can't reach /alexa/jam/*).
        Start a new room or explicitly rotate the invitation for an existing one."""
        if membership():
            return jsonify(error='Leave your current Jam before starting another.'), 409
        clear_stale_jam_cookie()
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify(error='Expected a JSON object.'), 400
        if 'replace_invite' in body:
            previous = body['replace_invite']
            token = active_token(identity_id())
            if not isinstance(previous, str) or not token or not jam_members.rotate(token, previous):
                return jsonify(error='The invite changed. Refresh the Jam before replacing it.'), 409
            return jsonify(ok=True, active=True, url=url(token),
                           queue_epoch=hashlib.sha256(token.encode()).hexdigest()[:16])
        device_id = body.get('device_id')
        serial = device_serial(claim=device_id if isinstance(device_id, str) else '')
        if not serial:
            return error_response(
                'No playback device. Play something in this browser or link an Alexa '
                'device, then start the jam again.', 409)
        with np_lock:
            seed = np_snapshot(serial)
            output = playback_output.snapshot()
            jam_now_playing.pop('_jam_keep_playing_room', None)
        echo = None
        if output['playback_output'] == 'alexa' and not serial.startswith('mobile:'):
            devices, _ = alexa_remote.remote.devices(refresh=False)
            device = next((row for row in devices or [] if row.get('serial') == serial), {})
            user = mu_web_identity() or {}
            echo = dict(serial=serial, identity=player_identity.get(),
                        name=device.get('name') or 'Alexa', username=user.get('username') or 'Host')
        try:
            token = open_room(identity_id())
        except JamConflict as exc:
            return error_response(str(exc), 409)
        # Remap the original occurrence through filtering, including repeated videos.
        rows = [(i, row) for i, row in enumerate(seed.get('queue') or [])
                if isinstance(row, dict) and valid_video_id(row.get('video_id'))]
        seed['queue'] = [row for _, row in rows]
        candidates = [(i, original, row) for i, (original, row) in enumerate(rows)
                      if row['video_id'] == seed.get('video_id')]
        seed['queue_index'] = next((i for i, _, row in candidates
                                    if seed.get('entry_id') and row.get('entry_id') == seed['entry_id']),
                                   next((i for i, original, _ in candidates if original == seed.get('queue_index')),
                                        candidates[0][0] if candidates else 0))
        jam_members.ensure()
        local_output = serial.removeprefix('mobile:') if serial.startswith('mobile:') else ''
        try:
            rooms.start(token, seed, local_output, echo=echo)
        except JamConflict as exc:
            close_all(identity_id())
            return error_response(str(exc), 409)
        if echo:
            drive(token)
        if isinstance(device_id,str) and device_id and isinstance(body.get('devices'),list):
            user=mu_web_identity()
            try:
                rooms.presence(token,device_id,None,body.get('name') or 'This phone',
                    details={'username':(user or {}).get('username','Host'),'kind':body.get('kind','phone'),
                             'identity':player_identity_for_user_id(user['id']) if user else 'owner','devices':body['devices'][:32]},status=body.get('status'))
            except JamConflict as exc:
                close_all(identity_id())
                return error_response(str(exc),409)
            drive(token)
        return jsonify(ok=True, active=True, url=url(token),
                       queue_epoch=hashlib.sha256(token.encode()).hexdigest()[:16])

    def _restore_jam_playback(token, playback, browser_id):
        """Install the final Jam queue under the account's playback lock."""
        output = playback_output.snapshot()
        queue = playback['queue']
        index = playback['queue_index']
        track = queue[index] if 0 <= index < len(queue) else {}
        echo_video = jam_now_playing.get('video_id')
        keep_echo = (bool(echo_video) and output['playback_output'] == 'alexa'
                     and jam_now_playing.get('playing'))
        jam_now_playing['_jam_keep_playing_room'] = token
        if jam_now_playing.get('_jam_driver_room') == token:
            jam_now_playing.pop('_jam_driver_room', None)
        if keep_echo:
            # Jam has an independent playback clock. Keep the Echo's active
            # stream and use its actual track to anchor the returned queue.
            if track.get('video_id') != echo_video:
                index = next((i for i, row in enumerate(queue) if row['video_id'] == echo_video), -1)
                if index == -1:
                    index = max(0, playback['queue_index'])
                    current = {key: jam_now_playing[key] for key in
                               ('video_id', 'title', 'artist', 'artists', 'thumbnail', 'duration_ms')
                               if key in jam_now_playing}
                    queue = queue[:index] + [current] + queue[index:]
            jam_now_playing.update(queue=queue, queue_index=index, queue_web_dirty=True)
            return

        online = {device['id'] for device in mobile_devices.list()}
        targets = playback.get('targets', {})
        selected = {device for device in playback['selected'] if not targets.get(device, '').startswith('alexa:')}
        browser_selected = (isinstance(browser_id, str) and browser_id.startswith('browser-')
                            and browser_id in online and browser_id in selected)
        owner = output['output_owner'] if output['playback_output'] == 'phone' else ''
        if not owner and browser_selected and not jam_now_playing.get('playing'):
            owner = browser_id
        playing = False
        if owner in online and not output['handoff_pending']:
            try:
                # The new token rejects old queue reports and makes the existing
                # renderer hydrate the final Jam queue via normal handoff polling.
                playback_output.select_idle_phone(owner, output['output_token'])
                playing = bool(track and playback['playing'] and owner in selected)
            except OutputConflict:
                pass

        jam_now_playing.pop('_playback_error_event', None)
        jam_now_playing.update(queue=queue, queue_index=index, queue_web_dirty=True,
            video_id=track.get('video_id', ''), title=track.get('title', ''),
            artist=track.get('artist', ''), artists=track.get('artists', []),
            thumbnail=track.get('thumbnail', ''), duration_ms=track.get('duration_ms', 0),
            playing=playing, playback_confirmed=not playing, playback_processing=playing,
            playback_instance=None, playback_error=None, updated_at=time.time(),
            playback_revision=int(jam_now_playing.get('playback_revision', 0)) + 1)
        reset_progress(playback['position_ms'])
        bump_playback_generation()

    @app.route("/alexa/jam/stop/", methods=["POST"])
    def jam_stop():
        """Revoke the invite and hand the final playback state back to the host."""
        if membership():
            return jsonify(error='Only the host can end this Jam.'), 403
        token = active_token(identity_id())
        if token:
            body = request.get_json(silent=True)
            browser_id = body.get('device_id') if isinstance(body, dict) else None
            with np_lock:
                try:
                    playback = rooms.transact(token, close=True)
                except PermissionError:
                    return jsonify(ok=True, active=False, keep_playing=True)
                except JamConflict:
                    # An old invite can exist without a playback record.
                    purge_token(token)
                    return jsonify(ok=True, active=False, keep_playing=True)
                _restore_jam_playback(token, playback, browser_id)
            cache().pop(token, None)
            prune_records()
            notify_sse()
        return jsonify(ok=True, active=False, keep_playing=True)

    @app.route("/alexa/jam/status/", methods=["GET"])
    def jam_status():
        token = active_token(identity_id())
        if not token:
            return jsonify({'active': False})
        return jsonify({'active': True, 'url': url(token)})

    @app.route("/alexa/jam/qr/", methods=["GET"])
    def jam_qr():
        token = active_token(identity_id())
        if not token:
            return jsonify({'error': 'no active jam'}), 404
        try:
            import io
            import qrcode
            import qrcode.image.svg
        except Exception:
            logger.exception("qrcode package is unavailable")
            return jsonify({'error': 'QR generation is unavailable'}), 503

        img = qrcode.make(url(token), image_factory=qrcode.image.svg.SvgImage)
        out = io.BytesIO()
        img.save(out)
        resp = Response(out.getvalue(), mimetype='image/svg+xml')
        resp.headers['Cache-Control'] = 'no-store'
        return resp

    @app.route('/.well-known/assetlinks.json')
    def android_asset_links():
        # Public certificate only; the private signing key stays in GitHub Actions.
        return jsonify([{'relation': ['delegate_permission/common.handle_all_urls'],
            'target': {'namespace': 'android_app', 'package_name': 'in.synthora.musicbox',
            'sha256_cert_fingerprints': ['F9:5F:9D:C7:05:DC:75:11:BE:87:C3:8E:83:F8:F0:AA:F7:1F:AE:61:AD:25:41:FB:F8:64:FE:2A:D2:F4:92:3C']}}])

    @app.route("/jam-invite/<token>", methods=["GET", "POST"])
    @app.route("/j/<token>", methods=["GET", "POST"])
    @app.route("/jam/<token>", methods=["GET", "POST"])
    def jam_join(token):
        invite = token
        token = jam_members.resolve(invite)
        if not token or not token_valid(token):
            return no_store(app.make_response((_JAM_ENDED_HTML, 410)))
        if request.method == 'GET':
            return no_store(app.make_response(render_template('jam_invite.html', token=invite)))
        if not request.is_json:
            return jsonify(error='Use the Join Jam button.'), 415
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify(error='Expected a JSON object.'), 400
        user_id = identity_id()
        entry = cache()[token]
        if (logged_in() or valid_key_supplied()) and entry['user_id'] == user_id:
            return jsonify(ok=True, host=True)
        if session.get('jam') and session['jam'] != token and membership():
            return jsonify(error='Leave your current Jam before joining another.'), 409
        if active_token(user_id) and logged_in():
            return jsonify(error='End your current Jam before joining another.'), 409
        device_id = body.get('device_id', '')
        if not isinstance(device_id, str) or len(device_id) > 128:
            return jsonify(error='Invalid device.'), 400
        user = mu_web_identity()
        display_name = body.get('display_name', '')
        if not isinstance(display_name, str) or len(display_name) > 40 or not all(c.isprintable() for c in display_name):
            return jsonify(error='Choose a name of up to 40 characters.'), 400
        name = (user or {}).get('username') or display_name.strip() or 'Guest'
        if not user and not logged_in():
            if not session.get('jam_guest_identity'):
                session['jam_guest_identity'] = 'guest:' + secrets.token_urlsafe(24)
            user_id = session['jam_guest_identity']
        try:
            member = jam_members.join(token, user_id, name, device_id, session.get('jam_member'), invite=invite)
        except PermissionError as exc:
            return jsonify(error=str(exc)), 403
        session['jam'] = token
        session['jam_member'] = member
        if body.get('listen') is True and device_id:
            devices=[d for d in body.get('devices',[]) if isinstance(d,dict) and d.get('kind')=='phone'] if isinstance(body.get('devices'),list) else []
            rooms.presence(token,device_id,member,body.get('name') or 'Phone',
                details={'username':name,'kind':'phone','identity':player_identity_for_user_id(user['id']) if user else None,
                         'devices':devices or [{'id':'phone','kind':'phone','name':body.get('name') or 'Phone','active':True,'online':True}]})
            rooms.attach_phone(token,member,device_id)
            drive(token)
        return jsonify(ok=True, host=False)

    @app.route('/jam-room/', methods=['GET'])
    def jam_room_page():
        token, member = access_token()
        if not token:
            return no_store(app.make_response((_JAM_ENDED_HTML, 410)))
        return no_store(redirect('/?jam=1'))

    @app.route('/api/jam/audio/<video_id>', methods=['GET', 'HEAD'])
    def jam_audio(video_id):
        token, member = access_token()
        if not token:
            return jsonify(error='Your Jam access has ended.'), 403
        try:
            state = rooms.transact(token, member=member['id'] if member else None)
        except (PermissionError, JamConflict) as exc:
            return jsonify(error=str(exc)), 403
        if not valid_video_id(video_id) or not any(row['video_id'] == video_id for row in state['queue']):
            return jsonify(error='This song is not in the Jam.'), 403
        entry = cache()[token]
        player_identity.set(player_identity_for_user_id(entry['user_id']) if entry['user_id'] else 'owner')
        response = serve_youtube_stream(video_id)
        if isinstance(response, Response) and request.method != 'HEAD':
            original = response.response
            member_id = member['id'] if member else None
            user_id = member['user_id'] if member else None
            def guarded_audio():
                checked = 0
                try:
                    for chunk in original:
                        now = time.monotonic()
                        if now - checked >= 1:
                            checked = now
                            if not token_valid(token) or member_id and not jam_members.get(member_id, token, user_id):
                                break
                        yield chunk
                finally:
                    close = getattr(original, 'close', None)
                    if close:
                        close()
            response.response = guarded_audio()
        return response

    @app.route('/api/jam/state/', methods=['GET'])
    def jam_state():
        token, member = access_token()
        if not token:
            return jsonify(active=False, revoked=bool(session.get('jam')),
                           keep_playing=bool(jam_now_playing.get('_jam_keep_playing_room')))
        try:
            playback = rooms.transact(token, member=member['id'] if member else None)
            drive(token)
            prepare(token,playback,expand=bool(playback['queue']) and len(playback['queue'])-playback['queue_index']<=2)
            playback = rooms.presented(token, playback)
        except (JamConflict, PermissionError) as exc:
            return jsonify(error=str(exc)), 409
        if (request.args.get('queue_epoch') == playback['queue_epoch'] and
                request.args.get('queue_version') == str(playback['queue_version'])):
            playback.pop('queue', None)
        members = jam_members.list(token)
        host = member is None
        unique_members = {}
        for participant in members:
            unique_members.setdefault(participant['user_id'] or participant['id'], participant)
        device = request.args.get('device_id', '')
        outputs = rooms.outputs(token)
        visible = []
        host_name = None
        for output in outputs:
            details = json.loads(output['details'])
            if output['member'] is None and not host_name:
                host_name = details.get('username')
            if not rooms.online(output):
                continue
            status = json.loads(output['status'])
            visible.append(dict(
                device=output['device'], name=output['name'], online=True,
                error=output['error'] or status.get('volume_error', ''),
                username=output['member_name'] or details.get('username', 'Host'),
                volume=status.get('volume'), playing=bool(status.get('playing')),
                processing=bool(status.get('processing')), confirmed=bool(status.get('confirmed')),
                kind=details.get('kind', 'phone'), devices=details.get('devices', []),
            ))
        return no_store(jsonify(active=True, host=host, url=url(token), playback=playback,
            host_name=host_name or 'Host',
            participants=[{'id': m['id'] if host else 'participant-'+str(i), 'name':m['name']} for i,m in enumerate(unique_members.values())],
            local_sync_key=hmac.new(str(app.secret_key).encode(),('jam-local-sync:'+token+':'+','.join(sorted(m['id'] for m in members))).encode(),hashlib.sha256).hexdigest(),
            members=[{'id': m['id'], 'name': m['name']} for m in unique_members.values()] if host else [],
            error=next((o['error'] for o in outputs if o['device'] in playback['selected'] and o['error']),None) if not playback['playback_confirmed'] else None,
            outputs=visible,
            listen=device in playback['selected'],
            member_count=len({m['user_id'] or m['id'] for m in members}) + 1))

    @app.route('/api/jam/presence/', methods=['POST'])
    def jam_presence():
        token, member = access_token()
        if not token:
            return jsonify(error={'code':'jam_access_revoked', 'message':'Your Jam access has ended.'}), 403
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify(error='Expected a JSON object.'), 400
        device = body.get('device_id')
        if not isinstance(device, str) or not 1 <= len(device) <= 128 or member and member['device_id'] != device:
            return jsonify(error='This device has not joined the Jam.'), 403
        try:
            rooms.presence(token, device, member['id'] if member else None,
                body.get('name') or 'Audio player', body.get('error') or '',
                details={'username': member['name'] if member else (mu_web_identity() or {}).get('username','Host'),
                         'kind':'alexa' if body.get('kind')=='alexa' else 'phone',
                         'identity':player_identity_for_user_id(mu_web_identity()['id']) if mu_web_identity() else ('owner' if member is None else None),
                         'devices':body.get('devices',[])[:32] if isinstance(body.get('devices',[]),list) else []},
                status=body.get('status'),ack=body.get('ack'))
        except JamConflict as exc:
            return jsonify(error=str(exc)),409
        except (ValueError, TypeError) as exc:
            return jsonify(error=str(exc)),400
        except PermissionError as exc:
            return jsonify(error=str(exc)), 403
        drive(token)
        return jsonify(ok=True, commands=rooms.device_commands(token,device,member['id'] if member else None))

    @app.route('/api/jam/control/', methods=['POST'])
    def jam_control():
        token, member = access_token()
        if not token:
            return jsonify(error={'code':'jam_access_revoked', 'message':'Your Jam access has ended.'}), 403
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify(error='Expected a JSON object.'), 400
        action = body.get('action')
        if not isinstance(action, str) or not action:
            return jsonify(error='Choose a Jam action.'), 400
        if action == 'configure':
            catalog = rooms.outputs(token)
            allowed = {o['device'] for o in catalog if rooms.online(o)}
            targets=body.get('targets',{})
            if not isinstance(targets,dict) or any(not isinstance(value,str) or not any(o['device']==key and rooms.online(o) and any(isinstance(d,dict) and d.get('id')==value and d.get('online',True) for d in json.loads(o['details']).get('devices',[])) for o in catalog) for key,value in targets.items()):
                return jsonify(error='Choose a connected participant device.'),400
            selected = body.get('selected')
            if not isinstance(selected, list) or any(not isinstance(d, str) or d not in allowed for d in selected):
                return jsonify(error='Choose a connected Jam output.'), 400
        try:
            if action == 'volume':
                rooms.volume(token,body.get('device_id'),body.get('value'),member['id'] if member else None)
                return jsonify(ok=True)
            state = rooms.transact(token, action, body, member['id'] if member else None)
            drive(token)
            if action in ('queue','select','next','previous','play','retry','radio'):
                prepare(token,state,expand=action=='radio' or action=='queue' and len(state['queue'])==1)
            state = rooms.presented(token,state)
        except PermissionError as exc:
            return jsonify(error=str(exc)), 403
        except JamConflict as exc:
            return jsonify(error=str(exc)), 409
        except (ValueError, TypeError) as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(ok=True, playback=state)

    @app.route('/alexa/jam/remove/', methods=['POST'])
    def jam_remove_member():
        token = active_token(identity_id())
        if not token or not (logged_in() or valid_key_supplied()):
            return jsonify(error='Only the host can remove participants.'), 403
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify(error='Expected a JSON object.'), 400
        member_id = body.get('member_id')
        if not isinstance(member_id, str):
            return jsonify(error='Choose a participant.'), 400
        if not jam_members.remove(token, member_id):
            return jsonify(error='Participant not found.'), 404
        return jsonify(ok=True)

    public_home = FeedCache(force_after=300, ttl=300, workers=1, wait=5, maxsize=1)

    @app.route('/api/jam/session/', methods=['GET'])
    def jam_guest_session():
        """The guest handshake: what the room plays and where it plays.

        The jam cookie has already bound this request to the host's identity, so
        `status` and the playback target describe the host's account. A guest has
        no session of its own, which is why availability is decided by the
        resolved target — an Echo *or* the host's live browser — rather than by
        the guest's Amazon login.
        """
        status = alexa_remote.remote.status()
        serial = device_serial()
        now_playing = None
        if serial:
            with np_lock:
                now_playing = safe_now_playing(np_snapshot(serial))
        return jsonify({
            'status': {
                'configured': bool(status.get('configured')),
                'logged_in': bool(status.get('logged_in')),
            },
            'device_available': bool(serial),
            'serial': 'jam' if serial else '',
            'now_playing': now_playing,
        })

    @app.route('/api/jam/home/', methods=['GET'])
    def jam_guest_home():
        def build():
            feed = build_jam_india_home()
            return feed if feed.get('shelves') else None

        data, stale = public_home.read('public', None, build)
        if data is None:
            return jsonify(schemaVersion=home_feed.SCHEMA_VERSION, generatedAt=int(time.time()),
                           partial=True, stale=stale, filters=[{'id': 'all', 'label': 'All'}], shelves=[])
        return jsonify(dict(data, stale=True) if stale else data)

    @app.route('/api/jam/leave/', methods=['POST'])
    def jam_guest_leave():
        jam_members.leave(session.get('jam_member'))
        session.pop('jam_member', None)
        session.pop('jam', None)
        return jsonify({'ok': True})
