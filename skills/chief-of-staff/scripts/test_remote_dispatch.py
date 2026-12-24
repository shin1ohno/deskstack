from test_quota import fixture_caller, legacy_new_args
"""Execute the documented remote blocks against local, isolated host-shaped fakes."""
import json
import copy
import os
from pathlib import Path
import pickle
import re
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

DOC = Path(__file__).resolve().parents[1] / 'references' / 'remote.md'


class RemoteDispatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.local_dir = self.root / 'local'
        self.local_dir.mkdir()
        self.remote = self.root / 'cos-0123456789abcdef-1'
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.calls = self.root / 'calls'
        self.calls.touch()
        self.blocks = dict(re.findall(r'```bash\n# remote-phase: (\w+)\n(.*?)```', DOC.read_text(), re.S))
        self.env = dict(os.environ, PATH=str(self.bin) + ':' + os.environ['PATH'],
                        CALLS=str(self.calls), FAIL_AT='', TASK_STATE='accepted',
                        FIXTURE_ROOT=str(self.root),
                        COS_STATE_DIR=str(self.root / 'ledger'))
        self.ledger = self.root / 'ledger.py'
        self.ledger.write_text('''import os,sys,json
with open(os.environ['CALLS'],'a') as f: f.write('ledger '+ ' '.join(sys.argv[1:])+'\\n')
from pathlib import Path
root=Path(os.environ['FIXTURE_ROOT']); command=sys.argv[1]
placement=dict(native_pane='w11:p12',pane='machine:mini-id#w11:p12',terminal_id='term12',
 workspace_id='w11',tab_id='w11:t12',target=dict(machine_id='mini-id'))
if os.environ.get('FAIL_AT') == 'bind' and command=='bind': sys.exit(1)
if command=='worker-open':
 if (root/'ambiguous').exists():sys.exit(1)
 if os.environ.get('FAIL_AT')=='worker-open':
  (root/'ambiguous').touch();sys.exit(1)
 already=(root/'allocated').exists();(root/'allocated').touch()
 print(json.dumps(dict(placement=placement,already_open=already)));sys.exit()
print(json.dumps({'task':{'state':os.environ.get('TASK_STATE'),'envelope_receipt':{'path':'received'},
 'attempts':[dict(number=1,placement=placement,kind='claude',agent='canary')]},'check':{'id':'check-id'}}))
''')
        self.fake('herdr', '''#!/usr/bin/env python3
import json,os,sys
args=sys.argv[1:]
with open(os.environ['CALLS'],'a') as f:f.write('herdr '+' '.join(args)+'\\n')
cmd=' '.join(args[2:4])
if os.environ.get('FAIL_AT')==cmd:sys.exit(1)
if cmd=='agent wait':sys.exit(1)
elif cmd in {'pane get','agent get'}:
 item=dict(pane_id='w11:p12',terminal_id='term12',workspace_id='w11',tab_id='w11:t12',
  agent='claude',name='canary',agent_status='idle')
 if os.environ.get('BAD_NATIVE'):item[os.environ['BAD_NATIVE']]='foreign'
 print(json.dumps({'result':{'pane' if cmd=='pane get' else 'agent':item}}))
elif cmd=='pane list':print(json.dumps({'result':{'panes':[dict(pane_id='anchor',terminal_id='anchor')]}}))
else:print('{}')
''')
        self.fake('ssh', '''#!/usr/bin/env python3
import os,subprocess,sys,time
cmd=sys.argv[-1]
with open(os.environ['CALLS'],'a') as f:f.write('ssh '+cmd+'\\n')
if os.environ.get('FAIL_AT')=='ssh':sys.exit(255)
if os.environ.get('FAIL_AT')=='hang':time.sleep(10)
sys.exit(subprocess.call(['/bin/bash','-c',cmd]))
''')
        self.fake('scp', '''#!/usr/bin/env python3
import os,shutil,sys
with open(os.environ['CALLS'],'a') as f:f.write('scp '+' '.join(sys.argv[1:])+'\\n')
if os.environ.get('FAIL_AT')=='scp':sys.exit(1)
paths=[p.split(':',1)[-1] for p in sys.argv[1:]]
try:shutil.copyfile(*paths)
except OSError:sys.exit(1)
''')
        self.vars = self.root / 'vars.sh'
        self.values = dict(ledger=str(self.ledger), owner='socket#controller', machine='mini-id',
                           host='fixture', task='0123456789abcdef', attempt='1', worker='canary',
                           local_dir=str(self.local_dir), remote_dir=str(self.remote),
                           remote_session='remote',session_id='ff08475d-0627-4047-89fd-86a87f58e8dc')
        self.write_vars()
        (self.local_dir / 'brief-1.md').write_text('fixture')

    def fake(self, name, content):
        p = self.bin / name
        p.write_text(content)
        p.chmod(0o755)

    def write_vars(self):
        self.vars.write_text(''.join('export '+k+'='+shlex.quote(v)+'\n' for k,v in self.values.items()))
        self.env['dispatch_vars'] = str(self.vars)

    def run_block(self, phase, ok=True, shorten=False):
        block = self.blocks[phase]
        if shorten:
            self.assertIn('timeout --kill-after=2s 15s ssh', block)
            block = block.replace('15s ssh', '0.2s ssh')
        result = subprocess.run(['bash', '-c', block], env=self.env, text=True,
                                capture_output=True, timeout=8)
        if self.env.get('ACTUAL_SCRIPTS'):
            self.assertNotIn('workspace create',self.calls.read_text())
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def workspace(self):
        self.run_block('directory')
        self.run_block('workspace')

    def test_every_mutating_block_is_fail_fast(self):
        self.assertEqual(len(self.blocks), 8)
        for block in self.blocks.values():
            self.assertTrue(block.startswith('set -euo pipefail\n'))

    def test_directory_exclusive_private_with_marker(self):
        self.run_block('directory')
        self.assertEqual(self.remote.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.remote / '.cos-owner').read_text(),
                         (self.local_dir / 'remote-1.token').read_text())
        self.run_block('directory', ok=False)
        self.assertEqual(self.calls.read_text().count('mkdir -m 700'), 1)

    def test_existing_remote_directory_not_adopted(self):
        self.remote.mkdir()
        self.run_block('directory', ok=False)
        self.assertFalse((self.remote / '.cos-owner').exists())

    def test_scp_failure_stops_before_create(self):
        self.run_block('directory')
        self.env['FAIL_AT'] = 'scp'
        self.run_block('workspace', ok=False)
        self.assertNotIn('workspace create', self.calls.read_text())
        self.assertNotIn('ledger bind', self.calls.read_text())

    def test_create_failure_stops_before_bind_and_refuses_retry(self):
        self.run_block('directory')
        self.env['FAIL_AT'] = 'worker-open'
        self.run_block('workspace', ok=False)
        self.env['FAIL_AT'] = ''
        self.run_block('workspace', ok=False)
        self.assertEqual(self.calls.read_text().count('ledger worker-open'), 2)
        self.assertNotIn('ledger bind', self.calls.read_text())

    def test_missing_configuration_refuses_any_side_effect(self):
        self.values.pop('remote_session');self.write_vars()
        self.run_block('workspace', ok=False)
        self.assertEqual(self.calls.read_text(), '')

    def test_bind_failure_stops_before_input(self):
        self.run_block('directory')
        self.env['FAIL_AT'] = 'bind'
        self.run_block('workspace', ok=False)
        self.assertNotIn('pane run', self.calls.read_text())

    def test_successful_workspace_is_not_created_twice(self):
        self.workspace()
        self.run_block('workspace')
        self.assertEqual(self.calls.read_text().count('ledger bind'), 1)
        self.assertEqual(self.calls.read_text().count('pane run'), 1)
        self.assertNotIn('workspace create',self.calls.read_text())

    def test_separate_shell_missing_config_fails(self):
        self.env.pop('dispatch_vars')
        self.run_block('launch', ok=False)
        self.assertEqual(self.calls.read_text(), '')

    def test_cleanup_requires_acceptance_close_and_marker(self):
        self.workspace()
        self.env['TASK_STATE'] = 'reviewing'
        self.run_block('cleanup', ok=False)
        self.assertNotIn('pane close', self.calls.read_text())
        self.env['TASK_STATE'] = 'accepted'
        self.env['FAIL_AT'] = 'pane close'
        self.run_block('cleanup', ok=False)
        self.assertNotIn('rm -rf', self.calls.read_text())
        self.env['FAIL_AT'] = ''
        (self.remote / '.cos-owner').write_text('wrong token')
        self.run_block('cleanup', ok=False)
        self.assertTrue(self.remote.exists())
        (self.remote / '.cos-owner').write_text((self.local_dir / 'remote-1.token').read_text())
        self.run_block('cleanup')
        self.assertFalse(self.remote.exists())
        self.assertNotIn('workspace close',self.calls.read_text())
        self.assertNotIn('tab close',self.calls.read_text())

    def test_cleanup_each_native_identity_gate_retains_group(self):
        self.workspace()
        for field in ['pane_id','terminal_id','workspace_id','tab_id','agent','agent_status','name']:
            self.env['BAD_NATIVE']=field
            self.run_block('cleanup',ok=False)
            self.assertNotIn('pane close',self.calls.read_text(),field)
            self.assertTrue(self.remote.exists())
        self.env.pop('BAD_NATIVE')
        self.run_block('cleanup')
        self.assertNotIn('workspace close',self.calls.read_text())

    def test_document_allocator_reuses_saved_target_and_controller_helpers(self):
        import tasks
        from test_worker_placement import NativeWorld
        state=self.root/'actual-state';state.mkdir(mode=0o700)
        world=NativeWorld();world_file=self.root/'world.pickle'
        controller=copy.deepcopy(world.proof)
        def reserve():
            task=tasks.run(tasks.parser().parse_args(['new','--owner',world.owner,'--topic','remote',
                '--cwd',str(self.root),'--scope','fixture','--acceptance','fixture',
                '--linear-waiver','fixture', *legacy_new_args(state, world.owner)]),state)['task']
            with patch.dict(os.environ,COS_STATE_DIR=str(state),COS_CALLER_CONTEXT=fixture_caller(self.root,world.owner)):
                tasks.run(tasks.parser().parse_args(['attempt',task['id'],'--owner',world.owner,
                    '--kind','claude','--model','haiku','--effort','low','--profile','common','--reason','fixture']),state)
            return tasks.read_task(state,task['id'])
        scripts=Path(__file__).resolve().parent
        self.ledger.write_text('''import sys,os,json,pickle
from pathlib import Path
sys.path.insert(0,os.environ['ACTUAL_SCRIPTS'])
import tasks,placement
from test_worker_placement import NativeWorld
path=Path(os.environ['WORLD_FILE']);world=pickle.loads(path.read_bytes())
placement.native=world.native
placement._helper_resolver=lambda action:world.proof
try:
 result=tasks.run(tasks.parser().parse_args(sys.argv[1:]),Path(os.environ['COS_STATE_DIR']))
 print(json.dumps(result))
except (ValueError,KeyError,TypeError,OSError) as error:
 print(str(error),file=sys.stderr);sys.exit(1)
finally:path.write_bytes(pickle.dumps(world))
''')
        self.env.update(ACTUAL_SCRIPTS=str(scripts),WORLD_FILE=str(world_file),COS_STATE_DIR=str(state))
        for index in range(2):
            task=reserve();identity=task['id'];self.local_dir=state/identity
            self.remote=self.root/('cos-'+identity+'-1')
            self.values.update(task=identity,local_dir=str(self.local_dir),remote_dir=str(self.remote),
                owner=world.owner,machine='machine-id',worker=task['attempts'][-1]['agent'])
            self.write_vars();(self.local_dir/'brief-1.md').write_text('fixture')
            world_file.write_bytes(pickle.dumps(world))
            self.workspace();self.run_block('workspace')
            world=pickle.loads(world_file.read_bytes())
            self.assertTrue(json.loads((self.local_dir/'open-1.json').read_text())['already_open'])
            waivers=tasks.read_task(state,identity)['attempts'][-1]['skills_gate']['waivers']
            self.assertEqual([(w['command'],w['reason'][:14]) for w in waivers],[('bind','remote worker:')])
        creates=[c for c in world.calls if 'create' in c]
        self.assertEqual(sum(c[3:5]==['workspace','create'] for c in creates),1)
        self.assertEqual(sum(c[3:5]==['tab','create'] for c in creates),2)
        self.assertTrue(all(c[1:3]==['--machine','machine-id'] for c in world.calls if c[0]=='herdr' and c[1]!='machine'))
        group=next(iter(json.loads((state/'worker-spaces.json').read_text())['groups'].values()))
        self.assertEqual(group['cwd'],str(self.root))
        attempt=tasks.read_task(state,identity)['attempts'][-1]
        argv=[sys.executable,str(self.ledger),'helper-open',identity,'--owner',world.owner,
              '--herdr-session','remote','--machine','machine-id','--remote-cwd',str(self.remote),
              '--ordinal','1','--attempt','1','--nonce',attempt['nonce']]
        result=subprocess.run(argv,env=self.env,text=True,capture_output=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr)
        helper=json.loads(result.stdout)['helper']['placement']
        self.assertEqual(helper['group_key'],group['key'])
        world=pickle.loads(world_file.read_bytes());before=len(world.calls)
        world.proof=dict(verified=True,method='foreground-ancestry',socket='/remote/socket',session='remote',pane_id=attempt['placement']['native_pane'])
        world_file.write_bytes(pickle.dumps(world));argv[argv.index('--ordinal')+1]='2'
        result=subprocess.run(argv,env=self.env,text=True,capture_output=True,timeout=15)
        self.assertNotEqual(result.returncode,0)
        after=pickle.loads(world_file.read_bytes())
        self.assertFalse(any('create' in c for c in after.calls[before:]))
        self.assertFalse(any(c[0]=='herdr' and '--session' in c for c in after.calls))

    def test_transfer_does_not_overwrite_landing_file(self):
        (self.local_dir / 'report-1.txt').write_text('keep')
        self.run_block('receive', ok=False)
        self.assertEqual((self.local_dir / 'report-1.txt').read_text(), 'keep')
        self.assertNotIn('scp', self.calls.read_text())

    def test_attempt_two_cannot_transfer_attempt_one_report(self):
        self.run_block('directory')
        (self.remote / 'report-1.txt').write_text('old')
        self.values['attempt'] = '2'
        self.write_vars()
        self.run_block('receive', ok=False)
        self.assertNotIn('ledger receive', self.calls.read_text())
        self.assertFalse((self.local_dir / 'report-2.txt').exists())

    def test_remote_ssh_has_real_wall_clock_bound(self):
        self.env['FAIL_AT'] = 'hang'
        start = time.monotonic()
        result = self.run_block('wait', shorten=True)
        self.assertLess(time.monotonic()-start, 3)
        self.assertIn('reason=transport', result.stdout)

    def test_atomic_temp_is_not_an_envelope(self):
        self.run_block('directory')
        (self.remote / 'envelope-1.tmp').write_text('{partial')
        self.env['FAIL_AT'] = 'agent get'
        self.assertIn('reason=gone', self.run_block('wait').stdout)
        (self.remote / 'envelope-1.tmp').rename(self.remote / 'envelope-1.json')
        self.assertIn('reason=envelope', self.run_block('wait').stdout)


if __name__ == '__main__':
    unittest.main()
