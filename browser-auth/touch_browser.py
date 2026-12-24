"""Owner-leased X11 browser surface. No VNC or credential inspection."""
import base64
import subprocess
import threading

TOOLBAR_HEIGHT = 86
_lock = threading.Lock()
KEYS = {'Enter':'Return', 'Backspace':'BackSpace', 'Tab':'Tab', 'Escape':'Escape',
        'ArrowLeft':'Left', 'ArrowRight':'Right', 'ArrowUp':'Up', 'ArrowDown':'Down'}


def run(*args):
    return subprocess.check_output(['xdotool', *map(str,args)], stderr=subprocess.DEVNULL, timeout=3)


def geometry():
    window = run('search', '--onlyvisible', '--class', 'chromium').splitlines()[-1].decode('ascii')
    values = dict(line.split('=',1) for line in run('getwindowgeometry','--shell',window).decode().splitlines() if '=' in line)
    return window, {k:int(values[k]) for k in ['X','Y','WIDTH','HEIGHT']}


def frame():
    with _lock:
        window, g = geometry()
        width, height = g['WIDTH'], g['HEIGHT'] - TOOLBAR_HEIGHT
        if width <= 0 or height <= 0 or not window.isdecimal() or int(window) == 0:
            raise ValueError('Invalid browser window')
        # Capture only this window below its toolbar. Keep sign-in frames in
        # memory and never fall back to capturing the desktop on failure.
        image = subprocess.check_output(
            ['maim', '-u', '-f', 'jpg', '-m', '8', '-i', window,
             '-g', f'{width}x{height}+0+{TOOLBAR_HEIGHT}'],
            stderr=subprocess.DEVNULL, timeout=3,
        )
        if not image.startswith(b'\xff\xd8') or not image.endswith(b'\xff\xd9'):
            raise ValueError('Invalid browser frame')
        return {'image': 'data:image/jpeg;base64,' + base64.b64encode(image).decode(),
                'width': width, 'height': height}


def input_event(data):
    kind=data.get('type')
    with _lock:
        window,g=geometry()
        if kind == 'click':
            x,y=data.get('x'),data.get('y')
            if type(x) is not int or type(y) is not int or not (0 <= x < g['WIDTH'] and 0 <= y < g['HEIGHT']-TOOLBAR_HEIGHT):
                raise ValueError('Invalid pointer')
            run('mousemove','--window',window,x,y+TOOLBAR_HEIGHT);run('click','1')
        elif kind == 'text':
            text=data.get('text')
            if not isinstance(text,str) or not 0 < len(text) <= 1024 or '\x00' in text:
                raise ValueError('Invalid text')
            run('type','--clearmodifiers','--delay','0','--',text)
        elif kind == 'key' and data.get('key') in KEYS:
            run('key','--clearmodifiers',KEYS[data['key']])
        elif kind == 'scroll' and data.get('direction') in ['up','down']:
            run('click','--repeat','3','--delay','25','4' if data['direction']=='up' else '5')
        else:
            raise ValueError('Unsupported input')
