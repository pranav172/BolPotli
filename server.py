"""BolPotli day 1. Local-only microphone → Saaras → linked phrases."""
from getpass import getpass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json, math, os, secrets, threading, urllib.error, urllib.request
from pathlib import Path

HOST='127.0.0.1:8765'
KEY=''
ROOT=Path(__file__).resolve().parent
MAX=6*1024*1024
TYPES={'audio/webm':'webm','audio/mp4':'m4a','audio/x-m4a':'m4a','audio/mpeg':'mp3',
       'audio/wav':'wav','audio/x-wav':'wav','audio/ogg':'ogg','audio/aac':'aac'}
BUSY=threading.Lock()

def time_ok(n):
    return type(n) in (float,int) and math.isfinite(n) and 0<=n<=30.5

def phrases(words):
    # A seek is approximate. Never manufacture offsets for untimed words.
    rows=[]
    current=None
    previous=0
    for word in words or []:
        if not isinstance(word,dict): continue
        start,end=word.get('start'),word.get('end')
        t=word.get('text')
        if not isinstance(t,str) or not t.strip(): continue
        if not time_ok(start) or not time_ok(end) or end<=start or start<previous:
            current=None
            continue
        if (current is None or start-current['end']>.64 or end-current['start']>5.5):
            current=dict(start=start,end=end,text=t)
            rows.append(current)
        else:
            current.update(end=end,text=current['text']+' '+t)
        previous=start
        if t.endswith(('।','.','?','!')): current=None
    return rows

def multipart(content,kind):
    boundary=secrets.token_hex(24)
    parts=[]
    for k,v in [('model','saaras:v4'),('mode','transcribe'),('timestamp_granularity','word')]:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="clip.{TYPES[kind]}"\r\nContent-Type: {kind}\r\n\r\n'.encode())
    parts.extend([content,f'\r\n--{boundary}--\r\n'.encode()])
    return b''.join(parts),'multipart/form-data; boundary='+boundary

def transcribe(data,kind):
    body,ct=multipart(data,kind)
    req=urllib.request.Request('https://api.sarvam.ai/speech-to-text',data=body,
        headers={'Content-Type':ct,'api-subscription-key':KEY})
    with urllib.request.urlopen(req,timeout=35) as r:
        j=json.load(r)
    return dict(transcript=j.get('transcript') or '',language=j.get('language_code'),
                rows=phrases(j.get('words')))

class App(BaseHTTPRequestHandler):
    def log_message(self,*_): pass
    def send(self,status,data):
        raw=isinstance(data,bytes)
        body=data if raw else json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type','text/html; charset=utf-8' if raw else 'application/json')
        self.send_header('Content-Length',str(len(body)))
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Frame-Options','DENY')
        self.send_header('Referrer-Policy','no-referrer')
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        if self.headers.get('Host')!=HOST: return self.send(403,{})
        if self.path=='/': return self.send(200,(ROOT/'index.html').read_bytes())
        if self.path=='/mode': return self.send(200,{'configured':bool(KEY)})
        self.send(404,{})
    def do_POST(self):
        if (self.path!='/transcribe' or self.headers.get('Host')!=HOST or
            self.headers.get('Origin')!='http://'+HOST or self.headers.get('X-BolPotli')!='1'):
            return self.send(403,{'error':'Open the local page again.'})
        if not KEY: return self.send(503,{'error':'Restart the local server with a key.'})
        try: n=int(self.headers.get('Content-Length','0'))
        except ValueError: n=0
        kind=self.headers.get_content_type()
        if kind not in TYPES or not 0<n<=MAX: return self.send(400,{'error':'Use a short audio file under 6 MiB.'})
        if not BUSY.acquire(False): return self.send(429,{'error':'One clip is processing. Please wait.'})
        try:
            data=self.rfile.read(n)
            if len(data)!=n: return self.send(400,{'error':'Upload interrupted.'})
            result=transcribe(data,kind)
        except urllib.error.HTTPError as e:
            message={400:'Check clip format and duration.',401:'Check the server key.',403:'Check account access.',
                402:'Check remaining credits.',422:'Check clip format and duration.',429:'Rate limited. Wait before retrying.'}.get(e.code,'Service unavailable.')
            return self.send(502,{'error':f'Sarvam HTTP {e.code}. '+message})
        except Exception:
            return self.send(502,{'error':'Transcription unavailable. Keep your original and try later.'})
        finally: BUSY.release()
        self.send(200,result)

if __name__=='__main__':
    KEY=os.environ.get('SARVAM_API_KEY','').strip() or getpass('Sarvam key (hidden, Enter for offline mode): ').strip()
    with ThreadingHTTPServer(('127.0.0.1',8765),App) as srv:
        print('Open http://'+HOST+'   |   '+('Key configured' if KEY else 'Offline')+'   |   Ctrl+C to stop')
        srv.serve_forever()
