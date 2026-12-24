from test_quota import legacy_new_args, skills_gate_off
"""Lifecycle selectors fail closed against a fake Herdr process and ledger."""
import contextlib
import io
import fcntl
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import tasks
import placement
from test_worker_placement import NativeWorld


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        skills_gate_off(self)
        self.root = Path(self.temp.name)
        self.owner = '/fixture/socket#w1:p1'
        self.record = dict(id='a'*16, owner=self.owner, state='reviewing',
                           envelope_receipt='receipt', history=[], attempts=[dict(
                               number=1, pane='w1:p2', terminal_id='term2', kind='codex',
                               agent='worker', route='herdr1', requested_model='model', observed_model='model',
                               effort='low', observed_effort='low')])
        self.record['attempts'][0]['nonce']='0'*16
        self.panes = [dict(pane_id='w1:p1', terminal_id='term1', agent='claude', agent_status='working'),
                      dict(pane_id='w1:p2', terminal_id='term2', name='worker', agent='codex', agent_status='idle')]
        fake = self.root/'herdr'
        fake.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
root=Path(os.environ['FAKE_HERDR'])
a=sys.argv[3:]
with (root/'calls').open('a') as f: f.write(' '.join(a)+'\\n')
if a==['status','server']: print('socket: '+(root/'socket').read_text())
elif a==['workspace','list']: print(json.dumps({'result':{'workspaces':[{'workspace_id':'w1'}]}}))
elif a==['pane','list','--workspace','w1']: print(json.dumps({'result':{'panes':json.loads((root/'panes').read_text())}}))
elif a[:2]==['agent','get']: print(json.dumps({'result':{'agent':next(p for p in json.loads((root/('agents' if (root/'agents').exists() else 'panes')).read_text()) if p['pane_id']==a[2])}}))
elif a[:2]==['pane','split']: print(json.dumps({'result':{'pane':{'pane_id':'w1:p5','terminal_id':'term5'}}}))
else: sys.exit(17)
''')
        fake.chmod(0o700)
        self.env = patch.dict(os.environ, PATH=str(self.root)+os.pathsep+os.environ['PATH'],
                              FAKE_HERDR=str(self.root))
        self.env.start()
        self.addCleanup(self.env.stop)
        (self.root/'socket').write_text('/fixture/socket')
        self.world=NativeWorld()
        self.world.proof['method']='foreground-ancestry'
        self.world.panes += [dict(workspace_id='w1',tab_id='w1:t1',pane_id='w1:p'+str(n),
            terminal_id='term'+str(n),agent='codex',agent_status='idle',name='worker') for n in (2,3,4)]
        def native(argv,env=None,raw=False):
            if argv[0]=='herdr' and argv[3:]==['status','server']:
                return 'socket: '+(self.root/'socket').read_text()+'\n'
            return self.world.native(argv,env,raw)
        self.native_patch=patch.object(placement,'native',native)
        self.native_patch.start(); self.addCleanup(self.native_patch.stop)
        self.resolver_patch=patch.object(placement,'_helper_resolver',lambda action:copy.deepcopy(self.world.proof))
        self.resolver_patch.start(); self.addCleanup(self.resolver_patch.stop)

    def trusted_repo(self):
        """A trusted Projects repository under a private HOME, as local Codex now requires."""
        home = self.root / 'home'
        repo = home / 'Projects' / 'repo'
        if not (repo / '.git').exists():
            repo.mkdir(parents=True)
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            trust = '[projects.%s]\ntrust_level = "trusted"\n' % json.dumps(str(repo))
            for config in [home / '.codex/config.toml'] + [home / '.agents/codex-homes' / name / 'config.toml'
                                                           for name in ('common', 'dev', 'writing')]:
                config.parent.mkdir(parents=True, exist_ok=True)
                config.write_text(trust)
            patcher = patch.object(Path, 'home', return_value=home)
            patcher.start()
            self.addCleanup(patcher.stop)
        return repo

    def codex_record(self, record):
        """Give a historical Codex record the profile and frozen trust facts local dispatch now checks."""
        repo = self.trusted_repo()
        home = Path.home()
        record['cwd'] = str(repo)
        attempt = record['attempts'][0]
        attempt['profile'] = 'dev'
        attempt['execution_context'] = {'execution_cwd': str(repo), 'codex_trust': placement.codex_trust_evidence(
            repo, home, home / '.agents/codex-homes/dev/config.toml')}
        return record

    def select(self, record=None, panes=None, others=()):
        for path in self.root.glob('*/task.json'): path.unlink()
        for t in [record or self.record, *others]: tasks.save_task(self.root, t)
        (self.root/'panes').write_text(json.dumps(self.panes if panes is None else panes))
        args=tasks.parser().parse_args(['closable','--owner',self.owner,'--herdr-session','fixture'])
        result=tasks.run(args,self.root)
        self.assertTrue(result['read_only'])
        self.assertNotIn('close', (self.root/'calls').read_text())
        return result['candidates']

    def test_positive_and_each_gate_mutation(self):
        self.assertEqual(len(self.select()),1)  # Positive control for every negative.
        for field, value in [('state','running'),('state','starting'),('state','retry'),
                             ('owner','/fixture/socket#'),
                             ('owner','/other/socket#w1:p1'),('envelope_receipt',None)]:
            with self.subTest(field=field,value=value):
                r=copy.deepcopy(self.record); r[field]=value
                self.assertEqual(self.select(r),[])
        for field,value in [('terminal_id','replaced'),('kind','claude'),('agent','replacement'),
                            ('route','hc'),('observed_model','wrong'),('observed_effort','high')]:
            with self.subTest(field=field,value=value):
                r=copy.deepcopy(self.record); r['attempts'][0][field]=value
                self.assertEqual(self.select(r),[])
        for value in ['working','blocked','unknown',None]:
            p=copy.deepcopy(self.panes); p[1]['agent_status']=value
            self.assertEqual(self.select(panes=p),[])
        self.assertEqual(self.select(panes=self.panes[:1]),[])
        r=copy.deepcopy(self.record); r['attempts'][0]['pane']='w1:p1'
        self.assertEqual(self.select(r),[])
        r=copy.deepcopy(self.record); r['attempts'].append(copy.deepcopy(r['attempts'][0]))
        self.assertEqual(self.select(r),[])

    def test_orphan_is_absent_owner_not_idle_owner(self):
        r=copy.deepcopy(self.record); r['owner']='/fixture/socket#w9:p1'
        self.assertEqual(self.select(r)[0]['reason'],'orphan')
        p=self.panes+[dict(pane_id='w9:p1',agent_status='idle')]
        self.assertEqual(self.select(r,p),[])
        r['state']='running'
        self.assertEqual(self.select(r),[])

    def test_helpers_legacy_and_unrecorded(self):
        r=copy.deepcopy(self.record)
        r['attempts'][0].pop('route')
        r['attempts'][0]['helpers']=[dict(pane='w1:p3',terminal_id='term3',kind='claude',agent='helper',creation_receipt={'result':{'pane':{'pane_id':'w1:p3','terminal_id':'term3'}}})]
        p=self.panes+[dict(pane_id='w1:p3',terminal_id='term3',name='helper',agent='claude',agent_status='done'),
                      dict(pane_id='w1:p4',terminal_id='term4',agent='claude',agent_status='idle')]
        self.assertEqual({c['pane'] for c in self.select(r,p)}, {'w1:p2','w1:p3'})
        other=copy.deepcopy(r); other['id']='b'*16; other['owner']='/fixture/socket#w8:p1'
        self.assertEqual(self.select(r,p,others=[other]),[])

    def test_inventory_failure_and_wrong_socket_fail_closed(self):
        self.select()
        (self.root/'socket').write_text('/different/socket')
        with self.assertRaises(ValueError): self.select()
        (self.root/'socket').write_text('/fixture/socket')
        with self.assertRaises(ValueError): self.select(panes=self.panes[1:])

    def test_resume_snapshot_new_pane_and_identity_guards(self):
        def run(*args):
            if args[0] == 'new': args += tuple(legacy_new_args(self.root, self.owner))
            return tasks.run(tasks.parser().parse_args(args), self.root)
        t=run('new','--linear-waiver','Owner fixture waiver','--owner',self.owner,'--cwd',str(self.trusted_repo()),'--topic','resume',
              '--scope','test','--acceptance','works')['task']['id']
        plan=self.root/'plan.json'
        original=dict(route='herdr1',harness='codex',profile='dev',launch_ready=True,
                      argv=['codex','--no-daemon','-m','model'],env_set={'CODEX_HOME':'/srv/profile'},
                      env_unset=['CODEX_API_KEY'])
        plan.write_text(json.dumps(original))
        common=['--owner',self.owner,'--kind','codex','--model','model','--effort','low',
                '--profile','dev','--route','herdr1','--reason','test']
        with self.assertRaisesRegex(ValueError, 'launch suffixes must be empty'):
            run('attempt',t,*common,'--plan',str(plan),'--launch-options','["-a", "never"]')
        run('attempt',t,*common,'--plan',str(plan))
        record=tasks.read_task(self.root,t)
        record['state']='retry'
        record['attempts'][0].update(observed_session='11111111-1111-1111-1111-111111111111',
                                     observed_model='model',observed_effort='low',
                                     launch_prompt='original',pane='w1:p2',
                                     original_launch_request={'prompt':'original'})
        tasks.save_task(self.root,record)
        for flag,value in [('--kind','claude'),('--model','different'),('--effort','high'),
                           ('--profile','common'),('--route','hc')]:
            changed=list(common); changed[changed.index(flag)+1]=value
            with self.assertRaises(ValueError): run('attempt',t,*changed,'--reuse-agent')
        # Older records may predate the profile field; do not break their reuse.
        legacy=tasks.read_task(self.root,t)
        legacy['attempts'][0].pop('profile')
        tasks.save_task(self.root,legacy)
        plan.write_text('{}')  # Resume must not read the mutable plan file.
        resumed=run('attempt',t,*common,'--reuse-agent')['attempt']
        self.assertEqual(resumed['launch_plan'],original)
        run('bind',t,'--owner',self.owner,'--pane','w1:p3','--terminal-id','term3')
        launch=run('launch-command',t,'--owner',self.owner,'--prompt','recall context')
        self.assertEqual(launch['argv'][1:3],['resume',resumed['resume_session']])
        self.assertEqual(launch['argv'][-1], 'recall context')
        self.assertEqual(launch['env_set'],original['env_set'])
        # Same session, but only this attempt's turns are model evidence.
        def log(session, at='2100-01-01T00:00:00Z'):
            p=self.root/('rollout-test-'+session+'.jsonl')
            rows=[dict(type='session_meta',payload=dict(id=session,cwd=str(self.trusted_repo()))),
                  dict(type='event_msg',payload=dict(type='item_completed',item=dict(
                      type='UserMessage',content=[dict(type='text',text='original')]))),
                  dict(type='turn_context',timestamp=at,payload=dict(model='model',effort='low'))]
            p.write_text('\n'.join(json.dumps(row) for row in rows)+'\n')
            return str(p)
        run('observe',t,'--owner',self.owner,'--transcript',log(resumed['resume_session']),
            '--launch-prompt','original')
        with self.assertRaisesRegex(ValueError,'session identity'):
            run('observe',t,'--owner',self.owner,
                '--transcript',log('22222222-2222-2222-2222-222222222222'),
                '--launch-prompt','original')
        with self.assertRaises(ValueError):
            run('observe',t,'--owner',self.owner,
                '--transcript',log(resumed['resume_session'],'2000-01-01T00:00:00Z'),
                '--launch-prompt','original')
        with self.assertRaises(ValueError):
            run('bind',t,'--owner',self.owner,'--pane','w1:p4')
        # An arbitrary existing pane cannot be registered as a trusted helper.
        with self.assertRaisesRegex(ValueError,'creation receipt'):
            run('helper',t,'--owner',self.owner,'--pane','w1:p5','--terminal-id','term5',
                '--kind','codex','--agent-name','helper')
        current=tasks.read_task(self.root,t); current['state']='running'
        tasks.save_task(self.root,current)
        opened=run('helper-open',t,'--owner',self.owner,'--herdr-session','fixture')['helper']
        native=next(p for p in self.world.panes if p['pane_id']==opened['pane'])
        native.update(agent='codex',name='helper',agent_status='idle')
        run('helper',t,'--owner',self.owner,'--pane',opened['pane'],'--terminal-id',opened['terminal_id'],
            '--kind','codex','--agent-name','helper')
        self.assertEqual(len(tasks.read_task(self.root,t)['attempts'][-1]['helpers']),1)

    def test_adoption_is_read_only_until_explicit_flag(self):
        r=copy.deepcopy(self.record); r['attempts'][0].pop('terminal_id')
        selected=self.select(r)
        self.assertEqual(selected[0]['terminal_id'],'term2')
        self.assertTrue(selected[0]['adoption'])
        self.assertNotIn('terminal_id',tasks.read_task(self.root,r['id'])['attempts'][0])
        args=tasks.parser().parse_args(['closable','--owner',self.owner,
                                     '--herdr-session','fixture','--adopt'])
        self.assertFalse(tasks.run(args,self.root)['read_only'])
        adopted=tasks.read_task(self.root,r['id'])
        self.assertEqual(adopted['attempts'][0]['terminal_id'],'term2')
        self.assertEqual(adopted['history'][-1]['adoption']['agent'],'worker')
        for field,value in [('name','other'),('agent','claude'),('agent',None),('agent_status','working')]:
            p=copy.deepcopy(self.panes);p[1][field]=value
            self.assertEqual(self.select(r,p),[])
        r['owner']='/fixture/socket#w9:p1'
        self.assertEqual(self.select(r)[0]['reason'],'orphan')
        self.assertEqual(self.select(r,self.panes+[dict(pane_id='w9:p1')]),[])

    def test_missing_observation_and_supervision_pause(self):
        r=copy.deepcopy(self.record); a=r['attempts'][0]
        a['observed_model']=a['observed_effort']=None
        r['state']='cancelled'
        self.assertEqual(len(self.select(r)),1)
        r['state']='needs-user'; r.pop('envelope_receipt')
        a['native_session']='11111111-1111-1111-1111-111111111111'
        self.assertEqual(self.select(r),[])
        r['owner']='/fixture/socket#w9:p1'
        self.assertEqual(self.select(r),[])  # An orphan is not proof of completion.
        r['owner']=self.owner
        self.select(r)
        args=tasks.parser().parse_args(['settle',r['id'],'--owner',self.owner,
            '--note','No background jobs remain','--evidence','inspected worker completion'])
        tasks.run(args,self.root)
        r=tasks.read_task(self.root,r['id'])
        self.assertEqual(len(self.select(r)),1)
        p=copy.deepcopy(self.panes);p[1]['agent_status']='working'
        self.assertEqual(self.select(r,p),[])
        r['attempts'][0]['native_session']='invalid'
        self.assertEqual(self.select(r),[])

    def test_same_live_pane_reuse_chain_is_not_ambiguous(self):
        r=copy.deepcopy(self.record)
        second=copy.deepcopy(r['attempts'][0]); second.update(number=2,reuse=True)
        second.pop('terminal_id'); r['attempts'].append(second)
        self.assertEqual(self.select(r)[0]['attempt'],2)
        legacy=copy.deepcopy(r);legacy['attempts'][0].pop('route')
        legacy['attempts'][1]['route']='herdr'
        self.assertEqual(self.select(legacy)[0]['attempt'],2)
        for field,value in [('reuse',False),('kind','claude'),('agent','other'),
                            ('route','hc'),('terminal_id','different'),('number',1)]:
            bad=copy.deepcopy(r);bad['attempts'][1][field]=value
            self.assertEqual(self.select(bad),[])
        p=copy.deepcopy(self.panes);p[1]['terminal_id']='replacement'
        self.assertEqual(self.select(r,p),[])

    def test_each_independent_inventory_gate(self):
        self.assertEqual(len(self.select()),1)
        r=copy.deepcopy(self.record);r['owner']='/other/socket#w9:p1'
        self.assertEqual(self.select(r),[])  # M01: absent owner on ANOTHER socket.
        with self.assertRaisesRegex(ValueError,'ambiguous pane inventory'):
            self.select(panes=self.panes+[self.panes[1]])  # M08
        # M03: caller is not also a ledger controller.
        r=copy.deepcopy(self.record);r['owner']='/fixture/socket#w9:p1'
        r['attempts'][0].update(pane='w1:p1',terminal_id='term1')
        p=copy.deepcopy(self.panes);p[0].update(agent='codex',name='worker',agent_status='idle')
        self.assertEqual(self.select(r,p),[])
        # M02: protect a controller other than the caller, even if misbound.
        r['attempts'][0].update(pane='w8:p1',terminal_id='term8')
        p=self.panes+[dict(pane_id='w8:p1',terminal_id='term8',agent='codex',name='worker',agent_status='idle')]
        controller=dict(id='b'*16,owner='/fixture/socket#w8:p1',state='running',attempts=[],history=[])
        self.assertEqual(self.select(r,p,others=[controller]),[])
        # M16: agent get sees replacement or work AFTER the pane-list snapshot.
        for field,value in [('terminal_id','replaced'),('agent','claude'),('agent_status','working')]:
            agents=copy.deepcopy(self.panes);agents[1][field]=value
            (self.root/'agents').write_text(json.dumps(agents))
            self.assertEqual(self.select(),[])
        (self.root/'agents').unlink()
        # M15: do not use a later idle read to erase a working/changed pane snapshot.
        (self.root/'agents').write_text(json.dumps(self.panes))
        for field,value in [('terminal_id','replaced'),('agent','claude'),('agent_status','working')]:
            panes=copy.deepcopy(self.panes);panes[1][field]=value
            self.assertEqual(self.select(panes=panes),[])
        (self.root/'agents').unlink()

    def test_hc_path_resume_guards_and_unknown_profile(self):
        self.world.proof['method']='hc-foreground-ancestry'
        def run(*args):
            if args[0] == 'new': args += tuple(legacy_new_args(self.root, self.owner))
            return tasks.run(tasks.parser().parse_args(args),self.root)
        t=run('new','--linear-waiver','Owner fixture waiver','--owner',self.owner,'--cwd',str(self.trusted_repo()),'--topic','fixture',
              '--scope','test','--acceptance','works')['task']['id']
        plan=self.root/'hc-plan.json'
        plan.write_text(json.dumps(dict(route='hc',harness='codex',profile='common',
            launch_ready=True,argv=['codex','--no-daemon'],env_set={},env_unset=[])))
        common=['--owner',self.owner,'--kind','codex','--model','model','--effort','low',
                '--profile','common','--route','hc','--reason','test']
        run('attempt',t,*common,'--plan',str(plan))
        original=tasks.read_task(self.root,t); original['state']='retry'
        a=original['attempts'][0]
        a.update(observed_session='11111111-1111-1111-1111-111111111111',
                 observed_model='model',observed_effort='low',
                 original_launch_request={'prompt':'original'})
        tasks.save_task(self.root,original)
        # Plan line 231 / L13: the closed suffix grammar refuses a Codex suffix at every ingress.
        with self.assertRaisesRegex(ValueError,'launch suffixes must be empty'):
            run('attempt',t,*common,'--reuse-agent','--launch-options','["--other"]')
        # M12: a refused observation's session is not valid resume evidence.
        for field,value in [('observed_model',None),('observed_effort','high')]:
            bad=copy.deepcopy(original);bad['attempts'][0][field]=value
            tasks.save_task(self.root,bad)
            resumed=run('attempt',t,*common,'--reuse-agent')['attempt']
            self.assertIsNone(resumed['resume_session'])
        native=copy.deepcopy(original);native['state']='needs-user'
        native['attempts'][0].update(observed_model=None,observed_effort=None)
        tasks.save_task(self.root,native)
        with self.assertRaisesRegex(ValueError,'native session UUID'):
            run('settle',t,'--owner',self.owner,'--note','finished','--evidence','completion')
        session_id='33333333-3333-3333-3333-333333333333'
        run('settle',t,'--owner',self.owner,'--session-id',session_id,
            '--note','finished; no background work','--evidence','native session metadata')
        self.assertEqual(run('attempt',t,*common,'--reuse-agent')['attempt']['resume_session'],session_id)
        tasks.save_task(self.root,original)
        run('attempt',t,*common,'--reuse-agent')
        launch=run('launch-command',t,'--owner',self.owner,'--prompt','hello')
        self.assertIn('PATH',launch['env_set'])
        self.assertEqual(launch['env_set']['PATH'],os.environ['PATH'])
        import shlex
        self.assertIn('PATH='+os.environ['PATH'],shlex.split(launch['command']))
        corrupt=tasks.read_task(self.root,t);corrupt['attempts'][-1]['resume_session']='not-a-uuid'
        tasks.save_task(self.root,corrupt)
        with self.assertRaisesRegex(ValueError,'UUID'):
            run('launch-command',t,'--owner',self.owner,'--prompt','hello')
        # D8: derive the old profile from the snapshot, or explicitly retain unknown.
        legacy=copy.deepcopy(original);legacy['attempts'][0].pop('profile')
        tasks.save_task(self.root,legacy)
        changed=list(common);changed[changed.index('--profile')+1]='dev'
        with self.assertRaisesRegex(ValueError,'profile'):
            run('attempt',t,*changed,'--reuse-agent')
        legacy['attempts'][0]['launch_plan'].pop('profile')
        tasks.save_task(self.root,legacy)
        self.assertIsNone(run('attempt',t,*changed,'--reuse-agent')['attempt']['profile'])

    def test_helper_cannot_claim_existing_pane_or_controller(self):
        r=self.codex_record(copy.deepcopy(self.record));r['state']='running'
        r['attempts'][0]['helpers']=[dict(pane=p,terminal_id=t,kind='shell',
            creation_receipt={'result':{'pane':{'pane_id':p,'terminal_id':t}}})
            for p,t in [('w1:p1','term1'),('w1:p2','term2'),('w1:p5','term5')]]
        self.select(r)
        def register(pane,terminal,*extra):
            args=tasks.parser().parse_args(['helper',r['id'],'--owner',self.owner,
                '--pane',pane,'--terminal-id',terminal,'--kind','codex',*extra])
            return tasks.run(args,self.root)
        for pane,terminal in [('w1:p1','term1'),('w1:p2','term2')]:
            with self.assertRaisesRegex(ValueError,'controller or worker'):
                register(pane,terminal,'--agent-name','helper')
        with self.assertRaisesRegex(ValueError,'live agent name'):
            register('w1:p5','term5')
        with self.assertRaisesRegex(ValueError,'creation receipt'):
            register('w1:p5','changed','--agent-name','helper')
        with self.assertRaisesRegex(ValueError,'creation receipt'):
            register('w1:p6','term6','--agent-name','helper')
        # Unconfirmed legacy helper registrations never authorize destruction.
        r=copy.deepcopy(self.record)
        r['attempts'][0]['helpers']=[dict(pane='w1:p3',terminal_id='term3',kind='claude',agent='helper')]
        p=self.panes+[dict(pane_id='w1:p3',terminal_id='term3',name='helper',agent='claude',agent_status='idle')]
        self.assertEqual({c['pane'] for c in self.select(r,p)}, {'w1:p2'})


    def test_missing_live_terminal_cannot_be_adopted(self):
        r=copy.deepcopy(self.record); r['attempts'][0].pop('terminal_id')
        self.assertEqual(len(self.select(r)),1)
        panes=copy.deepcopy(self.panes); panes[1].pop('terminal_id')
        self.assertEqual(self.select(r,panes),[])
        args=tasks.parser().parse_args(['closable','--owner',self.owner,
                                     '--herdr-session','fixture','--adopt'])
        self.assertEqual(tasks.run(args,self.root)['candidates'],[])
        self.assertNotIn('terminal_id',tasks.read_task(self.root,r['id'])['attempts'][0])

    def test_every_needs_user_entry_requires_fresh_settle(self):
        def run(*args):
            if args[0] == 'new': args += tuple(legacy_new_args(self.root, self.owner))
            return tasks.run(tasks.parser().parse_args(args),self.root)
        for transition in ('needs-user','retry'):
            with self.subTest(transition=transition):
                r=copy.deepcopy(self.record); r.update(state='needs-user',max_attempts=1)
                r['attempts'][0]['native_session']='11111111-1111-1111-1111-111111111111'
                self.select(r)
                run('settle',r['id'],'--owner',self.owner,'--note','complete','--evidence','checked')
                self.assertEqual(len(self.select(tasks.read_task(self.root,r['id']))),1)
                run('update',r['id'],'--owner',self.owner,'--state','running','--note','resume','--evidence','resumed')
                run('update',r['id'],'--owner',self.owner,'--state',transition,'--note','pause','--evidence','paused')
                current=tasks.read_task(self.root,r['id'])
                self.assertEqual(current['state'],'needs-user')
                self.assertFalse(current['worker_settled'])
                self.assertEqual(self.select(current),[])
                run('settle',r['id'],'--owner',self.owner,'--note','new completion','--evidence','rechecked')
                self.assertEqual(len(self.select(tasks.read_task(self.root,r['id']))),1)

    def test_new_attempt_discards_previous_settle(self):
        def run(*args):
            if args[0] == 'new': args += tuple(legacy_new_args(self.root, self.owner))
            return tasks.run(tasks.parser().parse_args(args),self.root)
        t=run('new','--linear-waiver','Owner fixture waiver','--owner',self.owner,'--cwd',str(self.trusted_repo()),'--topic','fixture',
              '--scope','test','--acceptance','works')['task']['id']
        common=['--owner',self.owner,'--kind','codex','--model','model','--effort','low',
                '--profile','common','--route','herdr1','--reason','test']
        run('attempt',t,*common)
        run('update',t,'--owner',self.owner,'--state','needs-user','--note','pause')
        run('settle',t,'--owner',self.owner,'--session-id','11111111-1111-1111-1111-111111111111',
            '--note','complete','--evidence','checked')
        self.assertTrue(tasks.read_task(self.root,t)['worker_settled'])
        current=run('attempt',t,*common)['task']
        self.assertFalse(current.get('worker_settled'))
        self.assertEqual(len(current['attempts']),2)

    def test_helper_open_and_settle_require_correct_state_and_socket(self):
        def run(command):
            return tasks.run(tasks.parser().parse_args([command,self.record['id'],'--owner',self.owner,
                *(['--herdr-session','fixture'] if command=='helper-open' else
                  ['--session-id','11111111-1111-1111-1111-111111111111','--note','finished','--evidence','checked'])]),self.root)
        r=self.codex_record(copy.deepcopy(self.record)); r.update(state='running'); self.select(r)
        with self.assertRaisesRegex(ValueError,'settle requires'): run('settle')
        (self.root/'socket').write_text('/different/socket')
        with self.assertRaises(ValueError): run('helper-open')
        self.assertNotIn('pane split',(self.root/'calls').read_text())
        (self.root/'socket').write_text('/fixture/socket')
        run('helper-open')
        self.assertEqual(sum(c[3:5]==['workspace','create'] for c in self.world.calls),1)
        self.assertEqual(sum(c[3:5]==['tab','create'] for c in self.world.calls),1)
        self.assertFalse(any(c[3:5]==['pane','split'] for c in self.world.calls))
        for state in ('needs-user','accepted','cancelled','reviewing'):
            r['state']=state; tasks.save_task(self.root,r)
            before=(self.root/'calls').read_text()
            with self.assertRaisesRegex(ValueError,'active attempt'): run('helper-open')
            self.assertEqual(before,(self.root/'calls').read_text())

    def test_plan_validation_at_reservation_and_launch(self):
        def run(*args):
            if args[0] == 'new': args += tuple(legacy_new_args(self.root, self.owner))
            return tasks.run(tasks.parser().parse_args(args),self.root)
        t=run('new','--linear-waiver','Owner fixture waiver','--owner',self.owner,'--cwd',str(self.trusted_repo()),'--topic','fixture',
              '--scope','test','--acceptance','works')['task']['id']
        plan=self.root/'plan.json'
        good=dict(route='herdr1',harness='codex',launch_ready=True,
                  argv=['codex'],env_set={},env_unset=[])
        common=['--owner',self.owner,'--kind','codex','--model','model','--effort','low',
                '--profile','common','--route','herdr1','--reason','test','--plan',str(plan)]
        for key,value in [('harness','claude'),('launch_ready',False)]:
            bad=dict(good); bad[key]=value; plan.write_text(json.dumps(bad))
            with self.assertRaisesRegex(ValueError,'ready plan'): run('attempt',t,*common)
            self.assertEqual(tasks.read_task(self.root,t)['attempts'],[])
        plan.write_text(json.dumps(good)); run('attempt',t,*common)
        original=tasks.read_task(self.root,t)
        self.assertIn('codex',run('launch-command',t,'--owner',self.owner,'--prompt','hello')['argv'])
        # Persisted legacy/corrupt snapshots must still be checked at launch.
        for key,value in [('harness','claude'),('launch_ready',False)]:
            bad=copy.deepcopy(original); bad['attempts'][0]['launch_plan'][key]=value
            tasks.save_task(self.root,bad)
            with self.assertRaisesRegex(ValueError,'recorded ready profile plan'):
                run('launch-command',t,'--owner',self.owner,'--prompt','hello')

    def test_read_only_cli_never_creates_or_changes_lock(self):
        self.select()
        argv=['closable','--owner',self.owner,'--herdr-session','fixture']
        lock=self.root/'.lock'
        with patch.dict(os.environ,COS_STATE_DIR=str(self.root)):
            with contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(tasks.main(argv),1)
            self.assertFalse(lock.exists())
            lock.touch(); lock.chmod(0o640)
            before=lock.stat()
            ledger=(self.root/self.record['id']/'task.json').read_bytes()
            with patch.object(tasks.fcntl,'flock',wraps=fcntl.flock) as flock:
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(tasks.main(argv),0)
                self.assertEqual(flock.call_args.args[1] & ~tasks.fcntl.LOCK_NB,fcntl.LOCK_SH)
            self.assertEqual(len(json.loads(output.getvalue())['candidates']),1)
            after=lock.stat()
            self.assertEqual((before.st_mode,before.st_mtime_ns,before.st_ctime_ns),
                             (after.st_mode,after.st_mtime_ns,after.st_ctime_ns))
            self.assertEqual(ledger,(self.root/self.record['id']/'task.json').read_bytes())

if __name__ == '__main__': unittest.main()
