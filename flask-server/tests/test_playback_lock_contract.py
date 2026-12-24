"""Actual non-reentrant-lock checks for maintenance and fallback control paths."""
import ast
from feature_support import Runtime, bind_core
import asyncio
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from flask import Flask, request, jsonify

SOURCE_DIR = Path(__file__).resolve().parents[1]


class ProductionLock:
    def __init__(self): self.lock = threading.Lock()
    def __enter__(self):
        if not self.lock.acquire(timeout=.2):
            raise AssertionError('Playback lock re-entered')
        return self
    def __exit__(self, *args): self.lock.release()


class PlaybackLockContractTests(unittest.TestCase):
    def test_thumbnail_backfill_notifies_once_after_releasing_lock(self):
        lock = ProductionLock()
        state = {'queue':[{'video_id':'A','thumbnail':''},{'video_id':'B','thumbnail':'existing'}]}
        notifications=[]
        def notify():
            with lock: notifications.append(True)
        namespace=dict(_np_lock=lock,_now_playing=state,_lookup_video_metadata=lambda _: {'thumbnail':'https://cover'},
            _thumbnail_url=lambda value:value,_notify_sse=notify,time=time,logger=Mock())
        from queue_advance import build_queue_advance
        namespace['_backfill_queue_thumbnail'] = build_queue_advance(Runtime(namespace))[2]
        previous = state['queue']
        namespace['_backfill_queue_thumbnail']('A')
        self.assertEqual(previous[0]['thumbnail'], '')
        self.assertEqual(state['queue'][0]['thumbnail'],'https://cover')
        self.assertEqual(state['queue'][1]['thumbnail'],'existing')
        self.assertEqual(notifications,[True])
        namespace['_backfill_queue_thumbnail']('A')
        self.assertEqual(notifications,[True])

    def test_like_current_song_uses_snapshot_without_wrapping_its_lock(self):
        client=SimpleNamespace(auth_type=object(),rate_song=Mock())
        namespace=dict(_np_lock=ProductionLock(),_now_playing={'video_id':'abcdefghijk'},
            _valid_video_id=lambda value: len(value)==11, LocalLibrary=type('LocalLibrary',(),{}),
            _playlist_tracks_cache_lock=threading.Lock(), _playlist_tracks_cache={}, _current_identity=lambda:'owner',
            _get_ytmusic_home=lambda:client,_bump_liked_version=Mock(),
            _liked_cache=lambda:SimpleNamespace(update=Mock()),
            asyncio=asyncio,request=request,jsonify=jsonify,logger=Mock())
        from like_routes import register_like_routes
        bind_core(namespace, '_get_now_playing')
        app = Flask(__name__)
        register_like_routes(app, Runtime(namespace))
        namespace['alexa_like'] = app.view_functions['alexa_like']
        with Flask(__name__).test_request_context('/alexa/like/',method='POST',json={'action':'LIKE'}):
            response=asyncio.run(namespace['alexa_like']())
        self.assertEqual(response.get_json()['video_id'],'abcdefghijk')
        client.rate_song.assert_called_once_with('abcdefghijk','LIKE')

    def test_lock_taking_helpers_are_never_called_inside_playback_lock(self):
        helpers={'_schedule_play_dispatch','_claim_alexa_output','_get_now_playing','_update_now_playing',
            '_notify_sse','_schedule_alexa_queue_sync','_reconcile_buffered_alexa_start'}
        def name(expr):
            return getattr(expr, 'id', getattr(expr, 'attr', None))

        violations = []
        for path in SOURCE_DIR.glob('*.py'):
            source = path.read_text()
            if '_np_lock' not in source:
                continue
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.With) and any(name(i.context_expr) == '_np_lock' for i in node.items):
                    violations.extend((path.name, call.lineno, name(call.func)) for call in ast.walk(node)
                                      if isinstance(call, ast.Call) and name(call.func) in helpers)
        self.assertEqual(violations,[])
