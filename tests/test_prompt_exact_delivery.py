from types import SimpleNamespace
import subprocess
import pytest
from moss import session_manager as sm

@pytest.mark.parametrize('size', [511,512,513,2047,2048,2049,50000])
def test_exact_prompt(monkeypatch, size):
    payload = '  中文🙂\n\t  code\n\n' + 'x' * size + '  \n'
    calls=[]
    def run(args, **kw):
        calls.append((args,kw))
        return SimpleNamespace(stdout='',returncode=0)
    monkeypatch.setattr(sm.subprocess,'run',run)
    monkeypatch.setattr(sm.time,'sleep',lambda _:None)
    assert sm.send_tmux_prompt('isolated',payload)['success']
    assert calls[0][1]['input'] == payload.encode('utf-8')
    paste=next(a for a,k in calls if a[1]=='paste-buffer')
    assert '-p' in paste and '-r' in paste
    assert sum(a[-1]=='Enter' for a,k in calls)==1

@pytest.mark.parametrize('stage',['paste-buffer','send-keys'])
def test_no_replay_after_uncertain_delivery(monkeypatch,stage):
    calls=[]
    def run(args,**kw):
        calls.append(args)
        if args[1]==stage and (stage!='send-keys' or args[-1]=='Enter'):
            raise subprocess.TimeoutExpired(args,1)
        return SimpleNamespace(stdout='',returncode=0)
    monkeypatch.setattr(sm.subprocess,'run',run)
    monkeypatch.setattr(sm.time,'sleep',lambda _:None)
    result=sm.send_tmux_prompt('isolated','hello\nworld')
    assert not result['success'] and result['deliveryUncertain']
    assert sum(a[1]=='paste-buffer' for a in calls)==1
    assert not any('-l' in a for a in calls)
