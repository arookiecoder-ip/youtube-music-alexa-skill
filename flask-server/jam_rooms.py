"""One persistent, server-clocked queue per Jam, independent of account playback.

SQLite serializes edits across workers. Devices follow snapshots; their local
end-of-track events never advance the shared queue a second time.
"""
import copy
import json
import hashlib
import random
import secrets
import time

from server_storage import SchemaReady


class JamConflict(ValueError):
    pass


class JamRooms:
    def __init__(self, database, clock=time.time, *, schema_key=lambda: None):
        self.database, self.clock = database, clock
        self.ensure = SchemaReady(self._initialize, schema_key)

    def _initialize(self):
        with self.database() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS jam_rooms(token TEXT PRIMARY KEY, state TEXT NOT NULL)')
            db.execute('''CREATE TABLE IF NOT EXISTS jam_outputs(
                token TEXT NOT NULL, device TEXT NOT NULL, member TEXT, name TEXT NOT NULL,
                seen REAL NOT NULL, error TEXT NOT NULL DEFAULT '', PRIMARY KEY(token,device))''')
            columns = {row[1] for row in db.execute('PRAGMA table_info(jam_outputs)')}
            for column in ('details', 'status'):
                if column not in columns:
                    db.execute(f"ALTER TABLE jam_outputs ADD COLUMN {column} TEXT NOT NULL DEFAULT '{{}}'")
            db.execute("""CREATE TABLE IF NOT EXISTS jam_device_commands(
                token TEXT, device TEXT, id TEXT PRIMARY KEY, payload TEXT, created REAL)""")
            db.execute('CREATE TABLE IF NOT EXISTS jam_echo_intents(token TEXT, device TEXT, intent TEXT, PRIMARY KEY(token,device))')
            db.execute('CREATE TABLE IF NOT EXISTS jam_commands(token TEXT, id TEXT, PRIMARY KEY(token,id))')
            db.commit()

    @staticmethod
    def tracks(items):
        if not isinstance(items, list) or len(items) > 5000:
            raise ValueError('Choose up to 5,000 songs.')
        tracks = []
        for raw in items:
            if not isinstance(raw, dict):
                raise ValueError('Invalid song.')
            video = raw.get('video_id') or raw.get('ytVideoId') or raw.get('videoId')
            if not isinstance(video, str) or len(video) != 11 or not all(c.isalnum() or c in '_-' for c in video) or not video.isascii():
                raise ValueError('Choose an online song for the Jam.')
            seconds = raw.get('durationSec', 0)
            duration = raw.get('duration_ms') or (seconds * 1000 if isinstance(seconds, (int, float)) else 0)
            if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not 0 <= duration <= 86400000:
                duration = 0
            tracks.append({'video_id': video, 'title': str(raw.get('title') or 'Song')[:500],
                'artist': str(raw.get('artist') or '')[:500], 'thumbnail': JamRooms.thumbnail(raw,video),
                'duration_ms': int(duration), 'entry_id': secrets.token_hex(12)})
        return tracks

    @staticmethod
    def thumbnail(raw, video):
        value=raw.get('thumbnail') or raw.get('thumbnailUri') or raw.get('thumbnails') or ''
        if isinstance(value,list):value=value[-1] if value else ''
        if isinstance(value,dict):value=value.get('url','')
        return value[:2048] if isinstance(value,str) and value.startswith(('https://','http://')) else 'https://i.ytimg.com/vi/'+video+'/hqdefault.jpg'

    def attach_phone(self, token, member, device):
        """Explicit invite consent adds only the guest phone; host transport is untouched."""
        with self.database() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM jam_members WHERE token=? AND id=? AND device_id=? AND removed=0 AND left_room=0',(token,member,device)).fetchone():
                raise PermissionError('This phone has not joined the Jam.')
            row=db.execute('SELECT state FROM jam_rooms WHERE token=?',(token,)).fetchone()
            if not row:raise JamConflict('This Jam has ended.')
            state=json.loads(row['state'])
            echoes={r['device'] for r in db.execute('SELECT device,details FROM jam_outputs WHERE token=?',(token,)) if json.loads(r['details']).get('server_echo')}
            if any(d in echoes or state.get('targets',{}).get(d,'').startswith('alexa:') for d in state['selected']):return False
            if device not in state['selected']:
                self._advance(state)
                state['selected'].append(device)
                state['mode']='multiple' if len(state['selected'])>1 else 'single'
                state.setdefault('targets',{})[device]='phone'
                state['revision']+=1
                db.execute('UPDATE jam_rooms SET state=? WHERE token=?',(json.dumps(state),token));db.commit()
            return True

    def start(self, token, snapshot, device, *, echo=None):
        self.ensure()
        tracks = self.tracks(snapshot.get('queue') or [])
        # Seed from trusted account playback without changing media-item identity.
        # Replacing IDs here forces the host phone to reload an already playing song.
        seen = set()
        for source, target in zip(snapshot.get('queue') or [], tracks):
            entry = source.get('entry_id')
            if isinstance(entry, str) and 1 <= len(entry) <= 128 and entry not in seen:
                target['entry_id'] = entry
            seen.add(target['entry_id'])
        index = snapshot.get('queue_index', 0)
        index = index if isinstance(index, int) and 0 <= index < len(tracks) else 0
        state = dict(queue=tracks, queue_index=index if tracks else -1, playing=bool(tracks and snapshot.get('playing')),
            position_ms=max(0, int(snapshot.get('position_ms') or 0)), anchored_at=self.clock(),
            revision=1, queue_version=1, seek_revision=0, transport_revision=1, shuffle=False, repeat='off', mode='single', selected=[device] if device else [])
        with self.database() as db:
            db.execute('BEGIN IMMEDIATE')
            if echo:
                identity, serial = echo['identity'], echo['serial']
                echo_device = 'echo:' + hashlib.sha256(f'{identity}:{serial}'.encode()).hexdigest()[:32]
                self._check_echo_reservations(db, token, [echo_device])
                state['selected'] = [echo_device]
                option = dict(id='current', kind='alexa', name=echo['name'], active=True, online=True)
                details = dict(identity=identity, serial=serial, username=echo['username'],
                               kind='alexa', server_echo=True, devices=[option])
                db.execute('''INSERT OR REPLACE INTO jam_outputs
                    (token,device,member,name,seen,error,details,status) VALUES(?,?,NULL,?,?,?,?,?)''',
                    (token, echo_device, echo['name'], self.clock(), '', json.dumps(details), '{}'))
            db.execute('INSERT OR REPLACE INTO jam_rooms VALUES(?,?)', (token, json.dumps(state)))
            db.commit()

    def _advance(self, state):
        now = self.clock()
        if state['playing'] and state.get('_running',True):
            state['position_ms'] += max(0, int((now - state['anchored_at']) * 1000))
            # Consume elapsed time, including while every device was disconnected.
            # Cap traversal to avoid a malformed zero-length queue spinning forever.
            for _ in range(len(state['queue']) + 1):
                item = state['queue'][state['queue_index']]
                duration = item['duration_ms']
                if not duration or state['position_ms'] < duration:
                    break
                if state['repeat'] == 'one':
                    state['position_ms'] %= duration
                    state['seek_revision'] += 1
                    state['revision'] += 1
                    break
                state['position_ms'] -= duration
                if state['queue_index'] + 1 < len(state['queue']):
                    state['queue_index'] += 1
                elif state['repeat'] == 'all':
                    state['queue_index'] = 0
                    state['seek_revision'] += 1
                    total = sum(row['duration_ms'] for row in state['queue'])
                    if total and all(row['duration_ms'] for row in state['queue']):
                        state['position_ms'] %= total
                else:
                    state.update(playing=False, position_ms=duration)
                    break
                state['revision'] += 1
        state['anchored_at'] = now

    def transact(self, token, action=None, body=None, member=None, *, close=False):
        """Read or update a Jam, optionally revoking it with the final snapshot."""
        if close and (action or member):
            raise ValueError('Only the host can close the Jam.')
        self.ensure()
        body = body or {}
        with self.database() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM jam_tokens WHERE token=?', (token,)).fetchone():
                raise PermissionError('This Jam has ended.')
            if member:
                row = db.execute('SELECT removed,left_room FROM jam_members WHERE id=? AND token=?', (member, token)).fetchone()
                if not row or row['removed'] or row['left_room']:
                    raise PermissionError('Your Jam access has ended.')
            row = db.execute('SELECT state FROM jam_rooms WHERE token=?', (token,)).fetchone()
            if not row:
                raise JamConflict('This Jam needs a new invite. Ask the host to restart it.')
            state = json.loads(row['state'])
            state.setdefault('seek_revision', 0)
            clock_reversed = self.clock() < state['anchored_at']
            before = (state['queue_index'], state['playing'], state['revision'], tuple(state['selected']),state.get('_running'),state.get('_report_seen'))
            echo_devices={row['device'] for row in db.execute('SELECT device,details FROM jam_outputs WHERE token=?',(token,))
                          if json.loads(row['details']).get('kind')=='alexa' or json.loads(row['details']).get('server_echo')}
            def echo_selected(value):
                return value in echo_devices or value.startswith('echo:') or state.get('targets',{}).get(value,'').startswith('alexa:')
            # Existing rooms also adopt the phone/tablet-only multiple-output policy.
            if state['mode']=='multiple':
                phones=[device for device in state['selected'] if not echo_selected(device)]
                if phones!=state['selected']:
                    state['selected']=phones
                    state['targets']={key:value for key,value in state.get('targets',{}).items() if key in phones}
                    state['revision']+=1
            selected_rows=[dict(r) for r in db.execute('SELECT device,status,seen FROM jam_outputs WHERE token=?',(token,)) if r['device'] in state['selected']]
            if selected_rows:
                current=state['queue'][state['queue_index']] if state['queue_index']>=0 else {}
                reports=[(row,json.loads(row['status'])) for row in selected_rows]
                ready=[(row,report) for row,report in reports if self.clock()-row['seen']<8 and report.get('video_id')==current.get('video_id') and report.get('seek_revision',0)==state['seek_revision'] and (not state.get('targets',{}).get(row['device']) or report.get('target_id')==state['targets'][row['device']]) and report.get('confirmed') is True and not report.get('processing') and report.get('playing') is True]
                running=bool(ready) and (len(ready)==len(state['selected']) if state['mode']=='single' else True)
                if running:
                    row,report=ready[0]
                    state['position_ms']=report.get('position_ms',state['position_ms'])+max(0,int((self.clock()-row['seen'])*1000))
                    state['anchored_at']=self.clock()
                    state['_report_seen']=[row['device'],row['seen']]
                state['_running']=running
                ended=any(report.get('ended') and report.get('confirmed') and not report.get('processing') and report.get('entry_id')==current.get('entry_id') and report.get('seek_revision',0)==state['seek_revision'] for _,report in reports)
                next_entry=state['queue'][state['queue_index']+1]['entry_id'] if state['queue_index']+1<len(state['queue']) else (state['queue'][0]['entry_id'] if state['queue'] and state['repeat']=='all' else None)
                advanced=any(next_entry and report.get('entry_id')==next_entry and report.get('playing') and report.get('confirmed') and report.get('seek_revision',0)==state['seek_revision'] for _,report in reports)
                if state['playing'] and (ended or advanced) and current.get('duration_ms'):
                    state['position_ms']=current['duration_ms']
                    state['anchored_at']=self.clock()
                    state['_running']=True
            if not state['selected']:state['_running']=False
            self._advance(state)
            detached = {row['device'] for row in db.execute('''SELECT o.device FROM jam_outputs o
                JOIN jam_members m ON m.id=o.member WHERE o.token=? AND (m.removed=1 OR m.left_room=1)
                AND NOT(COALESCE(json_extract(o.details,'$.server_echo'),0)=1 AND EXISTS(
                    SELECT 1 FROM jam_members active WHERE active.token=o.token AND active.user_id=m.user_id AND active.removed=0 AND active.left_room=0))''', (token,))}
            state['selected'] = [device for device in state['selected'] if device not in detached]
            if action:
                command = body.get('command_id')
                if not isinstance(command, str) or not 1 <= len(command) <= 128:
                    raise ValueError('A command ID is required.')
                duplicate = db.execute('SELECT 1 FROM jam_commands WHERE token=? AND id=?', (token, command)).fetchone()
                if not duplicate:
                    if action in ('remove', 'reorder', 'queue', 'shuffle', 'next', 'previous', 'select', 'repeat', 'configure', 'sort', 'clear_played', 'reshuffle', 'radio', 'clear') and body.get('revision') != state['revision']:
                        raise JamConflict('The Jam changed. Refresh and try again.')
                    if action == 'configure':
                        if body.get('mode') == 'multiple' and any(echo_selected(device) for device in state['selected']):
                            raise ValueError('Choose a different audio output before enabling multi-device audio.')
                        self._check_echo_reservations(db, token, body.get('selected', []))
                    self._command(state, action, body)
                    if state['mode']=='multiple' and any(echo_selected(device) for device in state['selected']):
                        raise ValueError('Echo devices are available only in single-device mode.')
                    state['revision'] += 1
                    db.execute('INSERT INTO jam_commands VALUES(?,?)', (token, command))
            after = (state['queue_index'], state['playing'], state['revision'], tuple(state['selected']),state.get('_running'),state.get('_report_seen'))
            if close:
                db.execute('DELETE FROM jam_tokens WHERE token=?', (token,))
            elif action or before != after or clock_reversed:
                db.execute('UPDATE jam_rooms SET state=? WHERE token=?', (json.dumps(state), token))
            db.commit()
        result = copy.deepcopy(state)
        current = state['queue'][state['queue_index']] if state['queue_index'] >= 0 else {}
        result.update(current)
        result.update(queue_epoch=hashlib.sha256(token.encode()).hexdigest()[:16], duration_ms=current.get('duration_ms', 0), playback_confirmed=True, playback_processing=False,
                      playback_revision=state['revision'], server_time_ms=int(self.clock() * 1000))
        return result

    def extend_radio(self, token, queue_version, seed, items):
        """Late recommendations must never replace a user's newer queue edits."""
        tracks=self.tracks(items)
        with self.database() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT state FROM jam_rooms WHERE token=? AND EXISTS(SELECT 1 FROM jam_tokens WHERE token=?)',(token,token)).fetchone()
            if not row:return False
            state=json.loads(row['state'])
            if state['queue_version']!=queue_version or not any(t['video_id']==seed for t in state['queue']):return False
            seen={t['video_id'] for t in state['queue']}
            additions=[]
            for track in tracks:
                if track['video_id'] not in seen:
                    seen.add(track['video_id']);additions.append(track)
            additions=additions[:5000-len(state['queue'])]
            if not additions:return False
            state['queue'].extend(additions)
            state['queue_version']+=1;state['revision']+=1
            db.execute('UPDATE jam_rooms SET state=? WHERE token=?',(json.dumps(state),token));db.commit()
            return True

    def _command(self, state, action, body):
        queue = state['queue']
        if action in ('play','pause','seek','next','previous','select','queue','retry','clear'):
            state['transport_revision']=state.get('transport_revision',1)+1
        if action in ('play', 'pause', 'seek', 'next', 'previous', 'select') and not queue:
            raise ValueError('Add a song to the Jam first.')
        if action == 'play':
            duration=queue[state['queue_index']]['duration_ms']
            if duration and state['position_ms']>=duration:
                state['position_ms']=0
                state['seek_revision']+=1
            state['playing'] = True
        elif action == 'pause':
            state['playing'] = False
        elif action == 'seek':
            value = body.get('position_ms')
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError('Invalid position.')
            duration = queue[state['queue_index']]['duration_ms']
            state['position_ms'] = min(value, duration) if duration else value
            state['seek_revision'] += 1
        elif action in ('next', 'previous', 'select'):
            index = body.get('index') if action == 'select' else state['queue_index'] + (1 if action == 'next' else -1)
            if action in ('next', 'previous') and state['repeat'] == 'all':
                index %= len(queue)
            if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(queue):
                raise ValueError('No song at that position.')
            state.update(queue_index=index, position_ms=0)
            state['seek_revision'] += 1
        elif action == 'radio':
            if body.get('tracks'):
                tracks=self.tracks(body['tracks'])
                if not tracks:raise ValueError('Choose a song.')
                seed=tracks[0]
                if not queue or queue[state['queue_index']]['video_id']!=seed['video_id']:
                    state.update(queue=[seed],queue_index=0,position_ms=0,playing=True)
                    state['transport_revision']=state.get('transport_revision',1)+1
                    state['seek_revision']+=1
                    queue=state['queue']
            if not queue:raise ValueError('Add a song to the Jam first.')
            state['queue']=queue[:state['queue_index']+1]
            state['shuffle']=False
            state['queue_version']+=1
        elif action in ('queue', 'append', 'next_items'):
            tracks = self.tracks(body.get('tracks'))
            if not tracks:
                raise ValueError('Choose a song.')
            if action == 'queue':
                index = body.get('index', 0)
                if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(tracks):
                    raise ValueError('Invalid queue position.')
                state.update(queue=tracks, queue_index=index, position_ms=0, playing=True,shuffle=False,unshuffled=[])
            else:
                if len(queue) + len(tracks) > 5000:
                    raise ValueError('This queue is full.')
                index = state['queue_index'] + 1 if action == 'next_items' else len(queue)
                queue[index:index] = tracks
                if state['queue_index'] < 0:
                    state.update(queue_index=0, position_ms=0)
            state['queue_version'] += 1
        elif action == 'remove':
            index = next((i for i, row in enumerate(queue) if row['entry_id'] == body.get('entry_id')), -1)
            if index < 0 or index == state['queue_index']:
                raise JamConflict('Choose a queued song other than the current song.')
            del queue[index]
            if index < state['queue_index']:
                state['queue_index'] -= 1
            state['queue_version'] += 1
        elif action == 'reorder':
            source, target = body.get('from'), body.get('to')
            if any(isinstance(v, bool) or not isinstance(v, int) or not 0 <= v < len(queue) for v in (source, target)):
                raise ValueError('Invalid queue positions.')
            current = queue[state['queue_index']]['entry_id']
            state['shuffle']=False
            queue.insert(target, queue.pop(source))
            state['queue_index'] = next(i for i, row in enumerate(queue) if row['entry_id'] == current)
            state['queue_version'] += 1
        elif action == 'clear':
            state.update(queue=[], queue_index=-1, position_ms=0, playing=False)
            state['queue_version'] += 1
        elif action in ('shuffle','reshuffle'):
            upcoming = queue[state['queue_index'] + 1:]
            if state.get('shuffle') and action=='shuffle':
                order={entry:index for index,entry in enumerate(state.get('unshuffled',[]))}
                upcoming=sorted(upcoming,key=lambda row:order.get(row['entry_id'],len(order)))
                state['shuffle']=False
            else:
                if not state.get('shuffle'):state['unshuffled']=[row['entry_id'] for row in upcoming]
                random.shuffle(upcoming)
                state['shuffle']=True
            queue[state['queue_index'] + 1:] = upcoming
            state['queue_version'] += 1
        elif action in ('sort', 'clear_played'):
            index = state['queue_index']
            if action == 'sort':
                state['shuffle']=False
                queue[index + 1:] = sorted(queue[index + 1:], key=lambda row: row['title'].casefold())
            elif index >= 0:
                state['queue'] = queue[index:]
                state['queue_index'] = 0
            state['queue_version'] += 1
        elif action == 'duration':
            index=state['queue_index']
            value=body.get('duration_ms')
            if index < 0 or queue[index]['entry_id'] != body.get('entry_id'):
                raise JamConflict('The song changed.')
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 86400000:
                raise ValueError('Invalid duration.')
            if not queue[index]['duration_ms']:
                queue[index]['duration_ms'] = value
        elif action == 'retry':
            pass
        elif action == 'repeat':
            state['repeat'] = {'off': 'all', 'all': 'one', 'one': 'off'}[state['repeat']]
        elif action == 'configure':
            mode, selected = body.get('mode'), body.get('selected')
            if mode not in ('single', 'multiple') or not isinstance(selected, list) or len(selected) > 64 or any(not isinstance(d, str) or not 1 <= len(d) <= 128 for d in selected):
                raise ValueError('Choose valid audio outputs.')
            if mode == 'single' and len(selected) > 1:
                raise ValueError('Select one audio output in single-output mode.')
            targets=body.get('targets',state.get('targets',{}))
            if not isinstance(targets,dict) or any(not isinstance(k,str) or not isinstance(v,str) or len(v)>160 for k,v in targets.items()):
                raise ValueError('Choose valid devices.')
            state.update(mode=mode, selected=list(dict.fromkeys(selected)),targets={k:v for k,v in targets.items() if k in selected})
        else:
            raise ValueError('Unknown Jam command.')

    def presence(self, token, device, member, name, error='', details=None, status=None, ack=None):
        self.ensure()
        with self.database() as db:
            existing = db.execute('SELECT member FROM jam_outputs WHERE token=? AND device=?', (token, device)).fetchone()
            if existing and existing['member'] != member:
                # Older join retries could create multiple memberships for one
                # account/device. Recover only that exact identity and device;
                # knowing another participant's device ID grants no ownership.
                same_device = db.execute('''SELECT 1 FROM jam_members old
                    JOIN jam_members current ON current.token=old.token
                    AND current.user_id=old.user_id AND current.device_id=old.device_id
                    WHERE old.id=? AND current.id=? AND current.token=?
                    AND current.device_id=? AND current.user_id IS NOT NULL
                    AND current.user_id<>'' AND old.removed=0
                    AND current.removed=0 AND current.left_room=0''',
                    (existing['member'], member, token, device)).fetchone()
                if not same_device:
                    raise PermissionError('This output belongs to another participant.')
            details = details if isinstance(details, dict) else {}
            status = status if isinstance(status, dict) else {}
            safe_status = {key: status[key] for key in ('video_id','entry_id','target_id','seek_revision','ended','playing','confirmed','processing','position_ms','duration_ms','volume') if key in status}
            for key in ('position_ms','duration_ms','volume','seek_revision'):
                value=safe_status.get(key)
                if value is not None and (isinstance(value,bool) or not isinstance(value,int) or not 0 <= value <= (100 if key=='volume' else 86400000)):
                    raise ValueError('Invalid output state.')
            for key in ('playing','confirmed','processing','ended'):
                if key in safe_status and not isinstance(safe_status[key],bool): raise ValueError('Invalid output state.')
            db.execute('INSERT OR REPLACE INTO jam_outputs(token,device,member,name,seen,error,details,status) VALUES(?,?,?,?,?,?,?,?)',
                       (token, device, member, str(name)[:100], self.clock(), str(error)[:200],json.dumps(details),json.dumps(safe_status)))
            identity=details.get('identity')
            for item in details.get('devices',[]):
                if not isinstance(item,dict) or item.get('kind')!='alexa' or not identity:
                    continue
                target=item.get('id','')
                if not isinstance(target,str) or not target.startswith('alexa:') or not 7<=len(target)<=150:
                    continue
                serial=target[6:]
                echo='echo:'+hashlib.sha256((identity+':'+serial).encode()).hexdigest()[:32]
                info=dict(username=details.get('username','Host'),identity=identity,serial=serial,server_echo=True,
                          kind='alexa',devices=[dict(item,active=True)])
                existing_echo=db.execute('SELECT status,error,seen FROM jam_outputs WHERE token=? AND device=?',(token,echo)).fetchone()
                db.execute('INSERT OR REPLACE INTO jam_outputs(token,device,member,name,seen,error,details,status) VALUES(?,?,?,?,?,?,?,?)',
                    (token,echo,member,str(item.get('name','Alexa'))[:100],existing_echo['seen'] if existing_echo else self.clock(),existing_echo['error'] if existing_echo else '',json.dumps(info),existing_echo['status'] if existing_echo else '{}'))
                if item.get('active') and details.get('kind')=='alexa':
                    room=db.execute('SELECT state FROM jam_rooms WHERE token=?',(token,)).fetchone()
                    if room:
                        room_state=json.loads(room['state'])
                        if device in room_state['selected'] and not room_state.get('targets',{}).get(device):
                            self._check_echo_reservations(db,token,[echo])
                            room_state['selected']=[echo if d==device else d for d in room_state['selected']]
                            db.execute('UPDATE jam_rooms SET state=? WHERE token=?',(json.dumps(room_state),token))
                # Root output is always the phone, regardless of personal routing.
            phone_details=dict(details,kind='phone',devices=[item for item in details.get('devices',[]) if isinstance(item,dict) and item.get('kind')!='alexa'])
            db.execute('UPDATE jam_outputs SET details=? WHERE token=? AND device=?',(json.dumps(phone_details),token,device))
            if isinstance(ack,list) and len(ack)<=32:
                for command in ack:
                    if isinstance(command,str):db.execute('DELETE FROM jam_device_commands WHERE token=? AND device=? AND id=?',(token,device,command))
            db.execute('DELETE FROM jam_device_commands WHERE created<?',(self.clock()-15,))
            db.commit()

    def outputs(self, token):
        self.ensure()
        with self.database() as db:
            return [dict(row) for row in db.execute('''SELECT o.device,o.name,o.seen,o.error,o.details,o.status,o.member,m.name AS member_name FROM jam_outputs o
                LEFT JOIN jam_members m ON m.id=o.member WHERE o.token=?
                AND (o.member IS NULL OR (m.removed=0 AND m.left_room=0) OR
                (COALESCE(json_extract(o.details,'$.server_echo'),0)=1 AND EXISTS(SELECT 1 FROM jam_members active
                 WHERE active.token=o.token AND active.user_id=m.user_id AND active.removed=0 AND active.left_room=0)))''', (token,))]

    def volume(self, token, device, value, member=None):
        if isinstance(value,bool) or not isinstance(value,int) or not 0<=value<=100:
            raise ValueError('Choose a volume between 0 and 100.')
        state=self.transact(token,member=member)
        output=next((o for o in self.outputs(token) if o['device']==device),None)
        if device not in state['selected'] or not output or not self.online(output):
            raise JamConflict('Choose a connected, selected Jam device.')
        with self.database() as db:
            db.execute('DELETE FROM jam_device_commands WHERE token=? AND device=?',(token,device))
            db.execute('INSERT INTO jam_device_commands VALUES(?,?,?,?,?)',
                (token,device,secrets.token_hex(16),json.dumps({'action':'volume','value':value,'target_id':state.get('targets',{}).get(device,'')}),self.clock()))
            db.commit()

    def device_commands(self, token, device, member):
        self.ensure()
        with self.database() as db:
            owner=db.execute('SELECT member FROM jam_outputs WHERE token=? AND device=?',(token,device)).fetchone()
            if not owner or owner['member']!=member:return []
            return [dict(id=row['id'],**json.loads(row['payload'])) for row in db.execute(
                'SELECT * FROM jam_device_commands WHERE token=? AND device=? AND created>? ORDER BY created',(token,device,self.clock()-15))]

    def presented(self, token, state):
        outputs={o['device']:o for o in self.outputs(token)}
        selected=state['selected']
        reports=[]
        for device in selected:
            output=outputs.get(device)
            report=json.loads(output['status']) if output else {}
            fresh=bool(output and self.clock()-output['seen']<8 and report.get('video_id')==state.get('video_id') and report.get('seek_revision',0)==state['seek_revision'] and (not state.get('targets',{}).get(device) or report.get('target_id')==state['targets'][device]))
            ready=fresh and report.get('confirmed') is True and not report.get('processing') and report.get('playing')==state['playing']
            reports.append((output,report,fresh,ready))
        confirmed=bool(reports) and (all(r[3] for r in reports) if state['mode']=='single' else any(r[3] for r in reports))
        state['playback_confirmed']=confirmed
        state['playback_processing']=bool(selected) and state['playing'] and not confirmed
        if reports:
            output,report,fresh,ready=next((r for r in reports if r[3]),reports[0])
            if fresh:
                position=report.get('position_ms',state['position_ms'])
                if ready and state['playing']:position+=max(0,int((self.clock()-output['seen'])*1000))
                state['position_ms']=min(position,state['duration_ms']) if state['duration_ms'] else position
            state['playback_running']=confirmed and state['playing']
        else:state['playback_running']=False
        return state

    def claim_echo(self, token, device, intent):
        self.ensure()
        with self.database() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT intent FROM jam_echo_intents WHERE token=? AND device=?',(token,device)).fetchone()
            if row and row['intent']==intent:
                status=db.execute('SELECT error,seen,status FROM jam_outputs WHERE token=? AND device=?',(token,device)).fetchone()
                if not status or not status['error'] or self.clock()-status['seen']<15 or json.loads(status['status']).get('retryable') is False:return False
            initial=row is None
            db.execute('UPDATE jam_outputs SET error=?,seen=? WHERE token=? AND device=?',('',self.clock(),token,device))
            db.execute('INSERT OR REPLACE INTO jam_echo_intents VALUES(?,?,?)',(token,device,intent));db.commit()
            return 'initial' if initial else True

    def echo_report(self, token, device, intent, report, error=''):
        with self.database() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT intent FROM jam_echo_intents WHERE token=? AND device=?',(token,device)).fetchone()
            if not row or row['intent']!=intent:return False
            current=db.execute('SELECT status FROM jam_outputs WHERE token=? AND device=?',(token,device)).fetchone()
            if not current:return False
            status=json.loads(current['status']);status.update(report)
            duration=report.get('duration_ms')
            room=db.execute('SELECT state FROM jam_rooms WHERE token=?',(token,)).fetchone()
            if room and isinstance(duration,int) and not isinstance(duration,bool) and 0<duration<=86400000:
                state=json.loads(room['state']);index=state['queue_index']
                if index>=0 and state['queue'][index]['entry_id']==report.get('entry_id') and not state['queue'][index]['duration_ms']:
                    state['queue'][index]['duration_ms']=duration;state['revision']+=1
                    db.execute('UPDATE jam_rooms SET state=? WHERE token=?',(json.dumps(state),token))
            db.execute('UPDATE jam_outputs SET status=?,seen=?,error=? WHERE token=? AND device=?',
                (json.dumps(status),self.clock(),str(error)[:200],token,device));db.commit()
            return True

    def echo_volume_ack(self, token, device, command, value):
        with self.database() as db:
            row=db.execute('SELECT status FROM jam_outputs WHERE token=? AND device=?',(token,device)).fetchone()
            if not row:return
            status=json.loads(row['status']);status['volume']=value;status.pop('volume_error',None)
            db.execute('UPDATE jam_outputs SET status=? WHERE token=? AND device=?',(json.dumps(status),token,device))
            db.execute('DELETE FROM jam_device_commands WHERE token=? AND device=? AND id=?',(token,device,command));db.commit()

    def online(self, output):
        details=json.loads(output['details'])
        if details.get('server_echo'):
            return any(d.get('online',True) for d in details.get('devices',[]) if isinstance(d,dict))
        return self.clock()-output['seen']<20

    def echo_volume_failed(self, token, device, command, error):
        with self.database() as db:
            row=db.execute('SELECT status FROM jam_outputs WHERE token=? AND device=?',(token,device)).fetchone()
            if row:
                status=json.loads(row['status']);status['volume_error']='Volume: '+str(error)[:150]
                db.execute('UPDATE jam_outputs SET status=? WHERE token=? AND device=?',(json.dumps(status),token,device))
            db.execute('DELETE FROM jam_device_commands WHERE token=? AND device=? AND id=?',(token,device,command));db.commit()

    def _check_echo_reservations(self, db, token, selected):
        if not isinstance(selected,list):return
        echoes={device for device in selected if isinstance(device,str) and device.startswith('echo:')}
        if not echoes:return
        for row in db.execute('SELECT r.state FROM jam_rooms r JOIN jam_tokens t ON t.token=r.token WHERE r.token<>? AND t.created_at>?',(token,self.clock()-86400)):
            if echoes.intersection(json.loads(row['state'])['selected']):
                raise JamConflict('This Alexa device is playing in another Jam. Leave that Jam before selecting it here.')
