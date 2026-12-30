#!/usr/bin/env python3
"""Opt-in real AGY/MOSS/browser integration check using a local model endpoint.

Requires tmux, openssl, Node.js, MOSS Python dependencies and a browser Python with Playwright.
All native storage, launchers, API state and the tmux server are isolated in /tmp.
"""
import argparse
import sys
import time
import tempfile
import pty
import json
import os
import subprocess
import threading
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--agy-bin', required=True, help='Official native AGY executable')
parser.add_argument('--browser-python', default='python3')
parser.add_argument('--chrome', default='', help='Optional Playwright Chromium executable')
options = parser.parse_args()
ROOT = Path(tempfile.mkdtemp(prefix='moss-agy-check-'))
requests = []
cert=ROOT/'local-cert.pem';key=ROOT/'local-key.pem'
if not cert.exists():
    subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-keyout',str(key),'-out',str(cert),'-days','1',
                    '-subj','/CN=generativelanguage.googleapis.com','-addext','subjectAltName=DNS:generativelanguage.googleapis.com'],
                   check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
tls=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);tls.load_cert_chain(str(cert),str(key))

class Gemini(BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def do_CONNECT(self):
        self.send_response(200);self.end_headers()
        try:
            self.connection=tls.wrap_socket(self.connection,server_side=True)
            self.rfile=self.connection.makefile('rb');self.wfile=self.connection.makefile('wb')
            self.close_connection=False
            self.handle_one_request()
        except (ssl.SSLError,OSError):pass
    def do_GET(self):
        requests.append({'method':'GET','path':self.path})
        body = json.dumps({'models':[{'name':'models/moss-test','displayName':'MOSS Test','supportedGenerationMethods':['generateContent','streamGenerateContent']}]}).encode()
        self.send_response(200);self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(body)
    def do_POST(self):
        requests.append({'method':'POST','path':self.path})
        self.rfile.read(int(self.headers.get('Content-Length','0')))
        result = {'candidates':[{'index':0,'content':{'role':'model','parts':[{'text':'AGY_ADAPTER_SMOKE_OK'}]},'finishReason':'STOP'}],
                  'usageMetadata':{'promptTokenCount':15,'candidatesTokenCount':5,'totalTokenCount':20}}
        sse='streamGenerateContent' in self.path
        body = ('data: '+json.dumps(result)+'\n\n').encode() if sse else json.dumps(result).encode()
        self.send_response(200);self.send_header('Content-Type','text/event-stream' if sse else 'application/json');self.end_headers();self.wfile.write(body)


import asyncio
skill=ROOT/'.agents/skills/moss-native-fixture';skill.mkdir(parents=True);(skill/'SKILL.md').write_text('---\nname: moss-native-fixture\ndescription: native integration fixture\n---\nReply with the test marker.\n')
WORKTREE=Path(__file__).resolve().parents[1]
os.environ['MOSS_HOME']=str(ROOT/'state')
sys.path.insert(0,str(WORKTREE))
from moss.agent_bridge.agy import AgyHarness
from moss.api import sessions as api
from moss.auth import CurrentUser
from starlette.requests import Request
tool_action = {'BROWSER_TOOL_DENY':False,'BROWSER_TOOL_APPROVAL':False}
class ToolGemini(Gemini):
 def do_POST(self):
  payload=json.loads(self.rfile.read(int(self.headers.get('Content-Length','0'))))
  tools=[d for tool in payload.get('tools',[]) for d in tool.get('functionDeclarations',[])]
  run=next((d for d in tools if d.get('name')=='run_command'),None)
  if run:
   (ROOT/'run_schema.json').write_text(json.dumps(run,indent=2))
  part={'text':'AGY_ADAPTER_SMOKE_OK'}
  marker=next((key for key,sent in tool_action.items() if key in json.dumps(payload) and not sent),None)
  if marker and run:
   props=(run.get('parameters') or run.get('parametersJsonSchema') or {}).get('properties',{})
   values={'commandline':'printf MOSS_APPROVAL_OK > tool-proof','cwd':str(ROOT),'safetoautorun':False,'waitmsbeforeasync':1000,'toolsummary':'Local approval test'}
   args={key:values[key.lower().replace('_','')] for key in props if key.lower().replace('_','') in values}
   part={'functionCall':{'name':'run_command','args':args}}
   tool_action[marker]=True
  result={'candidates':[{'index':0,'content':{'role':'model','parts':[part]},'finishReason':'STOP'}], 'usageMetadata':{'promptTokenCount':15,'candidatesTokenCount':5,'totalTokenCount':20}}
  body=('data: '+json.dumps(result)+'\n\n').encode()
  self.send_response(200);self.send_header('Content-Type','text/event-stream');self.end_headers();self.wfile.write(body)
server=ThreadingHTTPServer(('127.0.0.1',0),ToolGemini)
threading.Thread(target=server.serve_forever,daemon=True).start()
proxy='http://127.0.0.1:'+str(server.server_port)
socket='moss-agy-window-'+str(os.getpid())
base=['tmux','-L',socket]
def tmux(*args):
 return subprocess.run(base+list(args),capture_output=True,text=True,timeout=5,check=True).stdout.strip()
def wait_for(fn,timeout=20):
 deadline=time.monotonic()+timeout
 while time.monotonic()<deadline:
  value=fn()
  if value:return value
  time.sleep(.25)
 raise TimeoutError('Native window test did not settle: '+stage)
def pane_state():
 file=ROOT/'state/agy/panes'/(pane[1:]+'.json')
 return json.loads(file.read_text()) if file.exists() else {}
proof={};stage='setup';pane='%1'
try:
 tmux('new-session','-d','-s','smoke','-c',str(ROOT))
 tmux('set-option','-g','default-shell','/bin/sh')
 tmux('resize-window','-t','smoke:0','-x','120','-y','40')
 socket_path=tmux('display-message','-p','-t','smoke','#{socket_path}')
 os.environ['TMUX']=socket_path+',0,0'
 os.environ['MOSS_HOME']=str(ROOT/'state')
 os.environ['MOSS_AGY_BIN']=str(Path(options.agy_bin).resolve())
 api.current_user=lambda request:CurrentUser('user:test','test',True)
 api.audit_lifecycle=lambda *a,**kw:None
 api.launch_env=lambda *a:{'MOSS_AGY_HOME':str(ROOT/'home'),'GEMINI_API_KEY':'moss-local-test-only',
  'HTTPS_PROXY':proxy,'HTTP_PROXY':proxy,'https_proxy':proxy,'http_proxy':proxy,'NO_PROXY':'','no_proxy':'',
  'SSL_CERT_FILE':str(cert),'AGY_CLI_DISABLE_AUTO_UPDATE':'true','AGY_CLI_FORCE_FILE_TOKEN_STORAGE':'true'}
 async def receive():
  return {'type':'http.request','body':json.dumps({'cwd':str(ROOT),'command':'agy','windowName':'native-agy'}).encode()}
 response=asyncio.run(api.tmux_tree_new_window('smoke',Request({'type':'http','headers':[]},receive)))
 payload=json.loads(response.body)
 assert response.status_code==200,payload
 pane=payload['tmuxPaneId'];window=payload['tmuxWindowId']
 tmux('resize-window','-t',window,'-x','120','-y','40')
 stage='onboarding'
 wait_for(lambda:pane_state())
 for _ in range(30):
  screen=tmux('capture-pane','-p','-t',pane)
  if '? for shortcuts' in screen:break
  if 'Terms of Service & Data Use' in screen:
   if '[x]' in screen:tmux('send-keys','-t',pane,'Enter');time.sleep(.4)
   tmux('send-keys','-t',pane,'Tab','Tab','Enter')
  elif 'Welcome to Antigravity CLI!' in screen:tmux('send-keys','-t',pane,'Enter')
  time.sleep(1)
 else:raise RuntimeError('onboarding failed')
 adapter=AgyHarness()
 stage='pending slash without a warm discovery cache'
 pending=next(s.session_id for s in adapter.discover_sessions() if s.alive)
 async def input_receive():return {'type':'http.request','body':b'{"text":"/help"}'}
 pending_request=Request({'type':'http','headers':[],'query_string':b'harness=agy'},input_receive)
 response=asyncio.run(api.terminal_input(pending,pending_request))
 assert response.status_code==200,response.body
 time.sleep(.6)
 assert 'Keyboard:' in tmux('capture-pane','-p','-t',pane)
 tmux('send-keys','-t',pane,'Escape');time.sleep(.3)
 stage='first pending send'
 current=next(s.session_id for s in adapter.discover_sessions() if s.alive)
 assert adapter.send_message(current,'First native window prompt.').success
 old=wait_for(lambda:s['conversation_id'] if (s:=pane_state()).get('conversation_id') else None)
 stage='first history'
 wait_for(lambda:h if (h:=adapter.get_history(old,limit=0)) and any('AGY_ADAPTER_SMOKE_OK' in m.get('content','') for m in h.messages) else None)
 from fastapi import FastAPI
 from fastapi.staticfiles import StaticFiles
 from fastapi.responses import FileResponse
 from moss.api import agent as agent_api, terminal
 from moss.auth import CurrentUser
 import uvicorn,socket as net
 original_list=agent_api.list_agent_sessions
 agent_api.list_agent_sessions=lambda user,dead,harness:original_list(user,dead,harness or 'agy')
 app=FastAPI()
 app.include_router(agent_api.router)
 app.include_router(terminal.router)
 # Select existing core routes, avoiding unrelated background services.
 for route in api.router.routes:
  if route.path in ('/api/tmux/tree','/api/sessions/{session_id}/input','/api/skills'):
   app.router.routes.append(route)
 app.mount('/static',StaticFiles(directory=WORKTREE/'moss/static'),name='static')
 @app.get('/_test/tool-proof')
 def tool_proof():return {'exists':(ROOT/'tool-proof').exists()}
 @app.get('/')
 def index():return FileResponse(WORKTREE/'moss/static/index.html')
 user=CurrentUser('user:test','test',True)
 for module in (api,agent_api,terminal):module.current_user=lambda req:user
 listener=net.socket();listener.bind(('127.0.0.1',0));listener.listen()
 port=listener.getsockname()[1]
 config=uvicorn.Config(app,log_level='error')
 web=uvicorn.Server(config)
 thread=threading.Thread(target=lambda:web.run(sockets=[listener]),daemon=True);thread.start()
 wait_for(lambda:web.started)
 tmux('rename-window','-t',window,'renamed-agy')
 tmux('move-window','-s',window,'-t','smoke:7')
 tmux('rename-session','-t','smoke','renamed-smoke')
 stage='Remote attach to stable pane'
 master,slave=pty.openpty()
 attach_env=os.environ.copy();attach_env.pop('TMUX',None);attach_env['TERM']='xterm-256color'
 client=subprocess.Popen(base+['attach-session','-t',pane],stdin=slave,stdout=slave,stderr=slave,env=attach_env)
 try:
  wait_for(lambda:window in tmux('list-clients','-F','#{window_id}'))
 finally:
  client.terminate();client.wait(timeout=5);os.close(master);os.close(slave)
 tmux('resize-window','-t',window,'-x','120','-y','40')
 stage='live browser Chat and dialogs'
 browser_env=os.environ.copy();browser_env.pop('PYTHONPATH',None)
 output=subprocess.run([options.browser_python,str(WORKTREE/'scripts/check_agy_browser.py'),'http://127.0.0.1:'+str(port),old,'--chrome',options.chrome,'--artifacts',str(ROOT)],capture_output=True,text=True,timeout=180,env=browser_env)
 if output.returncode:raise RuntimeError(output.stderr)
 assert (ROOT/'tool-proof').read_text()=='MOSS_APPROVAL_OK'
 browser_proof=json.loads(output.stdout)
 new=browser_proof['new'].split(':')[-1]
 assert adapter.get_session(new).raw['tmuxPaneId']==pane
 assert adapter.get_session(new).tmux_session=='renamed-smoke:7'
 assert 'BROWSER_NEW_CHAT_PROMPT' not in tmux('capture-pane','-p','-t','%0')
 stage='first browser Chat from an empty native pane'
 async def new_receive():
  return {'type':'http.request','body':json.dumps({'cwd':str(ROOT),'command':'agy','windowName':'first-chat-agy'}).encode()}
 response=asyncio.run(api.tmux_tree_new_window('renamed-smoke',Request({'type':'http','headers':[]},new_receive)))
 assert response.status_code==200,response.body
 first_pane=json.loads(response.body)['tmuxPaneId']
 wait_for(lambda:'? for shortcuts' in tmux('capture-pane','-p','-t',first_pane))
 first_session=next(s for s in adapter.discover_sessions() if s.alive and s.raw.get('tmuxPaneId')==first_pane)
 assert first_session.session_id.startswith('tmux:agy:'),first_session.session_id
 output=subprocess.run([options.browser_python,str(WORKTREE/'scripts/check_agy_browser.py'),'http://127.0.0.1:'+str(port),first_session.session_id,'--chrome',options.chrome,'--pending-chat-only'],capture_output=True,text=True,timeout=90,env=browser_env)
 if output.returncode:raise RuntimeError(output.stderr)
 first_chat=json.loads(output.stdout)
 assert adapter.get_session(first_chat['new'].split(':')[-1]).raw['tmuxPaneId']==first_pane
 web.should_exit=True;thread.join(timeout=5)
 stage='short and narrow native dialogs'
 captures={}
 for size,width,height in [('wide',120,40),('short',120,18),('narrow',60,24),('narrow-short',60,18)]:
  tmux('resize-window','-t',window,'-x',str(width),'-y',str(height))
  for command in ['/model','/effort','/help']:
   assert adapter.send_message(new,command).success
   time.sleep(.6)
   captures[size+command]={'ansi':tmux('capture-pane','-e','-p','-J','-S','-1','-t',pane)}
   tmux('send-keys','-t',pane,'Escape');time.sleep(.2)
 (ROOT/'dialog_screens.json').write_text(json.dumps(captures,ensure_ascii=False,indent=2))
 html=(WORKTREE/'moss/static/index.html').read_text()
 begin=html.index('    const _PANEL_RE =')
 detection=html[begin:html.index('    async function detectPanelNow()',begin)]
 begin=html.index('    function cropTuiDialog(text) {')
 crop=html[begin:html.index('\n    }\n',begin)+6]
 check=detection+'\n'+crop+'\nconst captures='+json.dumps(captures)+';\n'
 check+=r"for(const [key,value] of Object.entries(captures)){if(!screenHasDialog(value.ansi))throw new Error('missed '+key);const clean=cropTuiDialog(value.ansi).replace(/\x1b\[[0-9;?]*[A-Za-z]/g,'');if(/BROWSER_NEW_CHAT_PROMPT|Exited \/|MOSS ·/.test(clean))throw new Error('history in '+key);}"
 (ROOT/'check_screens.js').write_text(check)
 screen_check=subprocess.run(['node',str(ROOT/'check_screens.js')],capture_output=True,text=True)
 if screen_check.returncode:raise RuntimeError(screen_check.stderr)
 proof={'success':True,'browser':browser_proof,'toolProof':True,'remoteAttach':True,
        'reindexStable':True,'siblingUntouched':True,'firstChat':first_chat,'dialogSizes':12,'artifacts':str(ROOT)}
except Exception as error:
 try:screen=tmux('capture-pane','-p','-t',pane)
 except Exception:screen=''
 proof={'success':False,'stage':stage,'error':str(error),'state':pane_state(),'screen':screen[-6500:],'requests':requests}
finally:
 subprocess.run(base+['kill-server'],capture_output=True,timeout=5)
 server.shutdown()
(ROOT/'result.json').write_text(json.dumps(proof,ensure_ascii=False,indent=2))
print(json.dumps(proof,ensure_ascii=False),flush=True)
if not proof.get('success'):raise SystemExit(1)
