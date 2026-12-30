#!/usr/bin/env python3
"""Real browser interactions against the isolated native AGY integration server."""
import argparse,json,sys
from pathlib import Path
from urllib.parse import quote,urlparse
from playwright.sync_api import sync_playwright
parser=argparse.ArgumentParser(description='Browser side of check_agy_integration.py')
parser.add_argument('url');parser.add_argument('session_id');parser.add_argument('--chrome',default='');parser.add_argument('--artifacts',default='')
parser.add_argument('--pending-chat-only',action='store_true')
options=parser.parse_args();url,old=options.url,options.session_id
chrome=options.chrome or None
with sync_playwright() as p:
 browser=p.chromium.launch(executable_path=str(chrome),headless=True,args=['--no-sandbox'])
 page=browser.new_page(viewport={'width':1280,'height':900});errors=[];posts=[];responses=[]
 page.on('pageerror',lambda e:errors.append(str(e)))
 def response(r):
  if '/api/agent/' in r.url:responses.append({'url':r.url,'status':r.status,'body':r.text()[:1800]})
 page.on('response',response)
 def route(r):
  path=urlparse(r.request.url).path
  if r.request.method=='POST':posts.append({'path':path,'body':r.request.post_data_json})
  actual=path=='/' or path.startswith('/static/') or path.startswith('/terminal/') or path.startswith('/_test/') or path=='/api/tmux/tree' or path=='/api/skills' or path.startswith('/api/agent/sessions') or path.endswith('/input')
  if actual:r.continue_();return
  data={}
  if path=='/api/auth/me':data={'userId':'user:test','username':'test','authenticated':True,'isAdmin':True}
  elif path=='/api/auth/preferences':data={'showSharedSessions':True,'showTuiSessions':True}
  elif path=='/api/auth/session-pins':data={'pins':[]}
  elif path=='/api/auth/session-archives':data={'archives':[]}
  elif path=='/api/auth/session-groups':data={'groups':[]}
  elif path=='/api/collab/rooms':data={'rooms':[]}
  elif path.startswith('/worker/'):data=[]
  r.fulfill(status=200,content_type='application/json',body=json.dumps(data))
 page.route('**/*',route);page.route_web_socket('**/*',lambda ws:ws.close())
 page.goto(url+'/?session='+quote(old,safe='')+'&harness=agy',wait_until='domcontentloaded')
 page.locator('#app:not([inert])').wait_for(timeout=15000)
 page.wait_for_timeout(4000)
 assert not errors,errors
 composer=page.locator('.input-box textarea').filter(visible=True).last
 def send(text):
  composer.fill(text);page.get_by_role('button',name='Send message',exact=True).click()
 if options.pending_chat_only:
  text='FIRST_PENDING_BROWSER_CHAT\n初次中文消息'
  send(text)
  page.get_by_text('AGY_ADAPTER_SMOKE_OK',exact=True).wait_for(timeout=15000)
  page.wait_for_function("id=>{const e=document.querySelector('.main-header [title^=\"Copy session id:\"]');return e&&!e.title.endsWith(id)}",arg=old,timeout=10000)
  title=page.locator('.main-header [title^="Copy session id:"]').get_attribute('title')
  new=title.split(': ',1)[1]
  assert not new.split(':',2)[-1].startswith('tmux:agy:'),new
  snapshot=page.request.get(url+'/api/agent/sessions/'+new.split(':')[-1]+'/history?harness=agy').json()
  assert any(m.get('content')==text for m in snapshot['messages']),snapshot
  message=page.locator('.user-message-body').filter(has_text='FIRST_PENDING_BROWSER_CHAT')
  assert message.inner_text().strip()==text,message.inner_text()
  assert page.request.post(url+'/api/sessions/'+quote(old,safe='')+'/input?harness=agy',data={'text':'must reject old pending id'}).status==409
  assert not errors,errors
  print(json.dumps({'success':True,'pending':old,'new':new,'initialChat':True,'pageErrors':errors},ensure_ascii=False))
  browser.close()
  sys.exit(0)
 page.get_by_text('AGY_ADAPTER_SMOKE_OK',exact=True).wait_for(timeout=15000)
 def dismiss():
  panel=page.get_by_role('dialog',name='Terminal dialog')
  for _ in range(3):
   if not panel.count():break
   panel.press('Escape');page.wait_for_timeout(450)
  panel.wait_for(state='hidden',timeout=5000)
  assert composer.evaluate('el=>el===document.activeElement')
 send('/commands')
 page.locator('.cmd-item').filter(has_text='/effort').wait_for()
 assert page.locator('.cmd-item').filter(has_text='/cost').count()==0
 assert page.locator('.cmd-item').filter(has_text='CLAUDE.md').count()==0
 page.locator('.cmd-item').filter(has_text='/moss-native-fixture').wait_for(timeout=8000)
 page.locator('.cmd-item').filter(has_text='/model').first.click()
 assert composer.input_value().strip()=='/model'
 page.get_by_role('button',name='Send message',exact=True).click()
 panel=page.get_by_role('dialog',name='Terminal dialog');panel.wait_for(timeout=8000)
 page.locator('.tui-panel-screen').filter(has_text='Switch Model').wait_for()
 assert 'First native window prompt.' not in panel.inner_text()
 if options.artifacts:page.screenshot(path=str(Path(options.artifacts)/'model-desktop.png'))
 panel.press('ArrowRight');page.wait_for_timeout(500)
 panel.press('Backspace')
 dismiss()
 results=[]
 for command,marker in [('/help','Quick Reference'),('/effort','Set Effort'),('/config','Settings'),('/permissions','Permission Config Editor'),('/resume','Conversations'),('/skills','Skills'),('/context','Context Usage'),('/mcp','MCP Servers')]:
  send(command);panel.wait_for(timeout=8000)
  page.locator('.tui-panel-screen').filter(has_text=marker).wait_for(timeout=5000)
  assert 'First native window prompt.' not in panel.inner_text(),command
  if command=='/context':panel.press('PageDown');panel.press('Control+End')
  dismiss();results.append(command)
 # A real native tool approval must be discovered by background polling.
 send('BROWSER_TOOL_DENY')
 panel.wait_for(timeout=10000)
 page.locator('.tui-panel-screen').filter(has_text='Requesting permission for:').wait_for(timeout=5000)
 assert 'printf MOSS_APPROVAL_OK' in panel.inner_text()
 dismiss()
 assert not page.request.get(url+'/_test/tool-proof').json()['exists']
 send('BROWSER_TOOL_APPROVAL')
 panel.wait_for(timeout=10000)
 page.locator('.tui-panel-screen').filter(has_text='Requesting permission for:').wait_for(timeout=5000)
 assert not page.request.get(url+'/_test/tool-proof').json()['exists']
 panel.press('Enter')
 panel.wait_for(state='hidden',timeout=5000)
 page.locator('.tool-header').last.wait_for(timeout=10000)
 page.locator('.tool-header').last.click()
 page.locator('.tool-result .msg-header').last.click()
 page.get_by_text('Command exited with code 0.',exact=False).wait_for(timeout=10000)
 # Native dialog opened outside the composer: background polling must find it.
 page.request.post(url+'/api/sessions/'+old+'/input',data={'text':'/model'})
 panel.wait_for(timeout=8000);dismiss()
 page.set_viewport_size({'width':390,'height':844})
 send('/effort');panel.wait_for(timeout=8000)
 panel.get_by_role('button',name='Right',exact=True).click()
 panel.get_by_role('button',name='Left',exact=True).click()
 if options.artifacts:page.screenshot(path=str(Path(options.artifacts)/'effort-mobile.png'))
 dismiss()
 page.set_viewport_size({'width':1280,'height':900})
 send('/statusline');page.wait_for_timeout(900)
 send('/clear')
 page.wait_for_function("id=>{const e=document.querySelector('.main-header [title^=\"Copy session id:\"]');return e&&!e.title.endsWith(id)}",arg=old,timeout=10000)
 page.wait_for_function("!document.body.textContent.includes('First native window prompt.')",timeout=10000)
 new_title=page.locator('.main-header [title^="Copy session id:"]').get_attribute('title')
 new=new_title.split(': ',1)[1]
 assert new.split(':')[-1]!=old and not new.split(':',2)[-1].startswith('tmux:')
 new_text='BROWSER_NEW_CHAT_PROMPT\n中文第二行'
 send(new_text)
 message=page.locator('.user-message-body').filter(has_text='BROWSER_NEW_CHAT_PROMPT')
 message.wait_for(timeout=5000)
 assert message.inner_text().strip()==new_text,message.inner_text()
 page.get_by_text('AGY_ADAPTER_SMOKE_OK',exact=True).wait_for(timeout=15000)
 snapshot=page.request.get(url+'/api/agent/sessions/'+new.split(':')[-1]+'/history?harness=agy').json()
 assert any(m.get('content')==new_text for m in snapshot['messages']),snapshot
 if options.artifacts:page.screenshot(path=str(Path(options.artifacts)/'chat-after-clear.png'))
 send('/model')
 panel.wait_for(timeout=8000)
 dismiss()
 assert page.request.post(url+'/terminal/mobile/input?mode=remote&harness=agy&session='+old,data={'keys':['Enter']}).status==403
 assert not errors,errors
 print(json.dumps({'success':True,'old':old,'new':new,'dialogs':results,'palette':True,'backgroundDialog':True,'approvalAndDeny':True,'mobileEffort':True,'statuslineDisabledClear':True,'pageErrors':errors,'postCount':len(posts)},ensure_ascii=False))
 browser.close()
