import os
import re
import shutil
import subprocess
import sys
import threading
import time
import requests

from flask import Flask, render_template, request, jsonify
import yt_dlp
import static_ffmpeg.run
import webview

# --- New Libraries for Social Media ---
try:
    import gdown
except ImportError:
    subprocess.check_call([sys.executable, '-m', 'pip', 'install', 'gdown', '--quiet'])
    import gdown

try:
    import rahad_all_downloader as rad
except ImportError:
    subprocess.check_call([sys.executable, '-m', 'pip', 'install', 'rahad-all-downloader', '--quiet'])
    import rahad_all_downloader as rad

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOADS = os.path.join(os.path.expanduser('~'), 'Downloads')
COOKIES = os.path.join(BASE_DIR, 'cookies.txt')

try:
    ffmpeg_exe, ffprobe_exe = static_ffmpeg.run.get_or_fetch_platform_executables_else_raise()
    FFMPEG_DIR = os.path.dirname(ffmpeg_exe)
    print('FFmpeg ready:', FFMPEG_DIR)
except Exception as e:
    print('static_ffmpeg error:', e)
    _sys = shutil.which('ffmpeg')
    FFMPEG_DIR = os.path.dirname(_sys) if _sys else None

app = Flask(__name__)
cancel_flag = threading.Event()
state_lock = threading.Lock()
ANSI = re.compile(r'\x1b\[[0-9;]*m')

FORMATS = {
    'best': 'bestvideo+bestaudio/best',
    '2160': 'bestvideo[height<=2160]+bestaudio/best[height<=2160]/best',
    '1080': 'bestvideo[height<=1080]+bestaudio/best[height<=1080]/best',
    '720': 'bestvideo[height<=720]+bestaudio/best[height<=720]/best',
    'audio': 'bestaudio/best',
}


def new_state():
    return {
        'running': False, 'stage': 'idle', 'percent': 0.0, 'status': 'Ready',
        'speed': '--', 'eta': '--', 'downloaded': '--', 'total': '--',
        'title': '', 'thumb': '', 'duration': '', 'channel': '', 'quality': '',
        'done': False, 'error': False, 'filepath': '',
        'total_items': 0, 'current_index': 0, 'queue': [],
    }


state = new_state()


def fmt_bytes(n):
    if not n:
        return '--'
    n = float(n)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or unit == 'TB':
            return f'{int(n)} B' if unit == 'B' else f'{n:.1f} {unit}'
        n /= 1024


def fmt_time(s):
    if s is None:
        return '--'
    s = int(s)
    h, r = divmod(s, 3600)
    m, sec = divmod(r, 60)
    return f'{h}:{m:02d}:{sec:02d}' if h else f'{m}:{sec:02d}'


def is_gdrive(url):
    return 'drive.google.com' in url or 'docs.google.com' in url

def is_social(url):
    domains = ['tiktok.com', 'instagram.com', 'facebook.com', 'fb.watch']
    return any(d in url for d in domains)

def _reset_current_item():
    state.update({'percent': 0.0, 'title': '', 'thumb': '', 'duration': '',
                  'channel': '', 'speed': '--', 'eta': '--', 'downloaded': '--',
                  'total': '--', 'done': False, 'error': False, 'filepath': ''})


def download_gdrive(url, idx):
    if not gdown:
        state['queue'][idx]['status'] = 'error'
        state['queue'][idx]['error'] = 'gdown missing'
        state['error'] = True
        state['status'] = 'Google Drive needs: pip install gdown'
        return
    file_id = None
    m = re.search(r'/d/([a-zA-Z0-9_-]+)', url)
    if m: file_id = m.group(1)
    else:
        m = re.search(r'[?&]id=([a-zA-Z0-9_-]+)', url)
        if m: file_id = m.group(1)
    
    if not file_id:
        state['queue'][idx]['status'] = 'error'
        state['queue'][idx]['error'] = 'Invalid Drive link'
        state['error'] = True
        state['status'] = 'Invalid Google Drive link'
        return
    try:
        state['stage'] = 'downloading'
        state['status'] = 'Downloading from Google Drive...'
        state['queue'][idx]['status'] = 'downloading'
        out_base = os.path.join(DOWNLOADS, f'gdrive_{file_id}')
        result_box = {}
        done_evt = threading.Event()

        def _run():
            try:
                result_box['path'] = gdown.download(id=file_id, output=out_base, quiet=True, fuzzy=True)
            except Exception as e:
                result_box['err'] = str(e)
            done_evt.set()

        threading.Thread(target=_run, daemon=True).start()
        base_name = os.path.basename(out_base)
        while not done_evt.is_set():
            if cancel_flag.is_set():
                state['queue'][idx]['status'] = 'cancelled'
                state['queue'][idx]['error'] = 'Cancelled'
                return
            try:
                for f in os.listdir(DOWNLOADS):
                    if f.startswith(base_name):
                        sz = os.path.getsize(os.path.join(DOWNLOADS, f))
                        state['downloaded'] = fmt_bytes(sz)
                        state['status'] = f'Google Drive: {fmt_bytes(sz)} downloaded'
            except Exception:
                pass
            time.sleep(0.6)
        if 'err' in result_box:
            raise Exception(result_box['err'])
        path = result_box.get('path')
        if path and os.path.exists(path):
            state['filepath'] = path
            state['queue'][idx]['status'] = 'done'
            state['queue'][idx]['done'] = True
            state['queue'][idx]['percent'] = 100
            state['percent'] = 100
            state['done'] = True
            state['status'] = 'Saved from Google Drive'
        else:
            raise Exception('Download failed')
    except Exception as e:
        state['queue'][idx]['status'] = 'error'
        state['queue'][idx]['error'] = str(e)[:120]
        state['error'] = True
        state['status'] = 'Drive failed: ' + str(e)[:140]


def download_social(url, idx):
    try:
        state['stage'] = 'fetching'
        state['status'] = 'Fetching social media link...'
        state['queue'][idx]['status'] = 'starting'
        
        # Use rahad-all-downloader to get direct video URL
        result = rad.alldl(url)
        if not result.get('success'):
            raise Exception(result.get('error', 'Unknown error'))
        
        video_url = result['videoUrl']
        title = result['data'].get('title', f'Social_Video_{idx}')
        
        state['title'] = title
        state['thumb'] = result['data'].get('thumbnail', '')
        state['queue'][idx]['title'] = title
        
        state['stage'] = 'downloading'
        state['status'] = 'Downloading video...'
        state['queue'][idx]['status'] = 'downloading'
        
        # Sanitize filename
        safe_title = re.sub(r'[\\/*?:"<>|]', "", title)[:100]
        filename = f"{safe_title} [social].mp4"
        filepath = os.path.join(DOWNLOADS, filename)
        
        # Download using requests
        response = requests.get(video_url, stream=True, timeout=60)
        response.raise_for_status()
        
        total_size = int(response.headers.get('content-length', 0))
        downloaded = 0
        
        with open(filepath, 'wb') as f:
            for chunk in response.iter_content(chunk_size=8192):
                if cancel_flag.is_set():
                    raise Exception('Cancelled')
                if chunk:
                    f.write(chunk)
                    downloaded += len(chunk)
                    if total_size > 0:
                        pct = (downloaded / total_size) * 100
                        state['percent'] = pct
                        state['queue'][idx]['percent'] = pct
                        state['downloaded'] = fmt_bytes(downloaded)
                        state['total'] = fmt_bytes(total_size)
                        state['status'] = f'Downloading ({pct:.0f}%)...'
        
        state['filepath'] = filepath
        state['queue'][idx]['status'] = 'done'
        state['queue'][idx]['done'] = True
        state['queue'][idx]['percent'] = 100
        state['percent'] = 100
        state['done'] = True
        state['status'] = 'Downloaded successfully'
        
    except Exception as e:
        if cancel_flag.is_set():
            state['queue'][idx]['status'] = 'cancelled'
            state['queue'][idx]['error'] = 'Cancelled'
        else:
            msg = str(e)
            state['queue'][idx]['status'] = 'error'
            state['queue'][idx]['error'] = msg[:120]
            state['error'] = True
            state['status'] = 'Failed: ' + msg[:140]


def download_ytdlp(url, quality, idx):
    # (Same as before, handles YouTube etc.)
    done_bytes, totals = {}, {}
    ctx = {'expected': 0, 'init': False}

    def progress_hook(d):
        if cancel_flag.is_set():
            raise yt_dlp.utils.DownloadCancelled('Cancelled')
        fn = d.get('filename') or d.get('tmpfilename') or 'x'
        info = d.get('info_dict') or {}
        if not ctx['init']:
            ctx['init'] = True
            reqs = info.get('requested_formats') or [info]
            ctx['expected'] = sum((f.get('filesize') or f.get('filesize_approx') or 0) for f in reqs)
            state['title'] = info.get('title') or ''
            state['thumb'] = info.get('thumbnail') or ''
            state['duration'] = fmt_time(info.get('duration')) if info.get('duration') else ''
            state['channel'] = info.get('uploader') or info.get('channel') or ''
            state['queue'][idx]['title'] = state['title']
        if d['status'] == 'downloading':
            done_bytes[fn] = d.get('downloaded_bytes') or 0
            tot = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
            if tot: totals[fn] = tot
            expected = max(ctx['expected'], sum(totals.values()))
            got = sum(done_bytes.values())
            if expected:
                pct = max(state['percent'], min(99.0, got / expected * 100))
                state['percent'] = pct
                state['queue'][idx]['percent'] = pct
                state['total'] = fmt_bytes(expected)
            state['downloaded'] = fmt_bytes(got)
            spd = d.get('speed')
            state['speed'] = (fmt_bytes(spd) + '/s') if spd else '--'
            if spd and expected:
                state['eta'] = fmt_time(max(0, expected - got) / spd)
            state['stage'] = 'downloading'
            state['status'] = f'Downloading ({state["percent"]:.0f}%)...'
            state['queue'][idx]['status'] = 'downloading'
        elif d['status'] == 'finished':
            b = d.get('downloaded_bytes') or d.get('total_bytes') or done_bytes.get(fn, 0)
            done_bytes[fn] = b
            totals[fn] = b

    def pp_hook(d):
        if d['status'] == 'started':
            name = d.get('postprocessor', '')
            state['stage'] = 'merging'
            state['percent'] = max(state['percent'], 99.0)
            state['queue'][idx]['percent'] = 99.0
            state['speed'] = '--'
            state['eta'] = '--'
            if name == 'Merger':
                state['status'] = 'Merging video + audio...'
            elif name == 'ExtractAudio':
                state['status'] = 'Converting to MP3...'
            else:
                state['status'] = 'Finalizing...'

    opts = {
        'format': FORMATS.get(quality, FORMATS['best']),
        'outtmpl': os.path.join(DOWNLOADS, '%(title).110s [' + quality + '].%(ext)s'),
        'noplaylist': True,
        'playlist_items': '1',
        'windowsfilenames': True,
        'quiet': True,
        'no_warnings': True,
        'nocheckcertificate': True,
        'concurrent_fragment_downloads': 8,
        'http_chunk_size': 10485760,
        'retries': 20,
        'fragment_retries': 20,
        'file_access_retries': 5,
        'extractor_retries': 5,
        'socket_timeout': 60,
        'source_address': '0.0.0.0',
        'continuedl': True,
        'progress_hooks': [progress_hook],
        'postprocessor_hooks': [pp_hook],
        'http_headers': {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
        }
    }
    
    if FFMPEG_DIR: opts['ffmpeg_location'] = FFMPEG_DIR
    if os.path.exists(COOKIES): opts['cookiefile'] = COOKIES
    if quality == 'audio':
        opts['postprocessors'] = [{'key': 'FFmpegExtractAudio', 'preferredcodec': 'mp3', 'preferredquality': '320'}]
    else:
        opts['merge_output_format'] = 'mp4'

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
        fp = ''
        try:
            fp = (info.get('requested_downloads') or [{}])[0].get('filepath', '') or ''
        except Exception:
            pass
        state['filepath'] = fp
        state['queue'][idx]['status'] = 'done'
        state['queue'][idx]['done'] = True
        state['queue'][idx]['percent'] = 100
        state['percent'] = 100
        state['done'] = True
    except Exception as e:
        if cancel_flag.is_set():
            state['queue'][idx]['status'] = 'cancelled'
            state['queue'][idx]['error'] = 'Cancelled'
        else:
            msg = ANSI.sub('', str(e)).replace('ERROR:', '').strip()
            low = msg.lower()
            
            if 'postprocessing' in low or 'ffmpeg' in low or 'conversion' in low:
                state['queue'][idx]['status'] = 'done'
                state['queue'][idx]['done'] = True
                state['queue'][idx]['percent'] = 100
                state['percent'] = 100
                state['done'] = True
                state['status'] = 'Downloaded (with minor ffmpeg warning)'
                return
                
            hint = ''
            if any(k in low for k in ('login', 'sign in', 'cookies', 'rate-limit', 'private')):
                hint = ' (Login needed: needs cookies.txt)'
            elif 'no video formats' in low or 'javascript' in low:
                hint = ' (Install Node.js LTS)'
            print('Download error:', msg)
            state['queue'][idx]['status'] = 'error'
            state['queue'][idx]['error'] = msg[:120] + hint
            state['error'] = True
            state['status'] = 'Failed: ' + msg[:140] + hint


def download_worker(urls, quality):
    try:
        for idx, url in enumerate(urls):
            if cancel_flag.is_set(): break
            _reset_current_item()
            state['current_index'] = idx + 1
            state['queue'][idx]['status'] = 'starting'
            state['queue'][idx]['percent'] = 0
            state['stage'] = 'fetching'
            state['status'] = f'[{idx+1}/{len(urls)}] Starting...'
            
            if is_gdrive(url):
                download_gdrive(url, idx)
            elif is_social(url):
                download_social(url, idx)
            else:
                download_ytdlp(url, quality, idx)
                
            if cancel_flag.is_set(): break
            time.sleep(0.4)
    except Exception as e:
        print('worker crash:', e)
    finally:
        ok = sum(1 for q in state['queue'] if q.get('done'))
        fail = sum(1 for q in state['queue'] if q.get('error'))
        state['running'] = False
        if ok > 0: state['percent'] = 100.0
        if cancel_flag.is_set():
            state['stage'] = 'idle'
            state['status'] = f'Cancelled ({ok} done, {fail} failed)'
        else:
            state['stage'] = 'done'
            state['status'] = f'All done: {ok} succeeded, {fail} failed'


@app.route('/')
def home():
    return render_template('index.html')


@app.route('/start', methods=['POST'])
def start():
    data = request.json or {}
    urls = data.get('urls') or []
    if not urls and data.get('url'):
        urls = [data['url']]
    urls = [u.strip() for u in urls if u and u.strip().lower().startswith(('http://', 'https://'))]
    quality = data.get('quality') or 'best'
    if quality not in FORMATS: quality = 'best'
    if not urls:
        return jsonify({'error': 'Please paste at least one valid link'}), 400
    with state_lock:
        if state.get('running'):
            return jsonify({'error': 'A download is already running'}), 409
        cancel_flag.clear()
        state.clear()
        state.update(new_state())
        state['queue'] = [{'url': u, 'status': 'pending', 'percent': 0,
                           'title': '', 'error': '', 'done': False} for u in urls]
        state.update(running=True, stage='fetching', quality=quality,
                     total_items=len(urls), current_index=0,
                     status=f'Starting {len(urls)} download(s)...')
    threading.Thread(target=download_worker, args=(urls, quality), daemon=True).start()
    return jsonify({'ok': True, 'count': len(urls)})


@app.route('/status')
def status():
    return jsonify(state)


@app.route('/cancel', methods=['POST'])
def cancel():
    cancel_flag.set()
    return jsonify({'ok': True})


@app.route('/open', methods=['POST'])
def open_folder():
    fp = state.get('filepath') or ''
    try:
        if fp and os.path.exists(fp):
            subprocess.Popen(['explorer', '/select,', os.path.normpath(fp)])
        else:
            os.startfile(DOWNLOADS)
    except Exception as e:
        print('open error:', e)
    return jsonify({'ok': True})


def run_flask():
    app.run(host='127.0.0.1', port=5000, use_reloader=False, threaded=True)


if __name__ == '__main__':
    threading.Thread(target=run_flask, daemon=True).start()
    time.sleep(1)
    webview.create_window('Video Recorder Pro', 'http://127.0.0.1:5000',
                          width=920, height=940, min_size=(760, 760),
                          background_color='#07070d')
    webview.start()
