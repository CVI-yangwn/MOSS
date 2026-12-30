"""Opt-in real CLI/browser regression; normal runs do not download or start AGY."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(not os.environ.get('MOSS_TEST_AGY_BIN'), reason='Set MOSS_TEST_AGY_BIN for the native integration check')
def test_real_agy_chat_commands_dialogs_approvals_and_clear():
    root=Path(__file__).resolve().parents[1]
    args=[sys.executable,str(root/'scripts/check_agy_integration.py'),
          '--agy-bin',os.environ['MOSS_TEST_AGY_BIN'],
          '--browser-python',os.environ.get('MOSS_TEST_BROWSER_PYTHON','python3')]
    if os.environ.get('MOSS_TEST_CHROME'):
        args += ['--chrome',os.environ['MOSS_TEST_CHROME']]
    env={**os.environ,'PYTHONPATH':os.pathsep.join(p for p in sys.path if p)}
    result=subprocess.run(args,capture_output=True,text=True,timeout=300,env=env)
    assert result.returncode==0,result.stdout+'\n'+result.stderr
    proof=json.loads(result.stdout.splitlines()[-1])
    assert proof['success'] and proof['remoteAttach'] and proof['reindexStable'] and proof['siblingUntouched']
    assert proof['browser']['approvalAndDeny'] and proof['browser']['pageErrors']==[]
    assert proof['firstChat']['initialChat'] and proof['firstChat']['pageErrors']==[]
