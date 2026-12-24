"""Validate the remote browser input boundary without launching X11."""
import importlib.util,sys
from pathlib import Path
from unittest.mock import Mock,patch
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parent))
from sidecar_support import requires_sidecar

@requires_sidecar('touch_browser.py')
class TouchInputTests(unittest.TestCase):
    def setUp(self):
        path=Path(__file__).resolve().parents[2]/'browser-auth'/'touch_browser.py'
        spec=importlib.util.spec_from_file_location('touch_browser_test',path);self.module=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.module.geometry=Mock(return_value=('window',{'WIDTH':480,'HEIGHT':900,'X':0,'Y':0}))
        self.module.run=Mock()

    def test_frame_is_scoped_to_window_and_uses_same_toolbar_offset_as_clicks(self):
        self.module.geometry.return_value = ('42', {'WIDTH':480, 'HEIGHT':900, 'X':-8, 'Y':10})
        with patch.object(self.module.subprocess, 'check_output', return_value=b'\xff\xd8\xff\xd9') as capture:
            self.assertEqual(self.module.frame(), {
                'image': 'data:image/jpeg;base64,/9j/2Q==', 'width':480, 'height':814,
            })
        capture.assert_called_once_with(
            ['maim', '-u', '-f', 'jpg', '-m', '8', '-i', '42', '-g', '480x814+0+86'],
            stderr=self.module.subprocess.DEVNULL, timeout=3,
        )

    def test_unusable_window_never_captures_the_desktop(self):
        with patch.object(self.module.subprocess, 'check_output') as capture:
            for window, width, height in [('0', 480, 900), ('x', 480, 900), ('42', 0, 900), ('42', 480, 86)]:
                self.module.geometry.return_value = (window, {'WIDTH':width, 'HEIGHT':height})
                with self.assertRaises(ValueError):
                    self.module.frame()
            capture.assert_not_called()

    def test_failed_or_truncated_frame_has_no_desktop_fallback(self):
        self.module.geometry.return_value = ('42', {'WIDTH':480, 'HEIGHT':900})
        with patch.object(self.module.subprocess, 'check_output', return_value=b'\xff\xd8') as capture:
            with self.assertRaises(ValueError):
                self.module.frame()
            self.assertEqual(capture.call_count, 1)

    def test_input_text_is_an_argument_not_a_shell_command(self):
        text='$(do-not-execute) --literal `text`'
        self.module.input_event({'type':'text','text':text})
        self.module.run.assert_called_once_with('type','--clearmodifiers','--delay','0','--',text)
    def test_text_length_and_nul_are_rejected(self):
        for text in ['', 'x'*1025, 'a\x00b']:
            with self.assertRaises(ValueError):self.module.input_event({'type':'text','text':text})
        self.module.run.assert_not_called()
    def test_invalid_coordinates_cannot_interact_outside_the_browser(self):
        for x,y in [(-1,5),(480,5),(5,814),(5.2,5),(True,5)]:
            with self.assertRaises(ValueError):self.module.input_event({'type':'click','x':x,'y':y})
        self.module.run.assert_not_called()
    def test_keys_are_allowlisted_and_valid_pointer_accounts_for_toolbar(self):
        with self.assertRaises(ValueError):self.module.input_event({'type':'key','key':'alt+F4'})
        self.module.input_event({'type':'click','x':20,'y':30})
        self.module.run.assert_any_call('mousemove','--window','window',20,116)
