"""Replay terminal markers and synthetic ballots offline, never a live CLI."""
import json
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import panel as p
import review_cli as cli
from submission import blind


def vote(n=20):
    return dict(scores=[n,16,9,8,11,5,6],strength="basis",objection="critique",
                test="compare",fatal=False,confidence="medium",revision="unchanged")


def synthetic_cli(output, code=1, err=b'', timeout=False):
    """Use the real stdout/stderr and parse paths without spawning a process."""
    class Fake:
        def __init__(self,cmd,**opts):
            self.returncode=code
            self.pid=12345
            opts['stdout'].write(output)
            opts['stderr'].write(err)
        def communicate(self,**opts):
            if timeout:
                raise subprocess.TimeoutExpired('fake',opts['timeout'])
        def wait(self):
            return self.returncode
    with patch.object(cli,'command',return_value=([],b'',b'')),patch.object(cli,'env_for',return_value={}), \
         patch.object(cli.subprocess,'Popen',Fake),patch.object(cli.os,'killpg'):
        return cli.run('opus','demo',['C01'])


class TerminalStatus(unittest.TestCase):
    def test_refusal_even_when_subtype_success_or_simultaneous_transport_error(self):
        raw=b'{"type":"result","subtype":"success","is_error":true,"stop_reason":"refusal"}'
        for code in (0,1):
            with self.subTest(code=code),self.assertRaises(cli.ReviewRefusal):
                synthetic_cli(raw,code,err=b'429 rate limit')
        with self.assertRaises(cli.ReviewRefusal):
            synthetic_cli(b'{}',1,err=b'refusal')
        with self.assertRaises(cli.ReviewRefusal):
            synthetic_cli(b'broken',0,err=b'model refused')
        with self.assertRaises(cli.ReviewRefusal):
            synthetic_cli(raw,timeout=True)

    def test_provider_refusal_variants(self):
        for name,raw in [
            ('neon',b'{"event":"result","result":{"status":"FAILED","finishReason":"SAFETY"}}'),
            ('neon',b'{"event":"result","result":{"promptFeedback":{"blockReason":"PROHIBITED_CONTENT"}}}'),
            ('astra',b'{"error":{"code":"content_policy_violation"}}'),
            ('astra',b'{"type":"refusal"}'),
            ('astra',b'{"refusal":"declined"}'),
            ('fable',b'{"is_error":true,"result":"API Error: content_filter"}'),
            ('opus',b'{"result":"I cannot assist with that request."}'),
        ]:
            with self.subTest(name=name,raw=raw),self.assertRaises(cli.ReviewRefusal):
                cli.parse(name,raw)
        payload={'C01':dict(vote(),strength="a study of refusal rates")}
        self.assertEqual(cli.parse('astra',json.dumps(payload).encode()),payload)

    def test_transport_failures_are_retryable(self):
        for raw,err,timeout,reason in [
            (b'{"is_error":true,"result":"API Error: 502"}',b'',False,'502'),
            (b'',b'connection refused',False,'실행 오류'),
            (b'',b'429 rate limit',False,'호출 한도'),
            (b'',b'',True,'40분'),
        ]:
            with self.subTest(reason=reason),self.assertRaisesRegex(cli.ReviewError,reason) as m:
                synthetic_cli(raw,err=err,timeout=timeout)
            self.assertNotIsInstance(m.exception,cli.ReviewRefusal)


class Retry(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder=Path(folder.name)
        self.candidates={cid:dict(title=cid,question="q",evidence="9/10",limits="unknown",
                                  overlap="none",request="compare",source="local",owner="team")
                         for cid in ('C01','C02','C03')}
        self.candidates['C01']['track']='method'
        self.candidates['C03']['track']='resource'
        self.cards=blind(self.candidates)
        wait=patch.object(p,'RETRY_WAIT',0)
        wait.start()
        self.addCleanup(wait.stop)

    def stage(self,runner):
        return p.review_stage(self.folder,'opus',1,self.cards,None,runner)

    def test_observed_cli_refusal_no_retry(self):
        def fake(*args):
            return synthetic_cli(b'{"subtype":"success","is_error":true,"stop_reason":"refusal"}')
        record=self.stage(fake)
        self.assertEqual(len(record['attempts']),1)
        self.assertTrue(record['attempts'][0]['refusal'])
        self.assertNotIn('votes',record)

    def test_same_reviewer_full_retry_only_on_failure(self):
        for failure in (b'{"is_error":true,"result":"API Error: 502"}', b'not-json'):
            calls=[]
            def fake(key,query,ids):
                calls.append((key,query,ids))
                if len(calls)==1:
                    return synthetic_cli(failure,code=int(failure.startswith(b'{')))
                return {cid:vote() for cid in ids}
            result=self.stage(fake)
            self.assertEqual(len(calls),2)
            self.assertEqual(calls[0],calls[1])
            self.assertEqual(calls[0][0],'opus')
            self.assertNotIn('error',result)
            self.assertEqual(len(result['votes']),3)

    def test_only_failed_ids_retried_and_no_raw_errors(self):
        calls=[]
        def fake(key,query,ids):
            calls.append(ids)
            if len(calls)==1:
                return {'C01':vote(25),'C02':dict(vote(),test='private@example.org')}
            return {cid:vote(5) for cid in ids}
        record=self.stage(fake)
        self.assertEqual(calls,[['C01','C02','C03'],['C02','C03']])
        self.assertEqual(record['votes']['C01'],vote(25))
        self.assertEqual(record['votes']['C02'],vote(5))
        self.assertNotIn('private@example.org',str(record))
        self.assertIn('C02 test',record['attempts'][0]['error'])
        self.assertIn('C03 누락',record['attempts'][0]['error'])
        self.assertNotIn('error',record)

    def test_final_refusal_preserves_already_valid_votes(self):
        def fake(key,query,ids):
            if len(ids)==3:
                return {'C01':vote(9),'C02':vote(20),'C03':vote(26)}
            raise cli.ReviewRefusal()
        record=self.stage(fake)
        self.assertEqual(set(record['votes']),{'C01','C02'})
        self.assertTrue(record['attempts'][1]['refusal'])
        self.assertEqual(record['attempts'][1]['ids'],['C03'])
        self.assertIn('C03 scores 1번',record['attempts'][0]['error'])

    def test_changed_caps_retry_only_the_invalid_ballot_with_its_track(self):
        packets = []
        maximum = dict(vote(), scores=[25,20,10,10,15,10,10])
        def fake(key, query, ids):
            packets.append(json.loads(query.splitlines()[-1]))
            response = {cid:maximum for cid in ids}
            if len(packets) == 1:
                response['C03'] = dict(vote(), scores=[20,16,11,8,10,5,5])
            return response
        record = self.stage(fake)
        self.assertEqual(packets, [{'candidates':self.cards}, {'candidates':{'C03':self.cards['C03']}}])
        self.assertEqual(packets[1]['candidates']['C03']['track'], 'resource')
        self.assertIn('C03 scores 3번 허용 범위 0~10점 이탈', record['attempts'][0]['error'])
        self.assertEqual(record['votes'], {cid:maximum for cid in self.cards})

    def test_two_failures_stop_and_exceptions_stay_private(self):
        def fail(*args):
            raise OSError("private@example.org")
        record=self.stage(fail)
        self.assertEqual(len(record['attempts']),2)
        self.assertNotIn('votes',record)
        self.assertIn("OSError",record['error'])
        self.assertNotIn("private@example.org",str(record))
        self.assertNotIn('votes',self.stage(lambda *a:{'extra@example.org':vote()}))

    def test_offline_recount_validates_partial_ballots_without_live_work(self):
        def store(stage,key,record):
            _,model,effort=cli.MODELS[key]
            p.task_path(self.folder,stage,key).write_text(p.dump(dict(record,model=model,effort=effort)))
        partial=self.stage(lambda key,query,ids:{cid:vote(10) for cid in ids if cid!='C02'})
        store(1,'opus',partial)
        store(1,'neon',{'votes':{cid:vote(15) for cid in self.cards}})
        store(1,'astra',{'error':'심사 응답 거절'})
        store(2,'neon',{'votes':{'C01':vote(20),'C03':vote(25)}})
        store(2,'fable',{'votes':{'C02':vote(1)}})
        notes=[]
        with patch.object(p,'wait_files',side_effect=AssertionError('live wait')), \
             patch.object(p,'atomic',side_effect=AssertionError('unexpected write')):
            rounds,errors=p.collect_rounds(self.folder,self.cards,notes)
            p.collect_rounds(self.folder,self.cards,notes)
        self.assertEqual(len(notes),1)
        self.assertEqual(set(rounds[0]['opus']),{'C01','C03'})
        self.assertEqual(set(rounds[1]),{'neon'})
        self.assertIn('거절',errors[0]['astra'])
        self.assertIn('C02',errors[1]['neon'])
        text=p.render('2026-12-28','20261228T0000',self.candidates,rounds,errors,notes)
        self.assertIn('| 2/4 | 72.50 | 72.50 |',text)
        self.assertIn('유효 5/12표',text)
        self.assertIn('1차 반영 3표',text)

    def test_missing_window_can_join_only_at_second_barrier(self):
        launches=[]
        packets=[]
        futures=[]
        joined={}
        def fake(key,query,ids):
            if key=='opus':
                packets.append(json.loads(query.splitlines()[-1]))
                if len(packets)==1:
                    return {'C01':vote(18),'C02':vote(19)}
            return {cid:vote() for cid in ids}
        def launch(folder,key):
            launches.append(key)
            if key=='opus' and launches.count(key)<=2:
                raise cli.ReviewError('심사 창 실행 실패')
            futures.append(pool.submit(p.worker,folder,key,runner=fake,limit=2))
            return '@42'
        with ThreadPoolExecutor(max_workers=4) as pool,patch.object(p,'GRACE',3):
            rounds,errors=p.run_rounds(self.folder,self.candidates,launch=launch,limit=2,joined=joined)
            for future in futures:future.result(timeout=3)
        self.assertEqual(launches.count('opus'),3)
        self.assertNotIn('opus',rounds[0])
        self.assertIn('opus',errors[0])
        self.assertEqual([packet['independent'] for packet in packets],[list(self.cards),['C03']])
        self.assertTrue(all(set(packet)=={'candidates','independent'} for packet in packets))
        self.assertEqual(joined,{'opus':list(self.cards)})
        self.assertEqual(rounds[1]['opus']['C01'],vote(18))
        self.assertFalse(errors[1])
        # If the receipt no longer matches the assignment, it cannot be counted.
        path=p.task_path(self.folder,2,'opus')
        record=p.read(path)
        del record['joined']
        path.write_text(p.dump(record))
        recovered,replay_errors=p.collect_rounds(self.folder,self.cards,[],joined=joined)
        self.assertNotIn('opus',recovered[1])
        self.assertEqual(joined,{})
        self.assertIn('무결성',replay_errors[1]['opus'])

    def test_mixed_revision_and_late_ballot_are_isolated_on_retry(self):
        feedback={'run':True,'own':{'C01':vote()},'joined':['C02','C03'],
                  'others':[{'C01':vote(),'C02':vote(11),'C03':vote(9)}]}
        packets=[]
        def fake(key,query,ids):
            packets.append(json.loads(query.splitlines()[-1]))
            if len(packets)==1:
                return {'C01':vote(20),'C02':vote(21)}
            raise cli.ReviewRefusal()
        record=p.review_stage(self.folder,'opus',2,self.cards,feedback,fake)
        self.assertEqual(packets[0]['peers'],[{'C01':vote()}])
        self.assertEqual(packets[0]['independent'],['C02','C03'])
        self.assertEqual(packets[1],{'candidates':{'C03':self.cards['C03']},'independent':['C03']})
        self.assertEqual(record['joined'],['C02'])
        self.assertEqual(set(record['votes']),{'C01','C02'})
        self.assertTrue(record['attempts'][-1]['refusal'])

    def test_only_one_separate_call_after_refusal_even_on_transport_error(self):
        feedback={'run':True,'own':{},'joined':list(self.cards),'others':[],'after_refusal':True}
        calls=[]
        def fake(key,query,ids):
            calls.append(json.loads(query.splitlines()[-1]))
            raise cli.ReviewError('서버 오류 (502)')
        record=p.review_stage(self.folder,'opus',2,self.cards,feedback,fake)
        self.assertEqual(calls,[{'candidates':self.cards,'independent':list(self.cards)}])
        self.assertTrue(record['attempts'][0]['after_refusal'])
        self.assertNotIn('votes',record)

    def test_partial_refusal_has_its_own_context_and_does_not_block_revisions(self):
        calls={'revisions':[],'independent':[]}
        feedback={'run':True,'own':{'C01':vote(),'C02':vote()},'others':[{'C01':vote(7),'C02':vote(9)}],
                  'joined':['C03'],'after_refusal':True}
        def fake(key,query,ids):
            packet=json.loads(query.splitlines()[-1])
            if 'independent' in packet:
                calls['independent'].append(packet)
                raise cli.ReviewRefusal()
            calls['revisions'].append(packet)
            if len(calls['revisions'])==1:
                return {'C01':vote(11)}
            return {'C02':vote(12)}
        record=p.review_stage(self.folder,'opus',2,self.cards,feedback,fake)
        self.assertEqual(calls['independent'],[{'candidates':{'C03':self.cards['C03']},'independent':['C03']}])
        self.assertEqual([list(a['candidates']) for a in calls['revisions']],[['C01','C02'],['C02']])
        self.assertNotIn('C03',str(calls['revisions']))
        self.assertEqual(record['votes'],{'C01':vote(11),'C02':vote(12)})
        self.assertEqual(record['joined'],[])
        self.assertIn('거절',record['error'])
        self.assertEqual(sum(a.get('after_refusal',False) for a in record['attempts']),1)
        _,model,effort=cli.MODELS['opus']
        p.task_path(self.folder,2,'opus').write_text(p.dump(dict(record,model=model,effort=effort)))
        notes=[]
        scores,errors=p.results(self.folder,2,{'opus':self.cards},None,notes,
                                admissions={'opus':['C03']},after_refusal={'opus'})
        self.assertEqual(scores['opus'],record['votes'])
        self.assertIn('거절',errors['opus'])
        self.assertIn('재시도 1건 중 1건 통과',str(notes))
        self.assertIn('2차 독립 평가 1건 중 0건 통과',str(notes))

    def test_second_round_partial_refusal_keeps_only_verified_new_votes(self):
        feedback={'run':True,'own':{'C01':vote(19)},'others':[{'C01':vote(8)}],
                  'joined':['C02','C03'],'after_refusal':True}
        def fake(key,query,ids):
            if ids==['C01']:
                return {'C01':vote(21)}
            if ids!=['C02','C03']:
                raise AssertionError('unexpected request')
            return {'C02':vote(12),'C03':vote(26)}
        record=p.review_stage(self.folder,'opus',2,self.cards,feedback,fake)
        self.assertEqual(record['joined'],['C02'])
        self.assertEqual(set(record['votes']),{'C01','C02'})
        self.assertEqual(len(record['attempts']),2)
        _,model,effort=cli.MODELS['opus']
        path=p.task_path(self.folder,2,'opus')
        record.update(model=model,effort=effort)
        path.write_text(p.dump(record))
        def read_scores():
            return p.results(self.folder,2,{'opus':self.cards},None,[],
                             admissions={'opus':['C02','C03']},after_refusal={'opus'})
        self.assertEqual(read_scores()[0]['opus'],record['votes'])
        # The independent assignment must be logged exactly once.
        record['attempts'].append(record['attempts'][-1])
        path.write_text(p.dump(record))
        scores,errors=read_scores()
        self.assertNotIn('opus',scores)
        self.assertIn('무결성',errors['opus'])

    def test_two_rounds_isolate_candidates_and_retry_only_once(self):
        calls={}
        launches=[]
        futures=[]
        notes=[]
        joined={}
        def fake(key,query,ids):
            packet=json.loads(query.splitlines()[-1])
            stage=2 if 'peers' in packet or 'independent' in packet else 1
            history=calls.setdefault((key,stage),[])
            history.append((ids,packet))
            if key=='fable':
                raise cli.ReviewRefusal()
            ballot={cid:vote() for cid in ids}
            if key=='opus' and stage==1:
                ballot['C01']=vote(26)
            if key=='astra' and stage==2 and len(history)==1:
                del ballot['C02']
            return ballot
        def launch(folder,key):
            launches.append(key)
            if key=='neon' and launches.count(key)==1:
                raise cli.ReviewError('심사 창 실행 실패')
            futures.append(pool.submit(p.worker,folder,key,runner=fake,limit=2))
            return '@1'
        with ThreadPoolExecutor(max_workers=4) as pool,patch.object(p,'GRACE',3):
            rounds,errors=p.run_rounds(self.folder,self.candidates,launch=launch,limit=2,
                                       notices=notes,joined=joined)
            for future in futures:future.result(timeout=3)
        self.assertEqual(launches.count('neon'),2)
        self.assertEqual(len(calls['fable',1]),1)
        self.assertEqual(len(calls['fable',2]),1)
        self.assertEqual(calls['fable',2][0][1],{'independent':list(self.cards),'candidates':self.cards})
        self.assertEqual(calls['opus',1][1][0],['C01'])
        self.assertEqual(calls['opus',2][0][0],['C01','C02','C03'])
        self.assertEqual(calls['opus',2][0][1]['independent'],['C01'])
        self.assertEqual(joined,{'opus':['C01']})
        self.assertIn('C01 scores',errors[0]['opus'])
        self.assertIn('거절',errors[0]['fable'])
        self.assertEqual(set(errors[1]),{'fable'})
        self.assertIn('거절',errors[1]['fable'])
        self.assertNotIn('fable',rounds[1])
        self.assertEqual(set(rounds[0]['opus']),{'C02','C03'})
        self.assertEqual(set(rounds[1]['opus']),{'C01','C02','C03'})
        self.assertEqual(len(rounds[1]['astra']),3)
        self.assertIn('재시도 1건 중 1건 통과',str(notes))
        ids,packet=calls['astra',2][1]
        self.assertEqual(ids,['C02'])
        self.assertEqual(list(packet['candidates']),ids)
        self.assertEqual(list(packet['first']),ids)
        self.assertEqual([list(v) for v in packet['peers']],[ids,ids])
        for (key,stage),history in calls.items():
            self.assertLessEqual(len(history),2)
            for ids,packet in history:
                self.assertEqual(list(packet['candidates']),ids)
                self.assertEqual(packet['candidates'], {cid:self.cards[cid] for cid in ids})
                if stage==1:
                    self.assertEqual(set(packet),{'candidates'})
                else:
                    existing=set(ids)-set(packet.get('independent',()))
                    self.assertEqual(set(packet.get('first',{})),existing)
                    self.assertTrue(all(set(v)<=existing for v in packet.get('peers',())))
        recovered={}
        with patch.object(p,'wait_files',side_effect=AssertionError('offline wait')), \
             patch.object(p,'atomic',side_effect=AssertionError('offline write')):
            replay=p.collect_rounds(self.folder,self.cards,[],joined=recovered)
        self.assertEqual(replay,(rounds,errors))
        self.assertEqual(recovered,joined)
        p.worker(self.folder,'opus',runner=lambda *a:self.fail("duplicate worker"),limit=2)
        self.assertEqual(len(calls['opus',1]),2)
