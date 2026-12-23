"""Provider-backed viewing and verified removal of individual listens."""
import asyncio
import hashlib
import hmac
import json
import re

from flask import jsonify, request
from track_metadata import _artist_entries_from_item


def register_history(app, *, identity, connected, client, valid_video_id):
    def _history_key(row):
        token = row.get('feedbackToken')
        if not isinstance(token, str) or not token:
            return None
        # Never give the browser a raw provider mutation token.
        message = json.dumps(['listen', identity(), row.get('videoId'), token]).encode()
        secret = app.secret_key
        return hmac.new(secret.encode() if isinstance(secret, str) else secret, message, hashlib.sha256).hexdigest()

    def _read_history():
        yt = client()
        rows = yt.get_history()
        if not isinstance(rows, list):
            raise ValueError('Invalid history response')
        return [row for row in rows if isinstance(row, dict) and valid_video_id(row.get('videoId'))]

    @app.route("/history/", methods=["GET"])
    async def get_history():
        if not connected(identity()):
            return jsonify(error='Connect YouTube Music to view listening history.'), 403
        try:
            rows = await asyncio.to_thread(_read_history)
        except Exception:
            return jsonify(error='Listening history is temporarily unavailable.'), 503
        return jsonify([{
            'video_id': row['videoId'], 'title': row.get('title') or '',
            'artist': ', '.join(a.get('name') or '' for a in row.get('artists') or [] if isinstance(a, dict)),
            'artists': _artist_entries_from_item(row),
            'thumbnail_url': next((t.get('url') for t in row.get('thumbnails') or [] if isinstance(t, dict)), ''),
            'duration': row.get('duration') or '', 'duration_seconds': row.get('duration_seconds') or 0,
            'played': row.get('played') or '', 'history_id': _history_key(row),
        } for row in rows])

    @app.route("/history/", methods=["DELETE"])
    async def clear_history():
        return jsonify(error='Bulk removal is unavailable. Remove individual listens instead.'), 400

    @app.route("/history/<video_id>", methods=["DELETE"])
    async def remove_history_item(video_id):
        if not connected(identity()):
            return jsonify(error='Connect YouTube Music first.'), 403
        body = request.get_json(silent=True)
        key = body.get('history_id') if isinstance(body, dict) else None
        if not valid_video_id(video_id) or not isinstance(key, str) or not re.fullmatch('[a-f0-9]{64}', key):
            return jsonify(error='Select a specific listen and try again.'), 400

        def remove():
            rows = [row for row in _read_history() if row['videoId'] == video_id]
            selected = [row for row in rows if _history_key(row) == key]
            if len(selected) != 1:
                return False
            result = client().remove_history_items([selected[0]['feedbackToken']])
            if not isinstance(result, dict) or 'error' in result:
                raise ValueError('Provider rejected the change')
            remaining = [row for row in _read_history() if row['videoId'] == video_id]
            if len(remaining) != len(rows) - 1 or any(_history_key(row) == key for row in remaining):
                raise ValueError('Removal unconfirmed')
            return True

        try:
            if not await asyncio.to_thread(remove):
                return jsonify(error='History changed. Refresh and choose the listen again.'), 409
        except Exception:
            return jsonify(error='Removal could not be confirmed. Refresh history before retrying.'), 502
        return jsonify(ok=True)
