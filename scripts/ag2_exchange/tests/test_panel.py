import datetime as dt
import contextlib
from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import tempfile
import unittest
import threading
from unittest.mock import patch

from exchange import Exchange,KST,A,B,dump,atomic
import review_cli as cli
import panel as p
from submission import collect,blind,prompt,missing_teams


DAY = "2026-12-28"
TRACKS = ("discovery", "model", "method", "interpretation", "resource")


def example(title):
    return dict(title=title,question="How many observations support claim "+title+"?",evidence="synthetic count 9/10",
                limits="fictional",overlap="unrelated",request="test selection",source="private_path/notes.md")

def vote(score=20):
    return dict(scores=[score,16,9,8,11,5,6],strength="example",objection="prior comparison",
                test="replicate",fatal=False,confidence="medium",revision="unchanged")

class Panel(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(prefix="ag2-sim-")
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()
        base=self.root/".codex/ag2-exchange"
        for d in ('history','run'):
            (base/d).mkdir(exist_ok=True,parents=True)
        (self.root/"daily_report").mkdir()
        self.box=Exchange(base)
        self.midnight=dt.datetime(2026,12,28,0,tzinfo=KST)
        for role in [A,B]:
            self.box.dirs[role].mkdir(parents=True)
            self.submit(role,[example('a' if role==A else 'b')])
        self.box.publish(self.midnight)
        self.output=self.root/'daily_report/1228.md'

    def submit(self,owner,entries,day=DAY):
        atomic(self.box.dirs[owner]/'candidates.json',dump(dict(for_date=day,candidates=entries)))

    def test_card_validation(self):
        self.submit(A,[example('x')]*4)
        self.submit(B,[example('y')],"2026-12-26")
        self.assertEqual(collect(self.box,DAY)[0],{})
        self.submit(A,[example('x'),example('x'),example('test@example.org')])
        self.assertEqual(len(collect(self.box,DAY)[0]),1)

    def test_optional_tracks_preserve_legacy_cards_and_provenance(self):
        entries = [dict(example(f"idea {i}"), track=track, evidence="미측정")
                   for i, track in enumerate(TRACKS)]
        entries.append(example("earlier work"))
        self.submit(A, entries[:3])
        self.submit(B, entries[3:])
        cards, _ = collect(self.box, DAY)
        self.assertEqual(len(cards), 6)
        self.assertFalse(missing_teams(cards))
        packet = blind(cards)
        by_title = {entry["title"]: entry for entry in entries}
        for cid, card in cards.items():
            original = by_title[card["title"]]
            self.assertEqual(card, dict(original, owner=A if original in entries[:3] else B))
            self.assertEqual(packet[cid], {k:v for k,v in original.items() if k != "source"})
        feedback = {"C01": dict(vote(), strength="Astra and Opus")}
        for query in (prompt(packet), prompt(packet, feedback, [feedback], joined=list(packet)[1:])):
            self.assertEqual(json.loads(query.splitlines()[-1])["candidates"], packet)
            for name in (A, B, "private_path", "owner", '"source"', "Astra", "Opus"):
                self.assertNotIn(name, query)

    def test_invalid_track_or_extra_keys_do_not_discard_valid_neighbors(self):
        for bad in ("", "MODEL", "other", "masked@example.org", A, None, False, 1, [], {}):
            with self.subTest(track=bad):
                self.submit(A, [dict(example("bad"), track=bad),
                                dict(example("extra"), track="model", owner=B), example("legacy")])
                cards, notes = collect(self.box, DAY, teams=(A,))
                self.assertEqual(list(cards.values()), [dict(example("legacy"), owner=A)])
                self.assertNotIn("masked@", str(notes))
        self.submit(A, [dict(example("same"), track="model"), dict(example("same"), track="method"),
                        dict(example("unsafe"), track="method", source="../outside.md")])
        cards, _ = collect(self.box, DAY, teams=(A,))
        self.assertEqual(list(cards.values()), [dict(example("same"), track="model", owner=A)])

    def test_no_early_review(self):
        def forbidden(*args):self.fail("unexpected launch")
        early = dt.datetime(2026, 12, 26, 23, 59, 59, tzinfo=KST)
        self.assertEqual(p.daily(self.box,early,launch=forbidden),"not_due")
        self.assertEqual(list(self.output.parent.iterdir()),[])

    def test_frozen_report_and_receipts_are_read_without_rescoring(self):
        old = dt.datetime(2026, 12, 27, tzinfo=KST)
        folder = self.box.base / "run/20261227"
        folder.mkdir()
        out = self.output.with_name("1227.md")
        text = "기존 보고서 · 실증 근거 (15) · 추가 연구 실현 가능성 (5)\n"
        p.publish_final(self.box, folder, out, "2026-12-27", text)
        receipt = self.box.history / "20261227.ready"
        record = p.task_path(folder, 1, "opus")
        atomic(record, dump({"votes":{"C01":dict(vote(), scores=[25,20,15,15,10,10,5])}}))
        saved = {path:path.read_bytes() for path in
                 (out, folder / "final.md", folder / "finished.json", receipt, record)}
        with patch.object(p, "render", side_effect=AssertionError("old votes rescored")), \
             patch.object(p, "atomic", side_effect=AssertionError("old report rewritten")):
            self.assertEqual(p.daily(self.box, old, launch=self.fail), "already_completed")
        self.assertEqual(self.box.read_review("20261227")[1], text)
        receipt.unlink()
        out.write_text("changed report")
        self.assertEqual(p.daily(self.box, old, launch=self.fail), "already_completed")
        self.assertFalse(receipt.exists())
        out.write_text(text)
        self.assertEqual(p.daily(self.box, old, launch=self.fail), "already_completed")
        self.assertEqual({path:path.read_bytes() for path in saved}, saved)

    def test_interrupted_frozen_day_never_replays_overlapping_scores(self):
        old = dt.datetime(2026, 12, 27, tzinfo=KST)
        folder = self.box.base / "run/20261227"
        folder.mkdir()
        manifest = dict(candidates={"C01":dict(example("old"), owner=A)}, notices=[],
                        slot="20261227T0000", day="2026-12-27")
        atomic(folder / "submission.json", dump(manifest))
        # This vector passes both sets of caps but the last three fields changed meaning.
        ballot = dict(vote(), scores=[20,16,9,8,7,6,5])
        atomic(p.task_path(folder, 1, "opus"), dump({"votes":{"C01":ballot}}))
        with patch.object(p, "atomic", side_effect=AssertionError("frozen day rewritten")), \
             patch.object(p, "run_rounds", side_effect=AssertionError("old review restarted")):
            with self.assertRaisesRegex(ValueError, "2026-12-27"):
                p.daily(self.box, old, launch=self.fail)
        self.assertFalse(self.output.with_name("1227.md").exists())

    def test_quota_is_per_team_not_combined(self):
        self.submit(A,[example('a'),example('b'),example('c')])
        self.submit(B,[])
        cards,notes=collect(self.box,DAY)
        self.assertEqual(len(cards),3)
        self.assertEqual(missing_teams(cards),[B])
        self.assertTrue(any(f'{B} · 최소 제출 기준 미달' in note for note in notes))
        self.submit(B,[dict(example('preliminary'),evidence='공개된 선행 관찰만 확인, 추가 대조는 미측정')])
        cards,notes=collect(self.box,DAY)
        self.assertEqual(len(cards),4)
        self.assertFalse(missing_teams(cards))
        self.assertFalse(any('최소 제출 기준 미달' in note for note in notes))

    def test_quota_uses_valid_explicit_cards_only(self):
        atomic(self.box.dirs[B]/'outbox.json',dump(example("exchange only")))
        for entry,day in [([], DAY),([example("x")], '2026-12-26'),
                          ([example("do-not-send@example.org")], DAY)]:
            self.submit(B,entry,day)
            cards,_=collect(self.box,DAY)
            self.assertEqual(missing_teams(cards),[B])
            self.assertEqual([c['owner'] for c in cards.values()],[A])
        (self.box.dirs[B]/'candidates.json').unlink()
        self.assertEqual(missing_teams(collect(self.box,DAY)[0]),[B])

    def test_check_reports_missing_team_without_launch(self):
        self.submit(B,[])
        def check(extra):
            with patch.object(p,'Exchange',return_value=self.box), \
                 patch.object(p.sys,'argv',['panel','check',DAY,*extra]), \
                 patch.object(p,'daily',side_effect=AssertionError('must not start reviews')), \
                 patch.object(p.os,'umask'), contextlib.redirect_stdout(io.StringIO()) as out:
                p.main()
            return out.getvalue()
        self.assertIn('1건 접수',check(['--team',A]))
        for extra in [[],['--team',B]]:
            with self.assertRaises(SystemExit) as e:
                check(extra)
            self.assertEqual(e.exception.code,1)

    def test_no_candidate_no_reviews(self):
        self.submit(A,[]);self.submit(B,[])
        p.daily(self.box,self.midnight,launch=lambda *a:self.fail('no candidates'))
        self.assertIn("후보 0건",self.output.read_text())

    def test_protect_user_file(self):
        self.output.write_text("user draft")
        with self.assertRaises(ValueError):
            p.daily(self.box,self.midnight,launch=lambda *a:self.fail('must not launch'))
        self.assertEqual(self.output.read_text(),"user draft")

    def test_first_ballot_blind(self):
        c,_=collect(self.box,DAY)
        text=prompt(blind(c))
        for name in (A,B,"private_path","owner","피드백","\"peers\""):
            self.assertNotIn(name,text)

    def test_rubric_limits_match_all_review_instructions(self):
        caps = [25,20,10,10,15,10,10]
        self.assertEqual(cli.CAPS, caps)
        self.assertEqual(sum(caps), 100)
        shape = cli.schema(["C01"])["properties"]["C01"]["properties"]["scores"]
        self.assertEqual((shape["minItems"], shape["maxItems"]), (7, 7))
        for valid in (caps, [0]*7):
            self.assertEqual(cli.validate_vote(dict(vote(), scores=valid))["scores"], valid)
        for pos, cap in enumerate(caps):
            for invalid in (-1, cap+1, True, 1.0):
                scores = caps.copy()
                scores[pos] = invalid
                with self.subTest(pos=pos, invalid=invalid), self.assertRaisesRegex(ValueError, f"scores {pos+1}번"):
                    cli.validate_vote(dict(vote(), scores=scores))
        for scores in (caps[:-1], caps+[0], [25,20,15,15,10,10,5]):
            with self.assertRaises(ValueError):
                cli.validate_vote(dict(vote(), scores=scores))
        cards = blind({"C01":example("early")})
        first = {"C01":vote()}
        for text in (prompt(cards), prompt(cards, first, [first]), prompt(cards, joined=["C01"])):
            self.assertIn("독창성 25, 트랙별 과학적·기술적 파급력 20, 실증 근거 10, 독립 검증 가능성 10, "
                          "경쟁 설명·반증 15, AG2 기여도 10, 일반화 10", text)
            for phrase in (*TRACKS, "외부 검증 완료를 요구하지 않는다", "독립 검증 전에 주 트랙", "기존 연구의 재평가"):
                self.assertIn(phrase, text)

    @patch.object(cli,'sandbox',return_value=['offline-cli'])
    def test_cli_and_parsers(self,_sandbox):
        payload={'C01':vote()}
        for model in cli.MODELS:
            cmd,body,fmt=cli.command(model,'DEMO_NO_API',['C01'])
            app,slug,effort=cli.MODELS[model]
            self.assertNotIn("DEMO_NO_API"," ".join(cmd))
            self.assertIn(b"DEMO_NO_API",body)
            self.assertEqual(cmd[cmd.index('--model')+1],slug)
            self.assertEqual(cmd[cmd.index('--effort')+1],effort)
            raw={'agy':{'event':'result','result':{'status':'SUCCESS','response':json.dumps(payload)}},
                 'claude':{'structured_output':payload,'modelUsage':{slug:{}}},'codex':payload}[app]
            self.assertEqual(cli.parse(model,json.dumps(raw).encode()),payload)
        with self.assertRaises(cli.ReviewError):
            cli.parse('fable',b'{"modelUsage":{"claude-opus-5-6":{}},"structured_output":{}}')
        with self.assertRaises(cli.ReviewError):
            p.clean_votes({'C01':vote(26)},['C01'])

    def test_partial_failure(self):
        calls=[]
        admitted=[]
        threads=[]
        def launch(folder,key):
            def fake(k,request,ids):
                packet=json.loads(request.splitlines()[-1])
                stage=2 if 'peers' in packet or 'independent' in packet else 1
                calls.append((key,stage))
                if 'independent' in packet:
                    admitted.append((key,packet))
                if (k,stage) in (('fable',1),('astra',2)):
                    raise cli.ReviewError("simulated failure")
                if stage==2:
                    assert 'owner' not in request and 'private_path' not in request
                return {i:vote() for i in ids}
            t=threading.Thread(target=p.worker,args=(folder,key),kwargs={'runner':fake,'limit':2})
            threads.append(t); t.start();return "x"
        with patch.object(p,'GRACE',3),patch.object(p,'RETRY_WAIT',0):
            self.assertEqual(p.daily(self.box,self.midnight,launch=launch,limit=3),"published")
        for t in threads:t.join(3)
        self.assertEqual(len(calls),10)
        self.assertEqual(calls.count(('fable',1)),2)
        self.assertEqual(calls.count(('astra',2)),2)
        self.assertEqual(calls.count(('fable',2)),1)
        self.assertEqual(len(admitted),1)
        self.assertEqual(admitted[0][0],'fable')
        self.assertEqual(set(admitted[0][1]),{'independent','candidates'})
        self.assertEqual(admitted[0][1]['independent'],['C01','C02'])
        self.assertEqual(p.daily(self.box,self.midnight,launch=launch,limit=1),"already_completed")
        self.assertEqual(len(calls),10)
        self.assertIn("simulated failure",self.output.read_text())
        self.assertIn("8/8",self.output.read_text())
        self.assertIn("1차 반영 2표",self.output.read_text())
        self.assertIn("2차 합류 2표",self.output.read_text())
        self.assertIn("2차 단독 제외 0건",self.output.read_text())
        self.assertEqual(self.box.last_review(),"20261228")
        self.assertEqual(self.box.read_review('20261228')[1], self.output.read_text())
        for n in [A,B]:
            self.box.ack(n,'20261228T0000')
            self.assertEqual(self.box.wait(n),'review 20261228')

    def _refusal_day(self,refuser,*,refuse_again):
        # First-round votes tie. Only the final ballots distinguish the candidates.
        self.submit(A, [dict(example("a"), track="interpretation", evidence="미측정")])
        totals={'C01':dict(neon=78,astra=80,fable=56,opus=60),
                'C02':dict(neon=60,astra=66,fable=68,opus=70)}
        folder=self.box.base/'run/20261228'
        calls={key:[] for key in cli.MODELS}
        futures=[]

        def fake(key,request,ids):
            packet=json.loads(request.splitlines()[-1])
            ready=all(p.task_path(folder,1,k).is_file() for k in cli.MODELS)
            calls[key].append((ready,ids,packet))
            first=len(calls[key])==1
            if key==refuser and (first or refuse_again):
                raise cli.ReviewRefusal()
            if first:
                return {cid:vote() for cid in ids}
            # The six fixed criteria in vote() contribute 55 points.
            return {cid:vote(totals[cid][key]-55) for cid in ids}

        def launch(folder,key):
            futures.append(pool.submit(p.worker,folder,key,runner=fake,limit=2))
            return 'x'

        with ThreadPoolExecutor(max_workers=4) as pool, \
             patch.object(p,'GRACE',3),patch.object(p,'RETRY_WAIT',0):
            self.assertEqual(p.daily(self.box,self.midnight,launch=launch,limit=3),'published')
            for future in futures:future.result(timeout=3)

        self.assertEqual(len(futures),4)
        # Exactly one call per reviewer on each side of the first-round barrier.
        for key,history in calls.items():
            self.assertEqual([ready for ready,_,_ in history],[False,True],key)
        ids=list(totals)
        cards=p.read(folder/'blind.json')
        self.assertEqual(list(cards),ids)
        self.assertCountEqual([card.get("track") for card in cards.values()], ["interpretation", None])
        self.assertEqual(calls[refuser],[
            (False,ids,{'candidates':cards}),
            (True,ids,{'candidates':cards,'independent':ids})])
        first=p.read(p.task_path(folder,1,refuser))
        second=p.read(p.task_path(folder,2,refuser))
        self.assertTrue(first['attempts'][0]['refusal'])
        accepted=[] if refuse_again else ids
        self.assertEqual([a['accepted'] for a in second['attempts']],[accepted])
        self.assertEqual(second.get('joined',[]),accepted)
        report=self.output.read_text()
        self.assertEqual(report.count("**기여 트랙** interpretation"), 1)
        if refuse_again:
            self.assertTrue(second['attempts'][0]['refusal'])
            self.assertIn('유효 6/8표',report)
        else:
            self.assertIn('유효 8/8표',report)
            self.assertIn('2차 합류 2표',report)

        def forbidden(*args):self.fail('published day launched another worker')
        with patch.object(p,'atomic',side_effect=AssertionError('published day rewritten')):
            self.assertEqual(p.daily(self.box,self.midnight,launch=forbidden,limit=1),'already_completed')
        self.assertEqual(self.box.read_review('20261228')[1],report)
        return {cid:next(line for line in report.splitlines() if line.startswith(f'| {cid} · '))
                for cid in ids}

    def test_refusal_then_independent_vote_counts_once(self):
        rows=self._refusal_day('neon',refuse_again=False)
        self.assertIn('| 4/4 | 68.50 | 72.00 | 1위 → 1위 · 유지 |',rows['C01'])
        self.assertIn('| 4/4 | 66.00 | 65.00 | 2위 → 2위 · 유지 |',rows['C02'])

    def test_neon_refuses_twice_remaining_families_reverse_ranks(self):
        rows=self._refusal_day('neon',refuse_again=True)
        # Astra and the Fable/Opus mean each have half the family weight.
        self.assertIn('| 3/4 | 65.33 | 69.00 | 2위 → 1위 · 민감 |',rows['C01'])
        self.assertIn('| 3/4 | 68.00 | 67.50 | 1위 → 2위 · 민감 |',rows['C02'])

    def test_opus_refuses_twice_fable_keeps_full_family_weight(self):
        rows=self._refusal_day('opus',refuse_again=True)
        self.assertIn('| 3/4 | 71.33 | 71.33 | 1위 → 1위 · 유지 |',rows['C01'])
        self.assertIn('| 3/4 | 64.67 | 64.67 | 2위 → 2위 · 유지 |',rows['C02'])

    def test_attached_grouped_or_duplicate_windows_cannot_receive_a_review(self):
        folder = self.box.base / 'run/20261228'
        for state in ('1 0 personal', '0 1 other', '0 0 ag_review_astra'):
            with self.subTest(state=state), patch.object(p, 'tmux') as tmux:
                tmux.return_value.returncode = 0
                tmux.return_value.stdout = state
                with self.assertRaises(cli.ReviewError):
                    p.start_window(folder, 'astra')
                tmux.assert_called_once_with('list-windows', '-t', '=ag2-daily-20261228', '-F',
                                             '#{session_attached} #{session_grouped} #{window_name}')

    def test_four_tmux_windows_isolated(self):
        # Only a separate tmux socket and fake, fixed responses. No CLI in this fixture.
        sock=self.root/'sock'
        tmux=p.tmux
        def isolated(*args):
            return tmux('-f','/dev/null','-S',str(sock),*args)
        self.addCleanup(isolated,'kill-server')
        isolated('new-session','-d','-s','0','-n','personal','sleep 60').check_returncode()
        isolated('new-window','-d','-t','=0:','-n','other','sleep 60').check_returncode()
        # Keep completed fake windows available for inspection until cleanup.
        isolated('set-window-option','-g','remain-on-exit','on').check_returncode()
        def personal_windows():
            state=isolated('list-windows','-t','=0','-F',
                           '#{window_id} #{window_name} #{window_active} #{pane_id} #{session_attached}')
            state.check_returncode()
            return state.stdout
        before=personal_windows()
        # This is the only script the synthetic windows can start.
        stub=self.box.base/'panel.py'
        stub.write_text("""import sys, os, json
from pathlib import Path
sys.path.insert(0, """+repr(str(p.BASE))+""")
from panel import worker
def offline(key,query,ids):
    assert not any(x in query for x in ('ag_toy','private_path','"owner"'))
    if '"peers"' in query:
        assert len(json.loads(query.splitlines()[-1])['peers'])==3
    return {i:"""+repr(vote())+""" for i in ids}
assert sys.argv[1:3]==['worker',Path.cwd().name]
worker(Path.cwd(),sys.argv[-1],runner=offline,limit=7)
""")
        folder=self.box.base/'run/20261228'
        with patch.object(p,'BASE',self.box.base),patch.object(p,'tmux',isolated),patch.object(p,'GRACE',3):
            self.assertEqual(p.daily(self.box,self.midnight,limit=7),'published')
            with self.assertRaises(cli.ReviewError):
                p.start_window(folder,'astra')
            # A grouped session would also add every new window to session 0.
            shared=self.box.base/'run/20261229'
            shared.mkdir()
            isolated('new-session','-d','-s','ag2-daily-20261229','-t','0').check_returncode()
            with self.assertRaises(cli.ReviewError):
                p.start_window(shared,'astra')
        self.assertEqual(personal_windows(),before)
        daily=isolated('list-windows','-t','=ag2-daily-20261228','-F',
                       '#{session_name} #{session_attached} #{window_name} #{window_id}')
        daily.check_returncode()
        ids={key:(folder/f'{key}.window').read_text().strip() for key in cli.MODELS}
        self.assertEqual(len(set(ids.values())),4)
        self.assertCountEqual(daily.stdout.splitlines(),[
            f'ag2-daily-20261228 0 ag_review_{key} {wid}' for key,wid in ids.items()])
        self.assertEqual(len(list(folder.glob('r?-*.json'))),8)
        self.assertEqual([x.name for x in self.output.parent.iterdir()],['1228.md'])
        self.assertIn('8/8',self.output.read_text())
        self.assertIn('심사 완료',self.output.read_text())


if __name__ == "__main__":
    unittest.main()
