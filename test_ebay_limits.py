import unittest
from unittest.mock import Mock
from upstream import UpstreamError
from ebay_limits import recover_request, read_limits

URL = 'https://api.ebay.com/buy/browse/v1/item/v1%7C123456789012%7C0?fieldgroups=COMPACT'
HEADERS = {'Authorization': 'Bearer fixture-secret'}

def usage(remaining=0, name='getItem'):
    return {'rateLimits': [{'apiContext':'buy','apiName':'browse','resources':[
        {'name':name,'rates':[{'limit':5000,'remaining':remaining,'timeWindow':86400,
                              'reset':'2026-12-18T00:00:00Z','token':'fixture-secret'}]}]}]}

class RecoveryTests(unittest.TestCase):
    def test_transient_recovers_same_request_and_honors_retry_after(self):
        client=Mock();client.api.side_effect=[UpstreamError(429,retry_after=65), usage(10), {'itemId':'ok'}]
        state={};sleep=Mock()
        self.assertEqual(recover_request(client,URL,HEADERS,state,sleep),{'itemId':'ok'})
        self.assertEqual([c.args[0] for c in sleep.call_args_list],[30,30,5])
        self.assertEqual(client.api.call_args_list[0],client.api.call_args_list[2])
        self.assertEqual(state['rate_limit_recovered_requests'],1)

    def test_confirmed_exhaustion_does_not_sleep_or_retry(self):
        client=Mock();client.api.side_effect=[UpstreamError(429),usage()]
        sleep=Mock();state={}
        with self.assertRaises(UpstreamError) as caught:
            recover_request(client,URL,HEADERS,state,sleep)
        self.assertEqual(caught.exception.kind,'quota_exhausted')
        self.assertEqual(client.api.call_count,2);sleep.assert_not_called()
        self.assertNotIn('fixture-secret',str(state))

    def test_other_resource_exhaustion_does_not_block_get_item(self):
        client=Mock();client.api.side_effect=[UpstreamError(429),usage(name='search'),{}]
        self.assertEqual(recover_request(client,URL,HEADERS,{},Mock()),{})

    def test_auth_and_quota_failures_are_not_retried(self):
        for kind in ('authentication','access_denied','quota_exhausted'):
            client=Mock();client.api.side_effect=UpstreamError(429,kind=kind)
            with self.assertRaises(UpstreamError):
                recover_request(client,URL,HEADERS,{},Mock())
            self.assertEqual(client.api.call_count,1)

    def test_recovery_exhausted_preserves_original_error(self):
        client=Mock();client.api.side_effect=[UpstreamError(429),usage(10)]
        with self.assertRaises(UpstreamError):
            recover_request(client,URL,HEADERS,{'rate_limit_recovery_attempts':1},Mock())
        self.assertEqual(client.api.call_count,2)

    def test_diagnostic_failure_does_not_invent_quota(self):
        client=Mock();client.api.side_effect=[UpstreamError(429),ValueError('fixture-secret'),{}]
        state={}
        self.assertEqual(recover_request(client,URL,HEADERS,state,Mock()),{})
        self.assertEqual(state['rate_limit_diagnostic'],{'kind':'unavailable'})
        self.assertNotIn('fixture-secret',str(state))
