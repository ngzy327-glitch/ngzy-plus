import asyncio,base64,hashlib,hmac,json,unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from Crypto.PublicKey import RSA
from core.claimers.vbipay_protocol import (ProtocolKeys,ProtocolError,signature,normalize_url,
    encrypt_body,decrypt_body,DirectClient)
from core.claimers.vbipay_protocol_flow import run_claim,challenge_metadata

class CryptoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key=RSA.generate(2048)
    def test_signature_exact_newlines_and_normalization(self):
        raw='POST\n/v2/auth/tgMiniApp/login\n123\nABC\n{}\n'
        expected=base64.b64encode(hmac.new(b'k'*32,raw.encode(),hashlib.sha256).digest()).decode()
        self.assertEqual(signature(b'k'*32,'post','/member/v2/auth/tgMiniApp/login','123','ABC','{}'),expected)
    def test_encryption_roundtrip_utf8(self):
        body='{"中文":"验证"}'
        cipher,header=encrypt_body(body,self.key.public_key().export_key())
        self.assertEqual(decrypt_body(cipher,header,self.key.export_key()),body)
    def test_invalid_response_is_not_silently_accepted(self):
        with self.assertRaises(ProtocolError):decrypt_body('bad','bad',self.key.export_key())
    def test_challenge_metadata_never_exports_unknown_secrets(self):
        d=challenge_metadata({'data':{'sceneId':'s','prefix':'p','region':'cn','challengeMethod':'aliyun','token':'SECRET'}})
        self.assertNotIn('token',d)
        self.assertEqual(d['sceneId'],'s')

class FlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_already_claimed_does_not_submit(self):
        c=SimpleNamespace(detail=AsyncMock(return_value={'data':{'myClaimedAmount':'0.5'}}),claim=AsyncMock())
        result=await run_claim(c,'RP123')
        self.assertEqual(result['state'],'already_claimed');c.claim.assert_not_awaited()
    async def test_missing_captcha_stops_after_one_claim(self):
        c=SimpleNamespace(detail=AsyncMock(return_value={'data':{'myClaimedAmount':'0'}}),
          claim=AsyncMock(return_value={'code':100004,'data':{'sceneId':'s','prefix':'p','region':'cn','challengeMethod':'aliyun'}}))
        result=await run_claim(c,'RP123')
        self.assertEqual(result['state'],'verification_required');c.claim.assert_awaited_once()
    async def test_http_denial_does_not_submit(self):
        c=SimpleNamespace(detail=AsyncMock(return_value={'http_status':403}),claim=AsyncMock())
        result=await run_claim(c,'RP123')
        self.assertEqual(result['state'],'detail_http_rejected');c.claim.assert_not_awaited()
    async def test_success_requires_own_positive_receipt(self):
        c=SimpleNamespace(detail=AsyncMock(side_effect=[{'data':{'myClaimedAmount':'0'}},{'data':{'myClaimedAmount':'0.5','currencyCode':'USDT'}}]),claim=AsyncMock(return_value={'code':0}))
        result=await run_claim(c,'RP123')
        self.assertEqual((result['state'],result['amount']),('claimed','0.5'))
    async def test_provided_endpoints_and_tls_remain_enabled(self):
        c=DirectClient(ProtocolKeys(b'k'*32,'',''))
        c.request=AsyncMock(return_value={})
        await c.detail('RP123');self.assertEqual(c.request.call_args.args[:2],('GET','/asset/v2/redPacket/detail?redPacketId=RP123'))
        await c.claim('RP123');self.assertEqual(c.request.call_args.args[1],'/asset/v2/redPacket/claim')
        self.assertTrue(c.session.verify);c.close()

    async def test_one_continuation_after_explicit_challenge_no_token_export(self):
        from unittest.mock import patch
        c=SimpleNamespace(detail=AsyncMock(side_effect=[{'data':{'myClaimedAmount':'0'}},{'data':{'myClaimedAmount':'0.5','currencyCode':'USDT'}}]),
            claim=AsyncMock(side_effect=[{'code':100004,'data':{'challengeMethod':'aliyun','sceneId':'s','prefix':'p','region':'cn','secret':'NEVER_PRINT'}},{'code':0}]))
        page=SimpleNamespace(evaluate=AsyncMock())
        with patch('core.claimers.vbipay_protocol_flow.solve_challenge',AsyncMock(return_value='PRIVATE_CAPTCHA')):
            result=await run_claim(c,'RP123',page=page,slider=AsyncMock())
        self.assertEqual(result['state'],'claimed')
        self.assertEqual(c.claim.await_count,2)
        self.assertEqual(c.claim.call_args.kwargs['captcha'],'PRIVATE_CAPTCHA')
        self.assertNotIn('PRIVATE_CAPTCHA',json.dumps(result))
        self.assertNotIn('NEVER_PRINT',json.dumps(result))

    async def test_challenge_failure_never_repeats_claim(self):
        from unittest.mock import patch
        c=SimpleNamespace(detail=AsyncMock(return_value={'data':{'myClaimedAmount':'0'}}),
          claim=AsyncMock(return_value={'code':100004,'data':{'challengeMethod':'cloudFlare'}}))
        page=SimpleNamespace(evaluate=AsyncMock())
        with patch('core.claimers.vbipay_protocol_flow.solve_challenge',AsyncMock(side_effect=TimeoutError)):
            result=await run_claim(c,'RP123',page=page,slider=AsyncMock())
        self.assertEqual(result['state'],'unconfirmed');c.claim.assert_awaited_once()
