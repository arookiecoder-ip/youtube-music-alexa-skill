import logging, os, data, re, time
import ask_sdk_core.utils as ask_utils
from ask_sdk_core.skill_builder import CustomSkillBuilder
from ask_sdk_core.api_client import DefaultApiClient
from ask_sdk_core.dispatch_components import AbstractRequestHandler, AbstractExceptionHandler, AbstractResponseInterceptor, AbstractRequestInterceptor
from ask_sdk_core.handler_input import HandlerInput
from ask_sdk_model import Response
from mediaUtils import player
from dataclasses import asdict
from models import player_models
from skill_security import SkillAuthorizationError, needs_state, persistence_key

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

ddb_region = os.environ.get('DYNAMODB_PERSISTENCE_REGION')
ddb_table_name = os.environ.get('DYNAMODB_PERSISTENCE_TABLE_NAME')
if os.environ.get('MUSICBOX_PERSISTENCE_MODE', 'dynamodb') == 'relay':
    from relay_store import RelayAdapter
    dynamodb_adapter = RelayAdapter()
elif os.environ.get('MUSICBOX_PERSISTENCE_MODE', 'dynamodb') == 'dynamodb':
    import boto3
    from ask_sdk_dynamodb.adapter import DynamoDbAdapter
    ddb_resource = boto3.resource('dynamodb', region_name=ddb_region)
    dynamodb_adapter = DynamoDbAdapter(table_name=ddb_table_name, create_table=False, dynamodb_resource=ddb_resource,
                                      partition_keygen=persistence_key)
else:
    raise RuntimeError('Unsupported skill persistence mode')

sb = CustomSkillBuilder(persistence_adapter = dynamodb_adapter, api_client=DefaultApiClient())

class LinkAccountIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return ask_utils.is_intent_name('LinkAccountIntent')(handler_input)

    def handle(self, handler_input):
        # Handle requests from cached interaction models without redeeming old codes.
        return handler_input.response_builder.speak('Echo pairing codes are no longer available.').response


class LaunchRequestHandler(AbstractRequestHandler):
    def can_handle(self, handler_input: HandlerInput) -> Response:
        return (ask_utils.is_request_type("LaunchRequest")(handler_input)
                or ask_utils.is_intent_name("AMAZON.NavigateHomeIntent")(handler_input))

    def handle(self, handler_input: HandlerInput) -> Response:
        logger.info("In LaunchRequestHandler")
        envelope = handler_input.request_envelope
        if getattr(envelope, '_musicbox_launch_control', '') == 'cancelled':
            return handler_input.response_builder.set_should_end_session(True).response
        if getattr(envelope, '_musicbox_launch_control', '') == 'resume':
            return player.Controller.resume(handler_input, is_playback=True)
        if getattr(envelope, '_musicbox_launch_control', '') == 'play':
            armed, error = player.Api.get_armed_play(handler_input)
            if error or not armed:
                return player.Controller.error_response(handler_input, error or Exception(data.NOT_FOUND), True)
            return player.Controller.fetch_video_id(handler_input, armed[0],
                                                   is_playback=True, offset_in_ms=armed[1])
        speak_output = "Welcome to Music Box. Ask me to play a song, artist, album, or playlist."
        return (
            handler_input.response_builder
                .speak(speak_output)
                .ask(speak_output)
                .response
        )
    
class PlaySongIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input: HandlerInput):
        return ask_utils.is_intent_name("PlaySongIntent")(handler_input)
    
    def handle(self, handler_input: HandlerInput):
        logger.info("In PlaySongIntentHandler")
        slots = handler_input.request_envelope.request.intent.slots
        song_name = slots['songName'].value
        if not song_name: return handler_input.response_builder.speak('Please say a song name, for example, "Alexa, ask Music Box to play Blinding Lights"').response

        # The web remote prepends a marker so app-initiated plays run silently
        # (no "Searching..."/"Playing X by Y" speech). Voice commands lack it
        # and keep their spoken confirmation.
        silent, song_name = player.strip_silent_marker(song_name)

        # Web-remote direct play: the remote armed an exact video id server-side
        # and sent this short trigger phrase (the hex-encoded id path below is
        # kept only as a legacy fallback — Alexa's NLU mangles the encoded id).
        if player.is_app_selection_request(song_name):
            armed, error = player.Api.get_armed_play(handler_input)
            if error or not armed:
                return player.Controller.error_response(
                    handler_input, error or Exception(data.NOT_FOUND), is_playback=True)
            armed_video_id, armed_offset_ms, _, armed_kind = armed
            if armed_kind.startswith('queue_sync:'):
                return player.Controller.replace_pending(handler_input, armed_kind.partition(':')[2])
            return player.Controller.fetch_video_id(
                handler_input=handler_input,
                video_id=armed_video_id,
                is_playback=True,
                offset_in_ms=armed_offset_ms
            )

        direct_play = player.direct_play_request(song_name)
        if direct_play:
            direct_video_id, offset_in_ms = direct_play
            return player.Controller.fetch_video_id(
                handler_input=handler_input,
                video_id=direct_video_id,
                is_playback=True,
                offset_in_ms=offset_in_ms
            )

        # Check if the said song is actually a playlist
        playlist_name = player.Attributes.match_playlist_name(handler_input, song_name)
        if playlist_name:
            playlist = player.Attributes.get_from_saved_playlists(handler_input, playlist_name)
            if playlist:
                if not silent:
                    player.send_progressive_response(handler_input, f'Starting playlist {playlist_name}.')
                return player.Controller.fetch(handler_input, playlist_id=playlist.id, is_playback=silent)

        if not silent:
            player.send_progressive_response(handler_input, 'Searching...')
        return player.Controller.fetch(
            handler_input=handler_input,
            query=song_name,
            filter=player_models.Filter.SONGS,
            is_playback=silent
        )
    
class PlayArtistIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input: HandlerInput):
        return ask_utils.is_intent_name("PlayArtistIntent")(handler_input)
    
    def handle(self, handler_input: HandlerInput):
        logger.info("In PlayArtistIntentHandler")
        slots = handler_input.request_envelope.request.intent.slots
        query = slots.get('artistName').value
        if not query: return handler_input.response_builder.speak('For artists, say, "Alexa, ask Music Box to play song by The Weekend"').response
        player.send_progressive_response(handler_input, 'Searching artist...')
        return player.Controller.fetch(
            handler_input=handler_input, 
            query=query,
            filter=player_models.Filter.ARTISTS,
            is_playback=False
        )
    
class PlayAlbumIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input: HandlerInput):
        return ask_utils.is_intent_name("PlayAlbumIntent")(handler_input)
    
    def handle(self, handler_input: HandlerInput):
        logger.info("In PlaySongIntentHandler")
        slots = handler_input.request_envelope.request.intent.slots
        query = slots.get('albumName').value
        if not query: return handler_input.response_builder.speak('For albums, say, "Alexa, ask Music Box to play album Thriller"').response
        player.send_progressive_response(handler_input, 'Searching album...')
        return player.Controller.fetch(
            handler_input=handler_input, 
            query=query,
            filter=player_models.Filter.ALBUMS,
            is_playback=False
        )
    
class StartPlaybackHandler(AbstractRequestHandler):
    def can_handle(self, handler_input: HandlerInput) -> Response:
        return (ask_utils.is_intent_name("AMAZON.ResumeIntent")(handler_input)
                or ask_utils.is_intent_name("PlayAudio")(handler_input))

    def handle(self, handler_input):
        logger.info("In StartPlaybackHandler")
        # Actual device context can disagree with persisted session state after
        # lost callbacks. A fresh server resume arm takes precedence.
        return player.Controller.resume(handler_input=handler_input, is_playback=True, guard_active=True)
    
class PausePlaybackHandler(AbstractRequestHandler):
    def can_handle(self, handler_input: HandlerInput) -> Response:
        return ask_utils.is_intent_name("AMAZON.PauseIntent")(handler_input)

    def handle(self, handler_input: HandlerInput) -> Response:
        logger.info("In PausePlaybackHandler")
        return player.Controller.pause(handler_input)
    
class StopPlaybackHandler(AbstractRequestHandler):
    def can_handle(self, handler_input: HandlerInput) -> Response:
        return (ask_utils.is_intent_name("AMAZON.StopIntent")(handler_input))

    def handle(self, handler_input: HandlerInput) -> Response:
        logger.info("In StopPlaybackHandler")
        return player.Controller.pause(handler_input)
    
class NextPlaybackHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return ask_utils.is_intent_name("AMAZON.NextIntent")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In NextPlaybackHandler")
        return player.Controller.play_next(handler_input, is_playback=player.Attributes.get_playback_info(handler_input).get('in_playback_session'))
    
class PreviousPlaybackHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return ask_utils.is_intent_name("AMAZON.PreviousIntent")(handler_input)

    def handle(self, handler_input):
        logger.info("In PreviousPlaybackHandler")
        return player.Controller.play_previous(handler_input, is_playback=player.Attributes.get_playback_info(handler_input).get('in_playback_session'))

def _slot_int(slots, name):
    """Numeric slot value as int, or None when absent/unparseable."""
    slot = slots.get(name) if slots else None
    value = getattr(slot, 'value', None)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None

def _current_offset_ms(handler_input: HandlerInput) -> int:
    """Best-known playback position: Alexa reports the live AudioPlayer offset
    in the request context while the skill's audio is playing; fall back to the
    last persisted offset (updated on pause/stop) when it's absent."""
    audio_player = handler_input.request_envelope.context.audio_player
    if audio_player and audio_player.offset_in_milliseconds is not None:
        return int(audio_player.offset_in_milliseconds)
    playback_info = player.Attributes.get_playback_info(handler_input)
    return int(playback_info.get('offset_in_ms', 0) or 0)

class SeekIntentHandler(AbstractRequestHandler):
    """Seek the current track to an absolute position. Triggered by voice
    ("skip to 2 minutes 30 seconds") and by the web remote's scrubber, which
    sends "ask music box to seek to N seconds" as a spoken-style command (the
    same routing transport buttons use)."""
    def can_handle(self, handler_input):
        return ask_utils.is_intent_name("SeekIntent")(handler_input)

    def handle(self, handler_input: HandlerInput):
        logger.info("In SeekIntentHandler")
        slots = handler_input.request_envelope.request.intent.slots
        minutes = _slot_int(slots, 'minutes')
        seconds = _slot_int(slots, 'seconds')
        if minutes is None and seconds is None:
            return handler_input.response_builder.speak('Say a position to skip to, for example, "skip to 2 minutes 30 seconds".').response
        total_seconds = (minutes or 0) * 60 + (seconds or 0)
        # Seek is only meaningful when something is playing; without a playlist
        # there is nothing to reposition.
        if not player.Attributes.get_playlist(handler_input):
            return handler_input.response_builder.speak(data.NOTHING_TO_RESUME).response
        # Silent: no spoken confirmation, the audio jumping is feedback enough
        # (and the web remote's scrubber relies on a speech-free response).
        return player.Controller.seek(handler_input, offset_in_ms=total_seconds * 1000, is_playback=True)

class RelativeSeekHandlerBase(AbstractRequestHandler):
    """Shared logic for fast-forward/rewind: shift from the live playback
    offset by the spoken amount (default 30 seconds)."""
    direction = 1  # +1 forward, -1 back

    def handle(self, handler_input: HandlerInput):
        slots = handler_input.request_envelope.request.intent.slots
        minutes = _slot_int(slots, 'minutes')
        seconds = _slot_int(slots, 'seconds')
        if minutes is None and seconds is None:
            delta_seconds = 30
        else:
            delta_seconds = (minutes or 0) * 60 + (seconds or 0)
        if not player.Attributes.get_playlist(handler_input):
            return handler_input.response_builder.speak(data.NOTHING_TO_RESUME).response
        new_offset = _current_offset_ms(handler_input) + self.direction * delta_seconds * 1000
        # Fast-forwarding past the end would re-issue the stream at an offset
        # beyond its length; do what the listener meant and go to the next
        # track instead. Only when the duration is actually known.
        metadata = player.Attributes.get_metadata_by_play_order(handler_input)
        duration_ms = int(getattr(metadata, 'duration_ms', 0) or 0) if metadata else 0
        if self.direction > 0 and duration_ms and new_offset >= duration_ms:
            return player.Controller.play_next(handler_input, is_playback=True)
        return player.Controller.seek(handler_input, offset_in_ms=max(0, new_offset), is_playback=True)

class FastForwardIntentHandler(RelativeSeekHandlerBase):
    direction = 1
    def can_handle(self, handler_input):
        return ask_utils.is_intent_name("FastForwardIntent")(handler_input)

    def handle(self, handler_input: HandlerInput):
        logger.info("In FastForwardIntentHandler")
        return super().handle(handler_input)

class RewindIntentHandler(RelativeSeekHandlerBase):
    direction = -1
    def can_handle(self, handler_input):
        return ask_utils.is_intent_name("RewindIntent")(handler_input)

    def handle(self, handler_input: HandlerInput):
        logger.info("In RewindIntentHandler")
        return super().handle(handler_input)

class LikeSongIntentHandler(AbstractRequestHandler):
    """Like the playing track for this account."""
    def can_handle(self, handler_input):
        return ask_utils.is_intent_name("LikeSongIntent")(handler_input)

    def handle(self, handler_input: HandlerInput):
        logger.info("In LikeSongIntentHandler")
        metadata = player.Attributes.get_metadata_by_play_order(handler_input)
        if not metadata:
            return handler_input.response_builder.speak('Nothing is playing right now, so there is no song to like.').response
        response, error = player.Api.like_song(handler_input, metadata)
        if error:
            return handler_input.response_builder.speak(str(error)).response
        title = player.ssml_safe(metadata.title)
        return handler_input.response_builder.speak(f'Saved {title} to your liked songs.').response


class PlayGenreIntentHandler(AbstractRequestHandler):
    """Play music of a genre: the server finds a top '<genre> music' playlist
    on YT Music and streams it (falls back to a plain song search)."""
    def can_handle(self, handler_input):
        return ask_utils.is_intent_name("PlayGenreIntent")(handler_input)

    def handle(self, handler_input: HandlerInput):
        logger.info("In PlayGenreIntentHandler")
        slots = handler_input.request_envelope.request.intent.slots
        genre = slots.get('genre').value if slots and slots.get('genre') else None
        if not genre:
            return handler_input.response_builder.speak('Say a genre to play, for example, "play some jazz music".').response
        player.send_progressive_response(handler_input, f'Finding {player.ssml_safe(genre)} music...')
        return player.Controller.fetch(handler_input, genre=genre, is_playback=False)

class LoopOnHandler(AbstractRequestHandler):
    """Handler for setting the audio loop on."""
    def can_handle(self, handler_input: HandlerInput) -> Response:
        return ask_utils.is_intent_name("AMAZON.LoopOnIntent")(handler_input)

    def handle(self, handler_input: HandlerInput) -> Response:
        logger.info("In LoopOnHandler")
        playback_setting = player.Attributes.get_playback_setting(handler_input)
        playback_setting["loop"] = True

        return handler_input.response_builder.speak(data.LOOP_ON_MSG).response

class LoopOffHandler(AbstractRequestHandler):
    def can_handle(self, handler_input: HandlerInput) -> Response:
        return ask_utils.is_intent_name("AMAZON.LoopOffIntent")(handler_input)

    def handle(self, handler_input: HandlerInput) -> Response:
        logger.info("In LoopOffHandler")
        playback_setting = player.Attributes.get_playback_setting(handler_input)
        playback_setting["loop"] = False

        return handler_input.response_builder.speak(data.LOOP_OFF_MSG).response

class ShuffleOnHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return ask_utils.is_intent_name("AMAZON.ShuffleOnIntent")(handler_input)

    def handle(self, handler_input: HandlerInput):
        logger.info("In ShuffleOnHandler")
        if not player.Attributes.change_shuffle(handler_input, True):
            return handler_input.response_builder.speak('I could not change shuffle. Check the current queue and try again.').response
        return handler_input.response_builder.speak('Shuffle On').response

class ShuffleOffHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):

        return ask_utils.is_intent_name("AMAZON.ShuffleOffIntent")(handler_input)

    def handle(self, handler_input: HandlerInput):
        logger.info("In ShuffleOffHandler")
        if not player.Attributes.change_shuffle(handler_input, False):
            return handler_input.response_builder.speak('I could not change shuffle. Check the current queue and try again.').response
        return handler_input.response_builder.speak('Shuffle Off').response

class StartOverHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return (ask_utils.is_intent_name("AMAZON.StartOverIntent")(handler_input)
                or ask_utils.is_intent_name("AMAZON.RepeatIntent")(handler_input))

    def handle(self, handler_input: HandlerInput):
        logger.info("In StartOverHandler")
        if not player.Attributes.get_playlist(handler_input):
            return handler_input.response_builder.speak(data.NOTHING_TO_RESUME).response
        
        return player.Controller.seek(handler_input, offset_in_ms=0, is_playback=True)
    
class AnnounceNowPlayingHandler(AbstractRequestHandler):
    def can_handle(self, handler_input: HandlerInput):
        return ask_utils.is_intent_name("AnnounceNowPlayingIntent")(handler_input)

    def handle(self, handler_input: HandlerInput):
        logger.info("In AnnounceNowPlayingHandler")

        metadata = player.Attributes.get_metadata_by_play_order(handler_input)
        if not metadata:
            return handler_input.response_builder.speak('Nothing is playing right now.').response
        return handler_input.response_builder.speak(f'This is {player.ssml_safe(metadata.title)} by {player.ssml_safe(metadata.artist)}').response
    
class CreatePlaylistHandler(AbstractRequestHandler):
    def can_handle(self, handler_input: HandlerInput) -> Response:
        return ask_utils.is_intent_name("CreatePlaylistIntent")(handler_input)
    
    def handle(self, handler_input: HandlerInput) -> Response:
        logger.info("In CreatePlaylistHandler")

        slots = handler_input.request_envelope.request.intent.slots
        playlist_id_encoded = getattr((slots or {}).get('encodedPlaylistId'), 'value', None)

        if not playlist_id_encoded or re.search(r'[^a-zA-Z0-9]', playlist_id_encoded): 
            return handler_input.response_builder.speak(f'Say save playlist followed by the hexadecimal playlist code.').response

        playlist_id = player.decode_hex(playlist_id_encoded.lower())
        if not playlist_id:
            return handler_input.response_builder.speak('That code does not look like valid hexadecimal. Please check it and try again.').response
        playlist, error = player.Api.get_playlist_info(handler_input, playlist_id)
        if error: return handler_input.response_builder.speak(str(error)).response
        playlist_name_original = playlist.title

        user_attr = player.Attributes.get_user_attributes(handler_input)
        if not user_attr.get('saved_playlists'): user_attr['saved_playlists'] = {}
        user_attr['saved_playlists'][playlist_name_original] = asdict(playlist)

        return handler_input.response_builder.speak(f'Playlist {player.ssml_safe(playlist_name_original)} saved.').response
    
class DeletePlaylistHandler(AbstractRequestHandler):
    def can_handle(self, handler_input: HandlerInput) -> Response:
        return ask_utils.is_intent_name("DeletePlaylistIntent")(handler_input)

    def handle(self, handler_input: HandlerInput) -> Response:
        logger.info("In DeletePlaylistHandler")

        slots = handler_input.request_envelope.request.intent.slots
        playlist_name = getattr((slots or {}).get('playlistName'), 'value', None)

        if not playlist_name: return handler_input.response_builder.speak('Please provide playlist name.').response

        # fuzzy match on name to get key
        actual_playlist_name = player.Attributes.match_playlist_name(handler_input, playlist_name)
        if not actual_playlist_name:
            return handler_input.response_builder.speak(f'Could not find the playlist {player.ssml_safe(playlist_name)} in saved playlists.').response

        user_attr = player.Attributes.get_user_attributes(handler_input)
        user_attr.get('saved_playlists', {}).pop(actual_playlist_name, None)
        return handler_input.response_builder.speak(f'Removed the shortcut for {player.ssml_safe(actual_playlist_name)}.').response

class StartPlaylistHandler(AbstractRequestHandler):
    def can_handle(self, handler_input: HandlerInput) -> Response:
        return ask_utils.is_intent_name("StartPlaylistIntent")(handler_input)

    def handle(self, handler_input: HandlerInput) -> Response:
        logger.info("In StartPlaylistHandler")

        # player.send_progressive_response(handler_input, 'Searching...')
        slots = handler_input.request_envelope.request.intent.slots
        playlist_name = getattr((slots or {}).get('playlistName'), 'value', None)
        if not playlist_name: return handler_input.response_builder.speak('To play from saved playlists, say, "Alexa, ask Music Box to play Favourites"').response
        
        # fuzzy match on name to get key
        actual_playlist_name = player.Attributes.match_playlist_name(handler_input, playlist_name)
        playlist = player.Attributes.get_from_saved_playlists(handler_input, actual_playlist_name)
        if not playlist: return handler_input.response_builder.speak(f'Could not find the playlist {player.ssml_safe(playlist_name)} in saved playlists.').response
        player.send_progressive_response(handler_input, f'Starting playlist {player.ssml_safe(playlist_name)}.')
        
        return player.Controller.fetch(handler_input, playlist_id=playlist.id)
    
class FindPlaylistHandler(AbstractRequestHandler):
    def can_handle(self, handler_input: HandlerInput) -> Response:
        return ask_utils.is_intent_name("FindPlaylistIntent")(handler_input)

    def handle(self, handler_input: HandlerInput) -> Response:
        logger.info("In FindPlaylistHandler")

        user_attr = player.Attributes.get_user_attributes(handler_input)
        saved_playlists = user_attr.get('saved_playlists')
        if saved_playlists: 
            to_string = ', '.join(list(saved_playlists.keys()))
            return handler_input.response_builder.speak(f'You have {player.ssml_safe(to_string)} in saved playlists.').response
        return handler_input.response_builder.speak(f'You do not have any playlists saved. To save a shortcut, say save playlist followed by its hexadecimal code.').response
    
class SetApiurlHandler(AbstractRequestHandler):
    def can_handle(self, handler_input: HandlerInput) -> Response:
        return ask_utils.is_intent_name("SetApiurlIntent")(handler_input)

    def handle(self, handler_input: HandlerInput) -> Response:
        return handler_input.response_builder.speak(
            'The music server address can only be changed by the skill administrator.').response
# ###################################################################


# ########## Additional Helper HANDLERS #########################
# Contains some extra helpers

class HelpIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input: HandlerInput) -> Response:
        return ask_utils.is_intent_name("AMAZON.HelpIntent")(handler_input)

    def handle(self, handler_input: HandlerInput) -> Response:
        speak_output = ("Say play some jazz music, like this song, or skip to two minutes. "
                        "To save a shortcut, say save playlist followed by its hexadecimal code. "
                        "Say what are my playlists, start playlist Favourites, or remove playlist Favourites.")
        return (
            handler_input.response_builder
                .speak(speak_output)
                .ask(speak_output)
                .response
        )

class CancelOrStopIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input: HandlerInput) -> Response:
        return ask_utils.is_intent_name("AMAZON.CancelIntent")(handler_input)

    def handle(self, handler_input: HandlerInput) -> Response:
        speak_output = "Goodbye!"
        return (
            handler_input.response_builder
                .speak(speak_output)
                .response
        )

class FallbackIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input: HandlerInput) -> Response:
        # type: (HandlerInput) -> bool
        return ask_utils.is_intent_name("AMAZON.FallbackIntent")(handler_input)

    def handle(self, handler_input: HandlerInput) -> Response:
        # type: (HandlerInput) -> Response
        logger.info("In FallbackIntentHandler")
        speech = "Hmm, I'm not sure. Try asking for help?"

        return handler_input.response_builder.speak(speech).response

class SessionEndedRequestHandler(AbstractRequestHandler):
    def can_handle(self, handler_input: HandlerInput) -> Response:
        return ask_utils.is_request_type("SessionEndedRequest")(handler_input)

    def handle(self, handler_input: HandlerInput) -> Response:

        # Any cleanup logic goes here.

        return handler_input.response_builder.response


class IntentReflectorHandler(AbstractRequestHandler):
    def can_handle(self, handler_input: HandlerInput) -> Response:
        return ask_utils.is_request_type("IntentRequest")(handler_input)

    def handle(self, handler_input: HandlerInput) -> Response:
        intent_name = ask_utils.get_intent_name(handler_input)
        speak_output = "You just triggered " + intent_name + "."
        logger.info(speak_output)

        return (
            handler_input.response_builder
                .speak(speak_output)
                .response
        )

class CatchAllExceptionHandler(AbstractExceptionHandler):
    def can_handle(self, handler_input, exception):
        return True

    def handle(self, handler_input, exception):
        logger.error(exception, exc_info=True)

        # Speech is not allowed in responses to AudioPlayer / PlaybackController
        # events. A handler may have partially populated the shared builder
        # before raising, so explicitly strip every standard response property.
        request_type = handler_input.request_envelope.request.object_type or ''
        if isinstance(exception, SkillAuthorizationError) and exception.code in ('stale_alexa_binding', 'stale_alexa_request'):
            handler_input.request_envelope._musicbox_state_loaded = False
            response = handler_input.response_builder.response
            response.directives = []
            response.output_speech = response.card = response.reprompt = response.should_end_session = None
            return response
        if isinstance(exception, SkillAuthorizationError):
            if request_type in ('IntentRequest', 'LaunchRequest', 'AudioPlayer.PlaybackStarted', 'AudioPlayer.PlaybackNearlyFinished', 'AudioPlayer.PlaybackFinished', 'AudioPlayer.PlaybackFailed') or request_type.startswith('PlaybackController.'):
                response = handler_input.response_builder.response
                response.directives = [player.StopDirective(),
                    player.ClearQueueDirective(clear_behavior=player.ClearBehavior.CLEAR_ALL)]
                if request_type in ('IntentRequest', 'LaunchRequest'):
                    response.should_end_session = True
        if request_type.startswith(('AudioPlayer.', 'PlaybackController.')) or request_type in ('SessionEndedRequest', 'System.ExceptionEncountered'):
            response = handler_input.response_builder.response
            response.output_speech = None
            response.card = None
            response.reprompt = None
            response.should_end_session = None
            # PlaybackStarted/PlaybackFinished allow 0 Play directives (only
            # Stop/ClearQueue); PlaybackStopped/SessionEnded/ExceptionEncountered
            # allow no directives at all. A Play added before the raise would
            # otherwise surface as a second INVALID_RESPONSE ("must not contain
            # more than 0 AudioPlayer.Play directive(s)").
            directives = getattr(response, 'directives', None) or []
            if request_type in ('AudioPlayer.PlaybackStarted',
                                'AudioPlayer.PlaybackFinished'):
                def _is_play(d):
                    dtype = getattr(d, 'object_type', None) or getattr(d, 'type', '') or type(d).__name__
                    return 'AudioPlayer.Play' in str(dtype) or 'PlayDirective' in str(dtype)
                response.directives = [d for d in directives if not _is_play(d)]
            elif request_type in ('AudioPlayer.PlaybackStopped',
                                  'SessionEndedRequest',
                                  'System.ExceptionEncountered'):
                response.directives = []
            return response

        if isinstance(exception, SkillAuthorizationError) and exception.code == 'amazon_permission_required':
            from ask_sdk_model.ui import AskForPermissionsConsentCard
            handler_input.response_builder.set_card(AskForPermissionsConsentCard(permissions=['alexa::profile:email:read']))
        speak_output = (str(exception) if isinstance(exception, SkillAuthorizationError)
                        else "Sorry, I had trouble doing what you asked. Please try again.")

        return (
            handler_input.response_builder
                .speak(speak_output)
                # .ask(speak_output)
                .response
        )
# ###################################################################

    
# ########## AUDIOPLAYER INTERFACE HANDLERS #########################
# This section contains handlers related to Audioplayer interface

class PlaybackStartedEventHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return ask_utils.is_request_type("AudioPlayer.PlaybackStarted")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In PlaybackStartedHandler")

        playback_info = player.Attributes.get_playback_info(handler_input)
        before_start = dict(playback_info)
        playback_info["index"] = player.Attributes.get_calculated_index(handler_input)
        # Started can arrive before the previous Finished, or without it.
        # A new token consumed the queued slot. A duplicate Started must
        # preserve any successor already queued for this same occurrence.
        if playback_info.get("current_token") != handler_input.request_envelope.request.token:
            playback_info["next_stream_enqueued"] = False
            playback_info.pop("next_decision", None)
            playback_info["offset_in_ms"] = player.Attributes.get_offset_in_ms(handler_input) or 0
        # Remember the exact token Alexa is now playing so the next ENQUEUE's
        # expected_previous_token matches it verbatim (robust to window trims).
        playback_info["current_token"] = handler_input.request_envelope.request.token
        playback_info["in_playback_session"] = True
        playback_info["has_previous_playback_session"] = True
        player.Attributes.log_attributes(handler_input)

        # Notify server: playback started (voice resume, auto-advance, etc.).
        # Include the offset so the web remote's progress bar can anchor its
        # local timer correctly — important when the track started at a non-zero
        # offset (a seek) or the app is opened partway through playback.
        token = player.Attributes.get_token(handler_input) or ''
        offset_in_ms = player.Attributes.get_offset_in_ms(handler_input) or 0
        # Report the track before the lazy radio lookup below. get_radio may
        # take many seconds; putting the webhook after it leaves the website
        # showing the previous hero and queue until that network call returns.
        reconciliation = player._notify_server(
            handler_input, 'started', video_id=token, offset_in_ms=offset_in_ms,
            queue=player.Attributes.get_queue_snapshot(handler_input),
            queue_index=playback_info.get('index', 0))

        if reconciliation and reconciliation.get('ignored'):
            if reconciliation['ignored'] == 'duplicate queued start':
                # The first POST may have committed but lost its HTTP response.
                # Keep the accepted token locally so NearlyFinished can enqueue.
                return handler_input.response_builder.response
            playback_info.clear()
            playback_info.update(before_start)
            actual = getattr(getattr(handler_input.request_envelope.context, 'audio_player', None), 'token', None)
            if reconciliation.get('stop') and actual == handler_input.request_envelope.request.token:
                return handler_input.response_builder.add_directive(player.StopDirective()).response
            return handler_input.response_builder.response

        # The seed track started fast (find_stream_list returned only it). Now
        # that audio is playing, lazily fill the radio/autoplay queue so tracks
        # 2+ are ready before this one nearly finishes. No-op if already filled.
        # /get_radio updates Flask with the exact returned queue as part of the
        # same request, so a second started webhook is unnecessary.
        player.Controller.expand_radio_queue(handler_input)

        # NOTE: do NOT enqueue the next track here, even when this track
        # starts inside the final ~40s (a resume/seek near the end). A
        # response to PlaybackStarted may only contain Stop/ClearQueue --
        # any AudioPlayer.Play directive (including ENQUEUE) fails validation
        # with "must not contain more than 0 AudioPlayer.Play directive(s)",
        # surfacing as System.ExceptionEncountered. The next track is enqueued
        # from PlaybackNearlyFinished instead; worst case for a start inside
        # the window is playback stopping at the end of this track, not an
        # INVALID_RESPONSE error.
        return handler_input.response_builder.response

class PlaybackFinishedEventHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return ask_utils.is_request_type("AudioPlayer.PlaybackFinished")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In PlaybackFinishedHandler")

        playback_info = player.Attributes.get_playback_info(handler_input)

        token = getattr(handler_input.request_envelope.request, 'token', None)
        if token and playback_info.get('current_token') and token != playback_info['current_token']:
            handler_input.request_envelope._musicbox_state_loaded = False
            return handler_input.response_builder.response
        playback_info["in_playback_session"] = False
        playback_info["has_previous_playback_session"] = False
        playback_info["next_stream_enqueued"] = False

        # Notify server: playback finished (song ended naturally)
        result = player._notify_server(handler_input, 'finished', video_id=player._parse_token(token or '')[1])
        if result and result.get('ignored'):
            # Started may already have saved the successor during this POST.
            handler_input.request_envelope._musicbox_state_loaded = False

        return handler_input.response_builder.response


class PlaybackStoppedEventHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return ask_utils.is_request_type("AudioPlayer.PlaybackStopped")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In PlaybackStoppedHandler")

        # playback_info["index"] = player.Attributes.get_index(handler_input)
        token_video_id = player.Attributes.get_token(handler_input) or ''
        request_offset_ms = player.Attributes.get_offset_in_ms(handler_input)
        # A stop for an already-interrupted track (voice play landed after it)
        # must not overwrite the current track's offset -- record_stop skips
        # exactly that case. The server is told which track stopped so it can
        # likewise ignore the stale event instead of freezing the new track.
        player.Controller.record_stop(handler_input, token_video_id, request_offset_ms)

        # Notify server: playback stopped (voice pause, stop, or track change)
        player._notify_server(handler_input, 'stopped', video_id=token_video_id,
                              offset_in_ms=request_offset_ms)

        return handler_input.response_builder.response


class PlaybackNearlyFinishedEventHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return ask_utils.is_request_type("AudioPlayer.PlaybackNearlyFinished")(handler_input)

    def handle(self, handler_input: HandlerInput):
        logger.info("In PlaybackNearlyFinishedHandler")
        # Enqueue the next track now that this one is nearly done. This is the
        # only AudioPlayer request (besides PlaybackFailed) whose response may
        # contain a Play directive, so all ENQUEUEs must happen here. Skips
        # internally when one is already enqueued or nothing can be enqueued.
        player.Controller.enqueue_next_stream(handler_input)
        return handler_input.response_builder.response


def _without_speech(response: Response) -> Response:
    # PlaybackController requests are sessionless custom-skill interface
    # events. Amazon permits only AudioPlayer directives in their response --
    # no speech, cards, reprompts, or shouldEndSession. Shared Controller paths
    # are also used by normal voice intents, so sanitize their response here.
    response.output_speech = None
    response.card = None
    response.reprompt = None
    response.should_end_session = None
    return response

class PlayCommandHandler(AbstractRequestHandler):
    """Play/resume button on the Alexa app's now-playing card or a remote."""
    def can_handle(self, handler_input):
        return ask_utils.is_request_type("PlaybackController.PlayCommandIssued")(handler_input)

    def handle(self, handler_input: HandlerInput):
        logger.info("In PlayCommandHandler")
        return _without_speech(player.Controller.resume(handler_input, is_playback=True))

class PauseCommandHandler(AbstractRequestHandler):
    """Pause button on the Alexa app's now-playing card or a remote."""
    def can_handle(self, handler_input):
        return ask_utils.is_request_type("PlaybackController.PauseCommandIssued")(handler_input)

    def handle(self, handler_input: HandlerInput):
        logger.info("In PauseCommandHandler")
        return _without_speech(player.Controller.pause(handler_input))

class NextCommandHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return ask_utils.is_request_type("PlaybackController.NextCommandIssued")(handler_input)

    def handle(self, handler_input: HandlerInput):
        logger.info("In NextCommandHandler")
        return _without_speech(player.Controller.play_next(handler_input, is_playback=True))

class PreviousCommandHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return ask_utils.is_request_type("PlaybackController.PreviousCommandIssued")(handler_input)

    def handle(self, handler_input: HandlerInput):
        logger.info("In PreviousCommandHandler")
        return _without_speech(player.Controller.play_previous(handler_input, is_playback=True))


class PlaybackFailedEventHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return ask_utils.is_request_type("AudioPlayer.PlaybackFailed")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In PlaybackFailedHandler")

        playback_info = player.Attributes.get_playback_info(handler_input)

        logger.info("Playback Failed: {}".format(
            handler_input.request_envelope.request.error))

        failed = handler_input.request_envelope.request
        token = getattr(failed, 'token', None)
        if token and playback_info.get('current_token') and token != playback_info['current_token']:
            # A failed prefetch or interrupted older occurrence must never
            # issue Stop against the audio currently playing on the Echo.
            decision = playback_info.get('next_decision') or {}
            if decision.get('decision_id') and token.split('|')[2:3] == ['q' + decision['decision_id']]:
                player._notify_server(handler_input, 'failed', video_id=player._parse_token(token)[1])
                playback_info['next_stream_enqueued'] = False
            else:
                handler_input.request_envelope._musicbox_state_loaded = False
            return handler_input.response_builder.response
        playback_info["in_playback_session"] = False
        playback_info["next_stream_enqueued"] = False
        # A failed current track is terminal. Clear Alexa's AudioPlayer queue so
        # an already-enqueued next item cannot start automatically, and leave
        # the failed item selected for an explicit user retry or selection.
        error = getattr(failed, 'error', None)
        # Failure must carry its own stream identity; an unscoped 'stopped'
        # could pause a newer selection and conceal the reason from clients.
        player._notify_server(handler_input, 'failed',
            video_id=player._parse_token(token or playback_info.get('current_token', ''))[1],
            error_type=str(getattr(error, 'object_type', '') or ''),
            error_message=str(getattr(error, 'message', '') or 'Device playback error'))
        return _without_speech(player.Controller.stop(handler_input))

class ExceptionEncounteredRequestHandler(AbstractRequestHandler):
    """Handle System.ExceptionEncountered, which Alexa sends when the skill's
    previous response caused an error. Without a handler the dispatcher raises
    its own DispatchException ("Unable to find a suitable request handler"),
    masking the real error and surfacing as a second failure."""
    def can_handle(self, handler_input):
        return ask_utils.is_request_type("System.ExceptionEncountered")(handler_input)

    def handle(self, handler_input):
        request = handler_input.request_envelope.request
        error = getattr(request, 'error', None)
        cause = getattr(request, 'cause', None)
        logger.error(f"System.ExceptionEncountered: error={error}, cause={cause}")
        return handler_input.response_builder.response

# ###################################################################
    

# ############# REQUEST / RESPONSE INTERCEPTORS #####################
class LogRequestInterceptor(AbstractRequestInterceptor):
    def process(self, handler_input: HandlerInput):
        handler_input.request_envelope._musicbox_request_started = time.monotonic()
        logger.info(f"Request type: {handler_input.request_envelope.request.object_type}")


class VerifyAccountRequestInterceptor(AbstractRequestInterceptor):
    def process(self, handler_input):
        envelope = handler_input.request_envelope
        if not needs_state(envelope):
            return
        envelope._musicbox_resume_arm = None
        envelope._musicbox_play_arm = None
        import skill_bootstrap
        kind = envelope.request.object_type
        intent = getattr(getattr(envelope.request, 'intent', None), 'name', '')
        slots = getattr(getattr(envelope.request, 'intent', None), 'slots', None) or {}
        query = getattr(slots.get('songName'), 'value', '')
        params = skill_bootstrap.identity_params(kind, intent, query)
        include_resume = 'include_resume' in params
        result, error = player.Api._get_json(handler_input, 'api/alexa/identity', params)
        binding = result.get('binding') if isinstance(result, dict) else None
        if error or not isinstance(binding, str) or not re.fullmatch(r'[0-9a-f]{64}', binding):
            if isinstance(error, SkillAuthorizationError):
                message = str(error)
                if not message.startswith('Music Box access was denied.'):
                    message = 'Music Box access was denied. ' + message
                raise SkillAuthorizationError(message, code=error.code)
            raise SkillAuthorizationError(
                'Music Box access was denied. Check your Music Box token and account access, connect the same Amazon account as this Echo, and allow email access in the Alexa app.',
                code=getattr(error, 'code', 'alexa_access_denied'))
        # Old callbacks must not install A's track/queue into B's fresh state.
        request_type = envelope.request.object_type or ''
        if request_type.startswith('AudioPlayer.'):
            token = getattr(envelope.request, 'token', '') or ''
        elif request_type.startswith('PlaybackController.'):
            token = getattr(getattr(envelope.context, 'audio_player', None), 'token', '') or ''
        else:
            token = ''
        if (request_type.startswith('AudioPlayer.') or token) and not token.endswith('|b' + binding):
            raise SkillAuthorizationError('This playback belongs to an earlier Echo account binding.', code='stale_alexa_binding')
        envelope._musicbox_binding = binding
        envelope._musicbox_control_revision = result.get('control_revision')
        envelope._musicbox_control_video = result.get('control_video')
        # Request-local only: never persist a capability or reuse it across events.
        resume = result.get('resume') if include_resume else None
        if isinstance(resume, dict):
            envelope._musicbox_resume_arm = resume
        play = result.get('play') if 'include_play' in params else None
        if isinstance(play, dict):
            envelope._musicbox_play_arm = play
        control = result.get('control') if 'include_control' in params else None
        if isinstance(control, dict) and control.get('kind') in ('play', 'resume', 'cancelled'):
            envelope._musicbox_launch_control = control['kind']
            if control['kind'] == 'resume':
                envelope._musicbox_resume_arm = control
            else:
                envelope._musicbox_play_arm = control


class LoadPersistenceAttributesRequestInterceptor(AbstractRequestInterceptor):
    def process(self, handler_input: HandlerInput):
        if getattr(handler_input.request_envelope, '_musicbox_launch_control', '') == 'cancelled':
            return
        if not needs_state(handler_input.request_envelope):
            return
        started = time.monotonic()
        persistence_attr = handler_input.attributes_manager.persistent_attributes
        logger.info('[skill-timing] persistence_load_ms=%.0f', (time.monotonic() - started) * 1000)
        handler_input.request_envelope._musicbox_state_loaded = True

        user_id = player.Attributes.get_user_id(handler_input)

        if not persistence_attr.get(user_id):
            persistence_attr[user_id] = {
                'playback_setting': {
                    "loop": False,
                    "shuffle": False
                },
                'playback_info': {
                    "play_order": [],
                    "index": 0,
                    "offset_in_ms": 0,
                    "next_stream_enqueued": False,
                    "in_playback_session": False,
                    "has_previous_playback_session": False,
                    "stream_url": None,
                    "stream_url_video_id": None,
                    "current_token": None
                },
                'playlist': [],
                'saved_playlists': {},
                'api_url': None
            }

        else:
            # Convert decimals to integers, because of AWS SDK DynamoDB issue
            # https://github.com/boto/boto3/issues/369
            
            playback_info = player.Attributes.get_user_attributes(handler_input).get("playback_info")
            playback_info["index"] = int(playback_info.get("index", 0))
            playback_info["play_order"] = [int(i) for i in playback_info.get("play_order", [])]
            playback_info["offset_in_ms"] = int(playback_info.get("offset_in_ms", 0))

            playlist = player.Attributes.get_user_attributes(handler_input).get("playlist") or []
            for metadata in playlist:
                thumbnail = metadata.get('thumbnail')
                if not thumbnail: continue
                thumbnail['width'] = int(thumbnail['width'])  # Convert Decimal to int
                thumbnail['height'] = int(thumbnail['height'])  # Convert Decimal to int

            # Heal oversized legacy state: playlists persisted before the
            # sliding window could hold hundreds of tracks, pushing the item
            # toward DynamoDB's 400KB cap where every save fails. (No-op when
            # already within bounds; never raises.)
            player.Controller.trim_window(handler_input)

class SavePersistenceAttributesResponseInterceptor(AbstractResponseInterceptor):
    def process(self, handler_input: HandlerInput, response):
        if getattr(handler_input.request_envelope, '_musicbox_state_loaded', False):
            started = time.monotonic()
            handler_input.attributes_manager.save_persistent_attributes()
            logger.info('[skill-timing] persistence_save_ms=%.0f', (time.monotonic() - started) * 1000)
        started = getattr(handler_input.request_envelope, '_musicbox_request_started', None)
        if started is not None:
            logger.info('[skill-timing] request=%s total_ms=%.0f',
                        handler_input.request_envelope.request.object_type,
                        (time.monotonic() - started) * 1000)
# ###################################################################


sb.add_request_handler(LinkAccountIntentHandler())
sb.add_request_handler(LaunchRequestHandler())

sb.add_request_handler(PlayArtistIntentHandler())
sb.add_request_handler(PlayAlbumIntentHandler())

sb.add_request_handler(PlaySongIntentHandler())
sb.add_request_handler(StartPlaybackHandler())
sb.add_request_handler(PausePlaybackHandler())
sb.add_request_handler(StopPlaybackHandler())
sb.add_request_handler(NextPlaybackHandler())
sb.add_request_handler(PreviousPlaybackHandler())
sb.add_request_handler(SeekIntentHandler())
sb.add_request_handler(FastForwardIntentHandler())
sb.add_request_handler(RewindIntentHandler())
sb.add_request_handler(LikeSongIntentHandler())
sb.add_request_handler(PlayGenreIntentHandler())
sb.add_request_handler(LoopOnHandler())
sb.add_request_handler(LoopOffHandler())
sb.add_request_handler(ShuffleOnHandler())
sb.add_request_handler(ShuffleOffHandler())
sb.add_request_handler(StartOverHandler())
sb.add_request_handler(AnnounceNowPlayingHandler())
sb.add_request_handler(CreatePlaylistHandler())
sb.add_request_handler(DeletePlaylistHandler())
sb.add_request_handler(StartPlaylistHandler())
sb.add_request_handler(FindPlaylistHandler())
sb.add_request_handler(SetApiurlHandler())

# More handlers
sb.add_request_handler(HelpIntentHandler())
sb.add_request_handler(CancelOrStopIntentHandler())
sb.add_request_handler(FallbackIntentHandler())
sb.add_request_handler(SessionEndedRequestHandler())
sb.add_request_handler(IntentReflectorHandler())

# Interface handlers
sb.add_request_handler(PlaybackStartedEventHandler())
sb.add_request_handler(PlaybackFinishedEventHandler())
sb.add_request_handler(PlaybackStoppedEventHandler())
sb.add_request_handler(PlaybackNearlyFinishedEventHandler())
sb.add_request_handler(PlaybackFailedEventHandler())
sb.add_request_handler(ExceptionEncounteredRequestHandler())

# PlaybackController events (buttons in the Alexa app / on remotes)
sb.add_request_handler(PlayCommandHandler())
sb.add_request_handler(PauseCommandHandler())
sb.add_request_handler(NextCommandHandler())
sb.add_request_handler(PreviousCommandHandler())

# Exceptions
sb.add_global_request_interceptor(LogRequestInterceptor())
sb.add_global_request_interceptor(VerifyAccountRequestInterceptor())
sb.add_exception_handler(CatchAllExceptionHandler())

# Interceptors
sb.add_global_request_interceptor(LoadPersistenceAttributesRequestInterceptor())
sb.add_global_response_interceptor(SavePersistenceAttributesResponseInterceptor())

_sdk_lambda_handler = sb.lambda_handler()

def lambda_handler(event, context):
    # Amazon's Lambda trigger/resource policy authenticates the invoking skill.
    # No deployment-specific application ID belongs in the shared source/config.
    return _sdk_lambda_handler(event, context)
