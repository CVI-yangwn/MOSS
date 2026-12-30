"""Antigravity native pane identity, transcripts and owner isolation."""
import asyncio
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest
from starlette.requests import Request

from moss.agent_bridge import default_registry
from moss.agent_bridge import agy
from moss.agent_bridge.base import AgentSessionCreate
from moss import agent_secrets, session_manager
from moss.api import sessions as sessions_api

A='11111111-1111-4111-8111-111111111111'
B='22222222-2222-4222-8222-222222222222'
C='33333333-3333-4333-8333-333333333333'

@pytest.fixture
def panes(tmp_path, monkeypatch):
    monkeypatch.setenv('MOSS_HOME',str(tmp_path))
    live=[{'name':'demo','index':'1','windowId':'@11','paneId':'%101','pid':1001,'cwd':'/shared'},
          {'name':'demo','index':'2','windowId':'@22','paneId':'%202','pid':2002,'cwd':'/shared'}]
    monkeypatch.setattr(agy,'_live_panes',lambda:list(live))
    monkeypatch.setattr(agy,'process_start',lambda pid:'start-'+str(pid))
    monkeypatch.setattr(agy,'_process_env',lambda pid:{'CC_OWNER_USER_ID':'user:alice','CC_OWNER_USERNAME':'alice'})
    def write(pane,sid,**fields):
        state={'conversation_id':sid,'paneId':pane['paneId'],'pid':pane['pid'],
               'process_start':'start-'+str(pane['pid']),'cwd':pane['cwd'],'ownerUserId':'user:alice',**fields}
        folder=agy.state_root()/'panes';folder.mkdir(parents=True,exist_ok=True)
        (folder/(pane['paneId'][1:]+'.json')).write_text(json.dumps(state))
        if sid:
            folder=agy.state_root()/'sessions';folder.mkdir(exist_ok=True)
            (folder/(sid+'.json')).write_text(json.dumps(state))
        return state
    write(live[0],A);write(live[1],B)
    # The native process independently identifies its selected conversation.
    monkeypatch.setattr(agy, '_fd_state', lambda pane: {
        k: v for k, v in agy._read_json(agy.state_root() / 'panes' / (pane['paneId'][1:] + '.json')).items()
        if k in ('conversation_id', 'transcript_path') and v
    })
    return live,write

def test_registry_exposes_native_agy_capabilities():
    adapter=default_registry.get('agy')
    assert isinstance(adapter,agy.AgyHarness)
    assert adapter.capabilities.chat and adapter.capabilities.history and adapter.capabilities.resume
    assert not adapter.capabilities.fork and not adapter.capabilities.stream


def test_live_panes_keeps_terminal_during_native_handoff(monkeypatch):
    monkeypatch.setattr(agy, '_process_tree_pids', lambda pid: [101, 202])
    monkeypatch.setattr(agy, '_is_agent_process', lambda pid, kind: True)
    monkeypatch.setattr(agy.subprocess, 'run', lambda *args, **kwargs: type('R', (), {
        'returncode': 0, 'stdout': 'demo\t1\t@11\t%101\t100\t/work\n',
    })())
    class FakePath:
        def __init__(self, value): self.value = str(value)
        def iterdir(self): return []
        def read_text(self): return ' (0) 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22'
    monkeypatch.setattr(agy, 'Path', FakePath)
    panes = agy._live_panes()
    assert panes and panes[0]['paneId'] == '%101'

def test_same_directory_windows_keep_distinct_conversation_ids(panes):
    sessions={s.session_id:s for s in agy.AgyHarness().discover_sessions()}
    assert sessions[A].raw['tmuxPaneId']=='%101'
    assert sessions[B].raw['tmuxPaneId']=='%202'
    assert sessions[A].owner_user_id=='user:alice'

def test_clear_and_first_turn_follow_original_stable_pane(panes):
    live,write=panes
    write(live[0],'')
    sessions={s.session_id:s for s in agy.AgyHarness().discover_sessions()}
    assert not sessions[A].alive
    assert sessions['tmux:agy:%101'].raw['pendingThread']
    assert sessions[B].alive
    live[0].update({'name':'renamed','index':'9'})
    write(live[0],C)
    sessions={s.session_id:s for s in agy.AgyHarness().discover_sessions()}
    assert sessions[C].tmux_session=='renamed:9'
    assert sessions[C].raw['tmuxPaneId']=='%101'
    assert sessions[B].raw['tmuxPaneId']=='%202'
    assert not sessions[A].alive

def test_reused_pid_does_not_reuse_old_pane_metadata(panes,monkeypatch):
    monkeypatch.setattr(agy,'process_start',lambda pid:'new-incarnation')
    monkeypatch.setattr(agy,'_fd_state',lambda pane:{})
    sessions={s.session_id:s for s in agy.AgyHarness().discover_sessions()}
    assert not sessions[A].alive and not sessions[B].alive
    assert sessions['tmux:agy:%101'].alive

def test_send_and_interrupt_use_pane_id_after_reindex(panes,monkeypatch):
    live,write=panes
    live[0]['index']='8'
    sends=[];keys=[]
    monkeypatch.setattr(session_manager,'send_tmux_prompt',lambda pane,text:sends.append((pane,text)) or {'success':True})
    monkeypatch.setattr(agy.subprocess,'run',lambda args,**kw:keys.append(args) or subprocess.CompletedProcess(args,0))
    adapter=agy.AgyHarness()
    assert adapter.send_message(A,'hello').success
    assert adapter.interrupt(A).success
    assert sends==[('%101','hello')]
    assert keys==[['tmux','send-keys','-t','%101','C-c']]
    write(live[0],C)
    assert not adapter.send_message(A,'stale').success
    assert not adapter.interrupt(A).success
    assert sends==[('%101','hello')]

def test_pending_thread_sends_only_to_its_live_pane(panes,monkeypatch):
    live,write=panes;write(live[0],'')
    sends=[]
    monkeypatch.setattr(session_manager,'send_tmux_prompt',lambda pane,text:sends.append(pane) or {'success':True})
    assert agy.AgyHarness().send_message('tmux:agy:%101','first').success
    live.pop(0)
    assert not agy.AgyHarness().send_message('tmux:agy:%101','stale').success
    assert sends==['%101']

def test_transcript_text_tools_and_paging_are_preserved(panes,tmp_path):
    live,write=panes
    rows=[{'type':'user','uuid':'u1','message':{'role':'user','content':'question'}},
          {'type':'assistant','uuid':'a1','message':{'role':'assistant','content':[{'type':'text','text':'answer'}, {'type':'tool_use','id':'t1','name':'Read','input':{'file_path':'/shared/a.py'}}]}},
          {'type':'user','uuid':'r1','message':{'role':'user','content':[{'type':'tool_result','tool_use_id':'t1','content':'contents'}]}},
          {'type':'assistant','uuid':'a2','message':{'role':'assistant','content':'done'}}]
    path=tmp_path/'transcript.jsonl'
    path.write_text('\n'.join(json.dumps(row) for row in rows)+'\n{"incomplete":')
    write(live[0],A,transcript_path=str(path))
    adapter=agy.AgyHarness()
    history=adapter.get_history(A,limit=0)
    assert [m['role'] for m in history.messages]==['user','assistant','tool_result','assistant']
    assert history.messages[1]['parts'][0]['text']=='answer'
    assert history.messages[2]['toolUseId']=='t1'
    page=adapter.get_history(A,limit=2,offset=1)
    assert [m['uuid'] for m in page.messages]==['a1','r1:t1']
    assert page.has_more

def test_foreign_transcript_identity_is_rejected(tmp_path):
    path=tmp_path/'transcript.jsonl'
    path.write_text(json.dumps({'sessionId':B,'type':'user','message':{'role':'user','content':'foreign'}}))
    assert agy._record_messages(str(path),A)==[]

def test_approval_status_is_visible(panes):
    live,write=panes;write(live[0],A,agent_state='reviewing',tool_confirmation_pending=True)
    status=agy.AgyHarness().get_status(A)
    assert status.status=='waiting_for_input' and status.waiting['waiting']

def test_stale_terminal_input_does_not_bypass_adapter(panes,monkeypatch):
    live,write=panes;write(live[0],C)
    from moss.services import agent_sessions
    monkeypatch.setattr(agent_sessions,'get_cached_agent_session',lambda sid:{'harness':'agy','alive':True,'tmuxPaneId':'%101'})
    assert sessions_api._agent_tmux_target(A) is None
    assert sessions_api._agent_tmux_target(C)=='%101'
    request=Request({'type':'http','method':'POST','path':'/','headers':[],'query_string':b''})
    result=asyncio.run(sessions_api.terminal_input(A,request))
    assert result.status_code==409

def test_owner_homes_and_credentials_are_isolated(tmp_path,monkeypatch):
    monkeypatch.setattr(agent_secrets,'AGENT_HOMES_DIR',str(tmp_path/'homes'))
    monkeypatch.setattr(agent_secrets,'get_owner_config_mode',lambda owner:{'mode':'isolated','chosen':True,'has_saved_secrets':True,'needs_choice':False})
    monkeypatch.setattr(agent_secrets,'get_owner_config',lambda owner,harness:{'api_key':owner+'-key','model':'Gemini Test'})
    monkeypatch.setenv('GEMINI_API_KEY','manager-secret')
    alice=agent_secrets.launch_env('user:alice','agy','/shared')
    bob=agent_secrets.launch_env('user:bob','agy','/shared')
    assert alice['MOSS_AGY_HOME']!=bob['MOSS_AGY_HOME']
    assert 'HOME' not in alice and 'HOME' not in bob
    assert alice['GEMINI_API_KEY']=='user:alice-key'
    assert bob['GEMINI_API_KEY']=='user:bob-key'

def test_session_settings_do_not_edit_native_configuration(tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings=agy.session_settings()
    assert settings['statusLine']['enabled']
    assert 'moss_agy_statusline.py' in settings['statusLine']['command']
    assert not list(tmp_path.iterdir())

def test_create_rejects_unsupported_modes_and_inexact_resume():
    adapter=agy.AgyHarness()
    assert not adapter.create_session(AgentSessionCreate('/shared',headless=True)).success
    assert not adapter.create_session(AgentSessionCreate('/shared',fork_session_id=A)).success
    assert not adapter.create_session(AgentSessionCreate('/shared',resume_session_id='short-id')).success

def test_missing_cli_fails_before_creating_tmux(monkeypatch,tmp_path):
    monkeypatch.delenv('MOSS_AGY_BIN',raising=False)
    monkeypatch.setattr(session_manager.shutil,'which',lambda name:'/bin/true' if name=='tmux' else None)
    monkeypatch.setattr(session_manager,'_which_tool',lambda name:None)
    result=session_manager.create_tmux_session('agy-test',str(tmp_path),agent_type='agy')
    assert not result['success'] and 'Antigravity CLI' in result['error']

def test_statusline_records_native_identity_without_account_information(tmp_path,monkeypatch):
    script=Path(__file__).parents[1]/'scripts'/'moss_agy_statusline.py'
    spec=importlib.util.spec_from_file_location('agy_statusline',script)
    hook=importlib.util.module_from_spec(spec);spec.loader.exec_module(hook)
    monkeypatch.setenv('MOSS_HOME',str(tmp_path));monkeypatch.setenv('TMUX_PANE','%101')
    monkeypatch.setattr(hook.os,'getppid',lambda:123)
    monkeypatch.setattr(hook,'process_identity',lambda pid:(1,'start',True))
    hook.capture({'conversation_id':A,'cwd':'/shared','email':'private@example.com','model':{'id':'Gemini Test'}})
    state=json.loads((tmp_path/'agy'/'panes'/'101.json').read_text())
    assert state['conversation_id']==A and state['pid']==123
    assert 'email' not in state
    hook.capture({'conversation_id':'','cwd':'/shared'})
    assert json.loads((tmp_path/'agy'/'panes'/'101.json').read_text())['conversation_id']==''
    assert (tmp_path/'agy'/'sessions'/(A+'.json')).exists()


def test_real_native_transcript_is_visible_without_internal_metadata():
    fixture=Path(__file__).parent/'fixtures'/'agy_transcript.jsonl'
    messages=agy._record_messages(str(fixture),A)
    assert [m['role'] for m in messages]==['user','assistant']
    assert messages[0]['content']=='Reply with the local smoke marker.'
    assert messages[1]['content']=='AGY_ADAPTER_SMOKE_OK'
    assert all('<ADDITIONAL_METADATA>' not in m['content'] for m in messages)


def test_native_transcript_path_cannot_cross_conversation_ids(tmp_path):
    path=tmp_path/'brain'/B/'logs'/'transcript.jsonl'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'step_index':0,'type':'USER_INPUT','content':'other conversation'}))
    assert agy._record_messages(str(path),A)==[]


def test_native_step_updates_replace_partial_text(tmp_path):
    path=tmp_path/'transcript.jsonl'
    rows=[{'step_index':1,'type':'PLANNER_RESPONSE','status':'ACTIVE','content':'part'},
          {'step_index':1,'type':'PLANNER_RESPONSE','status':'DONE','content':'complete'}]
    path.write_text('\n'.join(json.dumps(row) for row in rows))
    assert [m['content'] for m in agy._record_messages(str(path),A)]==['complete']


def test_native_tool_updates_keep_one_stable_message(tmp_path):
    path=tmp_path/'transcript.jsonl'
    rows=[{'step_index':2,'type':'RUN_COMMAND','status':'ACTIVE','content':'running'},
          {'step_index':2,'type':'RUN_COMMAND','status':'DONE','content':'exit 0'}]
    path.write_text('\n'.join(json.dumps(row) for row in rows))
    messages=agy._record_messages(str(path),A)
    assert len(messages)==1
    assert messages[0]['parts'][0]['inputSummary']=='exit 0'


def test_statusline_normalizes_native_cli_transcript_path(tmp_path,monkeypatch):
    script=Path(__file__).parents[1]/'scripts'/'moss_agy_statusline.py'
    spec=importlib.util.spec_from_file_location('agy_statusline_paths',script)
    hook=importlib.util.module_from_spec(spec);spec.loader.exec_module(hook)
    monkeypatch.setenv('HOME',str(tmp_path/'home'))
    monkeypatch.setenv('MOSS_HOME',str(tmp_path/'state'))
    monkeypatch.setenv('TMUX_PANE','%101')
    monkeypatch.setattr(hook.os,'getppid',lambda:123)
    monkeypatch.setattr(hook,'process_identity',lambda pid:(1,'start',True))
    suffix=Path('brain')/A/'.system_generated/logs/transcript.jsonl'
    legacy=tmp_path/'home/.gemini/antigravity'/suffix
    native=tmp_path/'home/.gemini/antigravity-cli'/suffix
    hook.capture({'conversation_id':A,'transcript_path':str(legacy)})
    record=tmp_path/'state/agy/sessions'/(A+'.json')
    # This must be correct even before the asynchronous native export exists.
    assert json.loads(record.read_text())['transcript_path']==str(native)
    legacy.parent.mkdir(parents=True)
    legacy.write_text('')
    hook.capture({'conversation_id':A,'transcript_path':str(legacy)})
    assert json.loads(record.read_text())['transcript_path']==str(legacy)


def test_context_tokens_use_current_request_not_cumulative_history(panes):
    live,write=panes
    write(live[0],A,context_window={'total_input_tokens':50000,'current_usage':
          {'input_tokens':100,'cache_creation_input_tokens':50,'cache_read_input_tokens':500}})
    assert agy.AgyHarness().get_session(A).raw['statusLine']['contextTokens']==650


@pytest.mark.parametrize('dangerous',[False,True])
def test_native_launcher_scopes_home_and_uses_verified_flags(tmp_path,monkeypatch,dangerous):
    executable=tmp_path/'agy';executable.write_text('');executable.chmod(0o700)
    owner_home=tmp_path/"owner's home"
    monkeypatch.setenv('MOSS_AGY_BIN',str(executable))
    monkeypatch.setenv('MOSS_HOME',str(tmp_path/'state'))
    monkeypatch.setenv('HOME',str(tmp_path/'manager'))
    monkeypatch.setattr(session_manager.shutil,'which',lambda name:'/bin/true')
    monkeypatch.setattr(session_manager,'_tool_setup_parts',lambda:[])
    monkeypatch.setattr(session_manager.time,'sleep',lambda _:None)
    monkeypatch.setattr(session_manager,'launch_env',lambda *a:{'MOSS_AGY_HOME':str(owner_home),
                        'GEMINI_API_KEY':'owner-key','MOSS_AGY_MODEL':'gemini-test'})
    monkeypatch.setattr(session_manager.subprocess,'run',lambda args,**kw:
                        subprocess.CompletedProcess(args,0,stdout='bash' if 'display-message' in args else '',stderr=''))
    launchers=[]
    monkeypatch.setattr(session_manager,'_write_tmux_launcher',lambda name,setup,command:
                        launchers.append((setup,command)) or str(tmp_path/'launcher.sh'))
    result=session_manager.create_tmux_session('agy-test',str(tmp_path),A,dangerous,'agy',
                        'user:alice','alice',"prompt with ' quotes")
    assert result['success']
    setup,command=launchers[0]
    import shlex
    argv=shlex.split(command.split(' && ',1)[1])
    assert argv[:3]==['env','HOME='+str(owner_home),str(executable)]
    settings=json.loads(argv[argv.index('--settings')+1])
    assert settings['modelProvider']=='gemini'
    assert settings['trustedWorkspaces']==[str(tmp_path)]
    assert settings['statusLine']['enabled']
    assert argv[argv.index('--conversation')+1]==A
    assert argv[argv.index('--model')+1]=='gemini-test'
    assert argv[argv.index('-i')+1]=="prompt with ' quotes"
    assert ('--dangerously-skip-permissions' in argv)==dangerous
    assert all(not part.startswith('export HOME=') or str(tmp_path/'manager') in part for part in setup)
    assert 'unset GEMINI_API_KEY GEMINI_BASE_URL AGY_LLM_GATEWAY_API_KEY' in setup



def test_new_window_uses_private_launcher_and_exact_pane(tmp_path,monkeypatch):
    from types import SimpleNamespace
    import shlex
    executable=tmp_path/'agy';executable.write_text('');executable.chmod(0o700)
    monkeypatch.setenv('MOSS_AGY_BIN',str(executable))
    monkeypatch.setenv('MOSS_HOME',str(tmp_path/'state'))
    monkeypatch.setattr(sessions_api,'current_user',lambda request:SimpleNamespace(user_id='user:alice',username='alice'))
    monkeypatch.setattr(sessions_api,'launch_env',lambda *a:{'MOSS_AGY_HOME':str(tmp_path/'owner'),
                        'GEMINI_API_KEY':'test-owner-key','MOSS_AGY_MODEL':'gemini-test'})
    calls=[];audits=[];launchers=[]
    monkeypatch.setattr(session_manager,'_write_tmux_launcher',lambda name,setup,command:
                        launchers.append((setup,command)) or str(tmp_path/'private.sh'))
    monkeypatch.setattr(sessions_api,'audit_lifecycle',lambda *a,**kw:audits.append(kw))
    def run(args,**kw):
        calls.append(args)
        return subprocess.CompletedProcess(args,0,stdout='7\t@70\t%71' if 'new-window' in args else '',stderr='')
    monkeypatch.setattr(sessions_api.subprocess,'run',run)
    async def receive():
        return {'type':'http.request','body':json.dumps({'cwd':str(tmp_path),'command':'agy'}).encode()}
    request=Request({'type':'http','headers':[],'query_string':b''},receive)
    response=asyncio.run(sessions_api.tmux_tree_new_window('mixed',request))
    assert response.status_code==200
    payload=json.loads(response.body)
    assert payload['index']==7 and payload['tmuxPaneId']=='%71'
    send=next(args for args in calls if 'send-keys' in args and '-l' in args)
    assert send[send.index('-t')+1]=='%71'
    assert shlex.split(send[-1])==['bash',str(tmp_path/'private.sh')]
    assert 'test-owner-key' not in str(calls) and 'test-owner-key' not in str(audits)
    setup,command=launchers[0]
    assert 'export GEMINI_API_KEY=test-owner-key' in setup
    argv=shlex.split(command)
    assert argv[:3]==['env','HOME='+str(tmp_path/'owner'),str(executable)]
    settings=json.loads(argv[argv.index('--settings')+1])
    assert settings['statusLine']['enabled'] and settings['modelProvider']=='gemini'
    assert audits[0]['command']=='agy'


def test_private_launcher_has_restricted_permissions_at_creation(tmp_path,monkeypatch):
    monkeypatch.setenv('MOSS_HOME',str(tmp_path))
    chmod=[]
    monkeypatch.setattr(session_manager.os,'chmod',lambda *args:chmod.append(args))
    path=session_manager._write_tmux_launcher('test',[], 'true')
    assert path and Path(path).stat().st_mode & 0o777==0o700


def test_disabled_callback_cannot_keep_old_uuid_live(panes, monkeypatch):
    live, _ = panes
    monkeypatch.setattr(agy, '_fd_state', lambda pane: {'conversation_id': C, 'transcript_path': '/native/' + C + '.jsonl'} if pane['paneId'] == '%101' else {'conversation_id': B})
    adapter = agy.AgyHarness()
    assert not adapter.get_session(A).alive
    assert adapter.get_session(C).raw['tmuxPaneId'] == '%101'
    assert not adapter.send_message(A, 'must reject').success
    assert (agy.state_root() / 'sessions' / (C + '.json')).exists()
    live.pop(0)
    assert adapter.get_session(C) and not adapter.get_session(C).alive


def test_saved_nonempty_callback_needs_independent_live_evidence(panes, monkeypatch):
    monkeypatch.setattr(agy, '_fd_state', lambda pane: {})
    sessions = {s.session_id: s for s in agy.AgyHarness().discover_sessions()}
    assert not sessions[A].alive and not sessions[B].alive
    assert sessions['tmux:agy:%101'].alive


def test_native_presence_selects_current_uuid_among_retained_databases(monkeypatch):
    from types import SimpleNamespace
    paths = ['/home/.gemini/antigravity-cli/conversations/' + sid + '.db' for sid in (A,B)]
    paths.append('/home/.gemini/antigravity-cli/presence/' + B + '.lock')
    monkeypatch.setattr(Path, 'iterdir', lambda self: [SimpleNamespace(readlink=lambda p=p: Path(p)) for p in paths])
    state = agy._fd_state({'pid': 1001})
    assert state['conversation_id'] == B
    assert '/brain/' + B + '/' in state['transcript_path']
    paths.append('/home/.gemini/antigravity-cli/presence/' + A + '.lock')
    assert agy._fd_state({'pid':1001}) == {}


def test_agy_skills_use_authorized_native_home_and_workspace(tmp_path, monkeypatch):
    from moss.agent_bridge.base import AgentSession
    owner, project, other = tmp_path/'owner', tmp_path/'project', tmp_path/'other'
    folders=[(project/'.agents/skills/local','local'), (owner/'.gemini/antigravity-cli/skills/native','native'), (owner/'.gemini/skills/shared','shared'), (other/'.claude/skills/wrong','wrong')]
    for folder,name in folders:
        folder.mkdir(parents=True)
        (folder/'SKILL.md').write_text('---\nname: '+name+'\ndescription: fixture\n---\n')
    monkeypatch.setenv('HOME',str(other))
    monkeypatch.setattr(agy,'_process_env',lambda pid:{'HOME':str(owner)})
    session=AgentSession('agy',A,str(project),alive=True,raw={'pid':1001})
    assert {s['name'] for s in agy.discover_skills(session)} == {'local','native','shared'}


def test_http_history_fast_path_reads_agy_without_rediscovery(tmp_path, monkeypatch):
    from moss.services.agent_sessions import get_agent_history_from_meta
    file=tmp_path/'brain'/A/'.system_generated/logs/transcript.jsonl'
    file.parent.mkdir(parents=True)
    file.write_text('\n'.join(json.dumps({'step_index':i,'type':'USER_INPUT' if i % 2 == 0 else 'PLANNER_RESPONSE','content':str(i)}) for i in range(5)))
    monkeypatch.setattr(agy,'_live_panes',lambda:pytest.fail('history polling must not rediscover native panes'))
    meta={'sessionId':A,'harness':'agy','cwd':'/workspace','jsonlPath':str(file)}
    result=get_agent_history_from_meta(meta,limit=2,offset=1)
    assert result['success'] and result['sessionId']==A and result['hasMore']
    assert [m['content'] for m in result['messages']]==['2','3']
    result=get_agent_history_from_meta(meta,limit=0)
    assert len(result['messages'])==5 and not result['hasMore']
    empty=get_agent_history_from_meta({'sessionId':'tmux:agy:%101','harness':'agy','alive':True})
    assert empty['success'] and empty['messages']==[] and not empty['hasMore']


def test_real_native_planner_tool_calls_and_result_are_visible_in_chat():
    fixture=Path(__file__).parent/'fixtures/agy_tool_transcript.jsonl'
    messages=agy._record_messages(str(fixture),A)
    tool=next(m for m in messages if any(p.get('type')=='tool_use' for p in m.get('parts',[])))
    part=tool['parts'][0]
    assert part['name']=='Bash'
    assert json.loads(part['inputSummary'])['CommandLine']=='printf MOSS_APPROVAL_OK > tool-proof'
    result=next(m for m in messages if m['role']=='tool_result')
    assert result['toolUseId']==part['id'] and 'Command exited with code 0.' in result['content']


def test_parallel_native_calls_do_not_invent_result_associations(tmp_path):
    file=tmp_path/'parallel.jsonl'
    file.write_text(json.dumps({'step_index':0,'type':'PLANNER_RESPONSE','tool_calls':[{'name':'run_command','args':{}},{'name':'view_file','args':{}}]})+'\n'+json.dumps({'step_index':1,'type':'GENERIC','content':'Uncorrelated result'}))
    messages=agy._record_messages(str(file),A)
    assert len(messages[0]['parts'])==2
    assert not any(m['role']=='tool_result' for m in messages)
    assert messages[-1]['content']=='Uncorrelated result'


def test_pending_agy_slash_input_uses_fresh_identity_and_permission(panes,monkeypatch):
    from moss.services import agent_sessions
    from types import SimpleNamespace
    live,write=panes;write(live[0],'')
    monkeypatch.setattr(agent_sessions,'get_cached_agent_session',lambda sid:None)
    monkeypatch.setattr(sessions_api,'current_user',lambda request:SimpleNamespace(user_id='user:alice'))
    monkeypatch.setattr(sessions_api,'can_write_session',lambda meta,user:meta.get('ownerUserId')=='user:alice')
    calls=[]
    monkeypatch.setattr(session_manager,'_tmux_send',lambda pane,text,raw:calls.append((pane,text,raw)) or {'success':True})
    async def receive():return {'type':'http.request','body':b'{"text":"/help"}'}
    request=Request({'type':'http','headers':[],'query_string':b'harness=agy'},receive)
    response=asyncio.run(sessions_api.terminal_input('tmux:agy:%101',request))
    assert response.status_code==200 and calls==[('%101','/help',False)]
    monkeypatch.setattr(sessions_api,'can_write_session',lambda meta,user:False)
    response=asyncio.run(sessions_api.terminal_input('tmux:agy:%101',request))
    assert response.status_code==403 and len(calls)==1


def test_transcript_strips_ansi_and_keeps_thinking_and_parallel_results(tmp_path):
    file = tmp_path / 'ansi_parallel.jsonl'
    rows = [
        {'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\ncheck\n</USER_REQUEST>'},
        {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'thinking': 'inspect\x1b[33m files\x1b[0m',
         'tool_calls': [{'name': 'read_file', 'args': {'Path': '"a.py"'}},
                        {'name': 'edit_file', 'args': {'Path': '"b.py"'}}]},
        {'step_index': 2, 'type': 'GENERIC', 'content': '\x1b]0;title\x07\x1b[32mResult 1\x1b[0m\r\n'},
        {'step_index': 3, 'type': 'GENERIC', 'content': '\x1b[31mResult 2\x1b[0m'},
    ]
    file.write_text('\n'.join(json.dumps(r) for r in rows))
    messages = agy._record_messages(str(file), A)
    assert messages[1]['parts'][0] == {'type': 'thinking', 'text': 'inspect files'}
    assert [p['name'] for p in messages[1]['parts'][1:]] == ['Read', 'Edit']
    assert [m['content'] for m in messages[2:]] == ['Result 1\n', 'Result 2']
    assert all(m.get('isToolOutput') for m in messages[2:])
    assert not any('\x1b' in str(m.get('content', '')) for m in messages)


def test_session_populates_last_user_message(panes, tmp_path):
    live, write = panes
    path = tmp_path / 'transcript.jsonl'
    path.write_text(json.dumps({'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\nHello agy\n</USER_REQUEST>'}) + '\n')
    write(live[0], A, transcript_path=str(path))
    session = agy.AgyHarness().get_session(A)
    assert session and session.raw.get('lastUserMessage') == 'Hello agy'


def test_status_endpoint_uses_agy_agent_state_and_waiting(monkeypatch):
    from types import SimpleNamespace
    from moss.api import agent as agent_api
    from moss.core import state as core_state
    meta = {'sessionId': A, 'harness': 'agy', 'alive': True, 'tmuxSession': 'demo:1',
            'tmuxPaneId': '%101', 'agentState': 'working', 'waiting': {'waiting': False}}
    monkeypatch.setattr(agent_api, 'get_cached_agent_session', lambda sid, h='': dict(meta))
    monkeypatch.setattr(agent_api, 'can_read_session', lambda m, u: True)
    monkeypatch.setattr(agent_api, 'current_user', lambda req: SimpleNamespace(user_id='user:alice'))
    monkeypatch.setattr(core_state, 'global_activity', {})
    monkeypatch.setattr(session_manager, 'cached_tmux_waiting', lambda target: {'waiting': False})
    req = Request({'type': 'http', 'method': 'GET', 'path': '/', 'headers': [], 'query_string': b''})
    resp = asyncio.run(agent_api.status(A, req, harness='agy'))
    assert json.loads(resp.body)['status'] == 'busy'
    meta['waiting'] = {'waiting': True, 'kind': 'approval'}
    resp = asyncio.run(agent_api.status(A, req, harness='agy'))
    payload = json.loads(resp.body)
    assert payload['status'] == 'waiting_for_input' and payload['waiting']['waiting']


def test_compact_endpoint_supports_agy_pane(monkeypatch):
    from types import SimpleNamespace
    from moss.api import agent as agent_api
    meta = {'sessionId': A, 'harness': 'agy', 'alive': True, 'tmuxSession': 'demo:1', 'tmuxPaneId': '%101'}
    monkeypatch.setattr(agent_api, 'get_agent_session', lambda sid, h=None: dict(meta))
    monkeypatch.setattr(agent_api, 'can_write_session', lambda m, u: True)
    monkeypatch.setattr(agent_api, 'current_user', lambda req: SimpleNamespace(user_id='user:alice'))
    monkeypatch.setattr(agent_api, 'get_agent_status', lambda sid, h=None: {'status': 'idle'})
    sent = []
    monkeypatch.setattr(session_manager, 'send_tmux_prompt', lambda target, text: sent.append((target, text)) or {'success': True})
    req = Request({'type': 'http', 'method': 'POST', 'path': '/', 'headers': [], 'query_string': b''})
    resp = asyncio.run(agent_api.compact_session(A, req, harness='agy'))
    assert resp.status_code == 202 and sent == [('%101', '/compact')]


def test_mcp_server_accepts_agy_harness():
    mcp_server = pytest.importorskip('moss.mcp_server')
    assert mcp_server._normalize_harness('agy') == 'agy'
    assert mcp_server._normalize_harness('antigravity') == 'agy'
    harnesses = json.loads(mcp_server.moss_harnesses())['harnesses']
    assert any(h['id'] == 'agy' for h in harnesses)


def test_harness_modes_disables_model_switch_for_agy():
    from moss.services.harness_modes import session_capabilities
    caps = session_capabilities({'harness': 'agy', 'alive': True, 'tmuxSession': 'demo:1'})
    assert caps['remote'] is True and caps['modelSwitch'] is False


def test_ttyd_attach_script_selects_pane_and_window_before_attach():
    script = (Path(__file__).parents[1] / 'scripts' / 'ttyd_attach_session.sh').read_text()
    assert 'tmux select-window -t "$pane"' in script
    assert 'tmux select-pane -t "$pane"' in script
    assert 'tmux attach-session -t "=$sess"' in script
    assert 'tmux select-window -t "=$name:$window"' in script
    # Restores the window size the browser terminal shrank on attach.
    assert '_moss_restore_window_size' in script
    assert 'resize-window' in script
    assert 'trap _moss_on_exit EXIT' in script


def test_agy_busy_esc_to_cancel_footer_is_not_treated_as_modal_panel(monkeypatch):
    running_screen = (
        "Previously discussed Requesting permission for: in chat.\n"
        "⡿  Running command...\n"
        "└ Tip: Press shift+tab to cycle modes (default, accept-edits, plan).\n"
        "────────────────────────────────────────────────────────────\n"
        ">\n"
        "────────────────────────────────────────────────────────────\n"
        "esc to cancel                         accept-edits · Gemini 4 Neon · medium\n"
    )
    approval_screen = (
        "Requesting permission for:\n"
        "   pytest -q\n"
        "Run this command?\n"
        "> 1. Yes, run command\n"
        "  2. No, cancel\n"
        "  ↑/↓ Navigate · tab Amend\n"
        "esc to cancel                         accept-edits · Gemini 4 Neon · medium\n"
    )
    idle_with_chat_keywords = (
        "Previously discussed Requesting permission for: and Esc to cancel.\n"
        "────────────────────────────────────────────────────────────\n"
        ">\n"
        "────────────────────────────────────────────────────────────\n"
        "? for shortcuts                       accept-edits · Gemini 4 Neon · medium\n"
    )
    autocomplete_screen = (
        "────────────────────────────────────────────────────────────\n"
        ">\n"
        "────────────────────────────────────────────────────────────\n"
        "   No matches\n"
        "  ↑/↓ Navigate · enter Select · tab Complete\n"
        "esc to cancel                         accept-edits · Gemini 4 Neon · medium\n"
    )
    assert session_manager._is_agy_running_footer(running_screen) is True
    assert session_manager._is_agy_running_footer(idle_with_chat_keywords) is True
    assert session_manager._is_agy_running_footer(autocomplete_screen) is True
    assert session_manager._is_agy_running_footer(approval_screen) is False
    monkeypatch.setattr(
        session_manager.subprocess, 'run',
        lambda args, **kw: subprocess.CompletedProcess(args, 0, stdout=running_screen, stderr=''),
    )
    session_manager._refresh_tmux_waiting('%999')
    assert session_manager.cached_tmux_waiting('%999') is None
    monkeypatch.setattr(
        session_manager.subprocess, 'run',
        lambda args, **kw: subprocess.CompletedProcess(args, 0, stdout=approval_screen, stderr=''),
    )
    session_manager._refresh_tmux_waiting('%999')
    waiting = session_manager.cached_tmux_waiting('%999')
    assert waiting and waiting['kind'] == 'panel' and waiting.get('alert') is True and 'Antigravity' in waiting['message']


def test_agy_check_tmux_idle_and_alert_summary(monkeypatch):
    from moss.api import alerts as alerts_api
    busy = (
        "⡿  Running command...\n"
        "────────────────────────────────────────────────────────────\n"
        ">\n"
        "────────────────────────────────────────────────────────────\n"
        "esc to cancel                         accept-edits · Gemini 4 Neon · medium\n"
    )
    idle = (
        "Done.\n"
        "────────────────────────────────────────────────────────────\n"
        ">\n"
        "────────────────────────────────────────────────────────────\n"
        "? for shortcuts                       accept-edits · Gemini 4 Neon · medium\n"
    )
    monkeypatch.setattr(
        session_manager.subprocess, 'run',
        lambda args, **kw: subprocess.CompletedProcess(args, 0, stdout=busy, stderr=''),
    )
    assert session_manager.check_tmux_idle(A, '%999') is False
    monkeypatch.setattr(
        session_manager.subprocess, 'run',
        lambda args, **kw: subprocess.CompletedProcess(args, 0, stdout=idle, stderr=''),
    )
    assert session_manager.check_tmux_idle(A, '%999') is True
    summary = alerts_api._last_reply({'messages': [
        {'role': 'assistant', 'content': '最终结论在这里。'},
        {'role': 'assistant', 'content': 'Created At: raw tool dump', 'isToolOutput': True},
    ]})
    assert summary == '最终结论在这里。'


def test_process_tree_pids_prunes_foreign_pty_web_terminals(tmp_path):
    """JupyterLab / code-server web terminals allocate a new pts/Y and must not attach to the server's tmux pane."""
    def make_proc(pid: int, tty_nr: int, children: list[int]):
        pdir = tmp_path / str(pid) / "task" / str(pid)
        pdir.mkdir(parents=True)
        (pdir / "children").write_text(" ".join(str(c) for c in children))
        # /proc/<pid>/stat fields after ')': state ppid pgrp session tty_nr ...
        (tmp_path / str(pid) / "stat").write_text(f"{pid} (proc) S 1 {pid} {pid} {tty_nr} -1 0 0 0 0 0 0 0 0 20 0 1 0 100")

    # 100: tmux pane shell (tty 1001) -> 101: jupyter-lab (tty 1001) + 102: same-tty agy (tty 1001)
    # 101 spawns 200: web terminal sh on NEW PTY (tty 2002) -> 201: foreign agy (tty 2002)
    # 102 spawns 103: detached pipe helper (tty 0)
    make_proc(100, 1001, [101, 102])
    make_proc(101, 1001, [200])
    make_proc(102, 1001, [103])
    make_proc(103, 0, [])
    make_proc(200, 2002, [201])
    make_proc(201, 2002, [])

    pids = session_manager._process_tree_pids(100, _proc_root=str(tmp_path))
    assert pids == [100, 101, 102, 103]
    assert 200 not in pids and 201 not in pids


def _encode_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_ld(field_num: int, data: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(data)) + data


def test_agy_hydrates_truncated_and_missing_steps_from_sqlite_and_surfaces_errors(tmp_path):
    """Agy transcript.jsonl truncates long replies and may omit steps; SQLite DB restores full output."""
    import sqlite3

    root = tmp_path / ".gemini" / "antigravity-cli"
    tr = root / "brain" / A / ".system_generated" / "logs" / "transcript.jsonl"
    db = root / "conversations" / f"{A}.db"
    tr.parent.mkdir(parents=True)
    db.parent.mkdir(parents=True)

    full_reply = "Header\n" + ("Detailed middle section. " * 200) + "\nFooter"
    full_thinking = "Deep reasoning " * 150
    missing_user = "Earlier prompt missing from transcript.jsonl"

    # Build native Agy SQLite DB containing step 0 (missing from jsonl) and step 1 (full untruncated reply)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER, step_payload BLOB)")
    # step 0: USER_INPUT (type 14), top f19 -> f2
    p0 = _pb_ld(19, _pb_ld(2, missing_user.encode("utf-8")))
    # step 1: PLANNER_RESPONSE (type 15), top f20 -> f1/f8 (content), f3 (thinking)
    p1 = _pb_ld(20, _pb_ld(1, full_reply.encode("utf-8")) + _pb_ld(3, full_thinking.encode("utf-8")) + _pb_ld(8, full_reply.encode("utf-8")))
    con.execute("INSERT INTO steps (idx, step_type, status, step_payload) VALUES (0, 14, 3, ?)", (p0,))
    con.execute("INSERT INTO steps (idx, step_type, status, step_payload) VALUES (1, 15, 3, ?)", (p1,))
    con.commit()
    con.close()

    # transcript.jsonl is missing step 0, truncates step 1, and has step 2 ERROR_MESSAGE + step 3 CHECKPOINT
    tr.write_text("\n".join([
        json.dumps({
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "content": "Header\n<truncated 4800 bytes>\nFooter",
            "thinking": "Deep\n<truncated 2000 bytes>",
            "truncated_fields": ["content", "thinking"],
            "created_at": "2026-12-10T10:00:01Z",
        }),
        json.dumps({
            "step_index": 2,
            "type": "ERROR_MESSAGE",
            "error": "API error (attempt 1): stream reading error: unexpected EOF",
            "created_at": "2026-12-10T10:00:02Z",
        }),
        json.dumps({
            "step_index": 3,
            "type": "CHECKPOINT",
            "content": "# Resuming from a compaction\nSummary body",
            "created_at": "2026-12-10T10:00:03Z",
        }),
    ]) + "\n", encoding="utf-8")

    agy._TRANSCRIPT_CACHE.clear()
    msgs = agy._record_messages(str(tr), A)
    assert len(msgs) == 4
    # Step 0 recovered from SQLite in order
    assert msgs[0]["role"] == "user"
    assert msgs[0]["content"] == missing_user
    # Step 1 hydrated with FULL untruncated content and thinking
    assert msgs[1]["content"] == full_reply
    assert "<truncated" not in msgs[1]["content"]
    assert any(p.get("type") == "thinking" and p.get("text") == full_thinking.strip() for p in msgs[1]["parts"])
    # Step 2 ERROR_MESSAGE surfaced instead of empty
    assert "unexpected EOF" in msgs[2]["content"]
    # Step 3 CHECKPOINT surfaced as compaction summary
    assert msgs[3].get("isCompactionSummary") is True
    assert "压缩" in msgs[3]["content"]


def test_frontend_merge_history_tail_and_digest_handle_agy_updates():
    import re
    html = Path("moss/static/index.html").read_text(encoding="utf-8")
    assert "if (!msg.parts && previous.parts) delete merged.parts;" in html
    assert "const tail = msgs.slice(-6);" in html

    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)</script>", html)
    assert scripts
    for idx, src in enumerate(scripts):
        proc = subprocess.run(["node", "--check"], input=src, text=True, capture_output=True)
        assert proc.returncode == 0, f"script block {idx} syntax error: {proc.stderr}"
