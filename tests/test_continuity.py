"""Offline work continuity, scope and non-disclosure contracts."""
import json
from email.message import Message
from pathlib import Path
import unittest
from unittest.mock import patch

from aihub import api, collaboration_api, continuity as work, trace_history as trace
import test_workcenter as fixtures
import test_trace_history as trace_fixtures
import test_collaboration as task_fixtures


class ContinuityTests(unittest.TestCase):
    setUp = fixtures.WorkcenterTests.setUp
    export = trace_fixtures.TraceHistoryTests.export
    sync = trace_fixtures.TraceHistoryTests.sync
    file = fixtures.WorkcenterTests.file
    scan = fixtures.WorkcenterTests.scan
    call = task_fixtures.CollaborationTests.call
    heartbeat = task_fixtures.CollaborationTests.heartbeat
    task = task_fixtures.CollaborationTests.task
    artifact = task_fixtures.CollaborationTests.artifact

    def find(self, group, query='', shared=False, **args):
        result = work.search(self.cfg, dict(group=group, query=query, **args), shared_only=shared)
        self.assertEqual(result['workspace_root'], str(self.root))
        self.assertEqual(result['access'], 'shared' if shared else 'desktop')
        return result['groups'][group]

    def test_distinct_file_references_and_private_conversations(self):
        path = self.root/'Wide  Angle.mov'
        self.export('first', path, 'Find the Milky Way')
        self.export('second', path, 'and then continue')
        self.sync()
        rows = self.find('files', 'angle')
        self.assertEqual(rows['total'], 1)
        self.assertEqual(rows['items'][0]['links'], 2)
        self.assertEqual(rows['items'][0]['path'], str(path))
        self.assertEqual(self.find('files','angle',True)['total'],0)
        private = self.find('sessions','milky')
        self.assertEqual(private['total'],1)
        self.assertNotIn('Milky Way', str(private))
        self.assertEqual(self.find('sessions','milky',True)['total'],0)
        key=private['items'][0]['id']
        revision=trace.detail(self.cfg,key)['revision']
        trace.share(self.cfg,key,revision,True)
        refs=[dict(group='sessions',id=key,revision=revision),dict(group='files',path=str(path))]
        self.assertEqual(self.find('files','angle',True)['items'][0]['links'],1)
        self.assertTrue(self.find('sessions','milky',True)['items'][0]['shared'])
        self.assertEqual(work.verify_refs(self.cfg,{'refs':refs})['revoked'],[])
        trace.share(self.cfg,key,revision,False)
        self.assertEqual(work.verify_refs(self.cfg,{'refs':refs})['revoked'],[0,1])
        trace.share(self.cfg,key,revision,True)
        self.export('first',path,'A different Milky Way')
        self.sync()
        self.assertEqual(self.find('sessions','milky',True)['total'],0)
        self.assertEqual(self.find('files','angle',True)['total'],0)

    def test_query_boundaries_and_no_implicit_indexing(self):
        for body in ({'size':6},{'group':'files','size':31},{'group':'n/a'},{'query':'x'*301},
                     {'query':'line\nbreak'},{'page':False},{'page':100001},{'client_id':'inject'},
                     {'shared_only':False},{'group':{}},{'query':None}):
            with self.subTest(body=body), self.assertRaises(ValueError):
                work.search(self.cfg,body)
        with self.assertRaises(ValueError):
            work.search(self.cfg,{'query':' '},shared_only=True)
        with self.assertRaises(ValueError):
            work.verify_refs(self.cfg,{'refs':[{'group':'tasks'}]*9})
        with patch.object(trace,'start',side_effect=AssertionError),patch.object(trace,'adapters',return_value={}):
            self.assertEqual(self.find('sessions')['total'],0)
            self.assertFalse(work.status(self.cfg)['job'])
            self.assertFalse(trace._path(self.cfg).exists())

    def test_unshared_deleted_and_stale_references_are_never_accepted(self):
        self.export('one',self.root/'a.png','private word')
        self.sync()
        key=self.find('sessions')['items'][0]['id']
        with trace._db(self.cfg) as db:
            db.execute("UPDATE sessions SET shared=revision,indexed='' WHERE key=?",(key,))
            db.execute("INSERT INTO files VALUES(?,?,?,?,?)",(key,'b',str(self.root/'.env'),'created',''))
        self.assertEqual(self.find('sessions','private')['total'],0)
        self.assertEqual(self.find('sessions','short',True)['total'],0)
        self.assertEqual(self.find('files')['total'],0)
        with trace._db(self.cfg) as db:
            db.execute('UPDATE sessions SET indexed=revision WHERE key=?',(key,))
        self.assertEqual(self.find('files','.env')['total'],0)
        self.assertEqual(work._safe_name(str(self.root/'credentials.json')),'')
        self.assertNotIn('sensitive-value',work._label('password=sensitive-value'))

    def test_unregistered_project_with_tasks_is_resumable_without_auto_registration(self):
        self.heartbeat('one')
        self.task(False)
        group=self.find('projects','Project')
        self.assertEqual(group['total'],1)
        self.assertFalse(group['items'][0]['registered'])
        self.assertEqual(group['items'][0]['tasks'],1)
        self.assertEqual(work.workcenter.list_projects(self.cfg)['total'],0)

    def test_status_reports_metadata_never_a_lease_or_message(self):
        self.heartbeat('one')
        self.task()
        self.export('one',self.root/'clip.mov','private message')
        self.sync()
        state=work.status(self.cfg)
        self.assertEqual(state['task_counts']['active'],1)
        self.assertEqual(state['recent_clients'][0]['tool'],'codex')
        self.assertEqual(next(r for r in state['sources'] if r['tool']=='exchange')['indexed'],1)
        self.assertNotIn('private message',str(state))
        self.assertNotIn(self.lease['lease_token'],str(state))
        self.assertNotIn('untrusted text',str(self.find('tasks')))

    def test_empty_native_record_keeps_its_position_without_claiming_an_excerpt(self):
        with trace._db(self.cfg) as db:
            key,revision,_=trace._save_meta(db,'codex',{'id':'empty','title':'Stub','updated_at':1},'scan')
            trace._save_detail(db,key,revision,dict(transcript_state='native',messages=[],truncated=True))
        row=self.find('sessions','Stub')['items'][0]
        self.assertTrue(row['ready'])
        self.assertEqual(row['status'],'metadata_only')

    def test_memory_must_be_approved_and_stays_scoped_to_workspace(self):
        self.heartbeat('one')
        self.task()
        source=self.artifact()
        m=self.call('memory_propose',title='camera',content='long lens only',scope='project',
                    project='Project',source_artifact_id=source['id'])
        refs=[dict(group='memories',id=m['id'])]
        self.assertEqual(self.find('memories','lens')['total'],0)
        self.assertEqual(work.verify_refs(self.cfg,dict(refs=refs))['revoked'],[0])
        self.call('memory_review',memory_id=m['id'],status='approved')
        rows=self.find('memories','lens',True)
        self.assertEqual(rows['total'],1)
        self.assertNotIn('long lens only',str(rows))
        other=self.base/'other'
        other.mkdir()
        cfg=dict(self.cfg,ai_root=str(other))
        self.assertEqual(work.search(cfg,{'group':'memories'})['groups']['memories']['total'],0)
        self.assertEqual(work.verify_refs(cfg,dict(refs=refs))['revoked'],[0])
        self.assertEqual(work.verify_refs(self.cfg,dict(refs=refs))['revoked'],[])
        self.call('memory_review',memory_id=m['id'],status='retired')
        self.assertEqual(work.verify_refs(self.cfg,dict(refs=refs))['revoked'],[0])

    def test_api_is_post_only_and_rejects_stale_workspace_before_checks(self):
        def request(action, data, method='POST'):
            return api.dispatch(None,self.cfg,method,'/api/continuity/'+action,{},data)[0]
        root=dict(_workspace_root=str(self.root))
        self.assertEqual(request('status',root),200)
        self.assertEqual(request('search',dict(root,group='memories')),200)
        self.assertEqual(request('verify-refs',dict(root,refs=[])),200)
        self.assertNotEqual(request('status',root,'GET'),200)
        with patch.object(work,'connections') as probe:
            self.assertEqual(request('connections',{}),409)
            self.assertEqual(request('connections',dict(_workspace_root=str(self.base))),409)
            self.assertEqual(request('connections',dict(root,url='http://invalid')),400)
            probe.assert_not_called()

    def test_mcp_keyword_and_shared_revision_required(self):
        self.heartbeat('one')
        self.export('one',self.root/'film.png','needle')
        self.sync()
        def invoke(**kw):
            return collaboration_api.execute(self.cfg,'work_search',dict(client_id='one',**kw),actor='mcp')
        with self.assertRaises(ValueError):
            invoke(group='sessions',query=' ')
        with self.assertRaises(ValueError):
            invoke(group='sessions',query='needle',shared_only=False)
        self.assertEqual(invoke(group='sessions',query='needle')['groups']['sessions']['total'],0)
        key=self.find('sessions')['items'][0]['id']
        trace.share(self.cfg,key,trace.detail(self.cfg,key)['revision'],True)
        result=invoke(group='sessions',query='needle')
        self.assertEqual(result['groups']['sessions']['total'],1)
        self.assertNotIn('needle',str(result))
        self.assertNotIn('messages',str(result))

    def test_catalog_is_bounded_does_not_return_document_text(self):
        self.file('Project/moonlight.md','this body should never be returned')
        self.scan()
        data=work.search(self.cfg,dict(query='moonlight'))
        self.assertEqual(list(data['groups']),list(work.GROUPS))
        self.assertEqual(data['groups']['documents']['total'],1)
        self.assertNotIn('this body',str(data))
        self.assertNotIn('unavailable',{x['state'] for x in data['groups'].values()})
        with patch.object(work.workcenter,'index_ready',return_value=False):
            self.assertEqual(self.find('projects')['state'],'building')

    def test_one_broken_source_does_not_hide_everything(self):
        self.heartbeat('one')
        self.task(False)
        trace._path(self.cfg).write_bytes(b'broken index')
        data=work.search(self.cfg,dict(query='任务'))
        self.assertEqual(data['groups']['sessions']['state'],'unavailable')
        self.assertEqual(data['groups']['files']['state'],'unavailable')
        self.assertEqual(data['groups']['tasks']['total'],1)
        self.assertIn('sessions',work.status(self.cfg)['unavailable'])

    def test_connections_use_only_a_fixed_loopback_identity(self):
        with patch.object(work.http.client,'HTTPConnection') as create:
            con=create.return_value
            response=con.getresponse.return_value
            response.headers=Message()
            response.headers['Content-Type']='application/json; charset=utf-8'
            response.status=200
            response.read.return_value=b'{"app_id":"zhiqun.agent-room","protocol_version":4,"version":"0.8.0","secret":"never"}'
            self.assertEqual(work._room(),dict(state='identified',version='0.8.0'))
            create.assert_called_once_with('127.0.0.1',8765,timeout=1)
            con.request.assert_called_once_with('GET','/.well-known/agent-room',headers={'Accept':'application/json'})
            con.close.assert_called_once()
            for bad in (b'[]', b'x'*4100, b'{"app_id":"different"}', b'{"version":false}'):
                response.read.return_value=bad
                self.assertEqual(work._room(),dict(state='unverified'))
            response.status=302
            self.assertEqual(work._room()['state'],'unverified')
            con.request.side_effect=ConnectionRefusedError()
            self.assertEqual(work._room()['state'],'unreachable')

    def test_local_cli_is_only_a_path_not_a_published_capability(self):
        script=self.file('tools/aihub_mcp.py','never execute or read',base=self.data.parent)
        with patch('aihub.harness_discovery.conventional_cli_paths',return_value={}),\
                patch('aihub.harness_discovery._local_drive',return_value=True):
            hints=work.local_interfaces()
            self.assertEqual(len(hints),1)
            self.assertEqual(hints[0]['source_path'],str(script))
            self.assertNotIn('never execute',str(hints))
            self.assertTrue(hints[0]['discovery_only'])
            self.assertFalse(hints[0]['queue_eligible'])
            self.assertFalse(hints[0]['published'])
            self.assertEqual(self.find('capabilities','aihub',True)['total'],0)
            with patch.object(work.capabilities,'execute',return_value={'interfaces':[]}):
                code,_,body=api.dispatch(None,self.cfg,'GET','/api/capabilities/discover',{},None)
                self.assertEqual(code,200)
                self.assertEqual(json.loads(body)['interfaces'],hints)
        with patch('aihub.harness_discovery._local_drive',return_value=False):
            self.assertEqual(work.local_interfaces(),[])

    def test_connections_strip_native_paths_and_do_not_register_candidates(self):
        candidate=dict(id='antigravity', name='Antigravity', executable='do not leak',
                       running=True,evidence_sources=['running_process'])
        with patch('aihub.harness_discovery.discover',return_value=dict(items=[candidate],limited=False,truncated=False)),\
                patch.object(work,'_room',return_value=dict(state='unreachable')),\
                patch.object(Path,'home',return_value=self.base),patch.object(work.harnesses,'save') as save:
            data=work.connections(self.cfg)
            self.assertNotIn('do not leak',str(data))
            self.assertEqual(data['detected'][0]['tool'],'antigravity')
            self.assertFalse(data['skill_present'])
            save.assert_not_called()
