"""SSE reads must enforce the same exact profile ownership as pending GET."""
import queue
from urllib.parse import urlparse


def test_secret_stream_never_projects_another_profile_home(monkeypatch):
    from api import routes, secret_prompt, streaming
    sid = 'sse-home-guard-fixture'
    secret_prompt.register_pending(sid, {
        'session_id': sid, 'stream_id': 'fixture-run',
        'profile_home': '/isolated/owner-a', 'env_var': 'SYNTHETIC_ONLY',
    })
    q = queue.Queue()
    q.put(None)
    monkeypatch.setattr(routes, 'queue', type('Queues', (), {'Queue': staticmethod(lambda **kw: q), 'Empty': queue.Empty}))
    monkeypatch.setattr(routes, '_request_profile_home', lambda: '/isolated/owner-b')
    monkeypatch.setattr(routes, 'end_sse_headers', lambda *a: None)
    monkeypatch.setattr(routes, '_sse_set_write_deadline', lambda *a: None)
    frames = []
    monkeypatch.setattr(streaming, '_sse', lambda handler, event, payload: frames.append((event, payload)))
    class Handler:
        def send_response(self, *a): pass
        def send_header(self, *a): pass
    try:
        routes._handle_secret_sse_stream(Handler(), urlparse('/api/secret/stream?session_id=' + sid))
        assert frames == [('initial', {'pending': None})]
    finally:
        secret_prompt.clear_pending(sid)
