import unittest, threading, http.client, json, pathlib, urllib.error
from unittest.mock import patch, MagicMock
import server
class Core(unittest.TestCase):
    def test_offsets(self):
        w=[dict(text=t,start=s,end=e) for t,s,e in [('एक',0,.5),('कप।',.5,.9),('unknown',None,None),('milk',1.2,1.8)]]
        self.assertEqual(server.phrases(w),[{'start':0,'end':.9,'text':'एक कप।'},{'start':1.2,'end':1.8,'text':'milk'}])
    def test_untimed(self):
        self.assertEqual(server.phrases([None,{},dict(text='word',start=None,end=2),dict(text='x',start=2,end=1)]),[])
    def test_body(self):
        b,t=server.multipart(b'content','audio/mp4')
        for word in (b'clip.m4a',b'saaras:v4',b'timestamp_granularity',b'content',t.split('=')[1].encode()):
            self.assertIn(word,b)
    def test_mock_provider(self):
        with patch('server.urllib.request.urlopen') as u:
            u.return_value.__enter__.return_value.read.return_value=b'{"transcript":"a","words":[{"text":"a","start":0,"end":0.2}]}'
            self.assertEqual(server.transcribe(b'x','audio/wav')['rows'][0]['start'],0)
            self.assertEqual(u.call_args.args[0].full_url,'https://api.sarvam.ai/speech-to-text')
    def test_html(self):
        s=pathlib.Path('index.html').read_text()
        for v in ('role="status"','aria-live="polite"','audio controls','label for="text"','<button','type="checkbox"'):
            self.assertIn(v,s)
        self.assertNotIn('innerHTML',s)
class Local(unittest.TestCase):
    def setUp(self):
        import tempfile
        from bolpotli.db import Database
        from bolpotli.storage import LocalBlobStore
        from bolpotli.service import BolPotliService
        from bolpotli.sarvam import SarvamClient
        self._tmp=tempfile.TemporaryDirectory()
        base=pathlib.Path(self._tmp.name)
        self._db=Database(base/'day1.db')
        server.reset_service_for_tests(BolPotliService(self._db,LocalBlobStore(base/'blobs'),SarvamClient('')))
        server.TRANSCRIBE_CACHE.clear()
        self.http=server.ThreadingHTTPServer(('127.0.0.1',0),server.App)
        threading.Thread(target=self.http.serve_forever,daemon=True).start()
        self.client=http.client.HTTPConnection(*self.http.server_address,timeout=5)
        self.h={'Host':server.HOST,'Origin':'http://'+server.HOST,'Content-Type':'audio/webm','X-BolPotli':'1'}
    def tearDown(self):
        self.client.close();self.http.shutdown();self.http.server_close()
        server.reset_service_for_tests(None)
        self._db.close()
        self._tmp.cleanup()
    def send(self,headers):
        self.client.request('POST','/transcribe',body=b'clip',headers=headers)
        r=self.client.getresponse()
        return r.status,json.loads(r.read())
    def test_guards(self):
        self.assertEqual(self.send(self.h)[0],503)
        with patch.object(server,'KEY','unit-test'):
            self.assertEqual(self.send(dict(self.h,Origin='https://example.org'))[0],403)
            self.assertEqual(self.send({**self.h,'Content-Type':'text/html'})[0],400)
    def test_response(self):
        with patch.object(server,'KEY','unit-test'), patch.object(server,'transcribe',return_value={'transcript':'ok'}):
            self.assertEqual(self.send(self.h),(200,{'transcript':'ok'}))
    def test_rate(self):
        with patch.object(server,'KEY','unit-test'),patch.object(server,'transcribe',side_effect=urllib.error.HTTPError('url',429,'',{},None)):
            code,body=self.send(self.h)
            self.assertEqual(code,502)
            self.assertIn('429',body['error'])
