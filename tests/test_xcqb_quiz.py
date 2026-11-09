import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from core.claimers.xcqb_quiz import parse_quiz,arithmetic_choice,button_choice
from core.claimers.direct import DirectClaimer

POPUP='本人验证题：8 + 9 = ?\nA: 15  B: 17  C: 50  D: 74\n记住答案字母，关闭后在原卡片点选。\n答对后领取到账，无需注册。2分钟有效。'
def card(labels=('A','B','C','D')):
    return NS(reply_markup=NS(rows=[NS(buttons=[NS(text=x,data=x.encode()) for x in labels])]))

class ParsingTests(unittest.TestCase):
    def test_screenshot_math_and_buttons(self):
        q=parse_quiz(POPUP)
        self.assertEqual(q.options,{'A':'15','B':'17','C':'50','D':'74'})
        self.assertEqual(arithmetic_choice(q),'B')
        for label in ('B','[B]','B: 17','选B'):self.assertEqual(button_choice(label),'B')
        self.assertIsNone(button_choice('领取红包'))
    def test_safe_arithmetic_and_ambiguity(self):
        for expression,options,answer in [('(8+9)*2', ['34','17','8','9'],'A'),('9÷2',['1','2','4.5','5'],'C'),('8-9',['0','1','-1','2'],'C')]:
            text='本人验证题：'+expression+' = ?\n'+' '.join(f'{k}: {v}' for k,v in zip('ABCD',options))
            self.assertEqual(arithmetic_choice(parse_quiz(text)),answer)
        q=parse_quiz(POPUP.replace('A: 15','A: 17'));self.assertIsNone(arithmetic_choice(q))
        self.assertIsNone(parse_quiz('普通问题 A: 1 B: 2 C: 3 D: 4'))
        self.assertIsNone(parse_quiz('本人验证题 A: 1 B: 2 C: 3'))
        q=parse_quiz(POPUP.replace('8 + 9','__import__("os")'));self.assertIsNone(arithmetic_choice(q))
    def test_prompt_not_judged_success(self):
        r=DirectClaimer(None)._judge(POPUP,{})
        self.assertFalse(r.ok);self.assertEqual(r.error_reason,'verification_required')

class FakeClient:
    def __init__(self,popup=POPUP,final='🎉领取成功，获得0.50 USDT',labels=('A','B','C','D')):
        self.replies=[NS(message=popup,url=None),NS(message=final,url=None)]
        self.requests=[]
        self.get_input_entity=AsyncMock(return_value='peer')
        self.get_messages=AsyncMock(return_value=card(labels))
    async def __call__(self,request):
        self.requests.append(request)
        return self.replies.pop(0)

class FlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_fast_path_answers_original_card(self):
        c=FakeClient();d=DirectClaimer(c);d._quiz_ai=AsyncMock()
        tm={};r=await d.claim_fast(-123,42,b'claim',tm)
        self.assertTrue(r.ok);self.assertEqual(r.amount,'0.50 USDT')
        self.assertEqual([x.data for x in c.requests],[b'claim',b'B'])
        self.assertEqual([x.msg_id for x in c.requests],[42,42])
        c.get_messages.assert_awaited_once_with('peer',ids=42)
        d._quiz_ai.assert_not_awaited()
    async def test_local_path_handles_letter_question_with_ai(self):
        popup='本人验证题：将 AB 和 CD 按顺序拼接\nA: ACBD B: CDAB C: ABCD D: ABDC\n记住答案字母'
        c=FakeClient(popup);d=DirectClaimer(c);d._quiz_ai=AsyncMock(return_value='C')
        event=NS(get_input_chat=AsyncMock(return_value='peer'))
        r=await d.claim(event,NS(id=9),b'claim',{})
        self.assertTrue(r.ok);self.assertEqual(c.requests[-1].data,b'C');d._quiz_ai.assert_awaited_once()
    async def test_unknown_ai_answer_no_guess(self):
        c=FakeClient(POPUP.replace('8 + 9','字母规律题'));d=DirectClaimer(c);d._quiz_ai=AsyncMock(return_value=None)
        r=await d.claim_fast(-123,42,b'claim',{})
        self.assertFalse(r.ok);self.assertFalse(r.retryable);self.assertEqual(len(c.requests),1)
    async def test_missing_or_ambiguous_button_no_guess(self):
        for labels in [('A','C','D'),('B','B')]:
            c=FakeClient(labels=labels);r=await DirectClaimer(c).claim_fast(-123,42,b'claim',{})
            self.assertFalse(r.ok);self.assertEqual(len(c.requests),1)
    async def test_wrong_answer_is_not_success_or_retried(self):
        c=FakeClient(final='答案错误');r=await DirectClaimer(c).claim_fast(-123,42,b'claim',{})
        self.assertFalse(r.ok);self.assertFalse(r.retryable);self.assertEqual(r.error_reason,'wrong_captcha')
        self.assertEqual(len(c.requests),2)
    async def test_popup_after_answer_not_success(self):
        c=FakeClient(final=POPUP);r=await DirectClaimer(c).claim_fast(-123,42,b'claim',{})
        self.assertFalse(r.ok);self.assertFalse(r.retryable)
    async def test_ordinary_receipt_unchanged(self):
        c=FakeClient(popup='🎉领取成功 1 USDT');r=await DirectClaimer(c).claim_fast(-123,42,b'claim',{})
        self.assertTrue(r.ok);self.assertEqual(len(c.requests),1);c.get_messages.assert_not_awaited()

    async def test_ai_uses_existing_account_configuration_and_only_quiz_payload(self):
        import sys,json
        from types import ModuleType
        from unittest.mock import Mock,patch
        c=FakeClient();d=DirectClaimer(c)
        create=AsyncMock(return_value=NS(choices=[NS(message=NS(content='{"answer":"B","confidence":0.99}'))]))
        ai=NS(chat=NS(completions=NS(create=create)))
        solver=NS(_get_client=Mock(return_value=ai),model='default')
        g=NS(client=c,solver=solver,run=NS(ai_enabled=True,vision_providers=[{'model':'configured-model','api_key':'PRIVATE_KEY','base_url':'https://example.test'}]))
        module=ModuleType('backend.runner');module.runner=NS(_runs={1:{'grabber':g}})
        with patch.dict(sys.modules,{'backend.runner':module}):
            answer=await d._quiz_ai(parse_quiz(POPUP))
        self.assertEqual(answer,'B')
        self.assertEqual(create.call_args.kwargs['model'],'configured-model')
        payload=json.dumps(create.call_args.kwargs['messages'])
        self.assertNotIn('PRIVATE_KEY',payload)
        self.assertNotIn('session',payload)

    async def test_conditional_or_intermediate_answer_reply_not_success(self):
        for feedback in ['验证通过，请点击领取红包','回答正确，尚未领取','答对后领取到账','未到账，请等待']:
            c=FakeClient(final=feedback);r=await DirectClaimer(c).claim_fast(-123,42,b'claim',{})
            self.assertFalse(r.ok);self.assertFalse(r.retryable)
