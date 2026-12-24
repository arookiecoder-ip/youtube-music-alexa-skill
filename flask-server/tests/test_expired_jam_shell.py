"""A revoked Jam must render a terminal page through the real auth hooks."""
from unittest.mock import patch

import pytest

import server


@pytest.mark.parametrize('path', ['/', '/remote/', '/album'])
@pytest.mark.parametrize('method', ['GET', 'HEAD'])
def test_revoked_jam_refresh_clears_membership_and_never_caches(path, method):
    client = server.app.test_client()
    with client.session_transaction() as session:
        session['jam'] = 'expired'
        session['jam_member'] = 'former-member'
    with patch.object(server, 'REMOTE_USER', 'fixture'), \
            patch.object(server, 'REMOTE_PASSWORD', 'fixture'), \
            patch.object(server, '_ytmusic_is_authenticated', return_value=False):
        response = client.open(path, method=method)
    assert response.status_code == 410
    assert 'no-store' in response.headers['Cache-Control']
    if method == 'HEAD':
        assert not response.data
    else:
        assert b'This jam has ended' in response.data
    with client.session_transaction() as session:
        assert 'jam' not in session
        assert 'jam_member' not in session
