"""Outbound MEDIA registration uses the emitting session, never global cwd."""
import hashlib
from types import SimpleNamespace


def test_relative_media_is_frozen_for_selected_session_workspace(tmp_path, monkeypatch):
    from api import media_snapshots
    from api import outbound_attachments

    monkeypatch.setenv('HERMES_WEBUI_MEDIA_SNAPSHOT_DIR', str(tmp_path / 'store'))
    ws = tmp_path / 'project_manager' / 'work'
    (ws / 'artifacts').mkdir(parents=True)
    data = b'nonsecret generated attachment\n'
    (ws / 'artifacts' / 'report.txt').write_bytes(data)
    monkeypatch.chdir(tmp_path)
    session = SimpleNamespace(session_id='attachment-test', profile='default', workspace=str(ws), messages=[
        {'role': 'assistant', 'content': 'Here it is.\nMEDIA:artifacts/report.txt'}])
    outbound_attachments.annotate_outbound_attachments(session)
    item = session.messages[0]['_outbound_attachments'][0]
    assert item['name'] == 'report.txt'
    assert item['mime'] == 'text/plain'
    assert item['size'] == len(data)
    assert item['digest'] == hashlib.sha256(data).hexdigest()
    assert media_snapshots.snapshot_path_for_digest(item['digest']).read_bytes() == data
    # Re-settlement cannot silently replace the historical attachment.
    (ws / 'artifacts' / 'report.txt').write_bytes(b'changed')
    outbound_attachments.annotate_outbound_attachments(session)
    assert session.messages[0]['_outbound_attachments'] == [item]


def test_imported_metadata_cannot_forge_another_session_export(tmp_path, monkeypatch):
    import copy
    from api import outbound_attachments as out
    monkeypatch.setenv('HERMES_WEBUI_MEDIA_SNAPSHOT_DIR', str(tmp_path / 'store'))
    ws=tmp_path/'work'
    (ws/'artifacts').mkdir(parents=True)
    (ws/'artifacts'/'a.txt').write_text('synthetic private export')
    owner=SimpleNamespace(session_id='owner',profile='default',workspace=str(ws),messages=[
        {'role':'assistant','content':'MEDIA:artifacts/a.txt'}])
    out.annotate_outbound_attachments(owner)
    item=owner.messages[0]['_outbound_attachments'][0]
    # Native recapture/dedup must not erase existing server-owned export grants.
    from api.media_snapshots import capture_snapshot
    capture_snapshot(ws/'artifacts'/'a.txt')
    forged=copy.deepcopy(item)
    forged.update(session_id='other',profile='developer')
    other=SimpleNamespace(session_id='other',profile='developer',messages=[
        {'role':'assistant','content':'MEDIA:artifacts/a.txt','_outbound_attachments':[forged]}])
    assert out.find_attachment(other,item['id']) is None
    assert out.find_attachment(owner,item['id']) == item
    # Even a matching binding redirected through a synthetic symlink is refused.
    binding=tmp_path/'store'/(item['digest']+'.src.json')
    redirected=tmp_path/'synthetic-binding.json'
    redirected.write_bytes(binding.read_bytes())
    binding.unlink()
    binding.symlink_to(redirected)
    assert out.find_attachment(owner,item['id']) is None


def test_export_scope_and_session_binding(tmp_path, monkeypatch):
    from api import outbound_attachments as out
    monkeypatch.setenv('HERMES_WEBUI_MEDIA_SNAPSHOT_DIR', str(tmp_path / 'store'))
    ws = tmp_path / 'work'
    root = ws / 'artifacts'
    root.mkdir(parents=True)
    (root / 'safe.txt').write_text('safe')
    (tmp_path / 'outside.txt').write_text('synthetic outside')
    (root / 'escape.txt').symlink_to(tmp_path / 'outside.txt')
    (root / '.env').write_text('synthetic protected')
    (root / 'keys').symlink_to(tmp_path, target_is_directory=True)
    refs = ['artifacts/safe.txt', 'artifacts/../artifacts/safe.txt',
            'artifacts/escape.txt', 'artifacts/.env', 'artifacts/keys/outside.txt',
            str(tmp_path / 'outside.txt'), 'artifacts', 'artifacts/missing.txt']
    s = SimpleNamespace(session_id='a', profile='default', workspace=str(ws), messages=[
        {'role': 'assistant', 'content': '\n'.join('MEDIA:'+r for r in refs)},
        {'role': 'user', 'content': 'MEDIA:artifacts/safe.txt'}])
    out.annotate_outbound_attachments(s)
    items = s.messages[0]['_outbound_attachments']
    assert [i['ref'] for i in items] == ['artifacts/safe.txt']
    assert '_outbound_attachments' not in s.messages[1]
    item = items[0]
    assert out.find_attachment(s, item['id']) == item
    s.session_id = 'b'
    assert out.find_attachment(s, item['id']) is None
    s.session_id, s.profile = 'a', 'developer'
    assert out.find_attachment(s, item['id']) is None


def test_outbound_card_has_safe_download_metadata():
    import json
    from pathlib import Path
    import subprocess
    source = (Path(__file__).parents[1] / 'static/ui.js').read_text()
    start = source.find('function _outboundAttachmentCard(')
    assert start >= 0, 'Missing native outbound card renderer'
    end = source.index('\nfunction ', start + 1)
    helper = source[start:end]
    script = "const esc=s=>String(s).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('\\\"','&quot;');\n" + helper
    script += '\nconsole.log(_outboundAttachmentCard('+json.dumps({'id':'a'*32,'name':'report.txt','mime':'text/plain','size':31})+',"test"));'
    html = subprocess.check_output(['node', '-e', script], text=True)
    assert 'report.txt' in html and 'text/plain' in html and '31 bytes' in html
    assert 'api/attachment?' in html and 'download=' in html
    # Exercise the actual locale helper and the real English entry as well;
    # rendering without t() alone misses interpolation-contract regressions.
    import re
    locale_source = (Path(__file__).parents[1] / 'static/i18n.js').read_text()
    value = re.search(r"outbound_attachment_bytes: '([^']+)'", locale_source).group(1)
    t_start = locale_source.index('function t(key, ...args)')
    t_end = locale_source.index('/**', t_start)
    translated = ('const _locale={};const LOCALES={en:{outbound_attachment_bytes:'+json.dumps(value)+',media_download:"Download"}};\n'
                  + locale_source[t_start:t_end] + script)
    html = subprocess.check_output(['node', '-e', translated], text=True)
    assert '31 bytes' in html and '{bytes}' not in html


def test_root_fragment_attachment_replacement_in_real_chromium(tmp_path):
    import os
    import shutil
    import subprocess
    from pathlib import Path
    import pytest
    chrome = os.getenv('HERMES_WEBUI_TEST_CHROME') or shutil.which('chromium') or shutil.which('google-chrome')
    if not chrome:
        pytest.skip('Set HERMES_WEBUI_TEST_CHROME for the native DOM regression')
    source = (Path(__file__).parents[1] / 'static/ui.js').read_text()
    start = source.index('function _outboundAttachmentCard(')
    end = source.index('function _renderAttachmentHtml(', start)
    script = "const esc=s=>String(s).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('\\\"','&quot;');\n"+source[start:end]
    script += """
    try {
      const item={id:'a'.repeat(32),ref:'artifacts/report.html',name:'report.html',mime:'application/octet-stream',size:31};
      const result=_stampOutboundAttachments('<div data-path="artifacts/report.html">pending</div><a href="api/media?path=artifacts%2Fescape.txt">bad</a>',[item],'test',['artifacts/escape.txt']);
      const t=document.createElement('template');t.innerHTML=result;
      if(t.content.querySelectorAll('.msg-outbound-attachment').length!==1 ||
         t.content.querySelectorAll('.msg-outbound-unavailable').length!==1 ||
         t.content.querySelector('iframe,img,script,[data-path]')) throw Error('unsafe or missing replacement');
      document.querySelector('#result').textContent='PASS';
    } catch(e) {document.querySelector('#result').textContent='FAIL '+e.message;}
    """
    import time
    import json
    import urllib.request
    from websockets.sync.client import connect
    profile = tmp_path/'browser'
    proc = subprocess.Popen([chrome,'--headless=new','--no-first-run','--no-default-browser-check',
        '--disable-background-networking','--remote-debugging-port=0',
        '--user-data-dir='+str(profile),'about:blank'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        port_file = profile/'DevToolsActivePort'
        for _ in range(100):
            if port_file.exists(): break
            if proc.poll() is not None: break
            time.sleep(.1)
        assert port_file.exists(), 'Test Chromium did not start'
        port = port_file.read_text().splitlines()[0]
        pages = json.load(urllib.request.urlopen('http://127.0.0.1:'+port+'/json/list', timeout=5))
        page = next(p for p in pages if p.get('type')=='page')
        with connect(page['webSocketDebuggerUrl'], open_timeout=5) as ws:
            ws.send(json.dumps({'id':1,'method':'Runtime.evaluate','params':{
                'expression':'document.head.innerHTML=\'<base href="http://localhost/">\';document.body.innerHTML=\'<pre id="result"></pre>\';'+script+';document.querySelector("#result").textContent',
                'returnByValue':True}}))
            while True:
                result = json.loads(ws.recv(timeout=10))
                if result.get('id')==1: break
            assert result.get('result',{}).get('result',{}).get('value')=='PASS', result
    finally:
        proc.terminate()
        try: proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)



def test_download_route_and_agent_guidance_are_wired():
    from api import streaming, routes
    prompt = streaming._webui_ephemeral_system_prompt(None, config_data={})
    assert 'MEDIA:artifacts/' in prompt
    assert callable(getattr(routes, '_handle_outbound_attachment', None))


def test_rejected_export_cannot_fall_back_to_native_snapshot_capture(tmp_path, monkeypatch):
    from api.media_snapshots import annotate_media_snapshots
    monkeypatch.setenv('HERMES_WEBUI_MEDIA_SNAPSHOT_DIR', str(tmp_path / 'store'))
    path = tmp_path / 'synthetic.txt'
    path.write_text('synthetic denied content')
    msg = {'role': 'assistant', 'content': 'MEDIA:'+str(path),
           '_outbound_attachment_rejections': [str(path)]}
    assert annotate_media_snapshots([msg], allowed_predicate=lambda p: True) == 0
    assert '_media_snapshots' not in msg


def test_existing_history_is_not_recaptured_in_a_different_workspace(tmp_path, monkeypatch):
    from api.outbound_attachments import annotate_outbound_attachments
    monkeypatch.setenv('HERMES_WEBUI_MEDIA_SNAPSHOT_DIR', str(tmp_path / 'store'))
    ws = tmp_path / 'other-workspace'
    (ws / 'artifacts').mkdir(parents=True)
    (ws / 'artifacts' / 'same.txt').write_text('different workspace synthetic bytes')
    old = {'role': 'assistant', 'content': 'MEDIA:artifacts/same.txt', 'id': 1}
    s = SimpleNamespace(session_id='a', profile='default', workspace=str(ws), messages=[dict(old)])
    annotate_outbound_attachments(s, previous_messages=[old])
    assert '_outbound_attachments' not in s.messages[0]


def test_registration_survives_sidecar_state_db_display_merge():
    from api.models import _merge_session_display_metadata
    target = {'role': 'assistant', 'content': 'MEDIA:artifacts/a.txt'}
    source = dict(target, _outbound_attachments=[{'id':'synthetic-registration'}],
                  _outbound_attachment_rejections=['artifacts/.env'])
    _merge_session_display_metadata(target, source)
    assert target['_outbound_attachments'] == source['_outbound_attachments']
    assert target['_outbound_attachment_rejections'] == source['_outbound_attachment_rejections']


def test_authenticated_downloads_fail_closed_and_preserve_bytes(tmp_path, monkeypatch):
    import io
    from urllib.parse import urlencode, urlparse
    from api import routes, auth
    from api import outbound_attachments as out
    monkeypatch.setenv('HERMES_WEBUI_MEDIA_SNAPSHOT_DIR', str(tmp_path / 'store'))
    ws = tmp_path / 'work'
    (ws / 'artifacts').mkdir(parents=True)
    (ws / 'artifacts' / 'report.txt').write_bytes(b'original synthetic text\n')
    (ws / 'artifacts' / 'active.svg').write_text('<svg onload="alert(1)"/>')
    s = SimpleNamespace(session_id='test-download', profile='default', workspace=str(ws), messages=[
        {'role': 'assistant', 'content': 'MEDIA:artifacts/report.txt\nMEDIA:artifacts/active.svg'}])
    out.annotate_outbound_attachments(s)
    text, svg = s.messages[0]['_outbound_attachments']
    monkeypatch.setattr(routes, 'get_session', lambda sid: s if sid == s.session_id else SimpleNamespace(
        session_id=sid, profile='default', messages=[]))
    monkeypatch.setattr(routes, '_refuse_cross_profile_before_load', lambda *a, **k: False)
    monkeypatch.setattr(routes, '_session_visible_to_active_profile', lambda *a: True)
    monkeypatch.setattr(auth, 'is_auth_enabled', lambda: True)
    monkeypatch.setattr(auth, 'parse_cookie', lambda h: h.headers.get('Cookie'))
    monkeypatch.setattr(auth, 'verify_session', lambda c: c == 'synthetic-valid')

    class Handler:
        command = 'GET'
        def __init__(self, authenticated=True):
            self.headers = {'Cookie': 'synthetic-valid'} if authenticated else {}
            self.wfile, self.sent = io.BytesIO(), {}
        def send_response(self, status): self.status = status
        def send_header(self, key, value): self.sent[key] = value
        def end_headers(self): pass

    def request(item=text, sid=s.session_id, authenticated=True, **extra):
        h = Handler(authenticated)
        routes._handle_outbound_attachment(h, urlparse('/api/attachment?'+urlencode(
            dict(session_id=sid, id=item['id'], **extra))))
        return h

    h = request()
    assert h.status == 200 and h.wfile.getvalue() == b'original synthetic text\n'
    assert h.sent['Content-Type'] == 'text/plain'
    assert h.sent['Content-Disposition'].startswith('attachment;')
    assert 'report.txt' in h.sent['Content-Disposition']
    assert h.sent['X-Content-Type-Options'] == 'nosniff'
    assert h.sent['Cache-Control'] == 'private, no-store'
    assert request(authenticated=False).status == 401
    assert request(sid='other-session').status == 404
    assert request(item={'id':'../../synthetic'}).status == 404
    h = request(item=svg, inline='1')
    assert h.sent['Content-Type'] == 'application/octet-stream'
    assert h.sent['Content-Disposition'].startswith('attachment;')
    (ws / 'artifacts' / 'report.txt').unlink()
    assert request().wfile.getvalue() == b'original synthetic text\n'
    from api.media_snapshots import snapshot_path_for_digest
    snapshot_path_for_digest(text['digest']).unlink()
    assert request().status == 404
