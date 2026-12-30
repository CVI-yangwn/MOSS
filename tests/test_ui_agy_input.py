"""Exercise composer commands and control keys without relying on source matching."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest

INDEX = Path(__file__).resolve().parents[1] / "moss/static/index.html"
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")


@pytest.mark.parametrize("writable,expected", [(True, 2), (False, 0)])
def test_double_ctrl_b_sends_twice_and_respects_permissions(writable, expected):
    source = INDEX.read_text()
    start = source.index("    function sendCtrlBB() {")
    function = source[start:source.index("\n    function scrollToBottom()", start)]
    script = """
const selectedSession={value:{sessionId:'local:agy:tmux:agy:%101'}};
const selectedSessionCanWrite={value:WRITABLE};
const waitingState={value:{waiting:true}},ctrlMode={value:true};
const requests=[],timers=[],toasts=[];
function sessionKind(){return 'agy'}
function agentInputUrl(sid,kind){return '/api/sessions/'+encodeURIComponent(sid.replace('local:agy:',''))+'/input?harness='+kind}
function showToast(text){toasts.push(text)}
function pollNewMessages(){}
function setTimeout(fn){timers.push(fn)}
async function fetch(url,options){requests.push({url,body:JSON.parse(options.body)});return {json:async()=>({success:true})}}
FUNCTION
(async()=>{
 sendCtrlBB();
 for(let i=0;i<10;i++){
  await Promise.resolve();await Promise.resolve();
  const ready=timers.splice(0);for(const fn of ready)fn();
 }
 if(requests.length!==EXPECTED)throw new Error(JSON.stringify(requests));
 for(const r of requests){
  if(r.url!=='/api/sessions/tmux%3Aagy%3A%25101/input?harness=agy')throw new Error(r.url);
  if(r.body.text!=='\\x02'||!r.body.raw)throw new Error(JSON.stringify(r.body));
 }
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    script = script.replace("WRITABLE", json.dumps(writable)).replace("EXPECTED", str(expected)).replace("FUNCTION", function)
    subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)


def test_commands_opens_palette_for_history_without_sending_to_agent():
    source = INDEX.read_text()
    start = source.index("    function sendMessage() {")
    end = source.index("      const targetSession = selectedSession.value;", start)
    function = source[start:end] + "\n    }"
    script = """
let _ttsGeneration=0;
const inputMessage={value:'/commands'},attachedImages={value:[]},composerSegments={value:[]};
const selectedSession={value:{alive:false}},selectedSessionCanWrite={value:true};
let opened=0;
function openCmdPalette(){opened++}
function showToast(message){throw new Error(message)}
function sendCommand(){throw new Error('sent command to agent')}
FUNCTION
sendMessage();
if(opened!==1||inputMessage.value!=='')throw new Error('palette not opened');
""".replace("FUNCTION", function)
    subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
