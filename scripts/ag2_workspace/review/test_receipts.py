import unittest, tempfile, json
from pathlib import Path
from receipts import classify, action, outcome, correlate, summarize, routes, digest, MODEL, SONNET, LITERATURE, REVIEWERS
class Receipts(unittest.TestCase):
    def test_review_roles_are_separate(self):
        self.assertEqual(REVIEWERS['direction'],{
            'F':dict(model='anthropic/claude-fable-5-2',reasoning_effort='high'),
            'A':dict(model='gpt-6.3-astra',reasoning_effort='max'),
            'O':dict(model='anthropic/claude-opus-5-6',reasoning_effort='xhigh'),
        })
        self.assertEqual(REVIEWERS['verification'],dict(model='anthropic/claude-opus-5-6',reasoning_effort='xhigh'))
        self.assertEqual(REVIEWERS['verification_fallback'],dict(model='gpt-6.3-astra',reasoning_effort='high'))
        self.assertEqual(LITERATURE['reading_fallback'],dict(model='gpt-6.3-astra',reasoning_effort='high'))
    def test_single_verifier_fallback_is_one_way(self):
        primary=REVIEWERS['verification']['model']
        backup=REVIEWERS['verification_fallback']['model']
        for status in ('refused','empty','error','quota','throttled','transport','overloaded','invalid_request','spawn_failed'):
            with self.subTest(status=status):
                self.assertEqual(action(status,primary,'verification'),'switch_to_astra_high')
                self.assertEqual(action(status,backup,'verification'),'record_missing_do_not_resend')
                self.assertEqual(action(status,REVIEWERS['direction']['F']['model'],'verification'),'record_missing_do_not_resend')
                self.assertEqual(action(status,primary,'review'),'record_missing_do_not_resend')
                self.assertEqual(action(status,primary,'literature'),'switch_to_astra_high')
        for m in (primary,backup):
            self.assertEqual(action('answered',m,'verification'),'read_report')
            self.assertEqual(action('unconfirmed',m,'verification'),'unconfirmed')
    def test_opus_review_is_not_a_literature_assignment(self):
        opus=REVIEWERS['direction']['O']['model']
        for status in ('refused','empty','error','quota','throttled','transport','overloaded','invalid_request'):
            self.assertEqual(action(status,opus,'review'),'record_missing_do_not_resend')
            self.assertEqual(action(status,opus,'literature'),'switch_to_astra_high')
        for status in ('unconfirmed','answered'):
            self.assertEqual(action(status,opus,'review'),action(status,opus,'literature'))
    def test_historical_panel_compositions(self):
        rows=[]
        for third in ('gpt-6.2-sol','antigravity-acp/gemini-4-neon',MODEL):
            for m in ('anthropic/claude-fable-5-2','gpt-6.3-astra',third):
                rows.append(dict(group=third,model=m,status='answered',outputs=1))
        out=summarize(rows)
        self.assertEqual(out['identical_three_model_briefs'],3)
        self.assertEqual(out['opus_in_trios'],{'answered':1})
        self.assertEqual(out['by_model']['gpt-6.2-sol'],{'answered':1})
        self.assertEqual(out['by_model']['antigravity-acp/gemini-4-neon'],{'answered':1})
        self.assertEqual(summarize(rows[:2])['identical_three_model_briefs'],0)
        self.assertEqual(summarize(rows[:2]+[dict(rows[0],model=SONNET)])['identical_three_model_briefs'],0)
    def test_literature_routes(self):
        self.assertEqual(LITERATURE,{
            'survey':dict(model='anthropic/claude-sonnet-5-6',reasoning_effort='xhigh'),
            'survey_fallback':dict(model='gpt-6.3-astra',reasoning_effort='medium'),
            'reading':dict(model='anthropic/claude-opus-5-6',reasoning_effort='xhigh'),
            'reading_fallback':dict(model='gpt-6.3-astra',reasoning_effort='high'),
        })
        self.assertEqual(MODEL,LITERATURE['reading']['model'])
        self.assertEqual(SONNET,LITERATURE['survey']['model'])
    def test_previous_version_receipts(self):
        old='anthropic/claude-opus-5-5'
        self.assertEqual(action('refused',old,'literature'),'switch_to_astra_high')
        self.assertEqual(action('refused','anthropic/claude-sonnet-5-5','literature'),'switch_to_astra_medium')
        rows=[dict(group=k,model=m,status='refused' if m==opus else 'answered',outputs=0)
              for k,opus in [('past',old),('current',MODEL)]
              for m in [opus,'gpt-6.3-astra','anthropic/claude-fable-5-2']]
        out=summarize(rows)
        self.assertEqual(out['identical_three_model_briefs'],2)
        self.assertEqual(out['opus_refused_before_tool_output'],2)
        self.assertEqual(out['opus_in_trios'],{'refused':2})
        self.assertEqual(out['by_model'][old],{'refused':1})
        self.assertEqual(out['by_model'][MODEL],{'refused':1})
    def test_model_versions_stay_distinct(self):
        old='anthropic/claude-opus-5-5'
        rows=[dict(group='Q',id=k,model=m,effort='xhigh',status='answered',outputs=1,begin=1,end=500)
              for k,m in [('previous',old),('current',MODEL)]]
        self.assertEqual(summarize(rows)['repeated_assignments'],0)
        entry=dict(key='parent',start=2,end=490,requested=MODEL,effort='xhigh',
                   served='claude-opus-5-6',status=200,sends=1,terminal='upstream')
        correlate(rows,[entry],'parent')
        self.assertEqual(rows[0]['route'],'unknown')
        self.assertEqual(rows[1]['route']['served'],'claude-opus-5-6')
        self.assertEqual(action('refused','antigravity-acp/claude-sonnet-5-6','literature'),
                         'record_missing_do_not_resend')
    def test_sonnet_screening(self):
        model=SONNET
        self.assertEqual(action('answered',model,'literature'),'read_report')
        self.assertEqual(action('unconfirmed',model,'literature'),'unconfirmed')
        for status in ('refused','quota','throttled','invalid_request','transport','overloaded','empty','error','spawn_failed'):
            self.assertEqual(action(status,model,'literature'),'switch_to_astra_medium')
            self.assertEqual(action(status,model),'switch_to_astra_medium')
            fallback=LITERATURE['survey_fallback']['model']
            self.assertEqual(action(status,fallback,'literature'),'record_missing_do_not_resend')
        self.assertEqual(action('unconfirmed',fallback,'literature'),'unconfirmed')
        self.assertEqual(action('answered',fallback,'literature'),'read_report')
    def test_literature_fallback_only_on_confirmed_opus_failure(self):
        for status in ('refused','quota','throttled','invalid_request','transport','overloaded','empty','error'):
            self.assertEqual(action(status,MODEL,'literature'),'switch_to_astra_high')
        self.assertEqual(action('answered',MODEL,'literature'),'read_report')
        self.assertEqual(action('unconfirmed',MODEL,'literature'),'unconfirmed')
        self.assertEqual(action('refused','gpt-6.2-sol','literature'),'record_missing_do_not_resend')
        self.assertEqual(action('refused','gpt-6.3-astra','literature'),'record_missing_do_not_resend')
    def test_refusal(self):
        event={'error':{'message':'upstream ended with stop_reason "refusal"','codex_error_info':'invalid_prompt'}}
        self.assertEqual(action(classify(event)), 'record_missing_do_not_resend')
    def test_historical_opus_refusal(self):
        status=classify({'error':{'message':'upstream ended with stop_reason "refusal"'}})
        old='anthropic/claude-opus-5-5'
        self.assertEqual(action(status,old),'switch_to_sol_xhigh')
        self.assertEqual(action(status,MODEL,'verification'),'switch_to_astra_high')
        self.assertEqual(action(status,'gpt-6.2-sol'),'record_missing_do_not_resend')
        self.assertEqual(action('answered',MODEL),'read_report')
        self.assertEqual(action('throttled',old),'respect_provider_wait')
        self.assertEqual(action('invalid_request',old),'inspect_request')
    def test_generic400(self):
        self.assertEqual(classify({'error':{'message':'400','codex_error_info':'invalid_prompt'}}),'invalid_request')
    def test_429(self):
        self.assertEqual(classify({'error':{'message':'rate limit exceeded','codex_error_info':{'http_status_code':429}}}),'throttled')
        self.assertEqual(classify({'error':{'message':'429 quota exceeded'}}),'quota')
        self.assertEqual(classify({'error':{'message':'529 overloaded'}}),'overloaded')
        self.assertEqual(classify({'error':{'message':'quota exhausted'}}),'quota')
    def test_usage_limit(self):
        self.assertEqual(classify({'error':{'codex_error_info':'usage_limit_exceeded',
                                            'message':'You’ve hit your usage limit.'}}),'quota')
    def test_inconsistent_route(self):
        entry=dict(key='parent',start=2,end=490,requested=MODEL,effort='xhigh',
                   served='claude-opus-5-6',status=200,sends=1,terminal='upstream')
        child=dict(model=MODEL,begin=1,end=500,status='throttled',id='a')
        correlate([child],[entry],'parent')
        self.assertEqual(child['route'],'conflict')
        self.assertEqual(child['status'],'throttled')
        correlate([child],[entry,dict(entry,status=429)],'parent')
        self.assertEqual(child['route'],'ambiguous')
        correlate([child],[dict(entry,status=429)],'parent')
        self.assertEqual(child['route']['status'],429)
    def test_unanswered(self):
        self.assertEqual(classify(None),'unconfirmed')
        self.assertEqual(classify({'last_agent_message':None}),'empty')
        self.assertEqual(classify({'last_agent_message':'ok','error':{'message':'connection reset'}}),'transport')
    def test_partial(self):
        with tempfile.TemporaryDirectory()as tmp:
            f=Path(tmp)/'x'
            f.write_text(json.dumps(dict(type='event_msg',timestamp='2026-01-01T00:00:00Z',payload=dict(type='task_complete',last_agent_message='yes')))+'\n')
            self.assertEqual(outcome(f)[0],'answered')
            with f.open('a')as w:w.write(json.dumps(dict(type='event_msg',payload=dict(type='task_started')))+'\n'+ '{"x":')
            self.assertEqual(outcome(f)[0],'unconfirmed')
    def test_parent(self):
        entry=dict(key='parent',start=2,end=490,requested=MODEL,effort='xhigh',served='claude-opus-5-6',status=400,sends=1,terminal='upstream')
        a=dict(model=MODEL,begin=1,end=500,status='answered',outputs=1,group='one',id='a')
        b={**a,'id':'b'}
        correlate([a,b],[entry],'parent')
        self.assertEqual([a['route'],b['route']],['ambiguous']*2)
        correlate([a],[entry,entry],'parent')
        self.assertEqual(a['route'],'ambiguous')
        correlate([a],[entry],'parent')
        self.assertEqual(a['route']['status'],400)
        self.assertEqual(a['status'],'answered')
    def test_separate_error_and_missing_time(self):
        with tempfile.TemporaryDirectory()as tmp:
            f=Path(tmp)/'events'
            standalone=dict(type='event_msg',payload=dict(type='error',message='rate limit'))
            empty=dict(type='event_msg',payload=dict(type='task_complete'))
            f.write_text(json.dumps(standalone)+'\n'+json.dumps(empty)+'\n')
            self.assertEqual(outcome(f),('throttled',0,0,False))
            final=dict(type='event_msg',payload=dict(type='task_complete',last_agent_message='text',error={'message':'connection reset'}))
            f.write_text(json.dumps(final)+'\n')
            self.assertEqual(outcome(f),('transport',0,0,True))
    def test_duplicate(self):
        g=dict(group='Q',model=MODEL,status='answered',outputs=0,effort='xhigh')
        one,two=g.copy(),g.copy()
        summary=summarize([one,two])
        self.assertEqual(summary['reports_to_read'],1)
        self.assertEqual(summary['repeated_assignments'],1)
        self.assertTrue(two['repeat'] and one['brief_number']==two['brief_number'])
    def test_trio(self):
        t=[dict(group='Q',model=m,status='refused'if m==MODEL else 'answered',outputs=0)
           for m in [MODEL,'gpt-6.3-astra','anthropic/claude-fable-5-2']]
        out=summarize(t)
        self.assertEqual((out['reports_to_read'],out['unanswered'],out['identical_three_model_briefs']),(2,1,1))
        self.assertEqual(out['opus_in_trios'],{'refused':1})
    def test_private(self):
        with tempfile.TemporaryDirectory()as tmp:
            p=Path(tmp)/'records'
            p.write_text(''.join(json.dumps(dict(conversationId=digest(i)[:32],requestBody='PRIVATE',timestamp=4,durationMs=32,accountLogLabel='PRIVATE'))+'\n' for i in ('a','b')))
            z=routes(p,['a'],5000)
            self.assertEqual(len(z),1)
            self.assertNotIn('PRIVATE',str(z))
if __name__=='__main__':unittest.main()
